import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import time
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import tasks
from discord import app_commands

from rsc import const
from rsc.admin import AdminGroup, AdminMixIn
from rsc.admin.admin import GM_CHANNEL_OVERWRITE
from rsc.admin.models import NonPlayingSyncPlan
from rsc.admin.sync_job import (
    NO_PINGS,
    TITLES,
    MissingPlayer,
    SyncAlreadyRunningError,
    SyncHolder,
    SyncJob,
    SyncProgress,
    already_running_text,
    hold_guild,
    summary_card,
)
from rsc.admin.transaction_channels import ACTIVE_FATES, INVALID_PREFIX, Fate, Listed, plan_channels
from rsc.admin.views import ConfirmSyncView
from rsc.embeds import (  # YellowEmbed,
    ApiExceptionErrorEmbed,
    BlueEmbed,
    ErrorEmbed,
    ExceptionErrorEmbed,
)
from rsc.enums import Status
from rsc.exceptions import RscException
from rsc.leagues.effective import is_playing
from rsc.logs import GuildLogAdapter
from rsc.transactions import planner
from rsc.transactions.roles import (
    claim_devleague_role,
    member_state,
    update_draft_eligible_discord,
    update_free_agent_discord,
    update_league_player_discord,
    update_nonplaying_discord,
    update_nonplaying_gm_discord,
)
from rsc.transactions.writer import SyncKind, SyncStats, api_pages, api_read, sync_run, waiting_for_staff
from rsc.utils import utils

if TYPE_CHECKING:
    from discord.types.guild import ChannelPositionUpdate
    from rscapi.models.franchise_list import FranchiseList
    from rscapi.models.league_player import LeaguePlayer
    from rscapi.models.tier import Tier

    from rsc.franchises.franchises import FranchiseStaff

logger = logging.getLogger("rsc.admin.sync")
log = GuildLogAdapter(logger)


SYNC_LOOP_TIME = time(hour=7)  # 7:00 AM UTC
NIGHTLY_GUILD_ID = 395806681994493964
NIGHTLY_HOLDER = "the bot"

CARD_FIELDS = {
    Fate.FOUND: "Found",
    Fate.CREATED: "Created",
    Fate.RESTORED: "Restored",
    Fate.MARKED: "Marked invalid",
    Fate.ALREADY_MARKED: "Already marked invalid",
}
CARD_FULL = "Some channels did not fit on this card."
RENAME_REASONS = {
    Fate.MARKED: "No active franchise matches this transaction channel",
    Fate.RESTORED: "The franchise of this transaction channel is active again",
}

# Mentions listed in one embed field. Discord caps a field value at 1024 characters.
MENTION_LIST_LIMIT = 20


def _mention_list(members: list[discord.Member]) -> str:
    listed = "\n".join(m.mention for m in members[:MENTION_LIST_LIMIT])
    if len(members) > MENTION_LIST_LIMIT:
        listed += f"\n...and {len(members) - MENTION_LIST_LIMIT} more"
    return listed


@dataclass(frozen=True)
class PreparedSync:
    job: SyncJob[Any]
    preview: discord.Embed | None = None


@dataclass(frozen=True)
class LeagueRead:
    """The API reads a player or non-playing sync works from, read once per run."""

    tiers: list["Tier"]
    staff: "FranchiseStaff"
    rows: list["LeaguePlayer"]

    def has_playing_member(self) -> bool:
        return any(is_playing(row) for row in self.rows)


def members_in_guild(
    guild: discord.Guild, rows: list["LeaguePlayer"]
) -> tuple[list[tuple[discord.Member, "LeaguePlayer"]], list[MissingPlayer]]:
    """Each row's member, and the active rows that have no member in the server."""
    targets: list[tuple[discord.Member, LeaguePlayer]] = []
    missing: list[MissingPlayer] = []
    for row in rows:
        discord_id = row.player.discord_id if row.player else None
        member = guild.get_member(discord_id) if discord_id else None
        if member:
            targets.append((member, row))
        elif row.status not in (Status.DROPPED, Status.FORMER):
            name = row.player.name if row.player else str(row.id)
            missing.append(MissingPlayer(discord_id, name, Status(row.status).full_name if row.status else "Unknown"))
            log.warning("League player %s (%s) is not in the server.", name, discord_id, guild=guild)
    return targets, missing


async def plan_nonplaying(guild: discord.Guild, read: LeagueRead) -> NonPlayingSyncPlan:
    """Find the members a non-playing sync changes, from the member cache. Reads nothing from the API.

    A member is a target when their effective row is missing or not playing, and
    they hold a league role or a nickname prefix, or are a GM or AGM.
    """
    rows = {did: row for row in read.rows if (did := row.player.discord_id)}
    staff = read.staff.gms.keys() | read.staff.agms.keys()
    tiers = [tier.name for tier in read.tiers if tier.name]
    targets: list[tuple[discord.Member, LeaguePlayer | None]] = []
    losing_prefix: list[discord.Member] = []
    for member in guild.members:
        row = rows.get(member.id)
        if is_playing(row):
            continue
        if member.id in staff:
            targets.append((member, row))
        elif planner.holds_league_state(member_state(member), tiers):
            targets.append((member, row))
            if await utils.get_prefix(member):
                losing_prefix.append(member)
    return NonPlayingSyncPlan(len(guild.members), targets, losing_prefix)


