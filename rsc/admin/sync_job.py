"""Run a Discord sync as one job: one per guild at a time, a failure per member, progress in one message."""

import io
import logging
import time
from collections.abc import Awaitable, Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Generic, TypeVar

import discord
from discord import ui
from discord.utils import escape_markdown, format_dt

from rsc.exceptions import DiscordNameTooLong
from rsc.logs import GuildLogAdapter
from rsc.transactions.writer import PlannedEdit, SyncKind, SyncStats, dry_run, member_visited
from rsc.utils.utils import NICKNAME_MAX_LENGTH

logger = logging.getLogger("rsc.admin.sync_job")
log = GuildLogAdapter(logger)

RowT = TypeVar("RowT")

PROGRESS_INTERVAL_S = 15.0
FAILURES_SHOWN = 20
# Keeps 20 failures and the rest of the card inside Discord's 4,000 characters of text per message.
FAILURE_REASON_LIMIT = 120
NO_PINGS = discord.AllowedMentions.none()
MISSING_FILENAME = "not-in-server.txt"

TITLES: dict[SyncKind, str] = {
    SyncKind.NIGHTLY: "Nightly Sync",
    SyncKind.PLAYERS: "League Player Sync",
    SyncKind.NONPLAYING: "Non-Playing Sync",
    SyncKind.MEMBER: "Member Sync",
    SyncKind.FREE_AGENT: "Free Agent Sync",
    SyncKind.DRAFT_ELIGIBLE: "Draft Eligible Sync",
    SyncKind.TRANSACTION_CHANNELS: "Transaction Channel Sync",
    SyncKind.FRANCHISE_ROLES: "Franchise Role Sync",
    SyncKind.TIERS: "Tier Sync",
}
# The syncs that post a progress message with a Cancel button.
WITH_PROGRESS = frozenset({SyncKind.PLAYERS, SyncKind.NONPLAYING, SyncKind.FREE_AGENT, SyncKind.DRAFT_ELIGIBLE})


@dataclass(frozen=True)
class SyncHolder:
    kind: SyncKind
    started_by: str
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))


class SyncAlreadyRunningError(Exception):
    def __init__(self, holder: SyncHolder):
        super().__init__(f"A {holder.kind} sync started by {holder.started_by} is running.")
        self.holder = holder


_running: dict[int, SyncHolder] = {}


@contextmanager
def hold_guild(guild_id: int, holder: SyncHolder) -> Generator[None, None, None]:
    """Let one sync run in a guild at a time. The hold ends with the block, also when the block raises."""
    running = _running.setdefault(guild_id, holder)
    if running is not holder:
        raise SyncAlreadyRunningError(running)
    try:
        yield
    finally:
        del _running[guild_id]


@dataclass(frozen=True)
class Failure:
    member_id: int
    reason: str


@dataclass(frozen=True)
class MissingPlayer:
    """A league player the API lists whose Discord account is not in the server."""

    discord_id: int | None
    name: str
    status: str


@dataclass(frozen=True)
class SyncReport:
    kind: SyncKind
    dry_run: bool
    cancelled: bool
    checked: int
    total: int
    missing: tuple[MissingPlayer, ...]
    changed: int
    requests: int
    failures: tuple[Failure, ...]
    planned: tuple[PlannedEdit, ...]
    elapsed_s: float


EXPECTED_FAILURES = (discord.HTTPException, ValueError, AttributeError)
NICKNAME_REFUSED = "Nickname left as it is. Discord does not let the bot rename this member."


def failure_reason(exc: Exception) -> str:
    match exc:
        case DiscordNameTooLong():
            length = f"{len(exc.nickname)} characters where Discord allows {NICKNAME_MAX_LENGTH}"
            return f"Nickname too long, {length}. {escape_markdown(exc.nickname)}"
        case discord.HTTPException():
            return f"Discord refused the change. {exc.text or exc.status}"
        case _:
            return str(exc) or type(exc).__name__


