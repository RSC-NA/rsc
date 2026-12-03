import logging
from collections import defaultdict
from collections.abc import AsyncIterator
from datetime import UTC, datetime

from aiohttp import web
import discord
from discord import app_commands
from rscapi import LeaguePlayersApi, LeaguesApi
from rscapi.models.error_code_enum import ErrorCodeEnum
from rscapi.models.league import League
from rscapi.models.league_player import LeaguePlayer
from rscapi.models.league_player_status_enum import LeaguePlayerStatusEnum
from rscapi.models.paginated_league_player_list import PaginatedLeaguePlayerList
from rscapi.models.patched_league_player_patch import PatchedLeaguePlayerPatch
from rscapi.models.season import Season

from rsc.abc import RSCMixIn
from rsc.db import AdminSettings
from rsc.embeds import BlueEmbed, ErrorEmbed, YellowEmbed
from rsc.enums import Status
from rsc.exceptions import NotFoundError
from rsc.leagues.effective import SyncSeasons, pick_effective_row
from rsc.tiers import TierMixIn
from rsc.utils import utils
from rsc.pagination import API_MAX_PAGE_SIZE, check_page_limit, iter_pages
from rsc.utils.pagify import Pagify

log = logging.getLogger("rsc.leagues")


class LeagueMixIn(RSCMixIn):
    def __init__(self):
        log.debug("Initializing LeagueMixIn")
        super().__init__()

    # Web App

    async def league_player_update_handler(self, request: web.Request):
        # Placeholder route, never implemented, and nothing is known to post to it.
        # League player changes reach the bot through the rsc/events poller instead.
        # Kept so a caller gets a clean 501 rather than a dropped connection.
        log.debug("Got league player update event.")
        return web.Response(status=501)  # 501 Not Implemented

    # Commands

    @app_commands.command(name="leagues", description="Show all RSC leagues")
    @app_commands.guild_only
    async def _leagues(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        leagues = await self.leagues(guild)

        embed = discord.Embed(title="RSC Leagues", color=discord.Color.blue())
        embed.add_field(
            name="League",
            value="\n".join(league.name for league in leagues),
            inline=True,
        )
        embed.add_field(
            name="Game Mode",
            value="\n".join(league.league_data.game_mode or "None" for league in leagues),
            inline=True,
        )

        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="leagueinfo", description="Show league and current season information")
    @app_commands.guild_only
    async def _leagues_info(self, interaction: discord.Interaction):
        if not interaction.guild:
            return

        await utils.not_implemented(interaction)

        league_data = await self.current_season(interaction.guild)

        if not league_data:
            await interaction.response.send_message(
                embed=ErrorEmbed(description="Unable to fetch league data. Is the league configured correctly?")
            )
            return

        # embed = discord.Embed(
        #     title=f"{league_data.league.name} League Information",
        # )
        # TODO - Is this useful?

    @app_commands.command(name="drafteligible", description="Display draft eligible players")
    @app_commands.describe(
        tier="Tier to search",
        season="RSC Season (Default: current)",
        limit="Max number of results to display (Default: 50)",
    )
    @app_commands.autocomplete(tier=TierMixIn.tier_autocomplete)
    @app_commands.guild_only
    async def _draft_eligible_cmd(
        self,
        interaction: discord.Interaction,
        tier: str,
        season: int | None = None,
        limit: app_commands.Range[int, 1, 100] = 50,
    ):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=True)

        tier = tier.capitalize()
        delist = await self.players(
            guild,
            status=Status.DRAFT_ELIGIBLE,
            tier_name=tier,
            season=season,
            limit=limit,
        )

        # Format output
        pfmt = []
        for p in delist:
            if not (p.player and p.player.discord_id):
                continue
            m = guild.get_member(p.player.discord_id)
            if m:
                pfmt.append(m.mention)
            else:
                pfmt.append(p.player.name)

        # Ensure we are within the character limit (name length + newline)
        if sum((len(i) + 1) for i in pfmt) > 1024:
            # Reformat with display name
            pfmt = []
            for p in delist:
                if not (p.player and p.player.discord_id):
                    continue
                m = guild.get_member(p.player.discord_id)
                if m:
                    pfmt.append(m.display_name)
                else:
                    pfmt.append(p.player.name)

            paged_msg = Pagify(text="\n".join(pfmt))
            for page in paged_msg:
                await interaction.followup.send(content=f"```\n{page}\n```", ephemeral=True)

        else:
            tcolor = await utils.tier_color_by_name(guild, name=tier)
            embed = discord.Embed(
                title=f"{tier.capitalize()} Draft Eligible",
                description=f"Displaying draft eligible players for {tier}.",
                color=tcolor,
            )

            if pfmt:
                embed.add_field(name="Players", value="\n".join(pfmt), inline=False)
            else:
                embed.description = f"There are currently no Draft Eligible players in {tier}"

            embed.set_footer(text=f"Found {len(pfmt)} players")

            if guild.icon:
                embed.set_thumbnail(url=guild.icon.url)

            await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="season", description="Display current RSC season for league")
    @app_commands.guild_only
    async def _season(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        season = await self.current_season(guild)
        if not season:
            await interaction.response.send_message(
                embed=ErrorEmbed(
                    title="Current Season",
                    description="Currently there is not an ongoing season in the league.",
                ),
                ephemeral=True,
            )
            return
        embed = BlueEmbed(
            title="Current Season",
            description=f"The current season is **S{season.number}**",
        )
        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="dates", description="Display important RSC dates")
    @app_commands.guild_only
    async def _dates_cmd(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        dates = self.store.settings.get(AdminSettings, guild.id).dates
        if not dates:
            await interaction.response.send_message(embed=YellowEmbed(description="No league dates have been posted."))
            return

        embed = BlueEmbed(title="Important League Dates", description=dates)

        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)
        await interaction.response.send_message(embed=embed)

    # API

    async def leagues(self, guild: discord.Guild) -> list[League]:
        """Get a list of leagues from the API"""
        async with self.bot.api.client(guild.id) as client:
            api = LeaguesApi(client)
            return await api.leagues_list()

    async def league(self, guild: discord.Guild) -> League | None:
        """Get data for the guilds configured league"""
        async with self.bot.api.client(guild.id) as client:
            api = LeaguesApi(client)
            return await api.leagues_retrieve(self.bot.api.league_id(guild.id))

    async def league_by_id(self, guild: discord.Guild, id: int) -> League | None:
        """Fetch a league from the API by ID"""
        async with self.bot.api.client(guild.id) as client:
            api = LeaguesApi(client)
            return await api.leagues_retrieve(id)

    async def current_season(self, guild: discord.Guild) -> Season | None:
        """Get current season of league from API"""
        async with self.bot.api.client(guild.id) as client:
            api = LeaguesApi(client)
            return await api.leagues_current_season_retrieve(self.bot.api.league_id(guild.id))

    async def league_seasons(self, guild: discord.Guild) -> list[Season]:
        """Get current season of league from API"""
        async with self.bot.api.client(guild.id) as client:
            api = LeaguesApi(client)
            return await api.leagues_seasons_list(self.bot.api.league_id(guild.id))

    async def players(
        self,
        guild: discord.Guild,
        status: Status | None = None,
        name: str | None = None,
        tier: int | None = None,
        tier_name: str | None = None,
        season: int | None = None,
        season_number: int | None = None,
        team_name: str | None = None,
        franchise: str | None = None,
        discord_id: int | None = None,
        captain: bool | None = None,
        limit: int = 0,
        offset: int = 0,
    ) -> list[LeaguePlayer]:
        """A single page of league players.

        `limit=0` means the API default (100 rows) and anything above 500 is clamped,
        so this is only safe for lookups bounded well below that by their filters (one
        `discord_id`, one team, one franchise). Anything that needs the full set must
        use `paged_players` -- raising `limit` here will not help.
        """
        check_page_limit(limit, caller="players()")
        async with self.bot.api.client(guild.id) as client:
            api = LeaguePlayersApi(client)
            players = await api.league_players_list(
                status=str(status) if status else None,
                name=name,
                tier=tier,
                tier_name=tier_name,
                season=season,
                season_number=season_number,
                league=self.bot.api.league_id(guild.id),
                team_name=team_name,
                franchise=franchise,
                discord_id=discord_id,
                captain=captain,
                limit=limit,
                offset=offset,
            )
            return players.results

    async def player_count(
        self,
        guild: discord.Guild,
        status: Status | None = None,
        name: str | None = None,
        tier: int | None = None,
        tier_name: str | None = None,
        season: int | None = None,
        season_number: int | None = None,
        team_name: str | None = None,
        franchise: str | None = None,
        discord_id: int | None = None,
    ) -> int:
        async with self.bot.api.client(guild.id) as client:
            api = LeaguePlayersApi(client)
            # Get one player to get the count, we don't actually care about the data here
            players = await api.league_players_list(
                status=str(status) if status else None,
                name=name,
                tier=tier,
                tier_name=tier_name,
                season=season,
                season_number=season_number,
                league=self.bot.api.league_id(guild.id),
                team_name=team_name,
                franchise=franchise,
                discord_id=discord_id,
                limit=1,
                offset=0,
            )
            return players.count

    async def total_players(
        self,
        guild: discord.Guild,
        status: Status | None = None,
        name: str | None = None,
        tier: int | None = None,
        tier_name: str | None = None,
        season: int | None = None,
        season_number: int | None = None,
        team_name: str | None = None,
        franchise: str | None = None,
        discord_id: int | None = None,
    ) -> int:
        async with self.bot.api.client(guild.id) as client:
            api = LeaguePlayersApi(client)
            players = await api.league_players_list(
                status=str(status) if status else None,
                name=name,
                tier=tier,
                tier_name=tier_name,
                season=season,
                season_number=season_number,
                league=self.bot.api.league_id(guild.id),
                team_name=team_name,
                franchise=franchise,
                discord_id=discord_id,
                limit=1,
                offset=0,
            )
            return players.count

    async def paged_players(
        self,
        guild: discord.Guild,
        status: Status | None = None,
        name: str | None = None,
        tier: int | None = None,
        tier_name: str | None = None,
        season: int | None = None,
        season_number: int | None = None,
        team_name: str | None = None,
        franchise: str | None = None,
        discord_id: int | None = None,
        captain: bool | None = None,
        per_page: int = API_MAX_PAGE_SIZE,
    ) -> AsyncIterator[LeaguePlayer]:
        """Every league player matching the filters, paged so no API page cap can truncate it."""
        async with self.bot.api.client(guild.id) as client:
            api = LeaguePlayersApi(client)

            async def fetch(limit: int, offset: int) -> PaginatedLeaguePlayerList:
                return await api.league_players_list(
                    status=str(status) if status else None,
                    name=name,
                    tier=tier,
                    tier_name=tier_name,
                    season=season,
                    season_number=season_number,
                    league=self.bot.api.league_id(guild.id),
                    team_name=team_name,
                    franchise=franchise,
                    discord_id=discord_id,
                    captain=captain,
                    limit=limit,
                    offset=offset,
                )

            async for player in iter_pages(fetch, per_page=per_page):
                yield player

    async def _sync_seasons(self, guild: discord.Guild, discord_id: int | None = None) -> SyncSeasons:
        default = await self.current_season(guild)
        try:
            signup = await self.next_signup_season(guild)
        except NotFoundError as exc:
            # The API also answers 404 for a league id it does not have, and a
            # proxy can answer 404 during a deploy. Neither says sign-ups closed.
            if exc.code is not ErrorCodeEnum.NO_SIGNUP_SEASON:
                raise
            signup = None

        wanted = [default, signup]
        not_returning_ids: frozenset[int] = frozenset()
        if signup and signup.id is not None and signup.number is not None:
            if not default or default.number != signup.number - 1:
                wanted += await self.seasons(guild, number=signup.number - 1)
            # A row with `missing` set is a member who has not answered, and the
            # API files it under `returning=False` with the real refusals.
            intents = await self.player_intents(guild, signup.id, discord_id=discord_id, returning=False, missing=False)
            not_returning_ids = frozenset(
                i.player.player.discord_id for i in intents if i.player and i.missing is False and i.returning is False
            )

        by_number = {s.number: s for s in wanted if s}
        return SyncSeasons(list(by_number.values()), signup is not None, not_returning_ids)

    async def effective_players(self, guild: discord.Guild) -> AsyncIterator[LeaguePlayer]:
        """One league player row per member, chosen across the seasons a sync has to read.

        Rows with no discord id are yielded as they are.
        """
        window = await self._sync_seasons(guild)
        by_member: defaultdict[int, list[LeaguePlayer]] = defaultdict(list)
        for season in window.seasons:
            async for row in self.paged_players(guild, season=season.id):
                if row.player.discord_id:
                    by_member[row.player.discord_id].append(row)
                else:
                    yield row

        now = datetime.now(UTC)
        for discord_id, rows in by_member.items():
            row = pick_effective_row(rows, window.seasons, now, window.signups_open, discord_id in window.not_returning_ids)
            if row:
                yield row

    async def effective_player(self, guild: discord.Guild, discord_id: int) -> LeaguePlayer | None:
        """The row `effective_players` would yield for one member, or None when no row applies."""
        window = await self._sync_seasons(guild, discord_id)
        rows: list[LeaguePlayer] = []
        for season in window.seasons:
            rows += await self.players(guild, discord_id=discord_id, season=season.id, limit=1)
        return pick_effective_row(rows, window.seasons, datetime.now(UTC), window.signups_open, discord_id in window.not_returning_ids)

    async def update_league_player(
        self,
        guild: discord.Guild,
        player_id: int,
        executor: discord.Member,
        base_mmr: int | None = None,
        current_mmr: int | None = None,
        tier: int | None = None,
        status: Status | None = None,
        team: str | None = None,
        contract_length: int | None = None,
        waiver_period: datetime | None = None,
    ) -> LeaguePlayer:
        data = PatchedLeaguePlayerPatch(executor=executor.id)
        if base_mmr:
            data.base_mmr = base_mmr
        if current_mmr:
            data.current_mmr = current_mmr
        if tier:
            log.debug(f"Tier: {type(tier)} {tier}")
            data.tier = tier
        if team:
            data.team_name = team
        if status:
            data.status = LeaguePlayerStatusEnum(status.value)
        if contract_length is not None:
            if contract_length < 0 or contract_length > 2:
                raise ValueError("Contract Length must be between 0 and 2.")
            data.contract_length = contract_length
        if waiver_period:
            # Use guild timezone if not provided. Force to noon.
            if not waiver_period.tzinfo:
                tz = await self.timezone(guild)
                waiver_period = waiver_period.replace(hour=12, minute=0, second=0, microsecond=0, tzinfo=tz)
            data.waiver_period = waiver_period

        async with self.bot.api.client(guild.id) as client:
            api = LeaguePlayersApi(client)
            log.debug(f"League Player Patch: {data}")
            result = await api.league_players_partial_update(
                id=player_id,
                patched_league_player_patch=data,
            )
            log.debug(f"Patch Result: {result}")
            return result
