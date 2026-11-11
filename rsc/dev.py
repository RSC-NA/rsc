"""Maintenance commands for the bot owner. An extension of its own, so it works when the RSC cog does not."""

import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import commands

from rsc.bot import RSCBot, SyncRefusedError
from rsc.update import Change, Restarting, describe, report_pending_update

log = logging.getLogger("rsc.dev")


async def _is_owner(interaction: discord.Interaction[RSCBot]) -> bool:
    return await interaction.client.is_owner(interaction.user)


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
        self._updating = asyncio.Lock()
        self._reported = False

    @dev.command(name="sync", description="Register the bot's slash commands with Discord")
    @app_commands.check(_is_owner)
    async def sync(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            names = await self.bot.sync_commands()
        except SyncRefusedError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        listing = " ".join(f"`/{name}`" for name in names)
        await interaction.followup.send(f"Synced {len(names)} commands with Discord.\n{listing}", ephemeral=True)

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
            await self._say(interaction, channel_id, describe(plan))
            if not isinstance(plan, Change):
                return
            outcome = await updater.apply(plan, channel_id=channel_id, requested_by=interaction.user.id)
            await self._say(interaction, channel_id, describe(outcome))
            if isinstance(outcome, Restarting):
                log.info(f"Update to {plan.new} applied by user {interaction.user.id}. Closing the bot so the service manager restarts it.")
                # The process then exits with code 0. What starts it again is the service manager, not the bot.
                await self.bot.close()

    async def _say(self, interaction: discord.Interaction, channel_id: int, text: str) -> None:
        """Send a step's result. An update can outlast the 15 minutes an interaction stays valid, so fall back to the channel."""
        try:
            await interaction.followup.send(text)
        except discord.HTTPException:
            log.warning("The interaction can no longer be answered. Sending the update's result to the channel instead.")
            try:
                await self.bot.get_partial_messageable(channel_id).send(text)
            except discord.HTTPException:
                log.exception(f"The update's result could not be sent. It said:\n{text}")

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # Discord sends READY again after a reconnect. Only the first one in a process is the end of a restart.
        if self._reported:
            return
        self._reported = True
        await report_pending_update(
            self.bot.settings.state_directory,
            lambda channel_id, text: self.bot.get_partial_messageable(channel_id).send(text),
            self.bot.sync_record(),
        )


async def setup(bot: RSCBot) -> None:
    await bot.add_cog(Dev(bot))