async def sync_league_row(
    guild: discord.Guild,
    member: discord.Member,
    row: "LeaguePlayer",
    *,
    tiers: list["Tier"],
    staff: "FranchiseStaff",
    devleague: bool = False,
) -> None:
    gm_franchise = staff.gms.get(member.id)
    if row.status == Status.UNSIGNED_GM and gm_franchise is None:
        raise ValueError("They are an unsigned GM, but no franchise in the API has them as GM.")
    await update_league_player_discord(
        guild=guild,
        player=member,
        league_player=row,
        franchise=gm_franchise,
        tiers=tiers,
        devleague=devleague,
        agm_franchise=staff.agms.get(member.id),
    )


async def sync_without_row(
    guild: discord.Guild,
    member: discord.Member,
    *,
    tiers: list["Tier"],
    staff: "FranchiseStaff",
    default_roles: list[discord.Role],
) -> None:
    gm_franchise = staff.gms.get(member.id)
    if gm_franchise:
        await update_nonplaying_gm_discord(guild=guild, player=member, franchise=gm_franchise, tiers=tiers)
    else:
        await update_nonplaying_discord(
            guild=guild, member=member, tiers=tiers, default_roles=default_roles, agm_franchise=staff.agms.get(member.id)
        )


async def _reply(interaction: discord.Interaction, embed: discord.Embed) -> None:
    if interaction.response.is_done():
        await interaction.edit_original_response(embed=embed, view=None)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def _confirm(interaction: discord.Interaction, dry_run: bool) -> bool:
    """Ask staff to confirm a run that writes. A dry run writes nothing, so it starts at once."""
    if dry_run:
        await interaction.response.defer(ephemeral=True)
        return True
    sync_view = ConfirmSyncView(interaction)
    await sync_view.prompt()
    with waiting_for_staff():
        await sync_view.wait()
    return sync_view.result


