import logging

import discord
from redbot.core import app_commands

from rsc.abc import RSCMixIn
from rsc.db import DevLeagueSettings
from rsc.embeds import BlueEmbed, ErrorEmbed, GreenEmbed, OrangeEmbed
from rsc.lobbies.commands import ended_lines, teardown_command

log = logging.getLogger("red.rsc.devleague.manager")


class DevLeagueManagerMixIn(RSCMixIn):
    def __init__(self):
        log.debug("Initializing DevLeagueMixIn:Manager")
        super().__init__()

    # Settings

    _devleague_manager = app_commands.Group(
        name="devleaguemanager",
        description="Manage dev league",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    # Privileged Commands

    @_devleague_manager.command(name="settings", description="Display dev league settings")
    async def _devleague_settings_cmd(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        active = self.store.settings.get(DevLeagueSettings, guild.id).active
        category = await self._get_devleague_category(guild)
        announce_channel = await self._get_devleague_announce_channel(guild)

        embed = BlueEmbed(
            title="Dev League Settings",
            description="Current configuration for Dev League game channels",
        )
        embed.add_field(name="Dev League Active", value=active, inline=False)
        embed.add_field(
            name="Dev League Category",
            value=category.mention if category else "None",
            inline=False,
        )
        embed.add_field(
            name="Announcement Channel",
            value=announce_channel.mention if announce_channel else "None",
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @_devleague_manager.command(name="category", description="Configure the dev league game channel category")
    @app_commands.describe(category="Category that dev league game channels are created in")
    async def _devleague_category_cmd(self, interaction: discord.Interaction, category: discord.CategoryChannel):
        guild = interaction.guild
        if not guild:
            return

        await self.store.settings.update(DevLeagueSettings, guild.id, lambda s: s.replace(category=category.id))
        await interaction.response.send_message(
            embed=GreenEmbed(
                title="Dev League Category",
                description=f"Dev League category has been configured: {category.mention}",
            ),
            ephemeral=True,
        )

    @_devleague_manager.command(name="announcements", description="Configure the dev league game announcement channel")
    @app_commands.describe(channel="Channel that new dev league games are announced in")
    async def _devleague_announcements_cmd(self, interaction: discord.Interaction, channel: discord.TextChannel):
        guild = interaction.guild
        if not guild:
            return

        await self.store.settings.update(DevLeagueSettings, guild.id, lambda s: s.replace(announce_channel=channel.id))
        await interaction.response.send_message(
            embed=GreenEmbed(
                title="Dev League Announcements",
                description=f"Dev League announcement channel has been configured: {channel.mention}",
            ),
            ephemeral=True,
        )

    @_devleague_manager.command(name="enable", description="Enable dev league game channel creation")
    async def _devleague_enable_cmd(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        if not await self._get_devleague_category(guild):
            await interaction.response.send_message(
                embed=ErrorEmbed(description="Dev League category must be configured before enabling."),
                ephemeral=True,
            )
            return

        await self.store.settings.update(DevLeagueSettings, guild.id, lambda s: s.replace(active=True))
        await interaction.response.send_message(
            embed=GreenEmbed(
                title="Dev League Enabled",
                description="Dev League game channels will now be created.",
            ),
            ephemeral=True,
        )

    @_devleague_manager.command(name="disable", description="Disable dev league game channel creation")
    async def _devleague_disable_cmd(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=True)
        # Off first, so no new match starts while the open ones are torn down
        await self.store.settings.update(DevLeagueSettings, guild.id, lambda s: s.replace(active=False))

        runner = self._devleague_runner
        lobby_ids = sorted(await runner.open_lobbies(guild))
        failed = await runner.end_now(guild, lobby_ids)

        lines = ["Dev League game channels will no longer be created.", *ended_lines(runner.league, lobby_ids, failed)]
        await interaction.followup.send(
            embed=(OrangeEmbed if failed else GreenEmbed)(title="Dev League Disabled", description="\n".join(lines)),
            ephemeral=True,
        )

    @_devleague_manager.command(name="teardown", description="End Dev League matches that are still up in Discord")
    @app_commands.describe(match_id="Match to end. Leave empty to end every match.")
    async def _devleague_teardown_cmd(self, interaction: discord.Interaction, match_id: int | None = None):
        await teardown_command(interaction, self._devleague_runner, match_id)

    # Settings

    async def _get_devleague_category(self, guild: discord.Guild) -> discord.CategoryChannel | None:
        cat_id = self.store.settings.get(DevLeagueSettings, guild.id).category
        if not cat_id:
            return None
        category = guild.get_channel(cat_id)
        if not isinstance(category, discord.CategoryChannel):
            return None
        return category

    async def _get_devleague_announce_channel(self, guild: discord.Guild) -> discord.TextChannel | None:
        channel_id = self.store.settings.get(DevLeagueSettings, guild.id).announce_channel
        if not channel_id:
            return None
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            return None
        return channel
