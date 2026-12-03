"""Maintenance commands for the bot owner. An extension of its own, so it works when the RSC cog does not."""

import asyncio
import logging
from collections.abc import Mapping, Sequence
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands

from rsc.bot import CacheRefresh, GuildRefresh, RSCBot, SyncRefusedError, SyncResult
from rsc.update import Change, Outcome, Report, Restarting, Status, describe, report_pending_update, scrub, secrets_of, status_of

log = logging.getLogger("rsc.dev")

# How long `/dev sync` waits for Discord before it says it is waiting.
SLOW_SYNC_SECONDS = 3
# The most text a refresh card gives to its blocks. Discord takes 4000 characters in one message.
REFRESH_BLOCKS_LIMIT = 3000
# The most of one error a refresh card shows. The log has the rest.
REASON_LIMIT = 200
REFRESHED_FOOTNOTE = (
    "-# Also read again: settings and rulebooks. Dropped until next use: permission checks, LLM tool answers, "
    "Ballchasing groups, the `/reportmatch` link."
)


class _OwnerCheck:
    """The check on every `/dev` command. Only a bot owner passes."""

    # rsc.command_reference shows a command with a check marked like this as "Bot owner only".
    __rsc_owner_only__ = True

    async def __call__(self, interaction: discord.Interaction[RSCBot]) -> bool:
        return await interaction.client.is_owner(interaction.user)


_is_owner = _OwnerCheck()


def _card(title: str, *body: str | discord.ui.Separator, colour: discord.Colour) -> discord.ui.LayoutView:
    """A reply as one container. The colour of its stripe says how the command went."""
    texts = (discord.ui.TextDisplay(part) if isinstance(part, str) else part for part in body)
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.Container(discord.ui.TextDisplay(f"## {title}"), *texts, accent_colour=colour))
    return view


def _names(names: tuple[str, ...]) -> str:
    return " ".join(f"`/{name}`" for name in names)


def _sync_card(result: SyncResult) -> discord.ui.LayoutView:
    """The reply to a sync. It shows what changed, because the full list is the same on most syncs."""
    changes = [
        f"**{label} ({len(names)})**\n{_names(names)}" for label, names in (("Added", result.added), ("Removed", result.removed)) if names
    ]
    return _card(
        "Commands synced",
        f"Discord now lists **{len(result.registered)}** commands for the bot.",
        discord.ui.Separator(),
        *(changes or ["No commands were added or removed."]),
        "-# Changed options and descriptions were sent too. They are not listed here.",
        colour=discord.Colour.green(),
    )


def _waiting_card(held_until: datetime | None) -> discord.ui.LayoutView:
    """Shown while Discord holds a sync back. `held_until` is when the sync will go through, when that is known."""
    if held_until is None:
        detail = "Discord has not answered yet. The bot is running normally."
    else:
        detail = f"Discord takes one command sync a minute. This one goes through {discord.utils.format_dt(held_until, 'R')}."
    return _card("Waiting for Discord", detail, "-# This message changes when the sync is done.", colour=discord.Colour.blurple())


STRIPES = {Status.OK: discord.Colour.green(), Status.IN_PROGRESS: discord.Colour.blurple(), Status.FAILED: discord.Colour.red()}


def _update_card(text: str, status: Status) -> discord.ui.LayoutView:
    """A reply to `/dev update`, or the report after the restart."""
    return _card("Bot update", text, colour=STRIPES[status])


def _count(number: int, plural: str) -> str:
    return f"{number} {plural if number != 1 else plural.removesuffix('s')}"


def _reason(error: BaseException, secrets: Sequence[str]) -> str:
    """Why a step failed, fit to show. Secrets go first, so cutting the text cannot leave half of one behind."""
    text = scrub(f"{type(error).__name__}: {error}".removesuffix(": "), secrets)
    return discord.utils.escape_markdown(" ".join(text.split())[:REASON_LIMIT])


def _refresh_block(
    name: str, counts: Mapping[str, int], failures: Mapping[str, BaseException], unset: str | None, secrets: Sequence[str]
) -> str:
    """One block of a refresh card, for a server or for what every server shares: what loaded, and what could not be read."""
    lines = [f"**{name}** failed" if failures else f"**{name}**"]
    if counts:
        lines.append(" · ".join(_count(number, cache) for cache, number in counts.items()))
    elif unset:
        lines.append(f"Nothing to load. This server has not set {unset}.")
    # One API outage fails every read of a server the same way, so steps that share a reason share a line.
    steps_by_reason: dict[str, list[str]] = {}
    for step, error in failures.items():
        steps_by_reason.setdefault(_reason(error, secrets), []).append(step)
    lines += [f"Not refreshed: {', '.join(steps)}\n> {reason}" for reason, steps in steps_by_reason.items()]
    return "\n".join(lines)


