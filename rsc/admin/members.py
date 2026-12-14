import logging
from datetime import UTC, datetime

import discord
from discord import app_commands
from discord.app_commands import Transform
from discord.ui import Container, Separator, TextDisplay
from rscapi.models.league_player import LeaguePlayer
from rscapi.models.member_ban import MemberBan
from rscapi.models.name_change_history import NameChangeHistory
from rscapi.models.player_transaction_updates import PlayerTransactionUpdates
from rscapi.models.simple_member import SimpleMember
from rscapi.models.transaction_response import TransactionResponse

from rsc.admin import AdminGroup, AdminMixIn
from rsc.embeds import (
    ApiExceptionErrorEmbed,
    BlueEmbed,
    ErrorEmbed,
    ExceptionErrorEmbed,
    SuccessEmbed,
    WarningEmbed,
    YellowEmbed,
    GreenEmbed,
    OrangeEmbed,
)
from rsc.enums import ACTIVE_STATUSES, Platform, PlayerType, Referrer, RegionPreference, StaffPositions, Status
from rsc.exceptions import (
    DiscordNameTooLong,
    LeagueNotConfigured,
    MalformedTransactionResponse,
    RscException,
    SignupsClosedError,
    TrackerLinkConflictError,
)
from rsc.logs import GuildLogAdapter
from rsc.teams import TeamMixIn
from rsc.tiers import TierMixIn
from rsc.trackers.views import send_tracker_conflict
from rsc.transactions.roles import claim_devleague_role, update_league_player_discord
from rsc.transformers import DateTransformer, StatusTransformer
from rsc.utils import utils
from rsc.utils.pagify import Pagify
from rsc.views import ConfirmLayoutView, ResultView, send_view

logger = logging.getLogger("rsc.admin.members")
log = GuildLogAdapter(logger)

# Cache misses are confirmed over HTTP one at a time. The cap keeps a badly stale
# cache from turning the report into hundreds of serialized requests.
NOTINSERVER_VERIFY_LIMIT = 100
NOTINSERVER_PROGRESS_INTERVAL = 100

# A message's text displays share one 4000 character budget, so the history shows
# the newest bans only and trims long notes.
BANS_SHOWN = 5
BAN_NOTE_LIMIT = 400


def _ban_end(expires_at: datetime | None) -> str:
    return discord.utils.format_dt(expires_at, "D") if expires_at else "Permanent"


def _who(member: SimpleMember | None) -> str:
    if member and member.discord_id:
        return f"<@{member.discord_id}>"
    return (member.rsc_name if member else None) or "Unknown"


def _trimmed(note: str) -> str:
    return note if len(note) <= BAN_NOTE_LIMIT else f"{note[: BAN_NOTE_LIMIT - 3]}..."


def _release_update(release: TransactionResponse, discord_id: int) -> PlayerTransactionUpdates | None:
    return next((u for u in release.player_updates or [] if u.player.player.discord_id == discord_id), None)


def _release_tokens(release: TransactionResponse, update: PlayerTransactionUpdates | None) -> str:
    """A ban's roster release as dot-separated tokens, e.g. "RSC 3v3 · Gold · Team Name · Franchise Name"."""
    team = update.old_team if update else None
    tokens = [
        update.player.league.name if update else None,
        team.tier if team else None,
        team.name if team else None,
        release.first_franchise.name if release.first_franchise else None,
    ]
    return discord.utils.escape_markdown(" · ".join(t for t in tokens if t) or "Unknown team")


def _released_team(update: PlayerTransactionUpdates | None) -> str:
    name = update.old_team.name if update and update.old_team else None
    return discord.utils.escape_markdown(name or "Unknown team")


def _api_failure(title: str, exc: RscException) -> ResultView:
    return ResultView(title=title, description=exc.message or str(exc), colour=discord.Colour.red())


def _ban_entry(ban: MemberBan) -> str:
    state = ban.state.value.capitalize() if ban.state else "Unknown"
    banned_at = discord.utils.format_dt(ban.banned_at, "D") if ban.banned_at else "an unknown date"
    lines = [
        f"**{state}** · banned {banned_at} by {_who(ban.banned_by)}",
        f"**Ends:** {_ban_end(ban.expires_at)}",
        f"**Note:** {_trimmed(ban.note or 'None')}",
    ]
    if ban.lifted_at:
        lines.append(f"**Lifted:** {discord.utils.format_dt(ban.lifted_at, 'D')} by {_who(ban.lifted_by)}")
        if ban.lift_note:
            lines.append(f"**Lift Note:** {_trimmed(ban.lift_note)}")
    return "\n".join(lines)


