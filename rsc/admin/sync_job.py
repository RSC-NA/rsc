"""Run a Discord sync as one job: one per guild at a time, a failure per member, progress in one message."""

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

logger = logging.getLogger("red.rsc.admin.sync_job")
log = GuildLogAdapter(logger)

RowT = TypeVar("RowT")

PROGRESS_INTERVAL_S = 15.0
FAILURES_SHOWN = 20
# Keeps 20 failures and the rest of the card inside Discord's 4,000 characters of text per message.
FAILURE_REASON_LIMIT = 120
EDITS_PER_PAGE = 10
PAGES_TIMEOUT_S = 900.0
NO_PINGS = discord.AllowedMentions.none()

TITLES: dict[SyncKind, str] = {
    SyncKind.NIGHTLY: "Nightly Sync",
    SyncKind.PLAYERS: "League Player Sync",
    SyncKind.NONPLAYING: "Non-Playing Sync",
    SyncKind.MEMBER: "Member Sync",
    SyncKind.FREE_AGENT: "Free Agent Sync",
    SyncKind.DRAFT_ELIGIBLE: "Draft Eligible Sync",
}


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
class SyncReport:
    kind: SyncKind
    dry_run: bool
    cancelled: bool
    checked: int
    total: int
    skipped: int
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
    the writer. In a dry run the writer records each write instead of sending it.
    """

    def __init__(
        self,
        kind: SyncKind,
        guild: discord.Guild,
        targets: Sequence[tuple[discord.Member, RowT]],
        sync_member: Callable[[discord.Member, RowT], Awaitable[object]],
        *,
        dry_run: bool = False,
        skipped: int = 0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.kind = kind
        self.guild = guild
        self.targets = targets
        self.sync_member = sync_member
        self.dry_run = dry_run
        self.skipped = skipped
        self.clock = clock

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

        # The writer counts a member whose nickname Discord refused, after their roles were written.
        for member_id in sorted(stats.failed - failures.keys()):
            failures[member_id] = Failure(member_id, NICKNAME_REFUSED)

        return SyncReport(
            kind=self.kind,
            dry_run=self.dry_run,
            cancelled=cancelled,
            checked=checked,
            total=len(self.targets),
            skipped=self.skipped,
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
        """Turn the progress message into the summary card, then post a dry run's changes below it."""
        self.stop()
        card = summary_card(report, self.starter_mention)
        if not await self._edit(card) and self.message is not None:
            await self._send(self.message.channel, card)
        if report.planned and self.message is not None:
            pages = PlannedEditPages(report.planned, self.starter_id)
            pages.message = await self._send(self.message.channel, pages)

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
    async def _send(channel: discord.abc.Messageable, view: ui.LayoutView) -> discord.Message | None:
        try:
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
    if report.skipped:
        counts.append(f"**Not in this server** {report.skipped}")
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


def describe_edit(edit: PlannedEdit) -> str:
    lines = [f"<@{edit.member_id}>"]
    if edit.added:
        lines.append("Adds " + ", ".join(escape_markdown(name) for name in edit.added))
    if edit.removed:
        lines.append("Removes " + ", ".join(escape_markdown(name) for name in edit.removed))
    if edit.nick is not None:
        lines.append(f"Nickname {escape_markdown(edit.old_nick)} → {escape_markdown(edit.nick)}")
    return _clip("\n".join(lines), 340)


class _PageButton(ui.Button["PlannedEditPages"]):
    def __init__(self, label: str, step: int):
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.step = step

    async def callback(self, interaction: discord.Interaction):
        if self.view is not None:
            await self.view.turn(interaction, self.step)


class PlannedEditPages(ui.LayoutView):
    """A dry run's changes, `EDITS_PER_PAGE` members a page."""

    def __init__(self, planned: Sequence[PlannedEdit], starter_id: int, timeout: float = PAGES_TIMEOUT_S):
        super().__init__(timeout=timeout)
        self.pages = [planned[i : i + EDITS_PER_PAGE] for i in range(0, len(planned), EDITS_PER_PAGE)]
        self.page = 0
        self.starter_id = starter_id
        self.message: discord.Message | None = None
        self.body = ui.TextDisplay("")
        self.previous = _PageButton("Previous", -1)
        self.next = _PageButton("Next", 1)
        self.buttons = ui.ActionRow(self.previous, self.next)
        self.container = ui.Container(self.body, accent_colour=discord.Colour.blue())
        if len(self.pages) > 1:
            self.container.add_item(self.buttons)
        self.add_item(self.container)
        self._render()

    def _render(self) -> None:
        entries = "\n\n".join(describe_edit(edit) for edit in self.pages[self.page])
        self.body.content = f"### What a live run would change\n{entries}\n-# Page {self.page + 1} of {len(self.pages)}"
        self.previous.disabled = self.page == 0
        self.next.disabled = self.page == len(self.pages) - 1

    async def turn(self, interaction: discord.Interaction, step: int) -> None:
        if not may_control(interaction, self.starter_id):
            await interaction.response.send_message("Run the dry run yourself to page through it.", ephemeral=True)
            return
        self.page = max(0, min(self.page + step, len(self.pages) - 1))
        self._render()
        await interaction.response.edit_message(view=self, allowed_mentions=NO_PINGS)

    async def on_timeout(self) -> None:
        if self.message is None or len(self.pages) < 2:
            return
        self.container.remove_item(self.buttons)
        try:
            await self.message.edit(view=self, allowed_mentions=NO_PINGS)
        except discord.HTTPException as exc:
            log.debug("Could not remove the dry run page buttons: %s", exc)


def already_running_text(holder: SyncHolder) -> str:
    return (
        f"A {TITLES[holder.kind].lower()} started by {holder.started_by} {format_dt(holder.started_at, 'R')} is still running. "
        "Wait for its summary card, or press Cancel on its progress message."
    )