def _refresh_card(result: CacheRefresh, secrets: Sequence[str]) -> discord.ui.LayoutView:
    """The reply to a refresh. Red when anything could not be read, with the failures first."""
    blocks = [_refresh_block("Shared by every server", {}, result.failures, None, secrets)] if result.failures else []
    # False sorts first, so a card that has to leave servers out never leaves out one that failed.
    for server in sorted(result.guilds, key=lambda server: not server.failures):
        name = discord.utils.escape_markdown(server.guild.name)
        blocks.append(_refresh_block(name, server.counts, server.failures, server.unset, secrets))
    shown: list[str] = []
    for block in blocks:
        if sum(map(len, shown)) + len(block) > REFRESH_BLOCKS_LIMIT:
            break
        shown.append(block)
    if len(shown) < len(blocks):
        shown.append(f"-# And {len(blocks) - len(shown)} more. The log names every server.")
    listing = "\n\n".join(shown) or "The bot is in no servers."
    if not _refreshed(result):
        return _card(
            "Cache refresh failed",
            "Not everything could be read again. Whatever was not refreshed keeps the value it had.",
            discord.ui.Separator(),
            listing,
            "-# The log has each error in full.",
            colour=discord.Colour.red(),
        )
    return _card(
        "Caches refreshed",
        f"The bot read its caches again for **{_count(len(result.guilds), 'servers')}**.",
        discord.ui.Separator(),
        listing,
        REFRESHED_FOOTNOTE,
        colour=discord.Colour.green(),
    )


def _refreshed(result: CacheRefresh) -> bool:
    return not result.failures and not any(server.failures for server in result.guilds)


def _refresh_log(server: GuildRefresh) -> str:
    """One server's result for the log. Step names only, because the cog has already logged each error."""
    if server.failures:
        return f"{server.guild.name} failed ({', '.join(server.failures)})"
    loaded = ", ".join(_count(number, cache) for cache, number in server.counts.items())
    return f"{server.guild.name} loaded {loaded or 'nothing'}"


