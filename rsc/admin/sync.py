import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import time
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import tasks
from redbot.core import app_commands

from rsc import const
from rsc.admin import AdminMixIn
from rsc.admin.models import NonPlayingChange, NonPlayingSyncPlan
from rsc.admin.sync_job import (
    NO_PINGS,
    TITLES,
    SyncAlreadyRunningError,
    SyncHolder,
    SyncJob,
    SyncProgress,
    already_running_text,
    hold_guild,
    summary_card,
)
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
from rsc.transactions.roles import (
    update_draft_eligible_discord,
    update_free_agent_discord,
    update_league_player_discord,
    update_nonplaying_discord,
    update_nonplaying_gm_discord,
)
from rsc.transactions.writer import SyncKind, SyncStats, api_pages, api_read, apply_member_changes, sync_run, waiting_for_staff
from rsc.utils import utils

if TYPE_CHECKING:
    from rscapi.models.league_player import LeaguePlayer
    from rscapi.models.member import Member as RSCMember
    from rscapi.models.tier import Tier

    from rsc.franchises.franchises import FranchiseStaff

logger = logging.getLogger("red.rsc.admin.sync")
log = GuildLogAdapter(logger)


SYNC_LOOP_TIME = time(hour=7)  # 7:00 AM UTC
NIGHTLY_GUILD_ID = 395806681994493964
NIGHTLY_HOLDER = "the bot"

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


def members_in_guild(guild: discord.Guild, rows: list["LeaguePlayer"]) -> tuple[list[tuple[discord.Member, "LeaguePlayer"]], int]:
    """Each row's member, and how many active rows have no member in the server."""
    targets: list[tuple[discord.Member, LeaguePlayer]] = []
    missing = 0
    for row in rows:
        discord_id = row.player.discord_id if row.player else None
        member = guild.get_member(discord_id) if discord_id else None
        if member:
            targets.append((member, row))
        elif row.status not in (Status.DROPPED, Status.FORMER):
            missing += 1
            log.warning("League player %s (%s) is not in the server.", row.player.name if row.player else row.id, discord_id, guild=guild)
    return targets, missing