class AdminSyncMixIn(AdminMixIn):
    def __init__(self):
        log.debug("Initializing AdminMixIn:Sync")
        super().__init__()

        # Start sync loop
        if not self.sync_discord_roles.is_running():
            self.sync_discord_roles.start()

    # Tasks
    @tasks.loop(time=SYNC_LOOP_TIME)
    async def sync_discord_roles(self):
        log.info("Discord role sync loop is running.")
        for guild in self.bot.guilds:
            if guild.id != NIGHTLY_GUILD_ID:
                continue

            log.info("Syncing discord roles", guild=guild)
            try:
                with hold_guild(guild.id, SyncHolder(SyncKind.NIGHTLY, NIGHTLY_HOLDER)):
                    with sync_run(SyncKind.NIGHTLY, guild) as stats:
                        read = await self._read_league(guild)
                        await self._league_player_job(guild, SyncKind.NIGHTLY, read, devleague=True).run(stats)
                    with sync_run(SyncKind.NONPLAYING, guild) as stats:
                        if read.has_playing_member():
                            job = await self._nonplaying_job(guild, read, await plan_nonplaying(guild, read))
                            await job.run(stats)
                        else:
                            log.warning("No league players were read from the API. Skipping the non-playing pass.", guild=guild)
            except SyncAlreadyRunningError as exc:
                log.warning("Skipping the nightly sync. %s", exc, guild=guild)
            except (RscException, RuntimeError) as exc:
                log.exception("Could not read the league from the API. Skipping the nightly sync.", guild=guild, exc_info=exc)

    @sync_discord_roles.before_loop
    async def before_sync_discord_roles(self):
        await self.bot.wait_until_ready()

    @sync_discord_roles.error
    async def sync_discord_roles_error(self, exc: BaseException):
        """Backstop. A loop that raises out of `_loop` never restarts on its own."""
        logger.error("Discord role sync loop crashed. Restarting.", exc_info=exc)
        self.sync_discord_roles.restart()

    async def _read_league(self, guild: discord.Guild) -> LeagueRead:
        tiers = await api_read(self.tiers(guild))
        # One read gives every GM and AGM, for the whole run.
        staff = await api_read(self.franchise_staff(guild))
        rows = [row async for row in api_pages(self.effective_players(guild))]
        return LeagueRead(tiers, staff, rows)

    def _league_player_job(
        self, guild: discord.Guild, kind: SyncKind, read: LeagueRead, *, dry_run: bool = False, devleague: bool = False
    ) -> SyncJob["LeaguePlayer"]:
        """Sync every playing row. Dropped, Former and Banned rows are the non-playing sync's."""
        targets, missing = members_in_guild(guild, [row for row in read.rows if is_playing(row)])

        async def sync_one(member: discord.Member, row: "LeaguePlayer") -> None:
            dev = devleague and await claim_devleague_role(self.store, guild.id, member.id, row)
            await sync_league_row(guild, member, row, tiers=read.tiers, staff=read.staff, devleague=dev)

        return SyncJob(kind, guild, targets, sync_one, dry_run=dry_run, missing=missing)

    async def _nonplaying_job(
        self, guild: discord.Guild, read: LeagueRead, plan: NonPlayingSyncPlan, *, dry_run: bool = False
    ) -> SyncJob["LeaguePlayer | None"]:
        default_roles = await self._get_welcome_roles(guild)

        async def sync_one(member: discord.Member, _row: "LeaguePlayer | None") -> None:
            await sync_without_row(guild, member, tiers=read.tiers, staff=read.staff, default_roles=default_roles)

        return SyncJob(SyncKind.NONPLAYING, guild, plan.targets, sync_one, dry_run=dry_run)

    async def _run_sync(
        self, interaction: discord.Interaction, kind: SyncKind, prepare: Callable[[discord.Guild], Awaitable[PreparedSync | None]]
    ) -> None:
        """Hold the guild, read what to sync, then run the job and post its summary card.

        `prepare` answers the interaction, with a confirmation or a defer, before it returns.
        """
        guild = interaction.guild
        if not guild:
            return

        try:
            with hold_guild(guild.id, SyncHolder(kind, interaction.user.mention)), sync_run(kind, guild) as stats:
                try:
                    prepared = await prepare(guild)
                except RscException as exc:
                    return await _reply(interaction, ApiExceptionErrorEmbed(exc))
                except RuntimeError as exc:
                    return await _reply(interaction, ExceptionErrorEmbed(exc_message=str(exc)))
                if prepared is None:
                    return

                if kind is SyncKind.MEMBER:
                    ((member, _),) = prepared.job.targets
                    report = await prepared.job.run(stats)
                    card = summary_card(report, interaction.user.mention, subject=member.mention)
                    await interaction.followup.send(view=card, allowed_mentions=NO_PINGS)
                    return

                await self._run_in_channel(interaction, prepared, stats)
        except SyncAlreadyRunningError as exc:
            await _reply(interaction, ErrorEmbed(title="Sync Already Running", description=already_running_text(exc.holder)))

    @staticmethod
    async def _run_in_channel(interaction: discord.Interaction, prepared: PreparedSync, stats: SyncStats) -> None:
        job = prepared.job
        channel = interaction.channel
        progress = SyncProgress(job.kind, interaction.user, dry_run=job.dry_run)
        if not (isinstance(channel, discord.abc.Messageable) and await progress.post(channel, len(job.targets))):
            await interaction.edit_original_response(
                embed=ErrorEmbed(description="The bot cannot post in this channel, so the sync did not start. Nobody was changed."),
                view=None,
            )
            return

        # The last use of the interaction. Its token expires after 15 minutes and a run can take longer.
        if job.dry_run:
            started = BlueEmbed(
                title="Dry Run Started", description="Nobody is changed. Progress and the summary card are posted in this channel."
            )
        else:
            started = BlueEmbed(
                title=f"{TITLES[job.kind]} Started", description="Progress and the summary card are posted in this channel."
            )
        try:
            await interaction.edit_original_response(embeds=[e for e in (prepared.preview, started) if e], view=None)
        except discord.HTTPException as exc:
            log.warning("Could not update the sync prompt: %s", exc, guild=interaction.guild)

        report = await job.run(stats, progress)
        await progress.finish(report)

    _sync = AdminGroup(
        name="sync",
        description="Sync API data to Discord",
        parent=AdminMixIn._admin,
        guild_only=True,
        default_permissions=discord.Permissions(administrator=True),
    )

    @_sync.command(
        name="requiredroles",
        description="Create any missing base required roles",
    )
    async def _validate_required_roles(
        self,
        interaction: discord.Interaction,
    ):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=True)

        guild_icon = None
        if guild.icon:
            gdata = await guild.icon.read()
            guild_icon = gdata

        role_list = []

        # Check feature list
        icons_allowed = "ROLE_ICONS" in guild.features

        # League
        r = discord.utils.get(guild.roles, name=const.LEAGUE_ROLE)
        if not r:
            if icons_allowed and guild_icon is not None:
                result = await guild.create_role(
                    name=const.LEAGUE_ROLE,
                    hoist=False,
                    display_icon=guild_icon,
                    permissions=const.GENERIC_ROLE_PERMS,
                    reason="Syncing required roles.",
                )
            else:
                result = await guild.create_role(
                    name=const.LEAGUE_ROLE,
                    hoist=False,
                    permissions=const.GENERIC_ROLE_PERMS,
                    reason="Syncing required roles.",
                )
            role_list.append(result)

        # General Manager
        r = discord.utils.get(guild.roles, name=const.GM_ROLE)
        if not r:
            if icons_allowed and guild_icon is not None:
                result = await guild.create_role(
                    name=const.GM_ROLE,
                    hoist=False,
                    display_icon=guild_icon,
                    permissions=const.GENERIC_ROLE_PERMS,
                    color=0x00D9FF,
                    reason="Syncing required roles.",
                )
            else:
                result = await guild.create_role(
                    name=const.GM_ROLE,
                    hoist=False,
                    permissions=const.GENERIC_ROLE_PERMS,
                    color=0x00D9FF,
                    reason="Syncing required roles.",
                )
            role_list.append(result)

        # AGM
        r = discord.utils.get(guild.roles, name=const.AGM_ROLE)
        if not r:
            result = await guild.create_role(
                name=const.AGM_ROLE,
                hoist=False,
                permissions=const.GM_ROLE_PERMS,
                color=0xCABDFF,
                reason="Syncing required roles.",
            )
            role_list.append(result)

        # Free Agent
        r = discord.utils.get(guild.roles, name=const.FREE_AGENT_ROLE)
        if not r:
            if icons_allowed and guild_icon is not None:
                result = await guild.create_role(
                    name=const.FREE_AGENT_ROLE,
                    hoist=False,
                    display_icon=guild_icon,
                    permissions=const.GENERIC_ROLE_PERMS,
                    reason="Syncing required roles.",
                )
            else:
                result = await guild.create_role(
                    name=const.FREE_AGENT_ROLE,
                    hoist=False,
                    permissions=const.GENERIC_ROLE_PERMS,
                    reason="Syncing required roles.",
                )
            role_list.append(result)

        # Captain
        r = discord.utils.get(guild.roles, name=const.CAPTAIN_ROLE)
        if not r:
            result = await guild.create_role(
                name=const.CAPTAIN_ROLE,
                hoist=False,
                permissions=const.GENERIC_ROLE_PERMS,
                reason="Syncing required roles.",
            )
            role_list.append(result)

        # Former Player
        r = discord.utils.get(guild.roles, name=const.FORMER_PLAYER_ROLE)
        if not r:
            result = await guild.create_role(
                name=const.FORMER_PLAYER_ROLE,
                hoist=False,
                permissions=const.GENERIC_ROLE_PERMS,
                color=0xBB2F5D,
                reason="Syncing required roles.",
            )
            role_list.append(result)

        # Former Admin
        r = discord.utils.get(guild.roles, name=const.FORMER_ADMIN_ROLE)
        if not r:
            result = await guild.create_role(
                name=const.FORMER_ADMIN_ROLE,
                hoist=False,
                permissions=const.GENERIC_ROLE_PERMS,
                color=0xCF7864,
                reason="Syncing required roles.",
            )
            role_list.append(result)

        # Former Staff
        r = discord.utils.get(guild.roles, name=const.FORMER_STAFF_ROLE)
        if not r:
            result = await guild.create_role(
                name=const.FORMER_STAFF_ROLE,
                hoist=False,
                permissions=const.GENERIC_ROLE_PERMS,
                color=0xA18BFA,
                reason="Syncing required roles.",
            )
            role_list.append(result)

        # Spectator
        r = discord.utils.get(guild.roles, name=const.SPECTATOR_ROLE)
        if not r:
            result = await guild.create_role(
                name=const.SPECTATOR_ROLE,
                hoist=False,
                permissions=const.GENERIC_ROLE_PERMS,
                color=0xE91E63,
                reason="Syncing required roles.",
            )
            role_list.append(result)

        # Subbed Out
        r = discord.utils.get(guild.roles, name=const.SUBBED_OUT_ROLE)
        if not r:
            result = await guild.create_role(
                name=const.SUBBED_OUT_ROLE,
                hoist=False,
                permissions=const.GENERIC_ROLE_PERMS,
                reason="Syncing required roles.",
            )
            role_list.append(result)

        # IR
        r = discord.utils.get(guild.roles, name=const.IR_ROLE)
        if not r:
            result = await guild.create_role(
                name=const.IR_ROLE,
                hoist=False,
                permissions=const.GENERIC_ROLE_PERMS,
                reason="Syncing required roles.",
            )
            role_list.append(result)

        # Muted
        r = discord.utils.get(guild.roles, name=const.MUTED_ROLE)
        if not r:
            result = await guild.create_role(
                name=const.MUTED_ROLE,
                hoist=False,
                permissions=const.MUTED_ROLE_PERMS,
                color=0x0E0B0B,
                reason="Syncing required roles.",
            )
            role_list.append(result)

        # Perm FA
        r = discord.utils.get(guild.roles, name=const.PERM_FA_ROLE)
        if not r:
            result = await guild.create_role(
                name=const.PERM_FA_ROLE,
                hoist=False,
                permissions=const.GENERIC_ROLE_PERMS,
                reason="Syncing required roles.",
            )
            role_list.append(result)

        # Perm FA (Waiting)
        r = discord.utils.get(guild.roles, name=const.PERM_FA_WAITING_ROLE)
        if not r:
            result = await guild.create_role(
                name=const.PERM_FA_WAITING_ROLE,
                hoist=False,
                permissions=const.GENERIC_ROLE_PERMS,
                reason="Syncing required roles.",
            )
            role_list.append(result)

        embed = BlueEmbed(
            title="Required Roles Synced",
            description="All of the following roles have been added to the server.",
        )

        embed.add_field(name="Name", value="\n".join([r.name for r in role_list]), inline=True)
        embed.add_field(name="Role", value="\n".join([r.mention for r in role_list]), inline=True)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @_sync.command(
        name="tiers",
        description="Create any missing tier roles and channels",
    )
    @app_commands.describe(
        scorecategory="Existing score reporting category",
        chatcategory="Existing category for tier chats",
    )
    async def _validate_tier_roles(
        self,
        interaction: discord.Interaction,
        chatcategory: discord.CategoryChannel | None = None,
        scorecategory: discord.CategoryChannel | None = None,
    ):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=True)
        tiers = await self.tiers(guild)

        # Validate response tier data
        if any(not t.name for t in tiers):
            return await interaction.followup.send(
                embed=ErrorEmbed(description="API returned malformed tier data. One or more tiers have no name."),
                ephemeral=True,
            )

        # Check feature list
        icons_allowed = "ROLE_ICONS" in guild.features

        gm_role = await utils.get_gm_role(guild)
        agm_role = await utils.get_agm_role(guild)
        league_role = await utils.get_league_role(guild)

        log.info("Syncing tier roles and channels", guild=guild)
        roles: dict[str, list[discord.Role]] = {}
        for t in tiers:
            if not t.name:
                log.error("%d has no name associated with it.", t.id)
                await interaction.followup.send(embed=ErrorEmbed(description=f"{t.id} has no name associated with it."))
                return

            schannel = None
            tchannel = None
            trole = None
            farole = None

            log.debug("Syncing %s roles", t.name, guild=guild)

            # Tier Role
            trole = discord.utils.get(guild.roles, name=t.name)
            if not trole:
                trole = await guild.create_role(
                    name=t.name,
                    hoist=False,
                    permissions=const.GENERIC_ROLE_PERMS,
                    color=t.color or discord.Color.default(),
                    reason="Syncing tier roles from API.",
                )
            elif t.color:
                await trole.edit(colour=t.color)

            # Get FA display icon
            fa_icon = None
            if icons_allowed:
                fa_img_path = await utils.fa_img_path_from_tier(t.name, tiny=True)
                if fa_img_path:
                    fa_icon = fa_img_path.read_bytes()

            # FA Role
            farole = discord.utils.get(guild.roles, name=f"{t.name}FA")
            if not farole:
                farole = await guild.create_role(
                    name=f"{t.name}FA",
                    hoist=False,
                    display_icon=fa_icon or discord.utils.MISSING,
                    permissions=const.GENERIC_ROLE_PERMS,
                    color=t.color or discord.Color.default(),
                    reason="Syncing tier roles from API.",
                )
            elif t.color:
                await farole.edit(colour=t.color)

            if scorecategory:
                # Score Reporting Permissions
                s_overwrites: dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite] = {
                    guild.default_role: discord.PermissionOverwrite(view_channel=False, send_messages=False, add_reactions=False),
                    league_role: discord.PermissionOverwrite(
                        view_channel=True,
                        read_messages=True,
                        send_messages=False,
                        add_reactions=False,
                        read_message_history=True,
                    ),
                    trole: discord.PermissionOverwrite(
                        view_channel=True,
                        read_messages=True,
                        send_messages=True,
                        add_reactions=False,
                        read_message_history=True,
                    ),
                    farole: discord.PermissionOverwrite(
                        view_channel=True,
                        read_messages=True,
                        send_messages=True,
                        add_reactions=False,
                        read_message_history=True,
                    ),
                    gm_role: discord.PermissionOverwrite(
                        view_channel=True,
                        send_messages=True,
                        read_messages=True,
                        read_message_history=True,
                        add_reactions=True,
                    ),
                    agm_role: discord.PermissionOverwrite(
                        view_channel=True,
                        send_messages=True,
                        read_messages=True,
                        read_message_history=True,
                        add_reactions=True,
                    ),
                }

                log.debug(f"Syncing {t.name} score reporting channel", guild=guild)
                schannel = discord.utils.get(scorecategory.channels, name=f"{t.name}-score-reporting".lower())
                if not schannel:
                    # Create score reporting channel
                    schannel = await guild.create_text_channel(
                        name=f"{t.name}-score-reporting".lower(),
                        category=scorecategory,
                        overwrites=s_overwrites,
                        reason="Syncing tier channels from API",
                    )
                elif isinstance(schannel, discord.TextChannel):
                    await schannel.edit(overwrites=s_overwrites)

            if chatcategory:
                # Tier Chat Permissions
                t_overwrites: dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite] = {
                    guild.default_role: discord.PermissionOverwrite(view_channel=False, send_messages=False),
                    trole: discord.PermissionOverwrite(
                        view_channel=True,
                        read_messages=True,
                        send_messages=True,
                        add_reactions=True,
                        read_message_history=True,
                    ),
                    farole: discord.PermissionOverwrite(
                        view_channel=True,
                        read_messages=True,
                        send_messages=True,
                        add_reactions=True,
                        read_message_history=True,
                    ),
                    gm_role: discord.PermissionOverwrite(
                        view_channel=True,
                        send_messages=True,
                        read_messages=True,
                        read_message_history=True,
                        add_reactions=True,
                    ),
                }

                log.debug(f"Syncing {t.name} tier chat", guild=guild)
                tchannel = discord.utils.get(chatcategory.channels, name=f"{t.name}-chat".lower())
                if not tchannel:
                    # Create tier chat channel
                    tchannel = await guild.create_text_channel(
                        name=f"{t.name}-chat".lower(),
                        category=chatcategory,
                        overwrites=t_overwrites,
                        reason="Syncing tier channels from API",
                    )
                elif isinstance(tchannel, discord.TextChannel):
                    await tchannel.edit(overwrites=t_overwrites)

            # Store roles for response
            roles[t.name] = [trole, farole]

        embed = BlueEmbed(
            title="Tiers Roles Synced",
            description="Synced all tier roles and created associated channels",
        )
        embed.add_field(
            name="Name",
            value="\n".join([t.name for t in tiers]),
            inline=True,
        )

        role_fmt = []
        for v in roles.values():
            role_fmt.append(", ".join([r.mention for r in v]))  # noqa: PERF401

        embed.add_field(name="Roles", value="\n".join(role_fmt), inline=True)

        await interaction.followup.send(embed=embed, ephemeral=True)

    @_sync.command(
        name="transactionchannels",
        description="Create and sort franchise transaction channels. Stale ones are marked invalid",
    )
    @app_commands.describe(
        category="Category that holds the franchise transaction channels",
        delete_stale="Delete channels that match no active franchise instead of marking them",
    )
    async def _validate_transaction_channels(
        self,
        interaction: discord.Interaction,
        category: discord.CategoryChannel,
        delete_stale: bool = False,
    ):
        guild = interaction.guild
        if not guild:
            return

        sync_view = ConfirmSyncView(interaction)
        await sync_view.prompt()
        franchises = await self.franchises(guild)
        await sync_view.wait()

        if not sync_view.result:
            return

        franchises = await self.franchises(guild)
        owners: dict[str, FranchiseList] = {}
        elsewhere: list[discord.TextChannel] = []
        for f in franchises:
            if not f.name:
                log.error("Franchise %d has no name.", f.id)
                await interaction.edit_original_response(embed=ErrorEmbed(description=f"Franchise {f.id} has no name in the API..."))
                return

            owners[await self.get_franchise_transaction_channel_name(f.name)] = f
            channel = await self.get_franchise_transaction_channel(guild, f.name)
            if channel and channel.category_id != category.id:
                elsewhere.append(channel)

        # Voice and stage channels are ordered apart from these, below them.
        shown = sorted(
            (c for c in category.channels if isinstance(c, discord.TextChannel | discord.ForumChannel)),
            key=lambda c: (c.position, c.id),
        )
        plan = plan_channels(
            [Listed(c.id, c.name, isinstance(c, discord.TextChannel)) for c in shown],
            owners.keys(),
            elsewhere={c.name for c in elsewhere},
            delete_stale=delete_stale,
        )

        by_id = {c.id: c for c in shown}
        for gone in plan.deleted:
            log.info("Deleting stale transaction channel: %s", gone.name, guild=guild)
            await by_id[gone.id].delete(reason="Removing stale franchise transaction channels during API sync")

        ordered: list[discord.TextChannel | discord.ForumChannel] = []
        for entry in plan.listing:
            if entry.id is None:
                log.info("Creating new transaction channel: %s", entry.name, guild=guild)
                ordered.append(await self._create_transaction_channel(guild, category, entry.name))
                continue
            channel = by_id[entry.id]
            if entry.fate in RENAME_REASONS:
                log.info("Renaming transaction channel %s to %s", channel.name, entry.name, guild=guild)
                await channel.edit(name=entry.name, reason=RENAME_REASONS[entry.fate])
            ordered.append(channel)

        # Discord shows a category's channels by position, then by ID.
        moved = sorted(ordered, key=lambda c: (c.position, c.id)) != ordered
        if moved:
            log.info("Sorting the channels of %s", category.name, guild=guild)
            # One request, numbered from 0 as `TextChannel.move` numbers a category. A `move` per channel would
            # read positions from a cache that has not caught up with the move before it.
            positions: list[ChannelPositionUpdate] = [{"id": c.id, "position": position} for position, c in enumerate(ordered)]
            await guild._state.http.bulk_channel_update(guild.id, positions, reason="Sorting franchise transaction channels")

        active = [(entry.name, channel) for entry, channel in zip(plan.listing, ordered, strict=True) if entry.fate in ACTIVE_FATES]
        granted: list[str] = []
        no_gm: list[str] = []
        for name, channel in [*active, *((c.name, c) for c in elsewhere)]:
            if not isinstance(channel, discord.TextChannel):
                continue
            franchise_gm = owners[name].gm
            gm = guild.get_member(franchise_gm.discord_id) if franchise_gm and franchise_gm.discord_id else None
            if gm is None:
                no_gm.append(channel.mention)
            elif line := await self._grant_gm_access(guild, channel, gm):
                granted.append(line)

        mentions: dict[Fate, list[str]] = {fate: [] for fate in CARD_FIELDS}
        for entry, channel in zip(plan.listing, ordered, strict=True):
            if entry.fate in mentions:
                mentions[entry.fate].append(channel.mention)
        mentions[Fate.FOUND].extend(c.mention for c in elsewhere)

        description = f"Successfully synced {len(franchises)} transaction channels to the RSC discord."
        if moved:
            description += "\n\nSorted the category. Active franchises come first in alphabetical order, then channels marked invalid."
        if mentions[Fate.MARKED] or mentions[Fate.ALREADY_MARKED]:
            description += (
                f"\n\nChannels marked `{INVALID_PREFIX}` match no active franchise. They were renamed, not deleted, "
                "and keep their messages. You can move them to an archive category."
            )
        embed = BlueEmbed(title="Franchise Transaction Channel Sync", description=description)
        lists = [(CARD_FIELDS[fate], listed) for fate, listed in mentions.items()] + [
            ("Deleted", [c.name for c in plan.deleted]),
            ("GM Access Added", granted),
            ("GM Not In Server", no_gm),
        ]
        cut = [embed.add_long_field(name, "\n".join(listed), inline=True, reserve=len(CARD_FULL)) for name, listed in lists if listed]
        if any(cut):
            embed.set_footer(text=CARD_FULL)

        await interaction.edit_original_response(embed=embed)

    async def _create_transaction_channel(self, guild: discord.Guild, category: discord.CategoryChannel, name: str) -> discord.TextChannel:
        overwrites: dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite] = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False)
        }

        trole = await self._trans_role(guild)
        if trole:
            overwrites[trole] = discord.PermissionOverwrite(
                manage_channels=True,
                manage_permissions=True,
                manage_messages=True,
                view_channel=True,
                send_messages=True,
                embed_links=True,
                attach_files=True,
                read_messages=True,
                read_message_history=True,
                add_reactions=True,
            )

        return await guild.create_text_channel(
            name=name,
            category=category,
            overwrites=overwrites,
            reason="Syncing franchise transaction channels from API",
        )

    async def _grant_gm_access(self, guild: discord.Guild, channel: discord.TextChannel, gm: discord.Member) -> str | None:
        """Give the GM their transaction channel, then welcome them as a transfer does.

        Returns the card line for a GM who was let in, or None when they could already see the channel.
        Effective permissions, not the member overwrite, decide that: a GM who sees the channel through a
        role must not be pinged on every sync.
        """
        if channel.permissions_for(gm).view_channel:
            return None

        log.info("Giving %s access to transaction channel %s", gm.id, channel.name, guild=guild)
        await channel.set_permissions(gm, overwrite=GM_CHANNEL_OVERWRITE, reason="Syncing franchise transaction channels from API")
        return f"{gm.mention} · {await self._post_gm_welcome(guild, channel, gm)}"

    @_sync.command(
        name="nonplaying",
        description="Sync all non playing discord members. (Slow)",
    )
    @app_commands.describe(dryrun="Do not modify any users.")
    async def _sync_nonplaying_cmd(self, interaction: discord.Interaction, dryrun: bool = False):
        await self._run_sync(interaction, SyncKind.NONPLAYING, lambda guild: self._prepare_nonplaying(interaction, guild, dryrun))

    async def _prepare_nonplaying(self, interaction: discord.Interaction, guild: discord.Guild, dry_run: bool) -> PreparedSync | None:
        # Reading every league player takes far past the 3 second window to answer the command.
        await interaction.response.defer(ephemeral=True)

        read = await self._read_league(guild)
        # With no playing members, every member with a league role would be stripped.
        if not read.has_playing_member():
            await interaction.edit_original_response(
                embed=ErrorEmbed(description="No league players were read from the API. Nobody was changed.")
            )
            return None
        plan = await plan_nonplaying(guild, read)

        preview = self._nonplaying_preview_embed(plan)
        if dry_run:
            preview.set_footer(text="Dry run. Nothing was changed.")
        else:
            sync_view = ConfirmSyncView(interaction)
            await sync_view.prompt(embed=preview)
            with waiting_for_staff():
                await sync_view.wait()
            if not sync_view.result:
                return None

        return PreparedSync(await self._nonplaying_job(guild, read, plan, dry_run=dry_run), preview)

    @staticmethod
    def _nonplaying_preview_embed(plan: NonPlayingSyncPlan) -> discord.Embed:
        embed = BlueEmbed(
            title="Non-Playing Sync Preview",
            description=(
                f"**{len(plan.targets)}** of {plan.scanned} server member(s) hold a league role or a nickname prefix, "
                "or are a GM or AGM, and have no league player row that counts as playing. "
                "Each will lose their tier and player roles, and anyone who is not a GM or AGM also loses their "
                "franchise role and the prefix on their nickname."
            ),
        )
        if plan.losing_prefix:
            embed.add_field(
                name=f"Losing a Prefix ({len(plan.losing_prefix)})",
                value=_mention_list(plan.losing_prefix),
                inline=False,
            )
        return embed

    @_sync.command(
        name="players",
        description="Sync all league players in discord members. (Slow)",
    )
    @app_commands.describe(dryrun="Do not modify any users.")
    async def _sync_players_cmd(self, interaction: discord.Interaction, dryrun: bool = False):
        await self._run_sync(interaction, SyncKind.PLAYERS, lambda guild: self._prepare_players(interaction, guild, dryrun))

    async def _prepare_players(self, interaction: discord.Interaction, guild: discord.Guild, dry_run: bool) -> PreparedSync | None:
        if not await _confirm(interaction, dry_run):
            return None
        return PreparedSync(self._league_player_job(guild, SyncKind.PLAYERS, await self._read_league(guild), dry_run=dry_run))

    @_sync.command(
        name="member",
        description="Sync an individual member from the API to discord",
    )
    @app_commands.describe(member="RSC Discord member to sync")
    async def _sync_member_cmd(self, interaction: discord.Interaction, member: discord.Member):
        await self._run_sync(interaction, SyncKind.MEMBER, lambda guild: self._prepare_member(interaction, guild, member))

    async def _prepare_member(self, interaction: discord.Interaction, guild: discord.Guild, member: discord.Member) -> PreparedSync:
        await interaction.response.defer()
        default_roles = await self._get_welcome_roles(guild=guild)
        row = await api_read(self.effective_player(guild, member.id))
        tiers = await api_read(self.tiers(guild))
        staff = await api_read(self.franchise_staff(guild))

        async def sync_one(member: discord.Member, row: "LeaguePlayer | None") -> None:
            if row is None or not is_playing(row):
                await sync_without_row(guild, member, tiers=tiers, staff=staff, default_roles=default_roles)
            else:
                await sync_league_row(guild, member, row, tiers=tiers, staff=staff)

        return PreparedSync(SyncJob(SyncKind.MEMBER, guild, [(member, row)], sync_one))

    @_sync.command(
        name="freeagent",
        description="Sync all free agent players in discord",
    )
    @app_commands.describe(dryrun="Do not modify any users.")
    async def _sync_freeagent_cmd(self, interaction: discord.Interaction, dryrun: bool = False):
        await self._run_sync(interaction, SyncKind.FREE_AGENT, lambda guild: self._prepare_free_agents(interaction, guild, dryrun))

    async def _prepare_free_agents(self, interaction: discord.Interaction, guild: discord.Guild, dry_run: bool) -> PreparedSync | None:
        if not await _confirm(interaction, dry_run):
            return None

        tiers: list[Tier] = await api_read(self.tiers(guild))
        if not tiers:
            await interaction.edit_original_response(
                embed=ErrorEmbed(title="Free Agent Sync", description="League has no tiers configured.")
            )
            return None

        agm_map = await api_read(self.agm_franchise_map(guild))
        rows = [row for status in (Status.FREE_AGENT, Status.PERM_FA) async for row in api_pages(self.paged_players(guild, status=status))]
        targets, missing = members_in_guild(guild, rows)

        async def sync_one(member: discord.Member, row: "LeaguePlayer") -> None:
            await update_free_agent_discord(
                guild=guild, player=member, league_player=row, tiers=tiers, agm_franchise=agm_map.get(member.id)
            )

        return PreparedSync(SyncJob(SyncKind.FREE_AGENT, guild, targets, sync_one, dry_run=dry_run, missing=missing))

    @_sync.command(
        name="drafteligible",
        description="Sync all draft eligible players in discord",
    )
    @app_commands.describe(dryrun="Do not modify any users.")
    async def _sync_drafteligible_cmd(self, interaction: discord.Interaction, dryrun: bool = False):
        await self._run_sync(interaction, SyncKind.DRAFT_ELIGIBLE, lambda guild: self._prepare_draft_eligible(interaction, guild, dryrun))

    async def _prepare_draft_eligible(self, interaction: discord.Interaction, guild: discord.Guild, dry_run: bool) -> PreparedSync | None:
        if not await _confirm(interaction, dry_run):
            return None

        rows = [row async for row in api_pages(self.paged_players(guild, status=Status.DRAFT_ELIGIBLE))]
        if not rows:
            await interaction.edit_original_response(
                embed=BlueEmbed(title="Draft Eligible Sync", description="There are no draft eligible players to sync.")
            )
            return None

        tiers: list[Tier] = await api_read(self.tiers(guild))
        if not tiers:
            await interaction.edit_original_response(
                embed=BlueEmbed(title="Draft Eligible Sync", description="League has no configured tiers.")
            )
            return None

        agm_map = await api_read(self.agm_franchise_map(guild))
        targets, missing = members_in_guild(guild, rows)

        async def sync_one(member: discord.Member, row: "LeaguePlayer") -> None:
            await update_draft_eligible_discord(
                guild=guild, player=member, league_player=row, tiers=tiers, agm_franchise=agm_map.get(member.id)
            )

        return PreparedSync(SyncJob(SyncKind.DRAFT_ELIGIBLE, guild, targets, sync_one, dry_run=dry_run, missing=missing))

    @_sync.command(
        name="franchiseroles",
        description="Create any missing franchise roles",
    )
    async def _validate_franchise_roles(
        self,
        interaction: discord.Interaction,
    ):
        added: list[discord.Role] = []
        existing: list[discord.Role] = []
        fixed: list[discord.Role] = []

        guild = interaction.guild
        if not guild:
            return

        sync_view = ConfirmSyncView(interaction)
        await sync_view.prompt()
        franchises = await self.franchises(guild)
        await sync_view.wait()

        if not sync_view.result:
            return

        log.debug(f"Guild Feature: {guild.features}")
        icons_allowed = "ROLE_ICONS" in guild.features
        for f in franchises:
            if not (f.name and f.gm):
                return await interaction.edit_original_response(
                    embed=ErrorEmbed(description=f"API returned no franchise name or GM name for ID: {f.id}")
                )

            fname = f"{f.name} ({f.gm.rsc_name})"
            frole = await utils.franchise_role_from_name(guild, f.name)
            if frole:
                log.debug("Found franchise role: %s", frole.name, guild=guild)
                if frole.name != fname:
                    log.info("Changing franchise role: %s", frole.name, guild=guild)
                    await frole.edit(name=fname)
                    fixed.append(frole)
                else:
                    existing.append(frole)
            else:
                log.info("Creating new franchise role: %s", fname, guild=guild)
                if icons_allowed and f.logo is not None:
                    nrole = await guild.create_role(
                        name=fname,
                        hoist=True,
                        display_icon=f.logo,
                        permissions=const.FRANCHISE_ROLE_PERMS,
                        reason="Syncing franchise roles from API",
                    )
                else:
                    nrole = await guild.create_role(
                        name=fname,
                        hoist=True,
                        permissions=const.FRANCHISE_ROLE_PERMS,
                        reason="Syncing franchise roles from API",
                    )
                added.append(nrole)

        added.sort(key=lambda x: x.name)
        existing.sort(key=lambda x: x.name)
        fixed.sort(key=lambda x: x.name)
        embed = BlueEmbed(
            title="Franchise Role Sync",
            description=f"Successfully synced {len(franchises)} franchise roles to the RSC discord.",
        )
        if existing:
            embed.add_field(
                name="Found",
                value="\n".join([r.mention for r in existing]),
                inline=True,
            )
        if fixed:
            embed.add_field(name="Fixed", value="\n".join([r.mention for r in fixed]), inline=True)
        if added:
            embed.add_field(name="Created", value="\n".join([r.mention for r in added]), inline=True)

        await interaction.edit_original_response(embed=embed)