class SyncJob(Generic[RowT]):
    """Sync each (member, row) pair in turn. A member who fails is recorded and the job goes on to the next.

    `sync_member` plans the member's roles and nickname and writes them through
    the writer. In a dry run the writer records each write instead of sending it, and the job
    logs each one at DEBUG.
    """

    def __init__(
        self,
        kind: SyncKind,
        guild: discord.Guild,
        targets: Sequence[tuple[discord.Member, RowT]],
        sync_member: Callable[[discord.Member, RowT], Awaitable[object]],
        *,
        dry_run: bool = False,
        missing: Sequence[MissingPlayer] = (),
        clock: Callable[[], float] = time.monotonic,
    ):
        self.kind = kind
        self.guild = guild
        self.targets = targets
        self.sync_member = sync_member
        self.dry_run = dry_run
        self.missing = tuple(missing)
        self.clock = clock

    def dry(self) -> "SyncJob[RowT]":
        """The same job over the same targets, writing nothing."""
        return SyncJob(self.kind, self.guild, self.targets, self.sync_member, dry_run=True, missing=self.missing, clock=self.clock)

    async def run(self, stats: SyncStats, progress: "SyncProgress | None" = None) -> SyncReport:
        started = self.clock()
        failures: dict[int, Failure] = {}
        checked = 0
        cancelled = False
        with dry_run(self.dry_run) as planned:
            for member, row in self.targets:
                if progress and progress.cancelled:
                    cancelled = True
                    break
                member_visited()
                try:
                    await self.sync_member(member, row)
                except Exception as exc:
                    failures[member.id] = Failure(member.id, failure_reason(exc))
                    log.warning(
                        "Sync of %s (%d) failed: %s",
                        member.display_name,
                        member.id,
                        exc,
                        guild=self.guild,
                        exc_info=not isinstance(exc, EXPECTED_FAILURES),
                    )
                checked += 1
                if progress:
                    await progress.update(checked, len(self.targets), len(failures))

        for edit in planned:
            log.debug("Dry run. %s", describe_edit(edit), guild=self.guild)

        # The writer counts a member whose nickname Discord refused, after their roles were written.
        for member_id in sorted(stats.failed - failures.keys()):
            failures[member_id] = Failure(member_id, NICKNAME_REFUSED)

        return SyncReport(
            kind=self.kind,
            dry_run=self.dry_run,
            cancelled=cancelled,
            checked=checked,
            total=len(self.targets),
            missing=self.missing,
            changed=len(stats.changed),
            requests=sum(stats.requests.values()),
            failures=tuple(failures.values()),
            planned=tuple(planned),
            elapsed_s=self.clock() - started,
        )


def may_control(interaction: discord.Interaction, starter_id: int) -> bool:
    user = interaction.user
    return user.id == starter_id or (isinstance(user, discord.Member) and user.guild_permissions.manage_guild)


class _CancelButton(ui.Button["SyncProgress"]):
    def __init__(self):
        super().__init__(label="Cancel", style=discord.ButtonStyle.danger)

    async def callback(self, interaction: discord.Interaction):
        if self.view is not None:
            await self.view.cancel(interaction)


class SyncProgress(ui.LayoutView):
    """The progress message in the invoking channel. Edited at most once per `PROGRESS_INTERVAL_S`.

    It is a channel message, not an interaction reply, so a run that outlives
    the 15 minute interaction token can still edit it and post its summary.
    """

    def __init__(
        self, kind: SyncKind, starter: discord.User | discord.Member, *, dry_run: bool, clock: Callable[[], float] = time.monotonic
    ):
        super().__init__(timeout=None)
        self.title = f"{TITLES[kind]} Dry Run" if dry_run else TITLES[kind]
        self.starter_id = starter.id
        self.starter_mention = starter.mention
        self.cancelled = False
        self.clock = clock
        self.last_edit = clock()
        self.message: discord.Message | None = None
        self.text = ui.TextDisplay("")
        self.button = _CancelButton()
        self.add_item(self.text)
        self.add_item(ui.ActionRow(self.button))

    def _line(self, status: str) -> str:
        return f"**{self.title}** started by {self.starter_mention}\n{status}\n-# Updates every {PROGRESS_INTERVAL_S:.0f} seconds."

    async def post(self, channel: discord.abc.Messageable, total: int) -> bool:
        self.text.content = self._line(f"Checked 0 of {total} members.")
        self.message = await self._send(channel, self)
        self.last_edit = self.clock()
        return self.message is not None

    async def update(self, checked: int, total: int, failed: int) -> None:
        if self.cancelled or self.clock() - self.last_edit < PROGRESS_INTERVAL_S:
            return
        self.last_edit = self.clock()
        failures = f" {failed} failed so far." if failed else ""
        self.text.content = self._line(f"Checked {checked} of {total} members.{failures}")
        await self._edit(self)

    async def cancel(self, interaction: discord.Interaction) -> None:
        if not may_control(interaction, self.starter_id):
            await interaction.response.send_message(
                "Only the staff member who started this sync, or someone with Manage Server, can cancel it.", ephemeral=True
            )
            return
        self.cancelled = True
        self.button.disabled = True
        self.button.label = "Cancelling"
        self.text.content = self._line("Cancelling after the member being synced now.")
        await interaction.response.edit_message(view=self, allowed_mentions=NO_PINGS)

    async def finish(self, report: SyncReport) -> None:
        """Turn the progress message into the summary card, then post the players who are not in the server as a file."""
        self.stop()
        card = summary_card(report, self.starter_mention)
        if not await self._edit(card) and self.message is not None:
            await self._send(self.message.channel, card)
        if report.missing and self.message is not None:
            await self._send(self.message.channel, missing_card(len(report.missing)), missing_file(report.missing))

    async def _edit(self, view: ui.LayoutView) -> bool:
        if self.message is None:
            return False
        try:
            await self.message.edit(view=view, allowed_mentions=NO_PINGS)
        except discord.HTTPException as exc:
            log.warning("Could not edit the sync progress message: %s", exc, guild=self.message.guild)
            return False
        return True

    @staticmethod
    async def _send(channel: discord.abc.Messageable, view: ui.LayoutView, file: discord.File | None = None) -> discord.Message | None:
        try:
            if file is not None:
                return await channel.send(view=view, files=[file], allowed_mentions=NO_PINGS)
            return await channel.send(view=view, allowed_mentions=NO_PINGS)
        except discord.HTTPException as exc:
            log.warning("Could not post a sync message: %s", exc)
            return None


