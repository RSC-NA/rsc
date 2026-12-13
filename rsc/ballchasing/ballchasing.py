import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urljoin

import aiohttp
import ballchasing
import discord
from ballchasing.exceptions import MissingAPIKey
from discord import app_commands
from rscapi.models.match import Match
from rscapi.models.match_results import MatchResults
from rscapi.models.match_team import MatchTeam

from rsc.abc import RSCMixIn
from rsc.ballchasing import validation
from rsc.ballchasing.modals import ReportMatchModal, score_error
from rsc.ballchasing.views import ChampionsCard, MatchResultCard, ResultCard
from rsc.const import MODAL_TIMEOUT
from rsc.db import BallchasingSettings
from rsc.embeds import (
    ApiExceptionErrorEmbed,
    ErrorEmbed,
    ExceptionErrorEmbed,
    SuccessEmbed,
    YellowEmbed,
)
from rsc.enums import MatchType
from rsc.exceptions import RscException
from rsc.logs import GuildLogAdapter
from rsc.matches.series import final_win
from rsc.matches.views import MATCH_ROSTER_STATUSES
from rsc.teams import TeamMixIn
from rsc.utils import utils
from rsc.utils.champions_banner import ChampionsBanner, champions_banner_bytes
from rsc.utils.website import match_page_url, website_url

logger = logging.getLogger("rsc.ballchasing")
log = GuildLogAdapter(logger)

# Seconds /reportmatch waits for the match before opening the modal. Leaves room in the 3 second ack window.
EARLY_MATCH_LOOKUP = 2.0


BALLCHASING_URL = "https://ballchasing.com"

# Upper bound on reading the attachments and handing them to the API, which parses them on a worker.
REPORT_TIMEOUT = 120


LOGO_FETCH_TIMEOUT = aiohttp.ClientTimeout(total=10)
LOGO_MAX_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class PrerenderedBanner:
    submitted_score: tuple[int, int]
    task: asyncio.Task[bytes | None]


async def fetch_logo(url: str) -> bytes:
    """The logo at `url`. Raises when it can't be fetched in time or is larger than `LOGO_MAX_BYTES`."""
    async with aiohttp.ClientSession(trust_env=True, timeout=LOGO_FETCH_TIMEOUT) as session, session.get(url) as resp:
        resp.raise_for_status()
        data = bytearray()
        async for chunk in resp.content.iter_chunked(64 * 1024):
            data += chunk
            if len(data) > LOGO_MAX_BYTES:
                raise ValueError(f"Logo at {url} is over {LOGO_MAX_BYTES} bytes")
        return bytes(data)


def normalize_scores(home: str, home_wins: int, away_wins: int, match: Match) -> tuple[int, int]:
    """Orient the reported scores to the API's home/away, not the reporter's.

    `get_match_from_list` accepts the teams in either order, so a reporter who
    names the away team first would otherwise have the result recorded backwards.
    """
    away_name = (match.away_team.name or "").casefold()
    if away_name and home.strip().casefold() == away_name:
        return away_wins, home_wins
    return home_wins, away_wins