def _ban_history_view(player: discord.User, bans: list[MemberBan]) -> discord.ui.LayoutView:
    """Ban history, newest first as the API sends it."""
    items: list[TextDisplay | Separator] = [TextDisplay("## Ban History"), TextDisplay(player.mention)]
    for ban in bans[:BANS_SHOWN]:
        items += [Separator(spacing=discord.SeparatorSpacing.small), TextDisplay(_ban_entry(ban))]
    if len(bans) > BANS_SHOWN:
        items.append(TextDisplay(f"-# {len(bans) - BANS_SHOWN} older ban(s) not shown."))
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(Container(*items, accent_colour=discord.Colour.blue()))
    return view


class AdminMembersMixIn(AdminMixIn):
    def __init__(self):
        log.debug("Initializing AdminMixIn:Members")

        super().__init__()

    _members = AdminGroup(
        name="members",
        description="League members",
        parent=AdminMixIn._admin,
        guild_only=True,
        default_permissions=discord.Permissions(administrator=True),
    )

    @_members.command(name="namehistory", description="Get an RSC discord member's API name history")
    @app_commands.describe(
        member="RSC discord member",
    )
    async def _member_namehistory_cmd(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
    ):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=False)

        try:
            history = await self.name_history(guild, member)
        except RscException as exc:
            await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=False)
            return

        log.debug(f"History: {history}")
        embed = BlueEmbed(title="Name History")

        if not history:
            embed.description = f"{member.mention} does not have any past name changes in the API."
            return await interaction.followup.send(embed=embed)
        else:
            embed.description = f"Member: {member.mention}"

        # Undated entries sort last
        history.sort(key=lambda x: x.date_changed.timestamp() if x.date_changed else 0, reverse=True)
        log.debug(f"Post sort: {history}")

        def executor_name(h: NameChangeHistory) -> str:
            # Always the discord ID, never the RSC name. A name is not a stable
            # identity -- it can itself be changed -- so an audit column keyed on
            # it could attribute a change to the wrong person.
            if not h.executor or not h.executor.discord_id:
                return "None"
            return f"<@!{h.executor.discord_id}>"

        # `old_name` is Optional in the API model, so a null would blow up the
        # join. Same for `new_name`, which is nullable by design.
        embed.add_field(name="Old Name", value="\n".join([h.old_name or "None" for h in history]), inline=True)
        embed.add_field(name="New Name", value="\n".join([h.new_name or "None" for h in history]), inline=True)
        embed.add_field(
            name="Date",
            value="\n".join([(h.date_changed.strftime("%-m-%d-%y") if h.date_changed else "None") for h in history]),
            inline=True,
        )
        embed.add_field(name="Changed By", value="\n".join([executor_name(h) for h in history]), inline=False)
        await interaction.followup.send(embed=embed)

    @_members.command(name="elevatedroles", description="Display API elevated roles for a member")
    @app_commands.describe(member="RSC discord member")
    async def _member_elevated_roles_cmd(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
    ):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=False)

        # Deliberately calls the API directly instead of `elevated_positions()` so
        # the output is never served from the permission check's TTL cache.
        try:
            roles = await self.member_elevated_roles(guild, member.id)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=False)

        log.debug(f"Elevated roles for {member.id}: {roles}", guild=guild)

        embed = BlueEmbed(title="Elevated Roles")

        if not roles:
            embed.description = f"{member.mention} has no elevated roles in this league."
            return await interaction.followup.send(embed=embed)

        league = roles[0].league.name if roles[0].league else "Unknown"
        embed.description = f"API elevated roles for {member.mention} in **{league}**"

        for r in roles:
            # The API returns display labels, not codes. Fall back to the raw
            # value if it ever sends a position we do not know yet.
            parsed = StaffPositions.parse(r.position)
            if parsed:
                name = parsed.full_name
            elif r.position:
                name = f"{r.position} (unrecognized)"
            else:
                name = "Unknown"

            details = [
                f"- **Role ID:** {r.id}",
                # Show the code too, since that is what permission checks match on
                f"- **Position:** {r.position or 'None'} (`{parsed.value if parsed else '?'}`)",
                f"- **Arbiter:** {'Yes' if r.arbiter else 'No'}",
                f"- **Project Role:** {r.project_role or 'None'}",
            ]
            embed.add_field(name=name, value="\n".join(details), inline=True)

        embed.set_footer(text="Fetched live from the API. Not served from the permission cache.")
        await interaction.followup.send(embed=embed)

    @_members.command(name="changename", description="Change RSC name for a member")
    @app_commands.describe(
        member="RSC discord member",
        name="New player name",
        tracker="Tracker link to add to the user",
        override="Admin override",
    )
    async def _member_changename(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        name: str,
        tracker: str | None = None,
        override: bool = False,
    ):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=False)

        try:
            if tracker:
                await self.add_tracker(guild, member, tracker)
            await self.change_member_name(guild, id=member.id, name=name, override=override, executor=interaction.user.id)
        except TrackerLinkConflictError as exc:
            await send_tracker_conflict(
                interaction, self.bot.api, exc, outcome=f"Not added to <@{member.id}>, and their name was not changed."
            )
            return
        except RscException as exc:
            await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=False)
            return

        # Sync roles and nickname in discord
        try:
            plist = await self.players(guild, discord_id=member.id, limit=1)
            tier_list = await self.tiers(guild)
            # GMs are FranchiseStaff now, so the rename response no longer says
            # whether this member is one. Ask the franchise endpoint once and
            # reuse the answer for both the unsigned GM path and the role rename.
            gm_of = await self.franchises(guild, gm_discord_id=member.id)
            # A rename must not cost a non-playing AGM their franchise prefix.
            agm_franchise = await self.agm_franchise_of(guild, member.id)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=False)

        # The franchise role name carries the GM's RSC name, which the API already
        # changed. Rename the role first so the sync below finds it under the new name.
        if gm_of:
            frole = await utils.franchise_role_from_disord_member(member)
            if not frole:
                return await interaction.followup.send(
                    embed=ErrorEmbed(
                        description=(
                            f"Name change was successful but could not find {member.mention} franchise role. "
                            "Unable to update GM name in role, Please open a modmail ticket."
                        )
                    )
                )

            fsplit = frole.name.split("(", maxsplit=1)
            if len(fsplit) != 2:
                return await interaction.followup.send(
                    embed=ErrorEmbed(description=f"Error updating franchise role {frole.mention}. Unable to parse name and GM.")
                )

            log.debug("Updating Franchise Role")
            fname = fsplit[0].strip()
            await frole.edit(name=f"{fname} ({name})")

        try:
            if not plist:
                # Not a league player. Only update the name, leave roles/prefix alone.
                log.debug(f"{member.id} is not a league player. Only updating nickname.")
                await utils.update_discord_name(member=member, name=name, prefix=await utils.get_prefix(member))
            else:
                lplayer = plist.pop(0)
                if lplayer.status == Status.UNSIGNED_GM:
                    # Need to pull franchise information for unsigned GMs
                    # Data not available in `LeaguePlayer`
                    flist = list(gm_of)
                    if len(flist) != 1:
                        return await interaction.followup.send(
                            embed=ErrorEmbed(
                                description=(
                                    "Name change was successful but unable to find a single franchise for un-signed GM in API. "
                                    "Discord roles and nickname were not updated."
                                )
                            )
                        )
                    await update_league_player_discord(
                        guild=guild,
                        player=member,
                        league_player=lplayer,
                        tiers=tier_list,
                        franchise=flist.pop(0),
                        agm_franchise=agm_franchise,
                    )
                else:
                    await update_league_player_discord(
                        guild=guild, player=member, league_player=lplayer, tiers=tier_list, agm_franchise=agm_franchise
                    )
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=False)
        except (ValueError, AttributeError) as exc:
            return await interaction.followup.send(embed=ExceptionErrorEmbed(exc_message=str(exc)))
        except discord.Forbidden as exc:
            await interaction.followup.send(content=f"Unable to update nickname {member.mention}: {exc}")

        await interaction.followup.send(embed=SuccessEmbed(description=f"Player RSC name has been updated to {member.mention}"))

    @_members.command(name="transfer", description="Transfer membership to a new Discord account")
    @app_commands.describe(
        old="Old Discord ID",
        new="New Discord Member",
    )
    async def _member_transfer(
        self,
        interaction: discord.Interaction,
        old: str,
        new: discord.Member,
    ):
        guild = interaction.guild
        if not guild:
            return

        # App commands have issues with discord ID as ints being invalid.
        # Use a string and convert it
        try:
            old_discord_id = int(old.strip())
            log.debug(f"Looking up league player discord ID: {old_discord_id}")
        except ValueError:
            return await interaction.response.send_message(embed=ErrorEmbed(description="Old Discord ID must be a number"))

        await interaction.response.defer()
        # Transfer membership to new account
        try:
            await self.transfer_membership(
                guild=guild,
                old=old_discord_id,
                new=new,
            )
        except RscException as exc:
            await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)
            return

        await interaction.followup.send(
            embed=SuccessEmbed(description=f"Transferred membership of {old} to {new.mention}"),
        )

    @_members.command(name="ban", description="Ban a member from signing up to RSC")
    @app_commands.describe(
        player="Discord user to ban",
        note="Why, for staff only",
        expires='End date, e.g. "2027-01-05". Blank is permanent',
    )
    async def _member_ban_cmd(
        self,
        interaction: discord.Interaction,
        player: discord.User,
        note: str,
        expires: Transform[datetime, DateTransformer] | None = None,
    ):
        guild = interaction.guild
        if not guild:
            return

        if expires and expires.tzinfo is None:
            expires = expires.replace(tzinfo=await self.timezone(guild))
        if expires and expires <= datetime.now(UTC):
            return await send_view(
                interaction,
                ResultView(
                    title="Ban Not Saved",
                    description="The end date must be in the future.",
                    colour=discord.Colour.red(),
                ),
            )

        view = ConfirmLayoutView(
            interaction,
            title="Ban Member",
            description=(
                f"Ban {player.mention} from signing up to RSC in every league?\n\n"
                f"**Ends:** {_ban_end(expires)}\n**Note:** {note}\n\n"
                "All their current and upcoming league player rows become Banned, and any team they are on releases them. "
                "Releases in this league are announced in this server's transactions channel like a cut. "
                "An unban restores neither their statuses nor their roster spot."
            ),
            confirm_label="Ban",
            confirm_style=discord.ButtonStyle.danger,
            working_title="Banning",
            working_description="Saving the ban...",
        )
        await view.prompt()
        await view.wait()
        if not view.result:
            return

        try:
            result = await self.ban_member(guild, player.id, note=note, expires_at=expires, executor=interaction.user.id)
        except RscException as exc:
            return await interaction.edit_original_response(view=_api_failure("Ban Failed", exc))

        released: list[str] = []
        failed: list[str] = []
        league_id = self.bot.api.find_league_id(guild.id)
        for release in result.transactions:
            update = _release_update(release, player.id)
            released.append(f"- {_release_tokens(release, update)}")
            # Each league has its own server, so another league's release is not ours to post.
            if not update or update.player.league.id != league_id:
                continue
            # The ban is already saved, so one release that cannot be announced must not stop the rest.
            try:
                card = await self.build_transaction_card(guild, release, player_in=player)
                await self.announce_transaction(guild, card)
            except (MalformedTransactionResponse, ValueError, discord.HTTPException) as exc:
                log.warning(f"Unable to announce ban release {release.id} for {player.id}: {exc}", guild=guild)
                failed.append(f"Announcement failed for {_released_team(update)}: {exc}")

        if member := guild.get_member(player.id):
            await self._best_effort_sync_member(guild, member)

        lines = [
            f"{player.mention} is banned from signing up to RSC.",
            f"**Ends:** {_ban_end(result.ban.expires_at)}",
            f"**Note:** {result.ban.note or note}",
        ]
        if released:
            lines += ["\n**Released**", *released]
        if failed:
            lines += ["", *failed]
        await interaction.edit_original_response(
            view=ResultView(title="Member Banned", description="\n".join(lines), colour=discord.Colour.green())
        )

    @_members.command(name="unban", description="Lift a member's sign-up ban")
    @app_commands.describe(player="Discord user to unban", note="Why, for staff only")
    async def _member_unban_cmd(self, interaction: discord.Interaction, player: discord.User, note: str | None = None):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=True)
        try:
            await self.unban_member(guild, player.id, note=note, executor=interaction.user.id)
        except RscException as exc:
            return await send_view(interaction, _api_failure("Unban Failed", exc))

        if member := guild.get_member(player.id):
            await self._best_effort_sync_member(guild, member)

        await send_view(
            interaction,
            ResultView(
                title="Member Unbanned",
                description=f"{player.mention} is no longer banned and can sign up again.",
                colour=discord.Colour.green(),
            ),
        )

    @_members.command(name="bans", description="Show a member's ban history")
    @app_commands.describe(player="Discord user")
    async def _member_bans_cmd(self, interaction: discord.Interaction, player: discord.User):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=True)
        try:
            bans = await self.member_bans(guild, player.id)
        except RscException as exc:
            return await send_view(interaction, _api_failure("Ban History", exc))

        if not bans:
            return await send_view(
                interaction,
                ResultView(title="Ban History", description=f"{player.mention} has never been banned.", colour=discord.Colour.blue()),
            )
        await send_view(interaction, _ban_history_view(player, bans))

    @_members.command(name="patch", description="Patch a league player in the API")
    @app_commands.describe(
        player="Discord member to patch",
        status="Player status",
        tier="Tier name",
        team="Team name",
        base_mmr="Base MMR",
        current_mmr="Current MMR",
        contract_length="Contract Length",
        waiver_period='Waiver start date (Example: "2025-01-25")',
    )
    @app_commands.autocomplete(tier=TierMixIn.tier_autocomplete, team=TeamMixIn.teams_autocomplete)
    async def _member_patch_cmd(
        self,
        interaction: discord.Interaction,
        player: discord.Member,
        status: Transform[Status, StatusTransformer] | None = None,
        tier: str | None = None,
        team: str | None = None,
        base_mmr: int | None = None,
        current_mmr: int | None = None,
        contract_length: app_commands.Range[int, 0, 2] | None = None,
        waiver_period: Transform[datetime, DateTransformer] | None = None,
    ):
        guild = interaction.guild
        if not (guild and isinstance(interaction.user, discord.Member)):
            return
        await interaction.response.defer()

        # Get Tier ID
        tid = None
        tier_list = []
        try:
            plist = await self.players(guild, discord_id=player.id, limit=1)
            tier_list = await self.tiers(guild)
            if tier:
                tid = await self.tier_id_by_name(guild, tier=tier)
                log.debug(f"Tier ID: {tid}")
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)
        except ValueError as exc:
            return await interaction.followup.send(embed=ExceptionErrorEmbed(exc_message=str(exc)))

        if not plist:
            return await interaction.followup.send(
                embed=ErrorEmbed(description="League player does not exist. Please create the player first.")
            )

        lplayer = plist.pop(0)
        if not lplayer.id:
            return await interaction.followup.send(embed=ErrorEmbed(description="LeaguePlayer object has no ID"))

        # Patch Player
        try:
            log.debug(f"Updating League Player ID: {lplayer.id}")
            result = await self.update_league_player(
                guild=guild,
                player_id=lplayer.id,
                current_mmr=current_mmr,
                base_mmr=base_mmr,
                tier=tid,
                status=status,
                contract_length=contract_length,
                team=team,
                executor=interaction.user,
                waiver_period=waiver_period,
            )
            # Get updated league player object
            plist = await self.players(guild, discord_id=player.id, limit=1)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)
        except ValueError as exc:
            return await interaction.followup.send(embed=ExceptionErrorEmbed(exc_message=str(exc)))

        if not plist:
            return await interaction.followup.send(embed=ErrorEmbed(description="Player was updated but league player does not exist."))

        # Update discord roles, etc
        try:
            log.debug("Updating player in discord")
            lplayer = plist.pop(0)
            agm_franchise = await self.agm_franchise_of(guild, player.id)
            if lplayer.status == Status.UNSIGNED_GM:
                # Need to pull franchise information for unsigned GMs
                # Data not available in `LeaguePlayer`
                flist = await self.franchises(guild, gm_discord_id=lplayer.player.discord_id)
                if not flist:
                    return await interaction.followup.send(
                        embed=ErrorEmbed(description="Unable to find franchise for un-signed GM in API.")
                    )
                elif len(flist) > 1:
                    return await interaction.followup.send(
                        embed=ErrorEmbed(description="Multiple franchises found for un-signed GM in API.")
                    )
                franchise = flist.pop(0)
                await update_league_player_discord(
                    guild=guild,
                    player=player,
                    league_player=lplayer,
                    tiers=tier_list,
                    franchise=franchise,
                    agm_franchise=agm_franchise,
                )
            else:
                await update_league_player_discord(
                    guild=guild, player=player, league_player=lplayer, tiers=tier_list, agm_franchise=agm_franchise
                )
        except (ValueError, AttributeError) as exc:
            return await interaction.followup.send(embed=ExceptionErrorEmbed(exc_message=str(exc)))
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)

        # Craft embed
        embed = BlueEmbed(title="League Player Updated")
        if tier:
            tcolor = await utils.tier_color_by_name(guild, name=tier)
            embed.colour = tcolor

        # Format player status
        pstatus = "Error"
        if result.status:
            pstatus = Status(result.status).full_name

        team_name = "None"
        if result.team and result.team.name:
            team_name = result.team.name

        tier = "None"
        if result.tier and result.tier.name and result.tier.id:
            tier = f"{result.tier.name} ({result.tier.id})"

        embed.add_field(name="Player", value=player.mention, inline=True)
        embed.add_field(name="Status", value=pstatus, inline=True)
        embed.add_field(name="", value="", inline=False)  # Line Break
        embed.add_field(name="Team", value=team_name, inline=True)
        embed.add_field(name="Tier", value=tier, inline=True)
        embed.add_field(name="", value="", inline=False)  # Line Break
        embed.add_field(name="Base MMR", value=str(result.base_mmr), inline=True)
        embed.add_field(name="Current MMR", value=str(result.current_mmr), inline=True)
        embed.add_field(name="", value="", inline=False)  # Line Break
        embed.add_field(name="Contract Length", value=str(result.contract_length), inline=True)

        await interaction.followup.send(embed=embed)

    @_members.command(name="create", description="Create an RSC member in the API")
    @app_commands.describe(
        member="Discord member being added",
        rsc_name="RSC player name (Default: display name)",
    )
    async def _member_create(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        rsc_name: str | None = None,
    ):
        if not interaction.guild:
            return

        try:
            await self.create_member(
                interaction.guild,
                member=member,
                rsc_name=rsc_name or member.display_name,
            )
        except RscException as exc:
            await interaction.response.send_message(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)
            return

        # Change nickname if specified
        if rsc_name:
            await member.edit(nick=rsc_name)

        await interaction.response.send_message(
            embed=SuccessEmbed(description=f"{member.mention} has been created in the RSC API."),
            ephemeral=True,
        )

    @_members.command(name="delete", description="Delete an RSC member in the API")
    @app_commands.describe(member="RSC discord member")
    async def _member_delete(self, interaction: discord.Interaction, member: discord.Member):
        if not interaction.guild:
            return

        try:
            await self.delete_member(interaction.guild, member=member)
        except RscException as exc:
            await interaction.response.send_message(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)
            return
        await interaction.response.send_message(
            embed=SuccessEmbed(description=f"{member.mention} has been deleted from the RSC API."),
            ephemeral=True,
        )

    @_members.command(name="list", description="Fetch a list of members based on specified criteria.")
    @app_commands.describe(
        rsc_name="RSC in-game player name (Do not include prefix)",
        discord_username="Player discord username",
        discord_id="Player discord ID",
        limit="Results to return (Default: 10, Max: 64)",
        offset="Result to start from (Default: 0)",
    )
    async def _member_list(
        self,
        interaction: discord.Interaction,
        rsc_name: str | None = None,
        discord_username: str | None = None,
        discord_id: str | None = None,
        limit: app_commands.Range[int, 1, 64] = 10,
        offset: app_commands.Range[int, 0, 64] = 0,
    ):
        guild = interaction.guild
        if not guild:
            return

        if not (rsc_name or discord_username or discord_id):
            await interaction.response.send_message("You must specify at least one search option.", ephemeral=True)
            return

        discord_id_int = None
        if discord_id:
            try:
                discord_id_int = int(discord_id)
            except ValueError:
                await interaction.response.send_message("Discord ID must be an integer.", ephemeral=True)
                return

        await interaction.response.defer(ephemeral=True)
        ml = await self.members(
            guild,
            rsc_name=rsc_name,
            discord_username=discord_username,
            discord_id=discord_id_int,
            limit=limit,
            offset=offset,
        )

        league_id = self.bot.api.league_id(guild.id)
        m_fmt = []
        for m in ml:
            player = None
            if m.discord_id:
                p_member = guild.get_member(m.discord_id)
                if p_member:
                    player = p_member.mention
            else:
                player = m.rsc_name

            league = None
            if m.player_leagues:
                league = next((i for i in m.player_leagues if i.league.id == league_id), None)

            status = "Spectator"
            if league and league.status:
                status = Status(league.status).full_name

            m_fmt.append(
                (
                    player,
                    m.discord_id,
                    status,
                )
            )

        embed = BlueEmbed(
            title="RSC Member Results",
            description="The following members matched the specified criteria",
        )
        embed.add_field(name="Member", value="\n".join([str(x[0]) for x in m_fmt]), inline=True)
        embed.add_field(name="ID", value="\n".join([str(x[1]) for x in m_fmt]), inline=True)
        embed.add_field(name="Status", value="\n".join([x[2] for x in m_fmt]), inline=True)

        if embed.exceeds_limits():
            await interaction.followup.send(content="Result exceeds discord character limits. Please refine your search.")
            return

        await interaction.followup.send(embed=embed, ephemeral=True)

    @_members.command(name="signup", description="Sign a player up for the latest RSC season")
    @app_commands.describe(
        player_type="New or Former Player",
        member="Discord member being added",
        rsc_name="RSC player name (Default: display name)",
        tracker="Rocket league tracker link",
        platform="Preferred platform",
        override="Admin override",
    )
    async def _admin_member_signup_cmd(
        self,
        interaction: discord.Interaction,
        player_type: PlayerType,
        member: discord.Member,
        rsc_name: str | None = None,
        tracker: str | None = None,
        platform: Platform = Platform.STEAM,
        override: bool = False,
    ):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return

        await interaction.response.defer()
        trackers = [tracker] if tracker else []

        try:
            lplayer = await self.signup(
                interaction.guild,
                member=member,
                rsc_name=rsc_name or member.display_name,
                trackers=trackers,
                player_type=player_type,
                platform=platform,
                region_preference=RegionPreference.EAST,
                referrer=Referrer.OTHER,
                executor=interaction.user,
                override=override,
            )
        except TrackerLinkConflictError as exc:
            await send_tracker_conflict(interaction, self.bot.api, exc, outcome=f"<@{member.id}> was not signed up.", ephemeral=True)
            return
        except RscException as exc:
            await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)
            return

        add_devleague_role = await claim_devleague_role(self.store, interaction.guild.id, member.id, lplayer)
        log.debug(f"Add Dev League Role: {add_devleague_role}")

        # Sync roles and name in discord.
        #
        # A fresh signup lands as DE or PermFA, neither of which an AGM can hold,
        # so there is no franchise staff record to preserve here.
        # The sign up is already recorded in the API, so a nickname that cannot
        # fit is reported to the executor rather than failing the command.
        try:
            await update_league_player_discord(
                guild=interaction.guild,
                player=member,
                league_player=lplayer,
                devleague=add_devleague_role,
                agm_franchise=None,
            )
        except DiscordNameTooLong as exc:
            log.warning(f"Unable to update nickname for {member.id}: {exc}", guild=interaction.guild)
            return await interaction.followup.send(
                embed=WarningEmbed(
                    title="Nickname Too Long",
                    description=(
                        f"{member.mention} has been signed up for the latest season of RSC but their nickname "
                        f"was not updated. `{exc.nickname}` is {len(exc.nickname)} characters and discord allows "
                        f"{utils.NICKNAME_MAX_LENGTH}."
                    ),
                ),
                ephemeral=True,
            )

        await interaction.followup.send(
            embed=SuccessEmbed(description=f"{member.mention} has been signed up for the latest season of RSC.")
        )

    @_members.command(name="signupstatus", description="Find the signup status for a member")
    @app_commands.describe(
        member="Discord member to check",
        season="Season to check (Default: next season)",
    )
    async def _admin_member_signupstatus_cmd(self, interaction: discord.Interaction, member: discord.Member, season: int | None = None):
        guild = interaction.guild
        if not guild:
            return

        if not isinstance(interaction.user, discord.Member):
            return

        player = member

        await interaction.response.defer(ephemeral=False)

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
                    title="Signup Status",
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
                    title=f"{player.display_name} Sign-up Status",
                    description=f"{player.mention} is currently **not** signed up for the league.",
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

            intent_list = await self.player_intents(guild, season_id=next_season.id, player=member)

            if not intent_list:
                return await interaction.followup.send(
                    embed=OrangeEmbed(
                        title=f"{player.display_name} Sign-up Not Found",
                        description=f"{player.mention} is not currently a league player or sign-up information was found.",
                    )
                )

            intent = intent_list.pop(0)

            embed = BlueEmbed(title=f"{player.display_name} Sign-up Status")
            if intent.returning:
                embed.description = f"{player.mention} is **returning** to the league next season"
            elif not intent.missing:
                embed.description = f"{player.mention} is **not returning** to the league next season"
            else:
                embed.description = f"{player.mention} has **not submitted** their intent status for next season"
                embed.colour = discord.Color.yellow()

            return await interaction.followup.send(embed=embed)

        if lp.status != Status.DRAFT_ELIGIBLE:
            return await interaction.followup.send(
                embed=YellowEmbed(
                    title=f"{player.display_name} Sign-up Status",
                    description=f"{player.mention} is currently **not** signed up for the league.",
                )
            )

        await interaction.followup.send(
            embed=GreenEmbed(
                title=f"{player.display_name} Sign-up Status",
                description=f"{player.mention} is **signed up** for the next season of RSC.",
            )
        )

    @_members.command(
        name="notinserver",
        description="Report this season's league players who left the server",
    )
    @app_commands.describe(
        status="Only check this status. Default: all except Former, Banned and Dropped",
    )
    async def _admin_member_notinserver_cmd(
        self, interaction: discord.Interaction, status: Transform[Status, StatusTransformer] | None = None
    ):
        guild = interaction.guild
        if not guild:
            return

        if not await utils.safe_defer(interaction, ephemeral=True):
            return

        try:
            season = await self.current_season(guild)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)

        if not (season and season.id):
            return await interaction.followup.send(
                embed=ErrorEmbed(description="Unable to determine the current season from the API."),
                ephemeral=True,
            )

        # Every miss below is read straight out of the member cache. On a cold cache
        # that reads as "the entire league left the server", which is exactly the
        # report an admin would act on. Refuse to guess.
        if not await self._ensure_chunked(guild):
            return await interaction.followup.send(
                embed=ErrorEmbed(
                    description=(
                        "Unable to load the full member list from discord, so the results would not be trustworthy. "
                        "Please try again in a moment."
                    )
                ),
                ephemeral=True,
            )

        wanted = frozenset({status}) if status else ACTIVE_STATUSES

        missing: list[LeaguePlayer] = []
        no_discord_id: list[LeaguePlayer] = []
        unverified: list[LeaguePlayer] = []
        checked = 0
        verified = 0
        overflow = 0

        try:
            total = await self.total_players(guild, season=season.id)

            # No status filter on the query itself. `paged_players` only accepts one
            # status per call, so filtering server side would mean one full sweep per
            # status. Every row carries its own status, so one sweep filtered locally
            # is the same answer for a fraction of the requests.
            async for lp in self.paged_players(guild=guild, season=season.id):
                checked += 1
                if lp.status is None or Status(lp.status) not in wanted:
                    continue

                if (checked % NOTINSERVER_PROGRESS_INTERVAL) == 0:
                    await interaction.edit_original_response(
                        embed=YellowEmbed(
                            title="Checking League Players",
                            description=f"Checked {checked}/{total} players. {len(missing)} not in server so far...",
                        )
                    )

                if not lp.player.discord_id:
                    no_discord_id.append(lp)
                    continue

                if guild.get_member(lp.player.discord_id):
                    continue

                # A chunked cache should not miss, but a member who joined mid-sweep
                # or a partial chunk still can. Confirm every miss over HTTP rather
                # than reporting someone as gone on the strength of a cache read.
                if verified >= NOTINSERVER_VERIFY_LIMIT:
                    overflow += 1
                    unverified.append(lp)
                    continue

                verified += 1
                try:
                    await guild.fetch_member(lp.player.discord_id)
                except discord.NotFound:
                    log.debug(f"Player {lp.player.name} ({lp.player.discord_id}) is not in the server", guild=guild)
                    missing.append(lp)
                except discord.HTTPException as exc:
                    log.warning(f"Unable to fetch member {lp.player.discord_id}: {exc}", guild=guild)
                    unverified.append(lp)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)

        if overflow:
            log.warning(
                f"Hit the member verification limit ({NOTINSERVER_VERIFY_LIMIT}). {overflow} player(s) reported as unverified.",
                guild=guild,
            )

        await self._send_notinserver_report(
            interaction,
            season_number=season.number,
            status=status,
            checked=checked,
            missing=missing,
            no_discord_id=no_discord_id,
            unverified=unverified,
        )

    async def _send_notinserver_report(
        self,
        interaction: discord.Interaction,
        season_number: int | None,
        status: Status | None,
        checked: int,
        missing: list[LeaguePlayer],
        no_discord_id: list[LeaguePlayer],
        unverified: list[LeaguePlayer],
    ):
        """Report the `notinserver` sweep. Read only -- nothing is retired here."""
        # Stable ordering so two runs of the same sweep are diffable by eye.
        missing.sort(key=lambda lp: (str(lp.status), lp.player.name.lower()))

        scope = Status(status).full_name if status else "Active"
        embed_cls = BlueEmbed if missing else GreenEmbed
        embed = embed_cls(
            title="League Players Not In Server",
            description=(
                f"Checked **{checked}** league player(s) with a **{scope}** status in season "
                f"**{season_number if season_number is not None else 'Unknown'}**."
            ),
        )
        embed.add_field(name="Not In Server", value=str(len(missing)), inline=True)
        embed.add_field(name="No Discord ID", value=str(len(no_discord_id)), inline=True)
        embed.add_field(name="Unverified", value=str(len(unverified)), inline=True)

        if missing:
            counts: dict[str, int] = {}
            for lp in missing:
                counts[Status(lp.status).full_name] = counts.get(Status(lp.status).full_name, 0) + 1
            breakdown = [f"{name}: {count}" for name, count in sorted(counts.items())]
            embed.add_field(name="By Status", value=self._format_truncated_list(breakdown), inline=False)

        if no_discord_id:
            embed.add_field(
                name="Missing Discord ID",
                value=self._format_truncated_list([f"{lp.player.name} (league player {lp.id})" for lp in no_discord_id]),
                inline=False,
            )

        if unverified:
            embed.add_field(
                name="Could Not Verify",
                value=self._format_truncated_list([f"{lp.player.name} ({lp.player.discord_id})" for lp in unverified]),
                inline=False,
            )

        embed.set_footer(text="No players were retired. Verify this list, then use /admin bulkretire to action it.")
        await interaction.followup.send(embed=embed, ephemeral=True)

        if not missing:
            return

        detail = "\n".join(
            f"{lp.player.name} ({lp.player.discord_id}) - {Status(lp.status).full_name}"
            f" | {lp.tier.name if lp.tier else 'No Tier'}"
            f" | {lp.team.franchise.name if lp.team and lp.team.franchise else 'No Franchise'}"
            for lp in missing
        )
        for page in Pagify(text=detail, page_length=1900):
            await interaction.followup.send(content=f"```\n{page}\n```", ephemeral=True)

        # Bare IDs on their own so an admin can paste the verified set straight into
        # the /admin bulkretire modal without hand editing the report above.
        ids = "\n".join(str(lp.player.discord_id) for lp in missing)
        for page in Pagify(text=ids, page_length=1900):
            await interaction.followup.send(content=f"Discord IDs for `/admin bulkretire`:\n```\n{page}\n```", ephemeral=True)
