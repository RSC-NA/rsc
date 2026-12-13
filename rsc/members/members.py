import asyncio
import logging
import time
from collections.abc import AsyncIterator
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands
from rscapi import ElevatedRolesApi, MembersApi
from rscapi.models.activity_request import ActivityRequest
from rscapi.models.activity_check import ActivityCheck
from rscapi.models.ban_kind_enum import BanKindEnum
from rscapi.models.ban_state_enum import BanStateEnum
from rscapi.models.create_member_input import CreateMemberInput
from rscapi.models.deleted import Deleted
from rscapi.models.elevated_role import ElevatedRole
from rscapi.models.elevated_role_input import ElevatedRoleInput
from rscapi.models.intent_to_play_request import IntentToPlayRequest
from rscapi.models.league_player import LeaguePlayer
from rscapi.models.league_player_status_enum import LeaguePlayerStatusEnum
from rscapi.models.league_player_signup import LeaguePlayerSignup
from rscapi.models.member_league_drop_request import MemberLeagueDropRequest
from rscapi.models.paginated_member_list import PaginatedMemberList
from rscapi.models.member import Member
from rscapi.models.member_ban import MemberBan
from rscapi.models.member_ban_request import MemberBanRequest
from rscapi.models.member_ban_result import MemberBanResult
from rscapi.models.member_transfer_request import MemberTransferRequest
from rscapi.models.member_unban_request import MemberUnbanRequest
from rscapi.models.name_change_history import NameChangeHistory
from rscapi.models.new_or_returning_enum import NewOrReturningEnum
from rscapi.models.patched_member_name_change_request import PatchedMemberNameChangeRequest
from rscapi.models.perm_fa_signup_details import PermFASignupDetails
from rscapi.models.platform_enum import PlatformEnum
from rscapi.models.player_season_stats import PlayerSeasonStats
from rscapi.models.position_enum import PositionEnum
from rscapi.models.referrer_enum import ReferrerEnum
from rscapi.models.region_preference_enum import RegionPreferenceEnum
from rscapi.models.signup_details_request import SignupDetailsRequest
from rscapi.models.stats_type_enum import StatsTypeEnum

from rsc.abc import RSCMixIn
from rsc.embeds import (
    ApiExceptionErrorEmbed,
    BlueEmbed,
    ErrorEmbed,
    GreenEmbed,
    OrangeEmbed,
    YellowEmbed,
)
from rsc.enums import Platform, PlayerType, Referrer, RegionPreference, StaffPositions, Status
from rsc.exceptions import (
    AlreadySignedUpError,
    ConflictError,
    DiscordNameTooLong,
    LeagueNotConfigured,
    MemberBannedError,
    NotFoundError,
    RscException,
    SignupsClosedError,
)
from rsc.franchises import FranchiseMixIn
from rsc.logs import GuildLogAdapter
from rsc.members.views.intent import IntentState, IntentToPlayView
from rsc.members.views.player_info import PlayerCard, player_info_notice
from rsc.members.views.signup import (
    AlreadySignedUp,
    AlreadySignedUpView,
    SignupContext,
    SignupFlowView,
    SignupKind,
    SignupOutcome,
    SignupPrefill,
    SignupSuccessView,
    banner_text,
)
from rsc.teams import TeamMixIn
from rsc.tiers import TierMixIn
from rsc.transactions.roles import claim_devleague_role, update_league_player_discord, update_nonplaying_gm_discord
from rsc.utils import utils
from rsc.utils.images import signup_banner_file
from rsc.pagination import API_MAX_PAGE_SIZE, check_page_limit, iter_pages
from rsc.views import ResultView, send_view

logger = logging.getLogger("rsc.members")
log = GuildLogAdapter(logger)

# Seconds an elevated role lookup stays cached before being refetched
ELEVATED_ROLE_TTL = 300.0
# Appended to a sign up confirmation when the member's RSC name and prefix do
# not fit in a discord nickname. The sign up worked, the rename did not.


def _ban_notice(title: str, ban: MemberBan) -> ResultView:
    """Tell a banned member when their ban ends. The ban note is staff-only and never shown."""
    until = f"until {discord.utils.format_dt(ban.expires_at, 'D')}" if ban.expires_at else "permanently"
    return ResultView(title=title, description=f"You are banned from RSC league play {until}.", colour=discord.Colour.red())