class Dev(commands.Cog):
    # Default permissions only hide the group from non-admins. The owner check on each command is the gate.
    dev = app_commands.Group(
        name="dev",
        description="Bot maintenance for the bot owner",
        guild_only=True,
        default_permissions=discord.Permissions(administrator=True),
    )

    def __init__(self, bot: RSCBot) -> None:
        self.bot = bot
        self._syncing = asyncio.Lock()
        self._updating = asyncio.Lock()
        self._refreshing = asyncio.Lock()
        self._reported = False

    @dev.command(name="sync", description="Register the bot's slash commands with Discord")
    @app_commands.check(_is_owner)
    async def sync(self, interaction: discord.Interaction) -> None:
        if self._syncing.locked():
            busy = _card("Already syncing", "A sync is waiting for Discord. Its own message shows the result.", colour=discord.Colour.red())
            await interaction.response.send_message(view=busy, ephemeral=True)
            return
        async with self._syncing:
            await interaction.response.defer(ephemeral=True)
            held_until = self.bot.sync_held_until()
            sync = asyncio.create_task(self._sync())
            if held_until is None:
                await asyncio.wait({sync}, timeout=SLOW_SYNC_SECONDS)
            if sync.done():
                await interaction.followup.send(view=await sync, ephemeral=True)
            else:
                waiting = await interaction.followup.send(view=_waiting_card(held_until), ephemeral=True, wait=True)
                await waiting.edit(view=await sync)

    async def _sync(self) -> discord.ui.LayoutView:
        """Sync the commands, and return the card that says how it went."""
        try:
            return _sync_card(await self.bot.sync_commands())
        except SyncRefusedError as exc:
            return _card("Not synced", str(exc), colour=discord.Colour.red())
        except discord.HTTPException as exc:
            log.exception("Discord rejected the command sync.")
            reason = f"Discord answered {exc.status}. The command list is unchanged. The log has the details."
            return _card("Sync failed", reason, colour=discord.Colour.red())

    # No parameters, on purpose. The update follows `origin` on the checked-out branch and nothing the caller names.
    @dev.command(name="update", description="Update the bot from git, check the new code, and restart")
    @app_commands.check(_is_owner)
    async def update(self, interaction: discord.Interaction) -> None:
        updater = self.bot.updater
        if updater is None:
            await interaction.response.send_message(
                "This bot cannot update itself. It was not started with `python -m rsc`.", ephemeral=True
            )
            return
        channel_id = interaction.channel_id
        if channel_id is None:
            await interaction.response.send_message(
                "Run this in a channel, so the report after the restart has somewhere to go.", ephemeral=True
            )
            return
        if self._updating.locked():
            await interaction.response.send_message("An update is already running.", ephemeral=True)
            return
        async with self._updating:
            await interaction.response.defer()
            plan = await updater.plan()
            await self._say(interaction, channel_id, plan)
            if not isinstance(plan, Change):
                return
            outcome = await updater.apply(plan, channel_id=channel_id, requested_by=interaction.user.id)
            await self._say(interaction, channel_id, outcome)
            if isinstance(outcome, Restarting):
                after = "so the service manager restarts it" if plan.supervised else "and no service manager will start it again"
                log.info(f"Update to {plan.new} applied by user {interaction.user.id}. Closing the bot, {after}.")
                # The process then exits with code 0. What starts it again is the service manager, not the bot.
                await self.bot.close()

    # No parameters, on purpose. A refresh is cheap enough to run for every server, and one server's failure leaves the rest alone.
    @dev.command(name="refreshcache", description="Read every cache again without restarting the bot")
    @app_commands.check(_is_owner)
    async def refreshcache(self, interaction: discord.Interaction) -> None:
        if self._refreshing.locked():
            busy = _card("Already refreshing", "A cache refresh is running. Its own message shows the result.", colour=discord.Colour.red())
            await interaction.response.send_message(view=busy, ephemeral=True)
            return
        async with self._refreshing:
            await interaction.response.defer()
            log.info(f"Cache refresh started by user {interaction.user.id}.")
            result = await self.bot.refresh_caches()
            if result is None:
                log.info(f"Cache refresh for user {interaction.user.id} did nothing. The RSC cog is not loaded.")
                card = _card(
                    "Nothing to refresh",
                    "The RSC cog is not loaded, so the bot holds no caches. Only the `/dev` commands are running.",
                    "Fix the cog and restart the bot. The log from the last start says why it did not load.",
                    colour=discord.Colour.red(),
                )
            else:
                shared = f" Not read for any server: {', '.join(result.failures)}." if result.failures else ""
                servers = "; ".join(map(_refresh_log, result.guilds)) or "no servers"
                verdict = "finished" if _refreshed(result) else "finished with failures"
                log.info(f"Cache refresh for user {interaction.user.id} {verdict}.{shared} Servers: {servers}.")
                secrets = {*secrets_of(self.bot.settings), *self.bot.store.settings.secrets()} - {""}
                card = _refresh_card(result, sorted(secrets, key=len, reverse=True))
            # An error from the API or a server's name could hold a mention.
            await interaction.followup.send(view=card, allowed_mentions=discord.AllowedMentions.none())

    async def _say(self, interaction: discord.Interaction, channel_id: int, outcome: Outcome) -> None:
        """Send a step's result. An update can outlast the 15 minutes an interaction stays valid, so fall back to the channel."""
        text = describe(outcome)
        card = _update_card(text, status_of(outcome))
        try:
            await interaction.followup.send(view=card)
        except discord.HTTPException:
            log.warning("The interaction can no longer be answered. Sending the update's result to the channel instead.")
            try:
                await self.bot.get_partial_messageable(channel_id).send(view=card)
            except discord.HTTPException:
                log.exception(f"The update's result could not be sent. It said:\n{text}")

    async def _post_report(self, report: Report) -> None:
        await self.bot.get_partial_messageable(report.channel_id).send(
            view=_update_card(report.text, report.status),
            # The report mentions the owner who ran the update. A mention in a card notifies like one in a plain message.
            allowed_mentions=discord.AllowedMentions(users=[discord.Object(report.requested_by)]),
        )

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # Discord sends READY again after a reconnect. Only the first one in a process is the end of a restart.
        if self._reported:
            return
        self._reported = True
        await report_pending_update(self.bot.settings.state_directory, self._post_report, self.bot.sync_record())


async def setup(bot: RSCBot) -> None:
    await bot.add_cog(Dev(bot))
