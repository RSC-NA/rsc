"""Maintenance commands for the bot owner. An extension of its own, so it works when the RSC cog does not."""

import asyncio
import logging
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands

from rsc.bot import RSCBot, SyncRefusedError, SyncResult
from rsc.update import Change, Outcome, Report, Restarting, Status, describe, report_pending_update, status_of

log = logging.getLogger("rsc.dev")

# How long `/dev sync` waits for Discord before it says it is waiting.
SLOW_SYNC_SECONDS = 3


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
