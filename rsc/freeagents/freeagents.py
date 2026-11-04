import logging
from datetime import datetime, time

import discord
from discord.ext import tasks
from redbot.core import Config, app_commands
from rscapi.models.league_player import LeaguePlayer

from rsc.abc import RSCMixIn
from rsc.db.state.checkins import CheckIn
from rsc.embeds import BetterEmbed, ErrorEmbed, SuccessEmbed
from rsc.enums import Status
from rsc.freeagents.views import CheckInView, CheckOutView
from rsc.tiers import TierMixIn
from rsc.utils import utils

log = logging.getLogger("red.rsc.freeagents")

# Noon - Eastern (-5) - Not DST aware
# Have to use UTC for loop. TZ aware object causes issues with clock drift calculations
FA_LOOP_TIME = time(hour=17)


defaults_guild: dict[str, list] = {"CheckIns": []}


class FreeAgentMixIn(RSCMixIn):
    def __init__(self):
        log.debug("Initializing FreeAgentMixIn")

        self.config: Config
        self.config.init_custom("FreeAgents", 1)
        self.config.register_custom("FreeAgents", **defaults_guild)
        super().__init__()

        # Start FA check in loop
        if not self.expire_free_agent_checkins_loop.is_running():
            self.expire_free_agent_checkins_loop.start()

    # Tasks

    @tasks.loop(time=FA_LOOP_TIME)
    async def expire_free_agent_checkins_loop(self):
        log.debug("Expire FA check-in Loop is running")
        for guild in self.bot.guilds:
            log.info(f"[{guild.name}] Removing expired free agents.")
            guild_tz = await self.timezone(guild)
            midnight = datetime.combine(datetime.now(guild_tz).date(), time.min, tzinfo=guild_tz)
            for checkin in await self.store.checkins.expire_before(guild.id, midnight):
                log.debug(f"[{guild.name} Expiring FA check in: {checkin.player}")

    @expire_free_agent_checkins_loop.before_loop
    async def before_expire_free_agent_checkins_loop(self):
        log.debug("Waiting for bot to be ready before starting expire FA check in loop...")
        await self.bot.wait_until_ready()
        log.debug("Bot is ready, starting expire FA check in loop.")

    @expire_free_agent_checkins_loop.error
    async def expire_free_agent_checkins_loop_error(self, exc: BaseException):
        """Backstop. A loop that raises out of `_loop` never restarts on its own."""
        log.error("Free agent check-in expiry loop crashed. Restarting.", exc_info=exc)
        self.expire_free_agent_checkins_loop.restart()

    # Groups

    _free_agent_group = app_commands.Group(
        name="freeagent",
        description="List of free agent commands for match check in",
        guild_only=True,
    )

    # Commands

    @app_commands.command(name="freeagents", description="List free agents in a specified tier")
    @app_commands.describe(tier='Free agent tier (Ex: "Elite")')
    @app_commands.autocomplete(tier=TierMixIn.tier_autocomplete)
    @app_commands.guild_only
    async def _free_agents(self, interaction: discord.Interaction, tier: str):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer()

        tier = tier.capitalize()
        if not await self.is_valid_tier(guild, tier):
            await interaction.followup.send(
                embed=ErrorEmbed(description=f"**{tier}** is not a valid tier."),
            )
            return
        free_agents = await self.free_agents(guild, tier)
        free_agents.extend(await self.permanent_free_agents(guild, tier))

        fa_fmt_list: list[tuple[str, int | None]] = []
        pfa_fmt_list: list[tuple[str, int | None]] = []
        for fa in free_agents:
            log.debug(fa.player)
            if not fa.player.discord_id:
                log.warning(f"FA player has no discord_id: {fa.id}")
                continue

            # Skip if they aren't in the guild. Could retire...
            fmember = guild.get_member(fa.player.discord_id)
            if not fmember:
                continue

            fstr = discord.utils.escape_markdown(fmember.display_name)
            if fa.status == Status.PERM_FA:
                pfa_fmt_list.append((fstr, fa.current_mmr))
            else:
                fa_fmt_list.append((fstr, fa.current_mmr))

        tier_role = await utils.role_by_name(guild, tier)

        # Sections go in the description instead of fields. Fields split into "(cont.)" fields past 1024 chars.
        sections = []
        for title, players in (("Free Agents", fa_fmt_list), ("Permanent FAs", pfa_fmt_list)):
            if not players:
                continue
            players.sort(key=lambda x: x[1] if x[1] is not None else float("-inf"), reverse=True)
            lines = [f"`{mmr if mmr is not None else 'N/A'}` {name}" for name, mmr in players]
            sections.append(f"**{title} ({len(players)})**\n" + "\n".join(lines))

        embed = BetterEmbed(
            title=f"{tier} Free Agents",
            description="\n\n".join(sections) or "No free agents available",
            color=tier_role.color if tier_role else discord.Color.blue(),
        )
        # Too long for one embed: paginate breaks on the blank line between sections first,
        # so FA and PermFA land in their own embeds before a section is split on newlines.
        for page in embed.paginate():
            await interaction.followup.send(embed=page)

    @_free_agent_group.command(
        name="checkin",
        description="Check in as an available free agent for the current match day",
    )
    @app_commands.guild_only
    async def _fa_checkin_cmd(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            return

        # Check if this player already checked in
        if await self.store.checkins.get(guild.id, interaction.user.id):
            return await interaction.response.send_message(
                embed=ErrorEmbed(
                    title="Check In Error",
                    description="You are already checked in for today",
                ),
                ephemeral=True,
            )

        # Check if match day
        if not await self.is_match_day(guild):
            return await interaction.response.send_message(
                embed=ErrorEmbed(title="Check In Error", description="There are no matches today!"),
                ephemeral=True,
            )

        # Check if player is an FA in the guilds league
        players = await self.players(
            guild,
            discord_id=interaction.user.id,
            limit=1,
        )

        # Check if member exists in RSC
        if not players:
            return await interaction.response.send_message(
                embed=ErrorEmbed(
                    title="Check In Error",
                    description="You are not currently a member of this RSC league",
                ),
                ephemeral=True,
            )

        player: LeaguePlayer = players[0]

        # Check if player is a Free Agent or PermFA
        if player.status not in (Status.FREE_AGENT, Status.PERM_FA, Status.WAIVERS):
            return await interaction.response.send_message(
                embed=ErrorEmbed(
                    title="Check In Error",
                    description="You are not a free agent.",
                ),
                ephemeral=True,
            )

        # More player validation
        if not (player.tier and player.tier.name):
            return await interaction.response.send_message(
                embed=ErrorEmbed(
                    title="Check In Error",
                    description="API does not have a tier associated with you. Please open a modmail.",
                ),
                ephemeral=True,
            )

        # Tier
        tier_role = await utils.role_by_name(guild, player.tier.name)
        tier_color = None
        if tier_role:
            tier_color = tier_role.color

        # Prompt for check in
        checkin_view = CheckInView(interaction, tier=player.tier.name, color=tier_color)
        await checkin_view.prompt()

        if checkin_view.result:
            tz = await self.timezone(guild)
            # A second confirm racing this one stores nothing, and its player is checked in either way.
            await self.store.checkins.add(guild.id, CheckIn(player=interaction.user.id, tier=player.tier.name, date=datetime.now(tz)))

    @_free_agent_group.command(
        name="checkout",
        description="Check out as an available free agent for the current match day",
    )
    @app_commands.guild_only
    async def _fa_checkout_cmd(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            return

        # Check if this player already checked in
        checkin = await self.store.checkins.get(guild.id, interaction.user.id)
        if not checkin:
            await interaction.response.send_message(
                embed=ErrorEmbed(
                    title="Check Out Error",
                    description="You are not currently checked in...",
                ),
                ephemeral=True,
            )
            return

        checkout_view = CheckOutView(interaction, tier=checkin.tier)
        await checkout_view.prompt()

        if checkout_view.result:
            await self.store.checkins.remove(guild.id, interaction.user.id)

    @_free_agent_group.command(
        name="availability",
        description="Get list of available free agents for specified tier",
    )
    @app_commands.describe(tier='Free agent tier (Ex: "Elite")')
    @app_commands.autocomplete(tier=TierMixIn.tier_autocomplete)
    @app_commands.guild_only
    async def _fa_availability_cmd(self, interaction: discord.Interaction, tier: str):
        guild = interaction.guild
        if not guild:
            return

        # Auto fix capitalization mistakes
        tier = tier.capitalize()
        checkins = await self.store.checkins.in_guild(guild.id, tier=tier)
        tier_color = await utils.tier_color_by_name(guild, tier) or discord.Color.blue()

        # Filter out anyone who isn't in the guild
        available = []
        for c in checkins:
            if not c.visible:
                continue
            m = guild.get_member(c.player)
            if m:
                available.append(m)

        embed = discord.Embed(
            title=f"{tier} Free Agent Availability",
            description="The following free agents are available",
            color=tier_color,
        )
        if not available:
            embed.description = f"No players have checked in for the **{tier}** tier"
        else:
            embed.add_field(
                name="Players",
                value="\n".join([discord.utils.escape_markdown(m.display_name) for m in available]),
                inline=False,
            )
        await interaction.response.send_message(embed=embed)

    @app_commands.command(
        name="clearavailability",
        description="Clear free agent availability for a specified tier",
    )
    @app_commands.describe(tier='Free agent tier (Ex: "Elite")')
    @app_commands.autocomplete(tier=TierMixIn.tier_autocomplete)
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.guild_only
    async def _clear_fa_availability(self, interaction: discord.Interaction, tier: str):
        if not interaction.guild:
            return

        tier = tier.capitalize()
        await self.store.checkins.clear(interaction.guild.id, tier=tier)
        await interaction.response.send_message(embed=SuccessEmbed(description=f"Cleared all free agent availability for **{tier}**"))

    @app_commands.command(
        name="clearallavailability",
        description="Clear free agent availability for all tiers",
    )
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.guild_only
    async def _clear_all_fa_availability(self, interaction: discord.Interaction):
        if not interaction.guild:
            return

        await self.store.checkins.clear(interaction.guild.id)
        await interaction.response.send_message(embed=SuccessEmbed(description="Cleared all free agent availability"))

    # Functions

    async def update_freeagent_visibility(self, guild: discord.Guild, player: discord.Member, visibility: bool):
        """Show or hide a checked in free agent in `/freeagent availability`"""
        log.debug(f"Changing checkin visibility for {player.id} to {visibility}")
        await self.store.checkins.set_visible(guild.id, player.id, visibility)

    # API Calls

    async def free_agents(self, guild: discord.Guild, tier_name: str) -> list[LeaguePlayer]:
        """Fetch a list of Free Agents for specified tier"""
        return [p async for p in self.paged_players(guild, status=Status.FREE_AGENT, tier_name=tier_name)]

    async def permanent_free_agents(self, guild: discord.Guild, tier_name: str) -> list[LeaguePlayer]:
        """Fetch a list of Permanent Free Agents for specified tier"""
        return [p async for p in self.paged_players(guild, status=Status.PERM_FA, tier_name=tier_name)]