async def sync_league_row(
    guild: discord.Guild,
    member: discord.Member,
    row: "LeaguePlayer",
    *,
    tiers: list["Tier"],
    staff: "FranchiseStaff",
    devleague: bool = False,
) -> None:
    franchise = None
    if row.status == Status.UNSIGNED_GM:
        franchise = staff.gms.get(member.id)
        if franchise is None:
            raise ValueError("They are an unsigned GM, but no franchise in the API has them as GM.")
    await update_league_player_discord(
        guild=guild,
        player=member,
        league_player=row,
        franchise=franchise,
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
                with hold_guild(guild.id, SyncHolder(SyncKind.NIGHTLY, NIGHTLY_HOLDER)), sync_run(SyncKind.NIGHTLY, guild) as stats:
                    job = await self._league_player_job(guild, SyncKind.NIGHTLY, devleague=True)
                    await job.run(stats)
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

    async def _league_player_job(
        self, guild: discord.Guild, kind: SyncKind, *, dry_run: bool = False, devleague: bool = False
    ) -> SyncJob["LeaguePlayer"]:
        tiers = await api_read(self.tiers(guild))
        # One read gives every GM and AGM, for the whole run.
        staff = await api_read(self.franchise_staff(guild))
        rows = [row async for row in api_pages(self.effective_players(guild))]
        targets, missing = members_in_guild(guild, rows)

        async def sync_one(member: discord.Member, row: "LeaguePlayer") -> None:
            dev = devleague and await self.should_get_devleague_role(member)
            await sync_league_row(guild, member, row, tiers=tiers, staff=staff, devleague=dev)

        return SyncJob(kind, guild, targets, sync_one, dry_run=dry_run, skipped=missing)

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
            started = BlueEmbed(title="Dry Run Started", description="What a live run would change is posted in this channel.")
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

    _sync = app_commands.Group(
        name="sync",
        description="Sync API data to Discord",
        parent=AdminMixIn._admin,
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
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
        description="Create any missing franchise transaction channels",
    )
    @app_commands.describe(
        category="Category that holds the franchise transaction channels",
        delete_stale="Delete channels that match no active franchise",
    )
    async def _validate_transaction_channels(
        self,
        interaction: discord.Interaction,
        category: discord.CategoryChannel,
        delete_stale: bool = False,
    ):
        added: list[discord.TextChannel] = []
        deleted: list[str] = []
        existing: list[discord.TextChannel] = []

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
        channel_names = []

        for f in franchises:
            if not f.name:
                log.error("Franchise %d has no name.", f.id)
                await interaction.edit_original_response(embed=ErrorEmbed(description=f"Franchise {f.id} has no name in the API..."))
                return

            channel_names.append(await self.get_franchise_transaction_channel_name(f.name))

        if delete_stale:
            franchise_channel_names = set(channel_names)

            for channel in category.text_channels:
                if channel.name in franchise_channel_names:
                    continue

                log.info("Deleting stale transaction channel: %s", channel.name, guild=guild)
                deleted.append(channel.name)
                await channel.delete(reason="Removing stale franchise transaction channels during API sync")

        for f in franchises:
            if not f.name:
                log.error("Franchise %d has no name.", f.id)
                await interaction.edit_original_response(embed=ErrorEmbed(description=f"Franchise {f.id} has no name in the API..."))
                return

            channel = await self.get_franchise_transaction_channel(guild, f.name)

            if channel:
                log.debug("Found transaction channel: %s", channel.name, guild=guild)
                existing.append(channel)
            else:
                channel_name = await self.get_franchise_transaction_channel_name(f.name)
                log.info("Creating new transaction channel: %s", channel_name, guild=guild)
                content = None
                gm = None

                # Default Permissions
                overwrites: dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite] = {
                    guild.default_role: discord.PermissionOverwrite(view_channel=False)
                }

                # Add Transactions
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

                # Add GM
                if f.gm and f.gm.discord_id:
                    gm = guild.get_member(f.gm.discord_id)

                if gm:
                    content = f"Welcome to your new transaction channel {gm.mention}"
                    overwrites[gm] = discord.PermissionOverwrite(
                        view_channel=True,
                        send_messages=True,
                        attach_files=True,
                        read_messages=True,
                        embed_links=True,
                        read_message_history=True,
                        add_reactions=True,
                    )

                channel = await guild.create_text_channel(
                    name=channel_name,
                    category=category,
                    overwrites=overwrites,
                    reason="Syncing franchise transaction channels from API",
                )

                # Ping GM
                if content:
                    await channel.send(
                        content=content,
                        allowed_mentions=discord.AllowedMentions(users=True),
                    )
                added.append(channel)

        added.sort(key=lambda x: x.name)
        existing.sort(key=lambda x: x.name)
        embed = BlueEmbed(
            title="Franchise Transaction Channel Sync",
            description=f"Successfully synced {len(franchises)} transaction channels to the RSC discord.",
        )
        if existing:
            embed.add_field(
                name="Found",
                value="\n".join([r.mention for r in existing]),
                inline=True,
            )
        if added:
            embed.add_field(name="Created", value="\n".join([r.mention for r in added]), inline=True)
        if delete_stale and deleted:
            embed.add_field(name="Deleted", value="\n".join(deleted), inline=True)

        await interaction.edit_original_response(embed=embed)

    @_sync.command(
        name="nonplaying",
        description="Sync all non playing discord members. (Slow)",
    )
    @app_commands.describe(dryrun="Do not modify any users.")
    async def _sync_nonplaying_cmd(self, interaction: discord.Interaction, dryrun: bool = False):
        await self._run_sync(interaction, SyncKind.NONPLAYING, lambda guild: self._prepare_nonplaying(interaction, guild, dryrun))

    async def _prepare_nonplaying(self, interaction: discord.Interaction, guild: discord.Guild, dry_run: bool) -> PreparedSync | None:
        # Working out the plan pages every API member, far past the 3 second
        # window to answer the command.
        await interaction.response.defer(ephemeral=True)

        # GMs and AGMs are fetched once for the whole run. Non-playing staff are
        # the population this command exists to get right, and they have no
        # league player to read a franchise off.
        log.debug("Fetching tiers", guild=guild)
        tiers: list[Tier] = await api_read(self.tiers(guild))
        log.debug("Fetching GMs and AGMs", guild=guild)
        staff = await api_read(self.franchise_staff(guild))
        log.debug("Fetching league players", guild=guild)
        playing = {did async for row in api_pages(self.effective_players(guild)) if is_playing(row) and (did := row.player.discord_id)}
        # With no playing members, the plan would strip everyone it visits.
        if not playing:
            await interaction.edit_original_response(
                embed=ErrorEmbed(description="No league players were read from the API. Nobody was changed.")
            )
            return None
        plan = await self._plan_nonplaying_sync(guild, staff, playing)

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

        default_roles = await self._get_welcome_roles(guild)

        async def sync_one(member: discord.Member, change: NonPlayingChange) -> None:
            match change:
                case NonPlayingChange.RESET:
                    await sync_without_row(guild, member, tiers=tiers, staff=staff, default_roles=default_roles)
                case NonPlayingChange.REMOVE_AGM_ROLE if plan.agm_role:
                    log.info("Removing stale AGM role: %s (%d)", member.display_name, member.id, guild=guild)
                    await apply_member_changes(member, remove=[plan.agm_role], reason="API has no AGM record for this member")

        job = SyncJob(SyncKind.NONPLAYING, guild, plan.changes(), sync_one, dry_run=dry_run)
        return PreparedSync(job, preview)

    async def _plan_nonplaying_sync(self, guild: discord.Guild, staff: "FranchiseStaff", playing: set[int]) -> NonPlayingSyncPlan:
        """Work out who `/admin sync nonplaying` would change. Reads only."""
        plan = NonPlayingSyncPlan()
        api_member: RSCMember
        async for api_member in api_pages(self.paged_members(guild=guild, per_page=250)):
            plan.total += 1
            if not api_member.discord_id:
                continue

            # Only a member with no effective league player row is non-playing.
            if api_member.discord_id in playing:
                continue

            m = guild.get_member(api_member.discord_id)
            if not m:
                continue

            plan.targets.append(m)
            # `update_nonplaying_discord` strips any prefix from a non-AGM. A GM
            # is synced as a GM instead, which sets their franchise prefix.
            if m.id not in staff.agms and m.id not in staff.gms and await utils.get_prefix(m):
                plan.losing_prefix.append(m)

        # Reverse sweep.
        #
        # The loop above can only reconcile members the API returns. Someone
        # holding the Assistant GM role who has no member record at all -- they
        # left the league, or predate the API -- is invisible to it, and the role
        # is the one piece of AGM state nothing else would ever take back.
        #
        # Only the role comes off here. A stale AGM who is still a rostered
        # player legitimately keeps their franchise role and prefix; `/admin sync
        # players` owns the rest of their state. Members the loop syncs are left
        # out, since `update_nonplaying_discord` already removes their role.
        try:
            plan.agm_role = await utils.get_agm_role(guild)
        except ValueError as exc:
            log.warning(f"Skipping stale AGM sweep: {exc}", guild=guild)
        else:
            planned = {m.id for m in plan.targets}
            plan.stale_agms = [m for m in plan.agm_role.members if m.id not in staff.agms and m.id not in planned]

        return plan

    @staticmethod
    def _nonplaying_preview_embed(plan: NonPlayingSyncPlan) -> discord.Embed:
        embed = BlueEmbed(
            title="Non-Playing Sync Preview",
            description=(
                f"**{len(plan.targets)}** of {plan.total} RSC member(s) have no league player row that counts as playing. "
                "Each will lose their tier and player roles, and anyone who is not an AGM also loses their franchise role "
                "and the prefix on their nickname."
            ),
        )
        if plan.losing_prefix:
            embed.add_field(
                name=f"Losing a Prefix ({len(plan.losing_prefix)})",
                value=_mention_list(plan.losing_prefix),
                inline=False,
            )
        if plan.stale_agms:
            embed.add_field(
                name=f"Stale AGM Roles ({len(plan.stale_agms)})",
                value=f"Would remove the AGM role from:\n{_mention_list(plan.stale_agms)}",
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
        return PreparedSync(await self._league_player_job(guild, SyncKind.PLAYERS, dry_run=dry_run))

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
            if row is None:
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

        return PreparedSync(SyncJob(SyncKind.FREE_AGENT, guild, targets, sync_one, dry_run=dry_run, skipped=missing))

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

        return PreparedSync(SyncJob(SyncKind.DRAFT_ELIGIBLE, guild, targets, sync_one, dry_run=dry_run, skipped=missing))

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