def _duration(seconds: float) -> str:
    minutes, secs = divmod(round(seconds), 60)
    return f"{minutes}m {secs}s" if minutes else f"{secs}s"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def summary_card(report: SyncReport, started_by: str, *, subject: str | None = None) -> ui.LayoutView:
    title = f"{TITLES[report.kind]} Dry Run" if report.dry_run else TITLES[report.kind]
    checked = f"Synced {subject}." if subject else f"Checked {report.checked} of {report.total} members."
    if report.cancelled:
        status = f"Cancelled. {checked}"
    elif report.dry_run:
        status = f"Nothing was changed. {checked}"
    else:
        status = f"Finished. {checked}"

    if report.dry_run:
        counts = [f"**Would change** {len({edit.member_id for edit in report.planned})}"]
    else:
        counts = [f"**Changed** {report.changed}", f"**Discord requests** {report.requests}"]
    counts.append(f"**Failed** {len(report.failures)}")
    if report.missing:
        counts.append(f"**Not in this server** {len(report.missing)}")
    counts.append(f"**Took** {_duration(report.elapsed_s)}")

    if report.failures or report.cancelled:
        colour = discord.Colour.red()
    elif report.dry_run:
        colour = discord.Colour.blue()
    else:
        colour = discord.Colour.green()

    container = ui.Container(accent_colour=colour)
    container.add_item(ui.TextDisplay(f"## {title}\n{status}"))
    container.add_item(ui.Separator())
    container.add_item(ui.TextDisplay("\n".join(counts)))
    if report.failures:
        shown = [f"<@{f.member_id}> {_clip(f.reason, FAILURE_REASON_LIMIT)}" for f in report.failures[:FAILURES_SHOWN]]
        hidden = len(report.failures) - FAILURES_SHOWN
        if hidden > 0:
            shown.append(f"...and {hidden} more in the bot log.")
        container.add_item(ui.Separator())
        container.add_item(ui.TextDisplay(f"### Failures ({len(report.failures)})\n" + "\n".join(shown)))
    container.add_item(ui.TextDisplay(f"-# Started by {started_by}"))

    view = ui.LayoutView(timeout=None)
    view.add_item(container)
    return view


def missing_text(missing: Sequence[MissingPlayer]) -> str:
    """The file's text. One line a player, by name, with the Discord ID first so a line can be found by it."""
    rows = [(str(player.discord_id or "none"), player.status, player.name) for player in sorted(missing, key=lambda m: m.name.casefold())]
    header = ("Discord ID", "Status", "Name")
    id_width, status_width = (max(len(row[column]) for row in [header, *rows]) for column in (0, 1))
    lines = [f"{discord_id:<{id_width}}  {status:<{status_width}}  {name}" for discord_id, status, name in [header, *rows]]
    return "\n".join([f"League players not in this server: {len(rows)}", "", *lines, ""])


def missing_file(missing: Sequence[MissingPlayer]) -> discord.File:
    return discord.File(io.BytesIO(missing_text(missing).encode("utf-8")), filename=MISSING_FILENAME)


def missing_card(count: int) -> ui.LayoutView:
    """The message that carries the file. It is sent with `missing_file()` attached."""
    view = ui.LayoutView(timeout=None)
    view.add_item(
        ui.Container(
            ui.TextDisplay(f"### Not in this server ({count})\nLeague players whose Discord account is not in this server."),
            ui.File(f"attachment://{MISSING_FILENAME}"),
        )
    )
    return view


def describe_edit(edit: PlannedEdit) -> str:
    """One log line for a write a dry run recorded."""
    parts = [f"Member {edit.member_id}."]
    if edit.added:
        parts.append(f"Adds {', '.join(edit.added)}.")
    if edit.removed:
        parts.append(f"Removes {', '.join(edit.removed)}.")
    if edit.nick is not None:
        parts.append(f"Nickname {edit.old_nick!r} to {edit.nick!r}.")
    return " ".join(parts)


def already_running_text(holder: SyncHolder) -> str:
    running = f"A {TITLES[holder.kind].lower()} started by {holder.started_by} {format_dt(holder.started_at, 'R')} is still running."
    if holder.kind in WITH_PROGRESS:
        return f"{running} Wait for its summary card, or press Cancel on its progress message."
    return f"{running} Try again when it ends."
