import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import time
from time import monotonic
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import tasks
from discord import app_commands

from rsc import const
from rsc.admin import AdminGroup, AdminMixIn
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
from rsc.admin.sync_plans import (
    Done,
    PlanCard,
    StaffRoles,
    SyncRefusedError,
    TierRole,
    TransactionChannelPlan,
    active_entries,
    chat_overwrites,
    fingerprint,
    franchise_role_card,
    franchise_roles_unchanged_card,
    gm_access_needed,
    listed_channels,
    plan_franchise_roles,
    plan_tiers,
    plural,
    score_overwrites,
    tier_card,
    tiers_unchanged_card,
    transaction_channel_card,
    transaction_channels_unchanged_card,
    will_sort,
)
from rsc.admin.transaction_channels import Fate, Listed, Planned, plan_channels
from rsc.embeds import BlueEmbed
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
from rsc.views import Choice, ConfirmLayoutView, ResultView, api_error_view, send_view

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

CHANNEL_SYNC_REASON = "Syncing franchise transaction channels from API"
RENAME_REASONS = {
    Fate.MARKED: "No active franchise matches this transaction channel",
    Fate.RESTORED: "The franchise of this transaction channel is active again",
}
WORKING = "Running the plan you confirmed. The result replaces this card.\n-# Another sync can't start until this one ends."
# What a player sync's counts card calls the rows it read.
ROWS_READ = {
    SyncKind.PLAYERS: ("playing member", "playing members"),
    SyncKind.FREE_AGENT: ("free agent", "free agents"),
    SyncKind.DRAFT_ELIGIBLE: ("draft eligible player", "draft eligible players"),
}


@dataclass(frozen=True)
class PreparedSync:
    job: SyncJob[Any]
    # The confirm card's preview, kept above the "started" card.
    preview: PlanCard | None = None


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


def nonplaying_card(plan: NonPlayingSyncPlan) -> PlanCard:
    card = PlanCard(TITLES[SyncKind.NONPLAYING])
    card.separator()
    card.text(
        f"**{len(plan.targets):,}** of {plural(plan.scanned, 'server member', 'server members')} hold a league role or a nickname prefix, "
        "or are a GM or AGM, and have no league player row that counts as playing. "
        "Each will lose their tier and player roles, and anyone who is not a GM or AGM also loses their "
        "franchise role and the prefix on their nickname."
    )
    card.section("Losing a Prefix", [m.mention for m in plan.losing_prefix])
    return card


def counts_card(job: SyncJob[Any]) -> PlanCard:
    """How many members a player sync will check. The per-member detail is what a dry run is for."""
    one, many = ROWS_READ[job.kind]
    card = PlanCard(TITLES[job.kind], f"{plural(len(job.targets) + len(job.missing), one, many)} read from the API")
    card.separator()
    synced = len(job.targets)
    card.text(f"**{synced:,}** {'member' if synced == 1 else 'members'} in the server will have their roles and nickname set from the API.")
    if missing := len(job.missing):
        card.text(f"**{missing:,}** {'is' if missing == 1 else 'are'} not in the server and skipped. The summary card lists them.")
    return card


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


def _failure(title: str, description: str) -> ResultView:
    return ResultView(title=title, description=description, colour=discord.Colour.red())


class _Reply:
    """The command's one ephemeral message.

    The first card replaces the "thinking" message a defer leaves, as a followup, and each
    later card edits it. No card pings anyone: a mention in a Components V2 text display would.
    """

    def __init__(self, interaction: discord.Interaction):
        self.interaction = interaction
        self.shown = False

    async def show(self, view: discord.ui.LayoutView) -> None:
        if self.shown:
            await self.interaction.edit_original_response(view=view, allowed_mentions=NO_PINGS)
        else:
            await send_view(self.interaction, view, allowed_mentions=NO_PINGS)
            self.shown = True

    async def confirm(self, view: ConfirmLayoutView) -> Choice | None:
        """Show the prompt and wait for a button. None after a timeout."""
        await self.show(view)
        with waiting_for_staff():
            await view.wait()
        return view.choice

    async def defer(self) -> None:
        # Reading the API takes far past the 3 second window to answer the command.
        await self.interaction.response.defer(ephemeral=True)


