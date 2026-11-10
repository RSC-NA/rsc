"""Maintenance commands for the bot owner. An extension of its own, so it works when the RSC cog does not."""

import discord
from discord import app_commands
from discord.ext import commands

from rsc.bot import RSCBot, SyncRefusedError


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


async def setup(bot: RSCBot) -> None:
    await bot.add_cog(Dev(bot))