class BallchasingMixIn(RSCMixIn):
    def __init__(self):
        log.debug("Initializing BallchasingMixIn")

        self._ballchasing_api: dict[int, ballchasing.Api] = {}

        super().__init__()

    # Setup

    async def prepare_ballchasing(self, guild: discord.Guild):
        secret = self.store.settings.get(BallchasingSettings, guild.id).auth_token
        log.debug("Preparing ballchasing API for guild", guild=guild)
        if not secret:
            return
        token = secret.get_secret_value().strip()

        # setup() re-runs on every on_ready(). Rebuilding unconditionally would
        # close the ClientSession out from under an in-flight /reportmatch, so
        # only do it when the token actually changed.
        existing = self._ballchasing_api.get(guild.id)
        if existing is not None and existing.auth_key == token:
            log.debug("Ballchasing API already configured", guild=guild)
            return

        try:
            api = await self._open_ballchasing_api(token)
        except MissingAPIKey:
            # The saved key was rejected (revoked or regenerated). That's guild
            # config, not a bot fault, so warn instead of letting setup log it as
            # an error.
            log.warning("Ballchasing rejected the saved API key. Skipping ballchasing setup.", guild=guild)
            return

        await self._install_ballchasing_api(guild, api)

    async def _ballchasing_settings_changed(self, guild_id: int, settings: BallchasingSettings):
        """Rebuild the client when the token changes, whether a command or a script changed it."""
        guild = self.bot.get_guild(guild_id)
        if guild is not None:
            await self.prepare_ballchasing(guild)

    @staticmethod
    async def _open_ballchasing_api(token: str) -> ballchasing.Api:
        """Return a client that ballchasing has accepted the key for.

        The library raises MissingAPIKey on any 401, so that means the key was
        rejected rather than missing.
        """
        # Not Api.create(): it pings before returning, and ping() lazily opens a
        # ClientSession. If the key is rejected or a sibling setup task cancels
        # us mid-request, create() never hands the instance back and the session
        # is orphaned ("Unclosed client session" at startup).
        api = ballchasing.Api(auth_key=token)
        try:
            await api.ping()
            await api.reconfigure_session()
        except BaseException:
            await api.close()
            raise
        return api

    async def _install_ballchasing_api(self, guild: discord.Guild, api: ballchasing.Api):
        """Make api the guild's client and close the one it replaces."""
        existing = self._ballchasing_api.get(guild.id)
        self._ballchasing_api[guild.id] = api

        if existing is not None:
            try:
                await existing.close()
            except Exception as exc:
                log.warning(f"Error closing stale ballchasing session: {exc}", guild=guild)

    # Settings

    _ballchasing: app_commands.Group = app_commands.Group(
        name="ballchasing",
        description="Ballchasing commands and configuration",
        guild_only=True,
        default_permissions=discord.Permissions(administrator=True),
    )

    # Sub Commands

    @_ballchasing.command(
        name="settings",
        description="Display settings for ballchasing replay management",
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def _bc_settings(self, interaction: discord.Interaction):
        """Show transactions settings"""
        guild = interaction.guild
        if not guild:
            return

        url = BALLCHASING_URL
        token = "Configured" if self.store.settings.get(BallchasingSettings, guild.id).auth_token else "Not Configured"
        log_channel = await self._get_bc_log_channel(guild)
        score_category = await self._get_score_reporting_category(guild)
        role = await self._get_bc_manager_role(guild)
        tlg = self.store.settings.get(BallchasingSettings, guild.id).top_level_group

        if tlg:
            tlg_url = await self.bc_group_full_url(tlg)
        else:
            tlg_url = "None"

        embed = discord.Embed(
            title="Ballchasing Settings",
            description="Current configuration for Ballchasing replay management",
            color=discord.Color.blue(),
        )

        embed.add_field(name="Ballchasing URL", value=url, inline=False)
        embed.add_field(name="Ballchasing API Token", value=token, inline=False)
        embed.add_field(name="Management Role", value=role.mention if role else "None", inline=False)
        embed.add_field(
            name="Log Channel",
            value=log_channel.mention if log_channel else "None",
            inline=False,
        )
        embed.add_field(
            name="Report Category",
            value=score_category,
            inline=False,
        )
        embed.add_field(
            name="Top Level Ballchasing Group",
            value=tlg_url,
            inline=False,
        )

        await interaction.response.send_message(embed=embed, ephemeral=True)

    @_ballchasing.command(name="key", description="Configure the Ballchasing API key for the server")
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(key="Ballchasing API key")
    async def _bc_key(self, interaction: discord.Interaction, key: str):
        guild = interaction.guild
        if not guild:
            return
        key = key.strip()

        # Check the key before saving it, so a typo or revoked key is refused here
        # instead of silently disabling ballchasing at the next startup.
        await interaction.response.defer(ephemeral=True)
        try:
            api = await self._open_ballchasing_api(key)
        except MissingAPIKey:
            await interaction.followup.send(
                embed=ErrorEmbed(description="Ballchasing rejected this API key. The saved key was not changed."),
                ephemeral=True,
            )
            return
        except Exception as exc:
            log.warning(f"Could not check ballchasing API key: {exc!r}", guild=guild)
            await interaction.followup.send(
                embed=ErrorEmbed(
                    description="Couldn't reach ballchasing to check this API key. Try again later. The saved key was not changed."
                ),
                ephemeral=True,
            )
            return

        # Installed before the save, so the settings subscription finds the token
        # unchanged and does not open and ping a second client.
        await self._install_ballchasing_api(guild, api)
        await self.store.settings.update(BallchasingSettings, guild.id, lambda s: s.replace(auth_token=key))
        await interaction.followup.send(
            embed=SuccessEmbed(description=f"Ballchasing API key saved. It belongs to **{api.steam_name}**."),
            ephemeral=True,
        )

    @_ballchasing.command(name="ping", description="Test the Ballchasing API key connectivity")
    @app_commands.checks.has_permissions(administrator=True)
    async def _bc_ping(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        bapi = self._ballchasing_api.get(guild.id)
        if not bapi:
            await interaction.response.send_message(
                embed=ErrorEmbed(description="Ballchasing API is not configured."),
                ephemeral=True,
            )
            return

        try:
            result = await bapi.ping()
        except Exception as exc:
            await interaction.response.send_message(
                embed=ExceptionErrorEmbed(exc_message=f"Ballchasing API ping failed: {exc}"),
                ephemeral=True,
            )
            return

        embed = SuccessEmbed(
            title="Ballchasing API Ping",
            description="API key is valid and ballchasing is reachable.",
        )
        embed.add_field(name="Steam Name", value=result.name, inline=True)
        embed.add_field(name="Steam ID", value=result.steam_id, inline=True)
        embed.add_field(name="Patreon Type", value=result.type.value, inline=True)

        await interaction.response.send_message(embed=embed, ephemeral=True)

    @_ballchasing.command(
        name="manager",
        description="Configure the ballchasing management role (Ex: @Stats Committee)",
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(role="Role that may use override on /reportmatch")
    async def _bc_management_role(self, interaction: discord.Interaction, role: discord.Role):
        if not interaction.guild:
            return
        await self.store.settings.update(BallchasingSettings, interaction.guild.id, lambda s: s.replace(manager_role=role.id))
        await interaction.response.send_message(
            embed=SuccessEmbed(description=f"Ballchasing management role set to {role.mention}"),
            ephemeral=True,
        )

    @_ballchasing.command(
        name="log",
        description="Configure the logging channel for Ballchasing commands (Ex: #stats-committee)",
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(channel="Text channel for ballchasing logs and report failures")
    async def _bc_log_channel(self, interaction: discord.Interaction, channel: discord.TextChannel):
        if not interaction.guild:
            return
        await self.store.settings.update(BallchasingSettings, interaction.guild.id, lambda s: s.replace(log_channel=channel.id))
        await interaction.response.send_message(
            embed=SuccessEmbed(description=f"Ballchasing log channel set to {channel.mention}"),
            ephemeral=True,
        )

    @_ballchasing.command(
        name="category",
        description="Configure the score reporting category for the server",
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(category="Category that holds the tier score reporting channels")
    async def _bc_score_category(self, interaction: discord.Interaction, category: discord.CategoryChannel):
        if not interaction.guild:
            return

        await self.store.settings.update(BallchasingSettings, interaction.guild.id, lambda s: s.replace(report_category=category.id))
        await interaction.response.send_message(
            embed=SuccessEmbed(description=f"Score reporting category set to **{category.name}**"),
            ephemeral=True,
        )

    @_ballchasing.command(
        name="toplevelgroup",
        description="Configure the top level ballchasing group for RSC",
    )
    @app_commands.describe(group='Ballchasing group string (Ex: "rsc-v4rxmuxj6o")')
    @app_commands.checks.has_permissions(administrator=True)
    async def _bc_top_level_group_cmd(self, interaction: discord.Interaction, group: str):
        if not interaction.guild:
            return
        await self.store.settings.update(BallchasingSettings, interaction.guild.id, lambda s: s.replace(top_level_group=group))
        full_url = await self.bc_group_full_url(group)
        await interaction.response.send_message(
            embed=SuccessEmbed(
                title="Ballchasing Group",
                description=f"Ballchasing top level group set to **{group}**",
                url=full_url,
            ),
            ephemeral=True,
        )

    # Commands

    @_ballchasing.command(
        name="scanmissing",
        description="Find missing matches in ballchasing",
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(
        matchday="Match day to report (Optional: Defaults to current match day)",
        matchtype="Match type to find. (Default: Regular Season)",
    )
    async def _bc_scan_missing_matches(
        self,
        interaction: discord.Interaction,
        matchday: int | None = None,
        matchtype: MatchType = MatchType.REGULAR,
    ):
        await utils.not_implemented(interaction)

    async def _find_report_match(self, guild: discord.Guild, *, home: str, away: str, day: int | None) -> Match | None:
        """The match `/reportmatch` is reporting: home vs away within a week either side of today."""
        tz = await self.timezone(guild)
        today = datetime.now(tz=tz)
        start_date = today - timedelta(days=7)
        end_date = today + timedelta(days=7)

        log.debug(f"Searching for match: {home} vs {away}. Start: {start_date}, End: {end_date}")
        mlist: list[Match] = await self.find_match(
            guild,
            match_type=MatchType.ANY,
            date_gt=start_date,
            date_lt=end_date,
            teams=[home, away],
            day=day,
        )
        if not mlist:
            return None
        # Check if we got a match with matching home/away team names
        return await self.get_match_from_list(home=home, away=away, matches=mlist)

    @app_commands.command(
        name="reportmatch",
        description="Report the results of your RSC match",
    )
    @app_commands.autocomplete(
        home=TeamMixIn.teams_autocomplete,
        away=TeamMixIn.teams_autocomplete,
    )
    @app_commands.describe(
        home="Home team name",
        away="Away team name",
        day="Match day (Optional)",
        override="Report a match you are not on. Needs Manage Server or the ballchasing manager role",
    )
    @app_commands.guild_only
    async def _reportmatch_cmd(
        self,
        interaction: discord.Interaction,
        home: str,
        away: str,
        day: int | None = None,
        override: bool = False,
    ):
        guild = interaction.guild
        member = interaction.user
        if not (guild and isinstance(member, discord.Member)):
            return

        # Check if override is allowed
        if override and not await self.has_bc_permissions(member):
            return await interaction.response.send_message(
                embed=ErrorEmbed(description="You do not have permission to override a match result.")
            )

        # Look the match up before the modal opens, so it can show the tier and format
        # and a wrong matchup is caught before anyone picks replay files. It must
        # finish inside the 3 second ack window; when it's slow, the modal opens with
        # the teams-only copy and the lookup runs again after submit.
        early: Match | None = None
        looked_up = False
        try:
            async with asyncio.timeout(EARLY_MATCH_LOOKUP):
                early = await self._find_report_match(guild, home=home, away=away, day=day)
                looked_up = True
        except TimeoutError:
            log.debug(f"Match lookup for {home} vs {away} was slow. Opening the modal without it.", guild=guild)
        except RscException as exc:
            log.warning(f"Early match lookup failed for {home} vs {away}: {exc}", guild=guild)
            return await interaction.response.send_message(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)

        if looked_up and not early:
            return await interaction.response.send_message(
                embed=ErrorEmbed(description=f"No matches found for **{home}** vs **{away}**."),
                ephemeral=True,
            )

        report_modal = ReportMatchModal(home_team=home, away_team=away, match=early, day=day, timeout=MODAL_TIMEOUT)
        await interaction.response.send_modal(report_modal)

        modal_timed_out = await report_modal.wait()
        # An invalid submission has already been answered by the modal
        if modal_timed_out or not report_modal.valid:
            return
        log.debug("Report match modal finished...")

        log.debug(f"Home Wins: {report_modal.home_wins}")
        log.debug(f"Away Wins: {report_modal.away_wins}")
        log.debug(f"Num Replays: {len(report_modal.replays)}")

        home_wins = report_modal.home_wins
        away_wins = report_modal.away_wins
        replay_files: list[discord.Attachment] = report_modal.replays

        if not replay_files:
            return await interaction.followup.send(
                embed=ErrorEmbed(description="No replays provided."),
                ephemeral=True,
            )

        # Validate score input
        if home_wins + away_wins <= 0:
            return await interaction.followup.send(
                embed=ErrorEmbed(description="Invalid score provided. At least one team must have a win."),
                ephemeral=True,
            )

        # Validate replays
        for replay in replay_files:
            if not await validation.is_replay_file(replay):
                return await interaction.followup.send(
                    embed=ErrorEmbed(description=f"`{replay.filename}` is not a valid replay file."),
                    ephemeral=True,
                )
        log.debug(f"Replay Count: {len(replay_files)}")

        if looked_up:
            match = early
        else:
            try:
                match = await self._find_report_match(guild, home=home, away=away, day=day)
            except RscException as exc:
                log.warning(f"Match lookup failed for {home} vs {away}: {exc}", guild=guild)
                return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)
        if not match:
            return await interaction.followup.send(
                embed=ErrorEmbed(description=f"No matches found for **{home}** vs **{away}**."),
                ephemeral=True,
            )

        # Make sure we have the match ID
        if not match.id:
            return await interaction.followup.send(
                embed=ErrorEmbed(description=f"Found match for **{home}** vs **{away}** but it has no match ID in the API."),
                ephemeral=True,
            )

        # Make sure we have a tier
        if not match.home_team.tier:
            return await interaction.followup.send(
                embed=ErrorEmbed(description=f"Match **{home}** vs **{away}** is missing tier information in the API."),
                ephemeral=True,
            )
        log.debug(f"Found match: {match}", match=match)

        # Check score against match format for validation
        if problem := score_error(home_wins, away_wins, match):
            return await interaction.followup.send(embed=ErrorEmbed(description=problem), ephemeral=True)

        # Reporter may have swapped home and away team names
        home_wins, away_wins = normalize_scores(home, home_wins, away_wins, match)

        prerendered = None
        if final_win(match, home_wins, away_wins):
            task = asyncio.create_task(self.champions_banner(guild, match, home_wins, away_wins))
            prerendered = PrerenderedBanner(submitted_score=(home_wins, away_wins), task=task)
        try:
            processing = await interaction.followup.send(
                embed=YellowEmbed(title="Reporting Match", description=f"Sending replays for **{home}** vs **{away}**."),
                ephemeral=True,
                wait=True,
            )
            try:
                async with asyncio.timeout(REPORT_TIMEOUT):
                    replays = [(replay.filename, await replay.read()) for replay in replay_files]
                    report = await self.report_match_replays(
                        guild,
                        match_id=match.id,
                        replays=replays,
                        home_score=home_wins,
                        away_score=away_wins,
                        executor=member,
                        override=override,
                    )
                log.debug(f"Match Report: {report}", match=match)
            except TimeoutError:
                log.error(f"Timed out reporting match {match.id}", guild=guild, match=match)
                return await processing.edit(
                    embed=YellowEmbed(
                        title="Report Timed Out",
                        description="The replays could not be sent in time. Please try again in a few minutes.",
                    )
                )
            except discord.HTTPException as exc:
                log.warning(f"Unable to read the replays attached for match {match.id}: {exc}", guild=guild, match=match)
                return await processing.edit(embed=ErrorEmbed(description="Discord could not give us the replay files. Please try again."))
            except RscException as exc:
                return await processing.edit(embed=ApiExceptionErrorEmbed(exc))

            if isinstance(report, MatchResults):
                await self.warn_replays_not_archived(guild, match=match, count=len(replays))
                home_wins, away_wins = report.home_wins or 0, report.away_wins or 0
                link = None
                summary = "Replay processing is switched off, so only the score was recorded."
            else:
                link = report.ballchasing_url or None
                summary = f"**{report.files_received}** sent. The website is recording the games."

            # Result card. Gathered once so the channel post and the reporter's copy match.
            card = await self.match_result_card(
                guild,
                match=match,
                home_wins=home_wins,
                away_wins=away_wins,
                link=link,
                prerendered=prerendered,
            )
        finally:
            if prerendered:
                prerendered.task.cancel()

        # Announce to score reporting. The GM line in the card carries the pings,
        # and the replay summary is only useful to the person who submitted the files.
        view, files = card.render()
        await self.announce_to_score_reporting(guild, tier=match.home_team.tier, view=view, files=files)

        # Replace the reporter's "Reporting Match" embed with their copy of the card.
        # It was an embed, so the edit must clear it: a V2 message can't carry one.
        view, files = card.render(replays=summary)
        await processing.edit(content=None, embed=None, attachments=files, view=view)

    # Functions

    # Functions

    async def warn_replays_not_archived(self, guild: discord.Guild, match: Match, count: int) -> None:
        """Tell the stats committee a match was reported while replay processing was switched off."""
        embed = YellowEmbed(
            title="Replays Not Archived",
            description=(
                f"**{match.home_team.name}** vs **{match.away_team.name}** was reported while replay processing is "
                f"switched off. The score was recorded, but its {count} replay(s) were not saved or uploaded to ballchasing."
            ),
        )
        await self.announce_to_stats_committee(guild, embed=embed)

    async def match_result_card(
        self,
        guild: discord.Guild,
        match: Match,
        home_wins: int,
        away_wins: int,
        link: str | None = None,
        prerendered: PrerenderedBanner | None = None,
    ) -> ResultCard:
        """Gather what the result card shows: the champions card when the score wins a final, else the match result.

        `prerendered` is used when it was rendered for this score. See `ChampionsCard.render` and `MatchResultCard.render`.
        """
        home, away = match.home_team, match.away_team

        colour = discord.Colour.default()
        if home.tier:
            colour = await utils.tier_color_by_name(guild, home.tier)

        def gm_mentions(*teams: MatchTeam) -> list[str]:
            return [member.mention for team in teams if team.gm and team.gm.discord_id and (member := guild.get_member(team.gm.discord_id))]

        win = final_win(match, home_wins, away_wins)
        if win is None:
            return MatchResultCard(
                match=match,
                home_wins=home_wins,
                away_wins=away_wins,
                colour=colour,
                logo_url=await self.winning_logo_url(guild, match, home_wins, away_wins),
                gm_mentions=gm_mentions(home, away),
                match_url=await self.match_page_link(guild, match),
                ballchasing_url=link,
            )

        if prerendered and prerendered.submitted_score == (home_wins, away_wins):
            banner = await prerendered.task
        else:
            banner = await self.champions_banner(guild, match, home_wins, away_wins)

        champions = [
            member.mention if p.discord_id and (member := guild.get_member(p.discord_id)) else discord.utils.escape_markdown(p.name)
            for p in win.winner.players or []
            if p.status in MATCH_ROSTER_STATUSES
        ]
        return ChampionsCard(
            season=match.season_number,
            tier=home.tier,
            winner=win.winner.name,
            runner_up=win.runner_up.name,
            winner_wins=win.winner_wins,
            runner_up_wins=win.runner_up_wins,
            colour=colour,
            champions=champions,
            gm_mentions=gm_mentions(win.winner, win.runner_up),
            banner=banner,
            match_url=await self.match_page_link(guild, match),
            ballchasing_url=link,
            bracket_url=await self.bracket_link(guild, home.tier, match.season_number),
        )

    async def champions_banner(self, guild: discord.Guild, match: Match, home_wins: int, away_wins: int) -> bytes | None:
        """The animated banner for the final this score wins. None when it isn't one or the banner couldn't be made."""
        win = final_win(match, home_wins, away_wins)
        if win is None:
            return None
        try:
            tier = match.home_team.tier or ""
            colour = await utils.tier_color_by_name(guild, tier) if tier else discord.Colour.default()
            logo = None
            if logo_url := await self.winning_logo_url(guild, match, home_wins, away_wins):
                try:
                    logo = await fetch_logo(logo_url)
                except Exception as exc:
                    log.warning(f"Unable to fetch the champions logo {logo_url}: {exc}", guild=guild, match=match)
            spec = ChampionsBanner(
                season=match.season_number,
                tier=tier,
                tier_colour=colour.to_rgb(),
                winner=win.winner.name,
                loser=win.runner_up.name,
                winner_wins=win.winner_wins,
                loser_wins=win.runner_up_wins,
                logo=logo,
            )
            return await champions_banner_bytes(spec)
        except Exception as exc:
            log.exception(f"Unable to make the champions banner: {exc}", exc_info=exc, guild=guild, match=match)
            return None

    async def winning_logo_url(self, guild: discord.Guild, match: Match, home_wins: int, away_wins: int) -> str | None:
        """The logo of the franchise ahead at this score, else the server icon. A tie has no winner."""
        home, away = match.home_team, match.away_team
        winning_franchise = None if home_wins == away_wins else (home.franchise if home_wins > away_wins else away.franchise)
        if winning_franchise:
            fsearch = await self.franchises(guild, name=winning_franchise)
            if fsearch and fsearch[0].id and (logo_url := await self.franchise_logo(guild=guild, id=fsearch[0].id)):
                return logo_url
        return guild.icon.url if guild.icon else None

    async def match_page_link(self, guild: discord.Guild, match: Match) -> str | None:
        """The match's page on the league website, or None if it can't be built."""
        api_url = self.bot.api.base_url(guild.id)
        league_id = self.bot.api.find_league_id(guild.id)
        site = website_url(api_url) if api_url else None
        if not (site and league_id and match.id):
            return None
        season_id = await self.season_id_for_number(guild, match.season_number) if match.season_number else None
        return match_page_url(site, match.id, league_id=league_id, season_id=season_id)

    async def announce_to_stats_committee(
        self,
        guild: discord.Guild,
        embed: discord.Embed,
        view: discord.ui.View | None = None,
        content: str | None = None,
        files: list[discord.File] | None = None,
    ) -> discord.Message | None:
        if files is None:
            files = []
        log_channel = await self._get_bc_log_channel(guild)
        if not log_channel:
            return None

        return await log_channel.send(content=content, embed=embed, files=files)

    async def announce_to_score_reporting(
        self,
        guild: discord.Guild,
        tier: str | None,
        view: discord.ui.LayoutView,
        files: list[discord.File] | None = None,
    ) -> discord.Message | None:
        """Post a result card to the tier's score reporting channel.

        Mentions in the card's TextDisplays ping, so users are allowed through.
        """
        category = await self._get_score_reporting_category(guild)
        if not category:
            log.warning(f"[{guild.name}] Ballchasing score report category is not configured")
            return None

        if not tier:
            log.warning(f"[{guild.name}] Match has no tier, so there is no score reporting channel to post to")
            return None

        cname = f"{tier.lower()}-score-reporting"

        score_channel = discord.utils.get(category.channels, name=cname)
        if not score_channel:
            log.warning(f"[{guild.name}] Unable to find tier score report channel: {cname}")
            return None

        if not isinstance(score_channel, discord.TextChannel):
            return None

        return await score_channel.send(
            view=view,
            files=files or [],
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
        )

    async def has_bc_permissions(self, member: discord.Member) -> bool:
        """Determine if member is able to manage guild or part of manager role"""
        # Guild Manager
        if member.guild_permissions.manage_guild:
            return True

        # BC Manager Role
        manager_role = await self._get_bc_manager_role(member.guild)
        return manager_role in member.roles

    @staticmethod
    async def bc_group_full_url(group: str) -> str:
        return urljoin(BALLCHASING_URL, f"/group/{group}")

    @staticmethod
    async def bc_replay_full_url(replay: str) -> str:
        return urljoin(BALLCHASING_URL, f"/replay/{replay}")

    async def close_ballchasing_sessions(self):
        log.info("Closing ballchasing sessions")
        for guild_id, bapi in list(self._ballchasing_api.items()):
            del self._ballchasing_api[guild_id]
            try:
                await bapi.close()
            except Exception as exc:
                log.warning(f"Error closing ballchasing session for guild {guild_id}: {exc}")

    # Settings

    async def _get_bc_log_channel(self, guild: discord.Guild) -> discord.TextChannel | None:
        id = self.store.settings.get(BallchasingSettings, guild.id).log_channel
        if not id:
            return None
        c = guild.get_channel(id)
        if not isinstance(c, discord.TextChannel):
            return None
        return c

    async def _get_bc_manager_role(self, guild: discord.Guild) -> discord.Role | None:
        r = self.store.settings.get(BallchasingSettings, guild.id).manager_role
        if not r:
            return None
        return guild.get_role(r)

    async def _get_score_reporting_category(self, guild: discord.Guild) -> discord.CategoryChannel | None:
        c = self.store.settings.get(BallchasingSettings, guild.id).report_category
        if not c:
            return None

        category = guild.get_channel(c)
        if not isinstance(category, discord.CategoryChannel):
            log.warning(f"[{guild.name}] Score report channel is not a category channel.")
            return None
        return category