class MemberMixIn(RSCMixIn):
    def __init__(self):
        log.debug("Initializing MemberMixIn")
        self._elevated_role_cache: dict[int, dict[int, tuple[float, frozenset[str]]]] = {}
        super().__init__()

    # Listeners

    @commands.Cog.listener("on_member_join")
    async def on_join_member_processing(self, member: discord.Member):
        guild = member.guild
        log.debug(f"Processing new member on_join: {member}", guild=guild)

        if not self.bot.api.has_api(guild.id):
            log.warning(f"Unable to process {member} ({member.id}) on join. Guild has not configured API settings.", guild=guild)
            return

        try:
            ml = await self.members(guild, discord_id=member.id, limit=1)
        except RscException as exc:
            log.warning(f"Unable to look up {member} ({member.id}) on join. {exc}", guild=guild)
            return

        if not ml:
            # Member does not exist, create one
            log.debug(f"{member} does not exist. Creating member in API", guild=guild)
            try:
                await self.create_member(guild, member=member)
            except RscException as exc:
                log.warning(f"Unable to create member {member} ({member.id}) on join. {exc}", guild=guild)
            return

        # Change nickname to RSC name
        m = ml.pop()
        log.debug(f"{member} already exists. Changing nickname to {m.rsc_name}", guild=guild)
        try:
            await member.edit(nick=m.rsc_name)
        except discord.Forbidden:
            log.warning(f"Missing permissions to change nickname of {member} ({member.id}) on join.", guild=guild)
        except discord.HTTPException as exc:
            log.warning(f"Error changing nickname of {member} ({member.id}) on join. {exc}", guild=guild)

    # App Groups

    _intent = app_commands.Group(
        name="intent",
        description="Declare or check status of player intent to play",
        guild_only=True,
    )

    # App Commands

    @app_commands.command(name="signupstatus", description="Check your status for the next RSC season")
    @app_commands.guild_only
    async def _member_signup_status(self, interaction: discord.Interaction):
        await self._signup_status_flow(interaction)

    async def _signup_status_flow(self, interaction: discord.Interaction):
        """Reply with the player's sign-up status. Also used by the sign-up "My status" button."""
        guild = interaction.guild
        if not guild:
            return

        if not isinstance(interaction.user, discord.Member):
            return

        player = interaction.user

        await interaction.response.defer(ephemeral=True)

        try:
            next_season = await self.next_signup_season(guild)
        except LeagueNotConfigured:
            return await interaction.followup.send(
                embed=YellowEmbed(
                    title="Not Configured",
                    description="League ID has not been configured for this guild.",
                )
            )
        except SignupsClosedError:
            log.debug("No signup season currently open. Defaulting to current season.")
            next_season = await self.current_season(guild)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc))

        if not next_season:
            return await interaction.followup.send(
                embed=YellowEmbed(
                    title="Intent To Play Status",
                    description="The next season of RSC has not started yet.",
                )
            )

        if not next_season.id:
            return await interaction.followup.send(
                embed=ErrorEmbed(description="API returned a Season without an ID. Please open a modmail ticket.")
            )

        log.debug(f"Player: {player.display_name} Discord ID: {player.id}")
        lp_list = await self.players(guild=guild, season=next_season.id, discord_id=player.id, limit=1)
        if not lp_list:
            return await interaction.followup.send(
                embed=YellowEmbed(
                    title="Sign-up Status",
                    description="You are currently **not** signed up for the league.",
                )
            )

        lp = lp_list.pop(0)

        log.debug(f"Player Status: {lp.status}")

        if lp.status in (
            Status.PERM_FA,
            Status.FREE_AGENT,
            Status.ROSTERED,
            Status.UNSIGNED_GM,
            Status.IR,
            Status.AGMIR,
            Status.RENEWED,
        ):
            # Check intent instead

            intent_list = await self.player_intents(guild, season_id=next_season.id, player=interaction.user)

            if not intent_list:
                return await interaction.followup.send(
                    embed=OrangeEmbed(
                        title="Sign-up Not Found",
                        description=("You are not currently a league player or sign-up information was found. Please run `/signup`"),
                    )
                )

            intent = intent_list.pop(0)

            embed = BlueEmbed(title="Sign-up Status")
            if intent.returning:
                embed.description = "You are **returning** to the league next season"
            elif not intent.missing:
                embed.description = "You are **not returning** to the league next season"
            else:
                embed.description = "You have **not submitted** your intent status for next season"
                embed.colour = discord.Color.yellow()

            return await interaction.followup.send(embed=embed)

        if lp.status != Status.DRAFT_ELIGIBLE:
            return await interaction.followup.send(
                embed=YellowEmbed(
                    title="Sign-up Status",
                    description="You are currently **not** signed up for the league.",
                )
            )

        await interaction.followup.send(
            embed=GreenEmbed(
                title="Sign-up Status",
                description="You are **signed up** for the next season of RSC.",
            )
        )

    @_intent.command(name="status", description="Display intent to play status for next season")
    @app_commands.guild_only
    async def _intents_status_cmd(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return
        if not isinstance(interaction.user, discord.Member):
            return

        await interaction.response.defer(ephemeral=True)

        try:
            next_season = await self.next_signup_season(guild)
        except LeagueNotConfigured:
            return await interaction.followup.send(
                embed=YellowEmbed(
                    title="Not Configured",
                    description="League ID has not been configured for this guild.",
                )
            )
        except SignupsClosedError:
            log.debug("No signup season currently open. Defaulting to current season.")
            next_season = await self.current_season(guild)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc))

        if not next_season:
            return await interaction.followup.send(
                embed=YellowEmbed(
                    title="Intent To Play Status",
                    description="The next season of RSC has not started yet.",
                )
            )

        if not next_season.id:
            return await interaction.followup.send(
                embed=ErrorEmbed(description="API returned a Season without an ID. Please open a modmail ticket.")
            )

        intent_list = await self.player_intents(guild, season_id=next_season.id, player=interaction.user)

        if not intent_list:
            return await interaction.followup.send(
                embed=OrangeEmbed(
                    title="Intent Not Found",
                    description=(
                        "You are not currently a league player or no intent information was found. Did you mean to sign up instead?"
                    ),
                )
            )

        intent = intent_list.pop(0)

        embed = BlueEmbed(title="Intent to Play Status")
        if intent.returning:
            embed.description = "You are **returning** to the league next season"
        elif not intent.missing:
            embed.description = "You are **not returning** to the league next season"
        else:
            embed.description = "You have **not submitted** your intent status for next season"
            embed.colour = discord.Color.yellow()

        await interaction.followup.send(embed=embed)

    @_intent.command(name="search", description="Search for intent to play status (Limit: 50)")
    @app_commands.autocomplete(
        franchise=FranchiseMixIn.franchise_autocomplete,
        team=TeamMixIn.teams_autocomplete,
    )
    @app_commands.describe(
        player="Discord member to search",
        missing="Display missing intents",
        returning="Display returning or not intents",
        franchise="Filter by franchise name",
        team="Filter by team name",
    )
    @app_commands.guild_only
    async def _intents_search_cmd(
        self,
        interaction: discord.Interaction,
        player: discord.Member | None = None,
        missing: bool | None = None,
        returning: bool | None = None,
        franchise: str | None = None,
        team: str | None = None,
    ):
        guild = interaction.guild
        if not guild:
            return
        if not isinstance(interaction.user, discord.Member):
            return

        # Ensure at least one search criteria is provided
        if not (player or missing is not None or returning is not None or franchise or team):
            return await interaction.response.send_message(
                embed=ErrorEmbed(description="You must provide one search option."),
                ephemeral=True,
            )

        await interaction.response.defer(ephemeral=True)

        try:
            next_season = await self.next_signup_season(guild)
        except LeagueNotConfigured:
            return await interaction.followup.send(
                embed=YellowEmbed(
                    title="Not Configured",
                    description="League ID has not been configured for this guild.",
                )
            )
        except SignupsClosedError:
            log.debug("No signup season currently open. Defaulting to current season.")
            next_season = await self.current_season(guild)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc))

        log.debug(f"Next Season: {next_season}")

        if not next_season:
            return await interaction.followup.send(
                embed=YellowEmbed(
                    title="Intent To Play Results",
                    description="The next season of RSC has not started yet.",
                )
            )

        if not next_season.id:
            return await interaction.followup.send(
                embed=ErrorEmbed(description="API returned a Season without an ID. Please open a modmail ticket.")
            )

        if not next_season.number:
            return await interaction.followup.send(
                embed=ErrorEmbed(description="API returned a Season without a season number. Please open a modmail ticket.")
            )

        intent_list = await self.player_intents(
            guild,
            season_id=next_season.id,
            player=player,
            returning=returning,
            missing=missing,
        )
        log.debug(f"Intent Length: {len(intent_list)}")

        if not intent_list:
            return await interaction.followup.send(
                embed=YellowEmbed(
                    title="Intent to Play Results",
                    description="No intent to play data found for criteria.",
                )
            )

        # Filter by season response (API returns all of them)
        intents = [i for i in intent_list if i.season and i.season == next_season.number]

        # Filter by franchise
        if franchise:
            log.debug(f"Filtering intents by franchise: {franchise}")
            intents = [i for i in intents if i.player and i.player.franchise and i.player.franchise.lower() == franchise.lower()]

        # Filter by team
        if team:
            log.debug(f"Filtering intents by team: {franchise}")
            intents = [i for i in intents if i.player and i.player.team and i.player.team.lower() == team.lower()]

        # Filter by returning value
        if returning is True or returning is False:
            log.debug(f"Filtering intents by returning: {returning}")
            intents = [i for i in intents if i.returning == returning]

        # Filter by missing value
        if missing is True or missing is False:
            log.debug(f"Filtering intents by missing: {missing}")
            intents = [i for i in intents if i.missing == missing]

        if not intents:
            return await interaction.followup.send(
                embed=YellowEmbed(
                    title="Intent to Play Results",
                    description="No intent to play data found for criteria.",
                )
            )

        # Limit to max of 50
        total_results = len(intents)
        intents = intents[:50]
        log.debug(f"Filtered Intent Length: {len(intents)}")

        intent_dict = {}
        for i in intents:
            # Fetch member
            if not (i.player and i.player.player.discord_id):
                log.debug("Player has no name or discord ID")
                continue
            m = guild.get_member(i.player.player.discord_id)
            if not m:
                log.debug(f"Couldn't find member in guild: {i.player.player.rsc_name} ({i.player.player.discord_id})")
                continue

            if i.returning:
                intent_dict[m.mention] = "Returning"
            elif not i.missing:
                intent_dict[m.mention] = "Not Returning"
            elif i.missing:
                intent_dict[m.mention] = "Missing"
            else:
                log.warning(f"Unknown intent status for player: {i.player.player.discord_id}")

        embed = BlueEmbed(
            title="Intent to Play Results",
            description="Displaying intent to play status for specified criteria.",
        )

        embed.add_field(name="Player", value="\n".join(intent_dict.keys()), inline=True)
        embed.add_field(
            name="Status",
            value="\n".join(intent_dict.values()),
            inline=True,
        )

        embed.set_footer(text=f"Displaying {len(intents)}/{total_results} results")

        if embed.exceeds_limits():
            return await interaction.followup.send(
                embed=ErrorEmbed(description="The embed exceeds Discord's field limits and cannot be sent."), ephemeral=True
            )

        await interaction.followup.send(embed=embed)

    @_intent.command(name="declare", description="Declare your intent to play next season of RSC")
    @app_commands.guild_only
    async def _intents_declare_cmd(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            return

        # The ban lookup is an API call, and Discord only waits 3 seconds
        if not await utils.safe_defer(interaction, ephemeral=True):
            return

        if ban := await self._active_league_ban(guild, interaction.user.id):
            return await send_view(interaction, _ban_notice("Intent to Play", ban))

        await self._intent_to_play_flow(interaction, guild, interaction.user)

    @app_commands.command(name="signup", description="Sign up for the next RSC season")
    @app_commands.guild_only
    async def _member_signup(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            return

        # Up to three API lookups run before the first message, and Discord drops
        # a command that isn't acknowledged within 3 seconds
        if not await utils.safe_defer(interaction, ephemeral=True):
            return

        # Signups must target the season currently accepting them, not whatever
        # season the API considers current (it rolls over mid signup period)
        try:
            signup_season = await self.next_signup_season(guild)
        except LeagueNotConfigured:
            return await interaction.followup.send(
                embed=YellowEmbed(
                    title="Not Configured",
                    description="League ID has not been configured for this guild.",
                )
            )
        except SignupsClosedError:
            return await interaction.followup.send(
                embed=YellowEmbed(
                    title="Signups Closed",
                    description="Signups are not currently open for RSC. Please try again when the next season is accepting signups.",
                )
            )
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc))

        if not (signup_season and signup_season.id and signup_season.number):
            return await interaction.followup.send(
                embed=ErrorEmbed(description="API returned a Season without an ID or number. Please open a modmail ticket.")
            )

        # Before the lookup below, because a ban turns the member's row for this season into Banned
        if ban := await self._active_league_ban(guild, interaction.user.id):
            return await send_view(interaction, _ban_notice("RSC Sign-up", ban))

        # A current player must declare intent, use that instead
        log.debug(f"Checking if user is already signed up for season {signup_season.number}")
        plist = await self.players(guild, season=signup_season.id, discord_id=interaction.user.id, limit=1)
        if plist and plist[0].status == Status.DRAFT_ELIGIBLE:
            log.debug("User already signed up for this season.")
            return await interaction.followup.send(view=AlreadySignedUpView(AlreadySignedUp.SIGNUP))
        if plist:
            log.debug("User is already signed up for the league. Using intent declaration instead.")
            return await self._intent_to_play_flow(interaction, guild, interaction.user)

        # A returning player declaring intent for the first time has no league player
        # for the signup season yet. Route on last season instead (dropped and former players must re-signup,
        # the API refuses their intent).
        log.debug(f"Checking if user played season {signup_season.number - 1}")
        prev_list = await self.players(guild, season_number=signup_season.number - 1, discord_id=interaction.user.id, limit=1)
        prev_lp = prev_list[0] if prev_list else None
        if prev_lp and prev_lp.status not in (Status.DROPPED, Status.FORMER):
            log.debug("User played last season. Using intent declaration instead.")
            return await self._intent_to_play_flow(interaction, guild, interaction.user)

        log.debug(f"{interaction.user} is signing up for the league")
        context = SignupContext.for_guild(
            guild,
            season_number=signup_season.number,
            player_type=PlayerType.FORMER if prev_lp else None,
        )
        await self._signup_flow(interaction, guild, interaction.user, context)

    @app_commands.command(name="permfa", description="Sign up as a permanent free agent")
    @app_commands.guild_only
    async def _member_permfa_signup(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            return

        log.debug(f"{interaction.user} is signing up as PermFA")

        # The status check below is an API lookup, and Discord only waits 3 seconds
        if not await utils.safe_defer(interaction, ephemeral=True):
            return

        if ban := await self._active_league_ban(guild, interaction.user.id):
            return await send_view(interaction, _ban_notice("RSC PermFA Sign-up", ban))

        # Check first, so an existing PermFA isn't walked through the sign-up for nothing
        state, member = await self._permfa_precheck(guild, interaction.user)
        if state:
            return await interaction.followup.send(
                view=AlreadySignedUpView(state, interaction=interaction, on_status=self._signup_status_flow)
            )

        context = SignupContext.for_guild(guild, command="permfa", kind=SignupKind.PERMFA)
        await self._signup_flow(interaction, guild, interaction.user, context, member=member, looked_up=True)

    async def _permfa_precheck(self, guild: discord.Guild, user: discord.Member) -> tuple[AlreadySignedUp | None, Member | None]:
        """Whether the player is already a PermFA (`PF`) or waiting on one (`PW`). Also returns their RSC member."""
        try:
            found = await self.members(guild, discord_id=user.id, limit=1)
        except RscException as exc:
            log.warning(f"Member lookup failed before PermFA sign-up for {user.id}: {exc}", guild=guild)
            return None, None
        member = found[0] if found else None
        league_player = await self.league_player_from_member(guild, member) if member else None
        match league_player.status if league_player else None:
            case Status.PERM_FA:
                return AlreadySignedUp.PERMFA, member
            case Status.PERMFA_W:
                return AlreadySignedUp.PERMFA_WAITING, member
            case _:
                return None, member

    async def _signup_flow(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        user: discord.Member,
        context: SignupContext,
        member: Member | None = None,
        looked_up: bool = False,
    ):
        """Run the sign-up for `/signup` and `/permfa`: two steps on one message, then one form. Every message in it is ephemeral."""
        flow = SignupFlowView(interaction, context)
        await flow.start()
        # Runs while steps 1 and 2 are on screen, so the form can open prefilled.
        # It also makes sure the RSC member exists before the sign-up is sent.
        flow.prefill = asyncio.create_task(self._signup_prefill(guild, user, member, looked_up))

        # Cancel and time outs have already been shown to the player
        if await flow.wait_for_outcome() is not SignupOutcome.SUBMITTED or flow.submit_interaction is None:
            return
        reply = flow.submit_interaction
        answers = flow.answers
        await flow.prefill

        if not (answers.ready and answers.kind and answers.player_type and answers.region and answers.platform and answers.referrer):
            log.error(f"Sign-up submitted without every answer: {answers}", guild=guild)
            return await reply.edit_original_response(
                view=ResultView(
                    title="Signup Failed",
                    description="Signup failed for an unknown reason. Please try again, if the issue persists contact a staff member.",
                    colour=discord.Colour.red(),
                )
            )

        permfa = answers.kind is SignupKind.PERMFA
        try:
            if permfa:
                result = await self.permfa_signup(
                    guild=guild,
                    member=user,
                    rsc_name=answers.rsc_name,
                    trackers=answers.tracker_urls,
                    player_type=answers.player_type,
                    platform=answers.platform,
                    referrer=answers.referrer,
                    region_preference=answers.region,
                    accepted_rules=answers.rules_accepted,
                    accepted_match_nights=answers.nights_confirmed,
                )
            else:
                result = await self.signup(
                    guild=guild,
                    member=user,
                    rsc_name=answers.rsc_name,
                    trackers=answers.tracker_urls,
                    player_type=answers.player_type,
                    platform=answers.platform,
                    referrer=answers.referrer,
                    region_preference=answers.region,
                    accepted_rules=answers.rules_accepted,
                    accepted_match_nights=answers.nights_confirmed,
                )
            log.debug(f"Signup result: {result}")
        except RscException as exc:
            title = "RSC PermFA Sign-up" if permfa else "RSC Sign-up"
            match exc:
                case AlreadySignedUpError():
                    view = AlreadySignedUpView(
                        AlreadySignedUp.PERMFA if permfa else AlreadySignedUp.SIGNUP,
                        interaction=reply,
                        on_status=self._signup_status_flow,
                        on_intent=None if permfa else lambda i: self._intent_to_play_flow(i, guild, user),
                    )
                    return await reply.edit_original_response(view=view)
                case SignupsClosedError():
                    return await reply.edit_original_response(
                        view=ResultView(title=title, description=exc.message or "Request not allowed.", colour=discord.Colour.yellow())
                    )
                case MemberBannedError():
                    return await reply.edit_original_response(
                        view=ResultView(title=title, description=exc.message, colour=discord.Colour.red())
                    )
                case _:
                    return await reply.edit_original_response(
                        view=ResultView(
                            title="API Error",
                            description=exc.message or "An unexpected error occurred.",
                            colour=discord.Colour.red(),
                        )
                    )

        add_devleague_role = await claim_devleague_role(self.store, guild.id, user.id, result)
        log.debug(f"Add Dev League Role: {add_devleague_role}")

        # Sync roles and name in discord.
        #
        # A signup lands as DE or PermFA, neither of which an AGM can hold, so
        # there is no franchise staff record to preserve here.
        # The sign up itself is already recorded in the API, so a discord
        # problem here must not be reported back as a failed sign up.
        nickname_too_long = False
        try:
            await update_league_player_discord(
                guild=guild,
                player=user,
                league_player=result,
                devleague=add_devleague_role,
                agm_franchise=None,
            )
        except DiscordNameTooLong as exc:
            log.warning(f"Unable to update nickname for {user.id}: {exc}", guild=guild)
            nickname_too_long = True

        # The banner is a nice-to-have. A failed render still shows the sign-up went through.
        text = banner_text(answers, context)
        banner: discord.File | None = None
        try:
            banner = await signup_banner_file(
                kicker=text.kicker, headline=text.headline, name=text.name, chips=text.chips, permfa=text.permfa
            )
        except Exception:
            log.exception("Unable to render the sign-up banner", guild=guild)

        await reply.edit_original_response(
            view=SignupSuccessView(answers, context, banner=banner is not None, nickname_too_long=nickname_too_long),
            attachments=[banner] if banner else [],
        )

    async def _signup_prefill(
        self,
        guild: discord.Guild,
        user: discord.Member,
        member: Member | None,
        looked_up: bool,
    ) -> SignupPrefill:
        """What RSC already has on file for the sign-up form. Creates the RSC member if there isn't one yet."""
        if not looked_up:
            try:
                found = await self.members(guild, discord_id=user.id, limit=1)
                member = found[0] if found else None
            except RscException as exc:
                log.warning(f"Member lookup failed during sign-up for {user.id}: {exc}", guild=guild)

        if member is None:
            try:
                await self.create_member(guild, user, rsc_name=user.display_name)
            except RscException as exc:
                log.warning(f"MemberCreate exception during sign-up for {user} ({user.id}). {exc}", guild=guild)

        # Existing trackers are shown so they can be kept. Leaving one out never removes it.
        try:
            links = tuple(t.link for t in await self.trackers(guild, player=user))
        except RscException as exc:
            log.warning(f"Tracker lookup failed during sign-up for {user.id}: {exc}", guild=guild)
            links = ()
        return SignupPrefill(rsc_name=member.rsc_name if member else None, trackers=links)

    @app_commands.command(name="playerinfo", description="Display league information about a player")
    @app_commands.describe(player="Player discord name to query")
    @app_commands.guild_only
    async def _playerinfo_cmd(self, interaction: discord.Interaction, player: discord.Member):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=True)
        players = await self.players(guild, discord_id=player.id, limit=1)
        if notice := player_info_notice(player.id, players):
            await interaction.followup.send(embed=notice)
            return

        card = await self.build_player_card(guild, players[0], player.id, player.display_avatar.url)
        # The card names the player, who shouldn't be pinged
        await interaction.followup.send(view=card.render(), allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="waivers", description="Display players currently on waivers")
    @app_commands.describe(tier='Waiver tier name (Ex: "Elite")')
    @app_commands.autocomplete(tier=TierMixIn.tier_autocomplete)
    @app_commands.guild_only
    async def _waivers(self, interaction: discord.Interaction, tier: str):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer()

        tier = tier.capitalize()
        players = await self.players(guild, status=Status.WAIVERS, tier_name=tier)

        tier_color = await utils.tier_color_by_name(guild, tier)
        embed = discord.Embed(
            title="Waiver List",
            description=f"Players on waivers in **{tier}**",
            color=tier_color,
        )

        if not players:
            embed.description = f"No players on waiver list for **{tier}**"
            await interaction.followup.send(embed=embed)
            return

        players.sort(key=lambda x: x.player.name, reverse=True)

        waiver_dates = []
        members = []
        for p in players:
            m = None
            if p.player.discord_id:
                m = guild.get_member(p.player.discord_id)
            pstr = m.mention if m else p.player.name
            members.append(pstr)
            if p.waiver_period_end_date:
                waiver_dates.append(str(p.waiver_period_end_date.date()))
            else:
                waiver_dates.append("Unknown")

        embed.add_field(name="Player", value="\n".join(members), inline=True)
        embed.add_field(name="End Date", value="\n".join(waiver_dates), inline=True)

        await interaction.followup.send(embed=embed)

    @app_commands.command(name="staff", description="Display RSC Committees and Staff")
    @app_commands.guild_only
    async def _staff_cmd(self, interaction: discord.Interaction):
        await utils.not_implemented(interaction)

    # Helper Functions

    async def build_player_card(self, guild: discord.Guild, player: LeaguePlayer, discord_id: int, avatar_url: str | None) -> PlayerCard:
        """The `/playerinfo` card for a league player whose status is set. The avatar stands in for a missing franchise logo."""
        colour = discord.Colour.blue()
        if player.tier and player.tier.name:
            colour = await utils.tier_color_by_name(guild, player.tier.name)

        franchise = player.team.franchise if player.team and player.team.franchise else None
        logo_url = await self.franchise_logo(guild, franchise.id) if franchise and franchise.id else None

        return PlayerCard(
            name=player.player.name,
            discord_id=discord_id,
            status=Status(player.status).full_name,
            colour=colour,
            tier=player.tier.name if player.tier else None,
            team=player.team.name if player.team else None,
            franchise=franchise.name if franchise else None,
            logo_url=logo_url or avatar_url,
            current_mmr=player.current_mmr,
            base_mmr=player.base_mmr,
        )

    async def _intent_to_play_flow(self, interaction: discord.Interaction, guild: discord.Guild, user: discord.Member):
        log.debug(f"{interaction.user} is declaring intent", guild=guild)

        # User prompts
        intent_view = IntentToPlayView(interaction)
        await intent_view.prompt()
        # A timed out view has already told the player
        if await intent_view.wait():
            return

        match intent_view.state:
            case IntentState.CANCELLED:
                await interaction.edit_original_response(
                    view=ResultView(
                        title="Intent Declaration Cancelled",
                        description=(
                            "You have cancelled declaring your intent to play for next season.\n\n"
                            "If this was an error, please run the command again."
                        ),
                        colour=discord.Colour.red(),
                    )
                )
                return
            case IntentState.FINISHED:
                log.debug("Intent view is in finished state.")
            case _:
                await interaction.edit_original_response(
                    view=ResultView(
                        title="Error",
                        description="Something went wrong declaring your intent to play. Please submit a modmail for assistance.",
                        colour=discord.Colour.red(),
                    )
                )
                return

        # Process intent if state is finished
        try:
            result = await self.declare_intent(
                guild=guild,
                member=user,
                returning=intent_view.result,
            )
            log.debug(f"Intent Result: {result}")
        except MemberBannedError as exc:
            await interaction.edit_original_response(
                view=ResultView(title="Intent to Play", description=exc.message, colour=discord.Colour.red())
            )
            return
        except ConflictError as exc:
            await interaction.edit_original_response(
                view=ResultView(
                    title="Intent to Play",
                    description=exc.message or "Conflict error.",
                    colour=discord.Colour.yellow(),
                )
            )
            return
        except RscException as exc:
            await interaction.edit_original_response(
                view=ResultView(
                    title="API Error",
                    description=exc.message or "An unexpected error occurred.",
                    colour=discord.Colour.red(),
                )
            )
            return

        await self._best_effort_sync_member(guild, user)

        if intent_view.result:
            desc = (
                "You have successfully declared your intent."
                " We are excited to have you back next season!\n\n"
                "If your situation changes before next season, please redeclare your intent."
            )
        else:
            desc = (
                "You have successfully declared your intent."
                " We are sorry to see you go and hope you return to the league soon!\n\n"
                "If you change your mind, please redeclare your intent."
            )

        await interaction.edit_original_response(
            view=ResultView(
                title="Intent to Play Declared",
                description=desc,
                colour=discord.Colour.green(),
            )
        )

    async def _best_effort_sync_member(self, guild: discord.Guild, user: discord.Member) -> None:
        """Bring one member's roles and nickname in line with the API. Logs a failure instead of raising."""
        try:
            lp = await self.effective_player(guild, user.id)
            tiers = await self.tiers(guild)
            gm_of = await self.franchises(guild, gm_discord_id=user.id)
            gm_franchise = gm_of[0] if gm_of else None

            if not lp and gm_franchise:
                return await update_nonplaying_gm_discord(guild=guild, player=user, franchise=gm_franchise, tiers=tiers)

            await update_league_player_discord(
                guild=guild,
                player=user,
                league_player=lp,
                tiers=tiers,
                franchise=gm_franchise,
                default_roles=await self._get_welcome_roles(guild),
                agm_franchise=await self.agm_franchise_of(guild, user.id),
            )
        except DiscordNameTooLong as exc:
            log.warning(f"Unable to update nickname for {user.id}: {exc}", guild=guild)
        except Exception:
            # The change that prompted the sync is already recorded, so a failed sync must not cost the caller its reply.
            log.exception(f"Unable to sync {user.id} with the API", guild=guild)

    async def league_player_from_member(self, guild: discord.Guild, member: Member) -> LeaguePlayer | None:
        """Return `LeaguePlayer` object for the guilds league from `Member`"""
        if not member.player_leagues:
            return None
        for lp in member.player_leagues:
            if lp.league.id == self.bot.api.league_id(guild.id):
                return lp
        return None

    async def elevated_positions(self, guild: discord.Guild, discord_id: int) -> frozenset[str]:
        """Staff positions held by a member in this guild's league.

        Cached for `ELEVATED_ROLE_TTL` seconds since this is called on every
        invocation of a permission gated command. Raises `RscException` on API
        failure so callers can decide how to handle it.
        """
        gcache = self._elevated_role_cache.setdefault(guild.id, {})

        cached = gcache.get(discord_id)
        if cached and cached[0] > time.monotonic():
            log.debug(f"Elevated role cache hit for {discord_id}: {sorted(cached[1])}", guild=guild)
            return cached[1]

        roles = await self.member_elevated_roles(guild, discord_id)

        # The API returns display labels ("Numbers"), not codes ("NUMS"), so
        # normalize before handing these to any check keyed off StaffPositions.
        found: set[str] = set()
        for r in roles:
            if not r.position:
                continue  # Arbiter and project_role rows carry no staff position
            parsed = StaffPositions.parse(r.position)
            if parsed is None:
                log.warning(f"Unrecognized elevated role position from API: {r.position!r}", guild=guild)
                continue
            found.add(parsed.value)
        positions = frozenset(found)

        log.debug(f"Fetched elevated roles for {discord_id}: {sorted(positions)}", guild=guild)
        gcache[discord_id] = (time.monotonic() + ELEVATED_ROLE_TTL, positions)
        return positions

    def invalidate_elevated_role_cache(self, guild: discord.Guild, discord_id: int | None = None) -> None:
        """Drop cached elevated positions after a mutation.

        Without this, a staff position grant or revocation leaves a stale
        permission answer for up to `ELEVATED_ROLE_TTL` seconds, and that
        failure is silent.

        AGM changes do not need it: AGMs are `FranchiseStaff` rows now and never
        enter this cache at all.
        """
        # Lazily initialized: a mixin used standalone has not run MemberMixIn.__init__.
        cache = getattr(self, "_elevated_role_cache", None)
        if cache is None:
            return

        if discord_id is None:
            cache.pop(guild.id, None)
            return

        gcache = cache.get(guild.id)
        if gcache:
            gcache.pop(discord_id, None)

    # API

    async def members(
        self,
        guild: discord.Guild,
        rsc_name: str | None = None,
        discord_username: str | None = None,
        discord_id: int | None = None,
        limit: int = 0,
        offset: int = 0,
    ) -> list[Member]:
        check_page_limit(limit, caller="members()")
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            members = await api.members_list(
                rsc_name=rsc_name,
                discord_username=discord_username,
                discord_id=discord_id,
                limit=limit,
                offset=offset,
            )
            return members.results

    async def paged_members(
        self,
        guild: discord.Guild,
        rsc_name: str | None = None,
        discord_username: str | None = None,
        discord_id: int | None = None,
        per_page: int = API_MAX_PAGE_SIZE,
    ) -> AsyncIterator[Member]:
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)

            async def fetch(limit: int, offset: int) -> PaginatedMemberList:
                return await api.members_list(
                    rsc_name=rsc_name,
                    discord_username=discord_username,
                    discord_id=discord_id,
                    limit=limit,
                    offset=offset,
                )

            async for member in iter_pages(fetch, per_page=per_page):
                yield member

    async def member_elevated_roles(
        self,
        guild: discord.Guild,
        discord_id: int,
        position: str | None = None,
    ) -> list[ElevatedRole]:
        """Elevated roles held by a member in this guild's league.

        Staff positions only. GMs and AGMs are `FranchiseStaff` now and never
        appear here: read them off `Franchise.gm` / `Franchise.agms` instead.

        Returns a bare list, not a paginated wrapper.
        """
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            return await api.members_elevated_roles_list(
                member_id=discord_id,
                league=self.bot.api.league_id(guild.id),
                position=position,
            )

    async def create_elevated_role(
        self,
        guild: discord.Guild,
        member: discord.Member | discord.User | int,
        executor: discord.Member | discord.User | int,
        position: StaffPositions,
    ) -> Member:
        """Attach a staff position to a member in this guild's league.

        `position` is required: the API no longer accepts a position-less grant,
        which is what GM/AGM rows used to be.
        """
        discord_id = member if isinstance(member, int) else member.id
        executor_id = executor if isinstance(executor, int) else executor.id

        data = ElevatedRoleInput(
            league=self.bot.api.league_id(guild.id),
            position=PositionEnum(position.value),
            executor=executor_id,
        )

        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            log.debug(f"Creating elevated role for {discord_id}: {data}", guild=guild)
            result = await api.members_elevated_roles_create(member_id=discord_id, elevated_role_input=data)

        self.invalidate_elevated_role_cache(guild, discord_id)
        return result

    async def delete_elevated_role(self, guild: discord.Guild, discord_id: int, role_id: int) -> None:
        """Delete one elevated role record.

        Both IDs are passed by keyword on purpose. The generated parameter order
        is `(id, member_id)`, which reads backwards and is easy to transpose.
        """
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            log.debug(f"Deleting elevated role {role_id} for {discord_id}", guild=guild)
            await api.members_elevated_roles_destroy(member_id=discord_id, id=role_id)

        self.invalidate_elevated_role_cache(guild, discord_id)

    async def league_elevated_roles(
        self,
        guild: discord.Guild,
        position: str | None = None,
        limit: int = 200,
    ) -> list[ElevatedRole]:
        """Every elevated role in this guild's league, in a single request.

        `member_elevated_roles` answers "what does this one person hold?". This
        answers "who holds this across the league?".

        Staff positions only. For AGMs in bulk, list franchises and read their
        `agms` field: see `FranchiseMixIn.franchises_agm_of`.
        """
        async with self.bot.api.client(guild.id) as client:
            api = ElevatedRolesApi(client)
            roles = await api.elevated_roles_list(
                league=self.bot.api.league_id(guild.id),
                position=position,
                limit=limit,
            )
            return roles.results or []

    async def signup(
        self,
        guild: discord.Guild,
        member: discord.Member,
        rsc_name: str,
        trackers: list[str],
        region_preference: RegionPreference,
        player_type: PlayerType,
        platform: Platform,
        referrer: Referrer,
        accepted_rules: bool = True,
        accepted_match_nights: bool = True,
        executor: discord.Member | None = None,
        override: bool = False,
    ) -> LeaguePlayer:
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            data = SignupDetailsRequest(
                league=self.bot.api.league_id(guild.id),
                rsc_name=rsc_name,
                tracker_links=trackers,
                new_or_returning=NewOrReturningEnum(player_type.value),
                platform=PlatformEnum(platform.value),
                referrer=ReferrerEnum(referrer.value),
                region_preference=RegionPreferenceEnum(region_preference.value),
                accepted_rules=accepted_rules,
                accepted_match_nights=accepted_match_nights,
                executor=executor.id if executor else None,
                admin_override=override,
            )
            log.debug(f"Signup Data: {data}")
            return await api.members_signup_create(member.id, data)

    async def create_member(
        self,
        guild: discord.Guild,
        member: discord.Member,
        rsc_name: str | None = None,
    ) -> Member:
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            data = CreateMemberInput(
                username=member.name,
                discord_id=member.id,
                rsc_name=rsc_name or member.display_name,
            )
            log.debug(f"Member Creation Data: {data}")
            return await api.members_create(data)

    async def delete_member(
        self,
        guild: discord.Guild,
        member: discord.Member,
    ):
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            await api.members_destroy(member.id)

    async def change_member_name(
        self,
        guild: discord.Guild,
        id: int,
        name: str,
        override: bool = False,
        executor: int | None = None,
    ) -> Member:
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            # `executor` is only sent when we know who ran the command. The
            # API defaults it to the authenticated caller (the bot's own key),
            # so passing an explicit null would discard that default rather
            # than fall back to it.
            data = PatchedMemberNameChangeRequest(
                name=name,
                admin_override=override,
                **({"executor": executor} if executor is not None else {}),
            )
            log.debug(f"NameChange Data. Name: {data.name} Override: {data.admin_override} Executor: {executor}")
            return await api.members_name_change_partial_update(id, data)

    async def player_stats(
        self,
        guild: discord.Guild,
        player: discord.Member,
        season: int | None = None,
        postseason: bool = False,
    ) -> PlayerSeasonStats:
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            # `members_postseason_stats_retrieve` is deprecated in favour of
            # the `stats_type` discriminator on the regular stats endpoint.
            stats_type = StatsTypeEnum.PST if postseason else StatsTypeEnum.REG
            return await api.members_stats_retrieve(
                player.id,
                self.bot.api.league_id(guild.id),
                season_number=season,
                stats_type=stats_type.value,
            )

    async def declare_intent(
        self,
        guild: discord.Guild,
        member: discord.Member | int,
        returning: bool,
        executor: discord.Member | None = None,
        admin_overrride: bool = False,
    ) -> LeaguePlayer | Deleted:
        """Record a member's intent. A 201 from the API carries their league player row, a 200 carries `Deleted`."""
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            data = IntentToPlayRequest(
                league=self.bot.api.league_id(guild.id),
                returning=returning,
                executor=executor.id if executor else None,
                admin_override=admin_overrride,
            )
            member_id = member.id if isinstance(member, discord.Member) else member
            log.debug(f"Intent Data ({member_id}): {data}")
            return await api.members_intent_to_play_create(member_id, data)

    async def permfa_signup(
        self,
        guild: discord.Guild,
        member: discord.Member,
        rsc_name: str,
        trackers: list[str],
        region_preference: RegionPreference,
        player_type: PlayerType,
        platform: Platform,
        referrer: Referrer,
        accepted_rules: bool = True,
        accepted_match_nights: bool = True,
        executor: discord.Member | None = None,
        override: bool = False,
    ) -> LeaguePlayer:
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            data = PermFASignupDetails(
                league=self.bot.api.league_id(guild.id),
                rsc_name=rsc_name,
                tracker_links=trackers,
                new_or_returning=NewOrReturningEnum(player_type.value),
                platform=PlatformEnum(platform.value),
                referrer=ReferrerEnum(referrer.value),
                region_preference=RegionPreferenceEnum(region_preference.value),
                accepted_rules=accepted_rules,
                accepted_match_nights=accepted_match_nights,
                executor=executor.id if executor else None,
                admin_override=override,
            )
            log.debug(f"PermFA Signup Data: {data}")
            return await api.members_permfa_signup_create(member.id, data)

    async def activity_check(
        self,
        guild: discord.Guild,
        player: discord.Member | int,
        returning_status: bool,
        executor: discord.Member | int | None = None,
        override: bool = False,
    ) -> ActivityCheck:
        """Submit an activity check for a player.

        `player` and `executor` accept a raw ID because a DM interaction yields
        a `discord.User`, not a `Member`. `executor` defaults to 0, the existing
        convention for a player submitting their own check.
        """
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            # Coerce on "is it already an int" rather than "is it a Member", so a
            # `discord.User` from a DM interaction resolves to its id too.
            executor_id = executor if isinstance(executor, int) else (executor.id if executor else 0)
            player_id = player if isinstance(player, int) else player.id
            data = ActivityRequest(
                league=self.bot.api.league_id(guild.id),
                returning_status=returning_status,
                executor=executor_id,
                admin_override=override,
            )
            log.debug(f"[{player_id}] Activity Check: {data}")
            return await api.members_activity_check_create(player_id, data)

    async def transfer_membership(self, guild: discord.Guild, old: int, new: discord.Member) -> Member:
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            data = MemberTransferRequest(new_account=new.id)
            log.debug(f"Transferring {old} membership to {new.id}", guild=guild)
            return await api.members_transfer_account_create(id=old, member_transfer_request=data)

    async def ban_member(
        self, guild: discord.Guild, discord_id: int, note: str, expires_at: datetime | None, executor: int
    ) -> MemberBanResult:
        """Ban a member from league play in every league. `expires_at` None is a permanent ban."""
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            data = MemberBanRequest(kind=BanKindEnum.LG, note=note, expires_at=expires_at, executor=executor)
            log.debug(f"Banning {discord_id}: {data}", guild=guild)
            return await api.members_ban_create(id=discord_id, member_ban_request=data)

    async def unban_member(self, guild: discord.Guild, discord_id: int, note: str | None, executor: int) -> MemberBan:
        """Lift a member's league ban. Their Banned league player rows stay Banned until they sign up again."""
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            data = MemberUnbanRequest(kind=BanKindEnum.LG, note=note or "", executor=executor)
            log.debug(f"Unbanning {discord_id}: {data}", guild=guild)
            return await api.members_unban_create(id=discord_id, member_unban_request=data)

    async def member_bans(self, guild: discord.Guild, discord_id: int) -> list[MemberBan]:
        """A member's league ban history, newest first."""
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            return await api.members_bans_list(id=discord_id, kind=BanKindEnum.LG.value)

    async def _active_league_ban(self, guild: discord.Guild, discord_id: int) -> MemberBan | None:
        """The member's active league ban, or None.

        Fails open, because the API refuses a banned member's sign-up or intent at submit anyway.
        """
        try:
            bans = await self.member_bans(guild, discord_id)
        except NotFoundError:
            return None
        except RscException as exc:
            log.warning(f"Ban lookup failed for {discord_id}: {exc}", guild=guild)
            return None
        return next((ban for ban in bans if ban.state == BanStateEnum.ACTIVE), None)

    async def name_history(self, guild: discord.Guild, member: discord.Member, offset: int = 0, limit: int = 25) -> list[NameChangeHistory]:
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            log.debug(f"Fetching name history for {member.id}", guild=guild)
            history = await api.members_name_changes_list(member.id, offset=offset, limit=limit)
            return history.results

    async def make_league_player(
        self,
        guild: discord.Guild,
        member: discord.Member,
        base_mmr: int,
        current_mmr: int,
        tier: int,
        status: Status,
        team_name: str | None = None,
        contract_length: int | None = None,
    ) -> LeaguePlayer:
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            data = LeaguePlayerSignup(
                league=self.bot.api.league_id(guild.id),
                base_mmr=base_mmr,
                current_mmr=current_mmr,
                tier=tier,
                status=LeaguePlayerStatusEnum(status.value),
                team_name=team_name,
                contract_length=contract_length,
            )
            log.debug(
                f"Converting {member.display_name} ({member.id}) to league player.",
                guild=guild,
            )
            return await api.members_make_player_create(id=member.id, league_player_signup=data)

    async def drop_player_from_league(
        self,
        guild: discord.Guild,
        member: discord.Member,
    ) -> Member:
        async with self.bot.api.client(guild.id) as client:
            api = MembersApi(client)
            data = MemberLeagueDropRequest(
                league=self.bot.api.league_id(guild.id),
            )
            log.debug(
                f"Droppping {member.display_name} ({member.id}) from league {data}",
                guild=guild,
            )
            return await api.members_member_league_drop_create(id=member.id, member_league_drop_request=data)