def _confirm_view(
    interaction: discord.Interaction,
    card: PlanCard,
    working_title: str,
    *,
    working_description: str = WORKING,
    deletes: int = 0,
    dry_run_label: str | None = None,
) -> ConfirmLayoutView:
    """The sync's preview with its buttons. A plan that deletes gets a red stripe and a red button that says so."""
    return ConfirmLayoutView(
        interaction,
        body=card.items(),
        confirm_label=f"Delete {deletes} and sync" if deletes else "Confirm",
        confirm_style=discord.ButtonStyle.danger if deletes else discord.ButtonStyle.success,
        colour=discord.Colour.red() if deletes else None,
        dry_run_label=dry_run_label,
        working_title=working_title,
        working_description=working_description,
        cancelled_title="Sync Cancelled",
    )


async def _confirm_job(reply: _Reply, job: SyncJob[Any], preview: PlanCard, dry_run: bool, *, offer_dry_run: bool) -> PreparedSync | None:
    """Ask staff to confirm a job built from one read. Dry run runs the same job writing nothing, with no second read."""
    if dry_run:
        return PreparedSync(job.dry(), preview)
    view = _confirm_view(
        reply.interaction,
        preview,
        f"Starting the {TITLES[job.kind]}",
        working_description="Progress and the summary card are posted in this channel.",
        dry_run_label="Dry run" if offer_dry_run else None,
    )
    match await reply.confirm(view):
        case Choice.CONFIRM:
            return PreparedSync(job, preview)
        case Choice.DRY_RUN:
            return PreparedSync(job.dry(), preview)
        case _:
            return None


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

    @staticmethod
    async def _hold(interaction: discord.Interaction, kind: SyncKind, run: Callable[[discord.Guild, _Reply], Awaitable[None]]) -> None:
        """Run a sync while it holds the guild, so a second sync is refused. A failed read or bad data ends on a red card."""
        guild = interaction.guild
        if not guild:
            return

        reply = _Reply(interaction)
        try:
            with hold_guild(guild.id, SyncHolder(kind, interaction.user.mention)):
                try:
                    await run(guild, reply)
                except RscException as exc:
                    await reply.show(api_error_view(exc))
                except (RuntimeError, SyncRefusedError) as exc:
                    await reply.show(_failure("Error", str(exc)))
        except SyncAlreadyRunningError as exc:
            await reply.show(_failure("Sync Already Running", already_running_text(exc.holder)))

    async def _run_sync(
        self, interaction: discord.Interaction, kind: SyncKind, prepare: Callable[[discord.Guild, _Reply], Awaitable[PreparedSync | None]]
    ) -> None:
        """Hold the guild, read what to sync, then run the job and post its summary card.

        `prepare` answers the interaction, with a defer and then a confirmation or a card, before it returns.
        """

        async def run(guild: discord.Guild, reply: _Reply) -> None:
            with sync_run(kind, guild) as stats:
                prepared = await prepare(guild, reply)
                if prepared is None:
                    return

                if kind is SyncKind.MEMBER:
                    ((member, _),) = prepared.job.targets
                    report = await prepared.job.run(stats)
                    card = summary_card(report, interaction.user.mention, subject=member.mention)
                    await interaction.followup.send(view=card, allowed_mentions=NO_PINGS)
                    return

                await self._run_in_channel(reply, prepared, stats)

        await self._hold(interaction, kind, run)

    @staticmethod
    async def _run_in_channel(reply: _Reply, prepared: PreparedSync, stats: SyncStats) -> None:
        job = prepared.job
        interaction = reply.interaction
        channel = interaction.channel
        progress = SyncProgress(job.kind, interaction.user, dry_run=job.dry_run)
        if not (isinstance(channel, discord.abc.Messageable) and await progress.post(channel, len(job.targets))):
            await reply.show(
                _failure("Sync Not Started", "The bot cannot post in this channel, so the sync did not start. Nobody was changed.")
            )
            return

        # The last use of the interaction. Its token expires after 15 minutes and a run can take longer.
        if job.dry_run:
            title, description = "Dry Run Started", "Nobody is changed. Progress and the summary card are posted in this channel."
        else:
            title, description = f"{TITLES[job.kind]} Started", "Progress and the summary card are posted in this channel."
        if prepared.preview is None:
            started = ResultView(title=title, description=description, colour=discord.Colour.blue())
        else:
            prepared.preview.separator()
            prepared.preview.text(f"**{title}**\n{description}")
            started = prepared.preview.view(discord.Colour.blue())
        try:
            await reply.show(started)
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
        await self._hold(interaction, SyncKind.TIERS, lambda guild, reply: self._sync_tiers(reply, guild, chatcategory, scorecategory))

    async def _sync_tiers(
        self,
        reply: _Reply,
        guild: discord.Guild,
        chat_category: discord.CategoryChannel | None,
        score_category: discord.CategoryChannel | None,
    ) -> None:
        await reply.defer()
        tiers = await self.tiers(guild)
        named = [(t.name, t.color) for t in tiers if t.name]
        if len(named) != len(tiers):
            raise SyncRefusedError("API returned malformed tier data. One or more tiers have no name.")
        try:
            staff = StaffRoles(await utils.get_league_role(guild), await utils.get_gm_role(guild), await utils.get_agm_role(guild))
        except ValueError as exc:
            raise SyncRefusedError(f"{exc}. Run `/admin sync requiredroles` first.") from exc

        plan = plan_tiers(guild, named, staff, score_category=score_category, chat_category=chat_category)
        if plan.changes_nothing():
            return await reply.show(tiers_unchanged_card(plan).view(discord.Colour.blue()))
        if await reply.confirm(_confirm_view(reply.interaction, tier_card(plan), "Syncing Tiers")) is not Choice.CONFIRM:
            return

        log.info("Syncing tier roles and channels", guild=guild)
        started = monotonic()
        made: dict[str, str] = {}
        icons_allowed = "ROLE_ICONS" in guild.features
        for steps in plan.tiers:
            log.debug("Syncing %s roles", steps.name, guild=guild)
            tier_role = await _tier_role(guild, steps.role, made)
            fa_icon = None
            if icons_allowed and steps.fa_role.role is None and (fa_img_path := await utils.fa_img_path_from_tier(steps.name, tiny=True)):
                fa_icon = fa_img_path.read_bytes()
            fa_role = await _tier_role(guild, steps.fa_role, made, icon=fa_icon)

            for planned, overwrites in (
                (steps.score, score_overwrites(guild, staff.league, tier_role, fa_role, staff.gm, staff.agm)),
                (steps.chat, chat_overwrites(guild, tier_role, fa_role, staff.gm)),
            ):
                if planned is None:
                    continue
                if planned.channel is None:
                    log.debug("Creating tier channel %s", planned.name, guild=guild)
                    channel = await guild.create_text_channel(
                        name=planned.name, category=planned.category, overwrites=overwrites, reason="Syncing tier channels from API"
                    )
                    made[planned.name] = channel.mention
                elif planned.reset and isinstance(planned.channel, discord.TextChannel):
                    log.debug("Resetting the overwrites of %s", planned.name, guild=guild)
                    await planned.channel.edit(overwrites=overwrites)

        await reply.show(tier_card(plan, Done(monotonic() - started, made)).view(discord.Colour.blue()))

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
        await self._hold(
            interaction,
            SyncKind.TRANSACTION_CHANNELS,
            lambda guild, reply: self._sync_transaction_channels(reply, guild, category, delete_stale),
        )

    async def _sync_transaction_channels(
        self, reply: _Reply, guild: discord.Guild, category: discord.CategoryChannel, delete_stale: bool
    ) -> None:
        await reply.defer()
        plan = await self._plan_transaction_channels(guild, category, delete_stale)
        if plan.changes_nothing():
            return await reply.show(transaction_channels_unchanged_card(plan).view(discord.Colour.blue()))

        view = _confirm_view(
            reply.interaction, transaction_channel_card(plan), "Syncing Transaction Channels", deletes=len(plan.channels.deleted)
        )
        if await reply.confirm(view) is not Choice.CONFIRM:
            return

        if fingerprint(listed_channels(category)) != plan.fingerprint:
            return await reply.show(
                _failure(
                    "Category Changed",
                    f"Channels in {category.name} were added, removed or renamed after you saw the preview. "
                    "Nothing was changed. Run the command again to see a new plan.",
                )
            )
        done = await self._apply_transaction_channels(guild, plan)
        await reply.show(transaction_channel_card(plan, done).view(discord.Colour.blue()))

    async def _plan_transaction_channels(
        self, guild: discord.Guild, category: discord.CategoryChannel, delete_stale: bool
    ) -> TransactionChannelPlan:
        franchises = await self.franchises(guild)
        owners: dict[str, FranchiseList] = {}
        elsewhere: list[discord.TextChannel] = []
        for f in franchises:
            if not f.name:
                log.error("Franchise %d has no name.", f.id)
                raise SyncRefusedError(f"Franchise {f.id} has no name in the API. Nothing was changed.")
            owners[await self.get_franchise_transaction_channel_name(f.name)] = f
            channel = await self.get_franchise_transaction_channel(guild, f.name)
            if channel and channel.category_id != category.id:
                elsewhere.append(channel)

        shown = listed_channels(category)
        channels = plan_channels(
            [Listed(c.id, c.name, isinstance(c, discord.TextChannel)) for c in shown],
            owners.keys(),
            elsewhere={c.name for c in elsewhere},
            delete_stale=delete_stale,
        )

        def gm_id(name: str) -> int | None:
            gm = owners[name].gm
            return gm.discord_id if gm else None

        text = {c.id: c for c in shown if isinstance(c, discord.TextChannel)} | {c.id: c for c in elsewhere}
        entries = [*active_entries(channels), *(Planned(c.name, Fate.FOUND, c.id) for c in elsewhere)]
        gm_access, gm_missing = gm_access_needed(guild, [(e, text.get(e.id) if e.id is not None else None, gm_id(e.name)) for e in entries])
        return TransactionChannelPlan(
            category=category,
            franchises=len(franchises),
            channels=channels,
            moved=will_sort(channels.listing, {c.id: c.position for c in shown}),
            gm_access=tuple(gm_access),
            gm_missing=tuple(gm_missing),
            elsewhere=tuple(elsewhere),
            fingerprint=fingerprint(shown),
        )

    async def _apply_transaction_channels(self, guild: discord.Guild, plan: TransactionChannelPlan) -> Done:
        """Carry out the plan staff confirmed, and nothing else."""
        started = monotonic()
        by_id: dict[int, discord.TextChannel | discord.ForumChannel] = {c.id: c for c in listed_channels(plan.category)}
        by_id.update((c.id, c) for c in plan.elsewhere)
        for gone in plan.channels.deleted:
            log.info("Deleting stale transaction channel: %s", gone.name, guild=guild)
            await by_id[gone.id].delete(reason="Removing stale franchise transaction channels during API sync")

        ordered: list[discord.TextChannel | discord.ForumChannel] = []
        created: dict[str, discord.TextChannel] = {}
        for entry in plan.channels.listing:
            if entry.id is None:
                log.info("Creating new transaction channel: %s", entry.name, guild=guild)
                created[entry.name] = await self._create_transaction_channel(guild, plan.category, entry.name, reason=CHANNEL_SYNC_REASON)
                ordered.append(created[entry.name])
                continue
            channel = by_id[entry.id]
            if entry.fate in RENAME_REASONS:
                log.info("Renaming transaction channel %s to %s", channel.name, entry.name, guild=guild)
                await channel.edit(name=entry.name, reason=RENAME_REASONS[entry.fate])
            ordered.append(channel)

        # Discord shows a category's channels by position, then by ID. The plan predicted this from the
        # positions it saw. Channels made just now have real positions, so the order is checked again.
        moved = sorted(ordered, key=lambda c: (c.position, c.id)) != ordered
        if moved:
            log.info("Sorting the channels of %s", plan.category.name, guild=guild)
            # One request, numbered from 0 as `TextChannel.move` numbers a category. A `move` per channel would
            # read positions from a cache that has not caught up with the move before it.
            positions: list[ChannelPositionUpdate] = [{"id": c.id, "position": position} for position, c in enumerate(ordered)]
            await guild._state.http.bulk_channel_update(guild.id, positions, reason="Sorting franchise transaction channels")

        welcomes: dict[str, str] = {}
        for access in plan.gm_access:
            channel = by_id[access.channel.id] if access.channel.id is not None else created[access.channel.name]
            if isinstance(channel, discord.TextChannel) and (
                welcome := await self._grant_gm_access(guild, channel, access.gm, reason=CHANNEL_SYNC_REASON)
            ):
                welcomes[access.channel.name] = welcome
        made = {name: channel.mention for name, channel in created.items()}
        return Done(monotonic() - started, made, sorted=moved, welcomes=welcomes)

    @_sync.command(
        name="nonplaying",
        description="Sync all non playing discord members. (Slow)",
    )
    @app_commands.describe(dryrun="Do not modify any users.")
    async def _sync_nonplaying_cmd(self, interaction: discord.Interaction, dryrun: bool = False):
        await self._run_sync(interaction, SyncKind.NONPLAYING, lambda guild, reply: self._prepare_nonplaying(reply, guild, dryrun))

    async def _prepare_nonplaying(self, reply: _Reply, guild: discord.Guild, dry_run: bool) -> PreparedSync | None:
        await reply.defer()
        read = await self._read_league(guild)
        # With no playing members, every member with a league role would be stripped.
        if not read.has_playing_member():
            await reply.show(_failure("Error", "No league players were read from the API. Nobody was changed."))
            return None
        plan = await plan_nonplaying(guild, read)
        job = await self._nonplaying_job(guild, read, plan)
        return await _confirm_job(reply, job, nonplaying_card(plan), dry_run, offer_dry_run=False)

    @_sync.command(
        name="players",
        description="Sync all league players in discord members. (Slow)",
    )
    @app_commands.describe(dryrun="Do not modify any users.")
    async def _sync_players_cmd(self, interaction: discord.Interaction, dryrun: bool = False):
        await self._run_sync(interaction, SyncKind.PLAYERS, lambda guild, reply: self._prepare_players(reply, guild, dryrun))

    async def _prepare_players(self, reply: _Reply, guild: discord.Guild, dry_run: bool) -> PreparedSync | None:
        await reply.defer()
        job = self._league_player_job(guild, SyncKind.PLAYERS, await self._read_league(guild))
        return await _confirm_job(reply, job, counts_card(job), dry_run, offer_dry_run=True)

    @_sync.command(
        name="member",
        description="Sync an individual member from the API to discord",
    )
    @app_commands.describe(member="RSC Discord member to sync")
    async def _sync_member_cmd(self, interaction: discord.Interaction, member: discord.Member):
        await self._run_sync(interaction, SyncKind.MEMBER, lambda guild, _reply: self._prepare_member(interaction, guild, member))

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
        await self._run_sync(interaction, SyncKind.FREE_AGENT, lambda guild, reply: self._prepare_free_agents(reply, guild, dryrun))

    async def _prepare_free_agents(self, reply: _Reply, guild: discord.Guild, dry_run: bool) -> PreparedSync | None:
        await reply.defer()
        tiers: list[Tier] = await api_read(self.tiers(guild))
        if not tiers:
            await reply.show(_failure(TITLES[SyncKind.FREE_AGENT], "League has no tiers configured."))
            return None

        agm_map = await api_read(self.agm_franchise_map(guild))
        rows = [row for status in (Status.FREE_AGENT, Status.PERM_FA) async for row in api_pages(self.paged_players(guild, status=status))]
        targets, missing = members_in_guild(guild, rows)

        async def sync_one(member: discord.Member, row: "LeaguePlayer") -> None:
            await update_free_agent_discord(
                guild=guild, player=member, league_player=row, tiers=tiers, agm_franchise=agm_map.get(member.id)
            )

        job = SyncJob(SyncKind.FREE_AGENT, guild, targets, sync_one, missing=missing)
        return await _confirm_job(reply, job, counts_card(job), dry_run, offer_dry_run=True)

    @_sync.command(
        name="drafteligible",
        description="Sync all draft eligible players in discord",
    )
    @app_commands.describe(dryrun="Do not modify any users.")
    async def _sync_drafteligible_cmd(self, interaction: discord.Interaction, dryrun: bool = False):
        await self._run_sync(interaction, SyncKind.DRAFT_ELIGIBLE, lambda guild, reply: self._prepare_draft_eligible(reply, guild, dryrun))

    async def _prepare_draft_eligible(self, reply: _Reply, guild: discord.Guild, dry_run: bool) -> PreparedSync | None:
        await reply.defer()
        title = TITLES[SyncKind.DRAFT_ELIGIBLE]
        rows = [row async for row in api_pages(self.paged_players(guild, status=Status.DRAFT_ELIGIBLE))]
        if not rows:
            await reply.show(
                ResultView(title=title, description="There are no draft eligible players to sync.", colour=discord.Colour.blue())
            )
            return None

        tiers: list[Tier] = await api_read(self.tiers(guild))
        if not tiers:
            await reply.show(_failure(title, "League has no configured tiers."))
            return None

        agm_map = await api_read(self.agm_franchise_map(guild))
        targets, missing = members_in_guild(guild, rows)

        async def sync_one(member: discord.Member, row: "LeaguePlayer") -> None:
            await update_draft_eligible_discord(
                guild=guild, player=member, league_player=row, tiers=tiers, agm_franchise=agm_map.get(member.id)
            )

        job = SyncJob(SyncKind.DRAFT_ELIGIBLE, guild, targets, sync_one, missing=missing)
        return await _confirm_job(reply, job, counts_card(job), dry_run, offer_dry_run=True)

    @_sync.command(
        name="franchiseroles",
        description="Create any missing franchise roles",
    )
    async def _validate_franchise_roles(
        self,
        interaction: discord.Interaction,
    ):
        await self._hold(interaction, SyncKind.FRANCHISE_ROLES, lambda guild, reply: self._sync_franchise_roles(reply, guild))

    async def _sync_franchise_roles(self, reply: _Reply, guild: discord.Guild) -> None:
        await reply.defer()
        plan = await plan_franchise_roles(guild, await self.franchises(guild))
        if plan.changes_nothing():
            return await reply.show(franchise_roles_unchanged_card(plan).view(discord.Colour.blue()))
        if (
            await reply.confirm(_confirm_view(reply.interaction, franchise_role_card(plan), "Syncing Franchise Roles"))
            is not Choice.CONFIRM
        ):
            return

        started = monotonic()
        made: dict[str, str] = {}
        icons_allowed = "ROLE_ICONS" in guild.features
        for new in plan.create:
            log.info("Creating new franchise role: %s", new.name, guild=guild)
            if icons_allowed and new.logo is not None:
                role = await guild.create_role(
                    name=new.name,
                    hoist=True,
                    display_icon=new.logo,
                    permissions=const.FRANCHISE_ROLE_PERMS,
                    reason="Syncing franchise roles from API",
                )
            else:
                role = await guild.create_role(
                    name=new.name, hoist=True, permissions=const.FRANCHISE_ROLE_PERMS, reason="Syncing franchise roles from API"
                )
            made[new.name] = role.mention
        for rename in plan.rename:
            log.info("Changing franchise role: %s", rename.role.name, guild=guild)
            await rename.role.edit(name=rename.name)

        await reply.show(franchise_role_card(plan, Done(monotonic() - started, made)).view(discord.Colour.blue()))


async def _tier_role(guild: discord.Guild, planned: TierRole, made: dict[str, str], *, icon: bytes | None = None) -> discord.Role:
    """The tier role as planned: created, recoloured, or as it is."""
    if planned.role is None:
        role = await guild.create_role(
            name=planned.name,
            hoist=False,
            display_icon=icon or discord.utils.MISSING,
            permissions=const.GENERIC_ROLE_PERMS,
            color=planned.colour or discord.Color.default(),
            reason="Syncing tier roles from API.",
        )
        made[planned.name] = role.mention
        return role
    if (colour := planned.new_colour) is not None:
        await planned.role.edit(colour=colour)
    return planned.role
