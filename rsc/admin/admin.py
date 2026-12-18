import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

import discord
from discord import app_commands
from discord.app_commands import Transform

from rsc.abc import RSCMixIn
from rsc.admin.modals import BulkRetireModal, LeagueDatesModal
from rsc.admin.models import BulkRetireResult
from rsc.const import MODAL_TIMEOUT
from rsc.db import AdminSettings
from rsc.embeds import (
    ApiExceptionErrorEmbed,
    BlueEmbed,
    EmbedLimits,
    ErrorEmbed,
    ExceptionErrorEmbed,
    GreenEmbed,
    OrangeEmbed,
    SuccessEmbed,
    YellowEmbed,
)
from rsc.exceptions import MalformedTransactionResponse, RscException
from rsc.logs import GuildLogAdapter
from rsc.transactions.roles import update_nonplaying_discord
from rsc.transformers import DateTransformer

if TYPE_CHECKING:
    from rsc.transactions import TransactionMixIn

logger = logging.getLogger("rsc.admin")
log = GuildLogAdapter(logger)

# Ceiling on individual member fetches after chunking. Chunking should resolve
# almost everyone, so exceeding this means something is wrong and we would rather
# report it than serialize hundreds of HTTP calls inside a slash command.
MEMBER_FETCH_LIMIT = 25

# `guild.chunk()` awaits a gateway reply with no timeout of its own, so a dropped
# websocket or resuming shard would hang this command until the interaction token
# expires. Bound it and fall through to the capped per-member fetch instead.
CHUNK_TIMEOUT = 30.0

GM_CHANNEL_OVERWRITE = discord.PermissionOverwrite(
    view_channel=True,
    send_messages=True,
    embed_links=True,
    attach_files=True,
    add_reactions=True,
    use_external_emojis=False,
    read_message_history=True,
    read_messages=True,
    use_application_commands=True,
)


class AdminGroup(app_commands.Group):
    """`/admin` and each of its subgroups.

    The Administrator default permission only hides the group, and a server's Integrations
    settings can show it to anyone. discord.py runs only a command's direct parent's check,
    so every subgroup needs this class, not just `/admin`.
    """

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.permissions.administrator


class AdminMixIn(RSCMixIn):
    def __init__(self):
        log.debug("Initializing AdminMixIn")

        super().__init__()

    async def _post_gm_welcome(self, guild: discord.Guild, tchannel: discord.TextChannel, gm: discord.Member) -> str:
        """Ping the GM in their transaction channel with the configured GM message.

        Callers have already changed the franchise or the channel, so a missing message or a failed send is
        reported to staff, not raised.
        """
        gm_msg = self.store.settings.get(AdminSettings, guild.id).gm_transfer_message
        if not gm_msg:
            return "Not posted. Set one with `/admin franchise transfermessage`."

        try:
            await tchannel.send(
                content=f"{gm.mention}\n\n{gm_msg}",
                allowed_mentions=discord.AllowedMentions(users=True),
            )
        except discord.HTTPException as exc:
            log.warning(f"Unable to post GM transfer message in {tchannel.id}: {exc}", guild=guild)
            return f"Could not post in {tchannel.mention}: {exc.text or exc.status}"
        return f"Posted in {tchannel.mention}"

    async def _create_transaction_channel(
        self, guild: discord.Guild, category: discord.CategoryChannel, name: str, *, reason: str
    ) -> discord.TextChannel:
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
            reason=reason,
        )

    async def _grant_gm_access(self, guild: discord.Guild, channel: discord.TextChannel, gm: discord.Member, *, reason: str) -> str | None:
        """Give the GM their transaction channel, then welcome them as a transfer does.

        Returns how the welcome went for a GM who was let in, or None when they could already see the channel.
        Effective permissions, not the member overwrite, decide that: a GM who sees the channel through a
        role must not be pinged on every sync.
        """
        if channel.permissions_for(gm).view_channel:
            return None

        log.info("Giving %s access to transaction channel %s", gm.id, channel.name, guild=guild)
        await channel.set_permissions(gm, overwrite=GM_CHANNEL_OVERWRITE, reason=reason)
        return await self._post_gm_welcome(guild, channel, gm)

    # Top Level Group

    _admin: app_commands.Group = AdminGroup(
        name="admin",
        description="Admin Only Commands",
        guild_only=True,
        default_permissions=discord.Permissions(administrator=True),
    )

    # Settings

    @_admin.command(name="settings", description="Display RSC Admin settings.")
    async def _admin_settings_cmd(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        intent_role = await self._get_intent_missing_role(guild)
        intent_channel = await self._get_intent_channel(guild)
        intent_missing_msg = self.store.settings.get(AdminSettings, guild.id).intent_missing_msg
        dates = self.store.settings.get(AdminSettings, guild.id).dates
        agm_msg = self.store.settings.get(AdminSettings, guild.id).agm_message
        gm_transfer_msg = self.store.settings.get(AdminSettings, guild.id).gm_transfer_message

        # Intents

        intent_role_fmt = intent_role.mention if intent_role else "None"
        intent_channel_fmt = intent_channel.mention if intent_channel else "None"

        intent_embed = BlueEmbed(
            title="Admin Intent Settings",
            description="Displaying configured settings for RSC Admins",
        )
        intent_embed.add_field(name="Intent Missing Channel", value=intent_channel_fmt, inline=False)
        intent_embed.add_field(name="Intent Missing Role", value=intent_role_fmt, inline=False)
        intent_embed.add_field(
            name="Intent Missing Message",
            value=(intent_missing_msg or "None")[: EmbedLimits.Field.Value],
            inline=False,
        )

        # AGM, GM transfer & Dates

        agm_msg_embed = BlueEmbed(title="Admin AGM Message", description=agm_msg)
        gm_transfer_embed = BlueEmbed(title="Admin GM Transfer Message", description=gm_transfer_msg)
        dates_embed = BlueEmbed(title="Admin Dates Setting", description=dates)

        # The 6000 character total spans every embed in a message, and each
        # configured message can run to thousands of characters.
        messages: list[list[discord.Embed]] = [[]]
        for embed in (intent_embed, agm_msg_embed, gm_transfer_embed, dates_embed):
            if messages[-1] and sum(map(len, messages[-1])) + len(embed) > EmbedLimits.Total:
                messages.append([])
            messages[-1].append(embed)

        await interaction.response.send_message(embeds=messages[0], ephemeral=True)
        for embeds in messages[1:]:
            await interaction.followup.send(embeds=embeds, ephemeral=True)

    @_admin.command(name="dates", description="Configure the dates command output")
    async def _admin_set_dates(self, interaction: discord.Interaction):
        if not interaction.guild:
            return

        dates_modal = LeagueDatesModal(timeout=MODAL_TIMEOUT)
        await interaction.response.send_modal(dates_modal)
        if await dates_modal.wait():
            return

        await self.store.settings.update(AdminSettings, interaction.guild.id, lambda s: s.replace(dates=dates_modal.date_input.value))

    @_admin.command(name="dmstatus", description="Check the status of the bot DM queue")
    async def _admin_dmstatus_cmd(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        helper = self._dm_helper
        status = "Running" if helper.is_running else "Idle"
        processed = helper.success + helper.failed
        desc = (
            f"**Status:** {status}\n"
            f"**Progress:** {processed}/{helper.total}\n"
            f"**Sent:** {helper.success}\n"
            f"**Failed:** {helper.failed}\n"
            f"**Pending:** {helper.pending}\n"
            f"**Scheduled:** {helper.scheduled}"
        )
        if helper.skipped:
            desc += f"\n**Skipped (no longer needed):** {helper.skipped}"
        if helper.cancelled:
            desc += f"\n**Cancelled:** {helper.cancelled}"
        if helper.pending or helper.scheduled:
            desc += "\n\nUse `/admin dmcancel` to abort the remaining queue."

        embed_cls = YellowEmbed if helper.pending > 0 else GreenEmbed
        embed = embed_cls(title="DM Queue Status", description=desc)

        # Name who could not be reached so an admin can follow up manually. The DM
        # queue is shared across features, so this is not scoped to a single batch.
        # The field caps at 1024 chars, so only the first ~23 render regardless of
        # how many are retained - the count in the heading is the honest number.
        unreachable = helper.failed_members
        if unreachable:
            embed.add_field(
                name=f"Recently Undeliverable ({len(unreachable)})",
                value=self._format_truncated_list([f"{m.mention} ({m.id})" for m in unreachable]),
                inline=False,
            )

        await interaction.response.send_message(embed=embed, ephemeral=True)

    @_admin.command(name="dmcancel", description="Abort all pending bot DMs")
    async def _admin_dmcancel_cmd(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        helper = self._dm_helper
        queued = helper.pending + helper.scheduled
        if not queued:
            return await interaction.response.send_message(
                embed=GreenEmbed(title="Nothing To Cancel", description="The DM queue is already empty."),
                ephemeral=True,
            )

        # No confirmation gate on purpose. This is an abort - every second spent
        # confirming is another DM delivered.
        dropped = await helper.purge()
        log.warning(f"{interaction.user} cancelled {dropped} pending DM(s)", guild=guild)

        await interaction.response.send_message(
            embed=OrangeEmbed(
                title="DM Queue Cancelled",
                description=(f"Dropped **{dropped}** pending DM(s).\n\nA message already being sent when you ran this may still go out."),
            ),
            ephemeral=True,
        )

    @_admin.command(name="bulkretire", description="Bulk retire players by Discord ID")
    async def _admin_bulk_retire_cmd(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            return

        bulk_modal = BulkRetireModal(timeout=MODAL_TIMEOUT)
        await interaction.response.send_modal(bulk_modal)
        timed_out = await bulk_modal.wait()
        if timed_out or not bulk_modal.interaction:
            return

        modal_interaction = bulk_modal.interaction
        await modal_interaction.response.defer(ephemeral=True, thinking=True)

        discord_ids, invalid_ids = bulk_modal.parse_discord_ids()
        if not discord_ids:
            return await modal_interaction.followup.send(
                embed=ErrorEmbed(description="No valid Discord IDs were provided."),
                ephemeral=True,
            )

        try:
            result = await self.bulk_retire_players(
                guild,
                executor=interaction.user,
                discord_ids=discord_ids,
                notes="Bulk retire",
                skipped=[f"`{discord_id}` invalid ID" for discord_id in invalid_ids],
            )
        except RscException as exc:
            return await modal_interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)
        except RuntimeError as exc:
            return await modal_interaction.followup.send(embed=ExceptionErrorEmbed(exc_message=str(exc)), ephemeral=True)

        await modal_interaction.followup.send(embed=self.build_bulk_retire_embed(result), ephemeral=True)

    async def bulk_retire_players(
        self,
        guild: discord.Guild,
        executor: discord.Member,
        discord_ids: list[int],
        notes: str,
        skipped: list[str] | None = None,
    ) -> BulkRetireResult:
        """Retire a batch of players by discord ID, announcing and syncing roles for each.

        Shared by `/admin bulkretire` and the departed player reconciliation in
        `rsc.admin.retire`. Raises `RscException`/`RuntimeError` only from the
        one-time setup below; per-player failures are collected, not raised, so a
        single bad player cannot abort the batch.
        """
        # Fetched once for the batch rather than per retiree.
        tiers = await self.tiers(guild=guild)
        default_roles = await self._get_welcome_roles(guild)
        staff = await self.franchise_staff(guild)

        transactions = cast("TransactionMixIn", self)
        retired_players: list[str] = []
        skipped_players = list(skipped or [])
        failed_players: list[str] = []

        for discord_id in discord_ids:
            member = guild.get_member(discord_id)
            player: discord.Member | discord.User

            if member:
                player = member
            else:
                try:
                    player = await self.bot.fetch_user(discord_id)
                except discord.NotFound:
                    skipped_players.append(f"`{discord_id}` user not found")
                    continue
                except discord.HTTPException as exc:
                    failed_players.append(f"`{discord_id}` lookup failed: {exc}")
                    continue

            try:
                result = await transactions.retire(
                    guild,
                    player=player,
                    executor=executor,
                    notes=notes,
                    override=True,
                )
                log.debug(f"Bulk Retire Result: {result}", guild=guild)

                if member:
                    await update_nonplaying_discord(
                        guild=guild,
                        member=member,
                        tiers=tiers,
                        default_roles=default_roles,
                        gm_franchise=staff.gms.get(member.id),
                        agm_franchise=staff.agms.get(member.id),
                    )

                card = await transactions.build_transaction_card(guild=guild, response=result, player_in=player)
                await transactions.announce_transaction(guild, card)
            except RscException as exc:
                failed_players.append(f"{player.mention}: {exc}")
                continue
            except MalformedTransactionResponse as exc:
                failed_players.append(f"{player.mention}: retired, announcement failed: {exc}")
                continue
            except (discord.HTTPException, AttributeError, ValueError) as exc:
                failed_players.append(f"{player.mention}: retired, Discord update failed: {exc}")
                continue

            retired_players.append(player.mention)

        return BulkRetireResult(retired=retired_players, skipped=skipped_players, failed=failed_players)

    def build_bulk_retire_embed(self, result: BulkRetireResult, title: str = "Bulk Retire Complete") -> discord.Embed:
        description = f"**Retired:** {len(result.retired)}\n**Skipped:** {len(result.skipped)}\n**Failed:** {len(result.failed)}"
        embed_cls = SuccessEmbed if result.retired and not result.skipped and not result.failed else YellowEmbed
        embed = embed_cls(title=title, description=description)

        if result.retired:
            embed.add_field(name="Retired", value=self._format_truncated_list(result.retired), inline=False)
        if result.skipped:
            embed.add_field(name="Skipped", value=self._format_truncated_list(result.skipped), inline=False)
        if result.failed:
            embed.add_field(name="Failed", value=self._format_truncated_list(result.failed), inline=False)

        return embed

    @_admin.command(name="directmessage", description="Send a direct message to a user")
    @app_commands.describe(
        member="Discord member to DM",
        message="Message content to send",
        send_at="Send at a future date/time (e.g. 2025-04-20T18:00)",
    )
    async def _admin_dm_user_cmd(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        message: str,
        send_at: Transform[datetime, DateTransformer] | None = None,
    ):
        guild = interaction.guild
        if not guild:
            return

        # If scheduling, convert naive input to guild timezone then to UTC
        utc_send_at: datetime | None = None
        if send_at is not None:
            guild_tz = await self.timezone(guild)
            if send_at.tzinfo is None:
                send_at = send_at.replace(tzinfo=guild_tz)
            utc_send_at = send_at.astimezone(UTC)
            if utc_send_at <= datetime.now(UTC):
                return await interaction.response.send_message(
                    embed=YellowEmbed(description="Scheduled time must be in the future."),
                    ephemeral=True,
                )

        if utc_send_at:
            await self._dm_helper.enqueue(member, content=message, send_at=utc_send_at)
            local_fmt = discord.utils.format_dt(utc_send_at, style="F")
            await interaction.response.send_message(
                embed=GreenEmbed(description=f"DM to {member.mention} scheduled for {local_fmt}."),
                ephemeral=True,
            )
        else:
            try:
                await member.send(content=message)
            except discord.Forbidden:
                return await interaction.response.send_message(
                    embed=YellowEmbed(description=f"Unable to DM {member.mention}. They may have DMs disabled."),
                    ephemeral=True,
                )
            except discord.HTTPException as exc:
                return await interaction.response.send_message(
                    embed=YellowEmbed(description=f"Failed to DM {member.mention}: {exc}"),
                    ephemeral=True,
                )

            await interaction.response.send_message(
                embed=GreenEmbed(description=f"DM sent to {member.mention}."),
                ephemeral=True,
            )

    # Settings

    async def _get_intent_channel(self, guild: discord.Guild) -> discord.TextChannel | None:
        channel_id = self.store.settings.get(AdminSettings, guild.id).intent_channel
        channel = guild.get_channel(channel_id) if channel_id else None
        if not isinstance(channel, discord.TextChannel):
            return None
        log.debug(f"Intent Channel: {channel}")
        return channel

    async def _get_intent_missing_role(self, guild: discord.Guild) -> discord.Role | None:
        role_id = self.store.settings.get(AdminSettings, guild.id).intent_missing_role
        role = guild.get_role(role_id) if role_id else None
        log.debug(f"Intent Missing Role: {role}")
        return role

    async def _ensure_chunked(self, guild: discord.Guild) -> bool:
        """Populate the member cache, returning whether it can be trusted.

        A cold cache misses for everyone, which turns any `get_member` sweep into
        either one serialized HTTP call per player or a pile of false "not in the
        server" results. Chunking is a single gateway operation that populates the
        whole cache, so callers only have to handle stragglers.
        """
        if guild.chunked:
            return True

        log.debug("Member cache is not chunked. Chunking before resolving members.", guild=guild)
        try:
            await asyncio.wait_for(guild.chunk(), timeout=CHUNK_TIMEOUT)
        except TimeoutError:
            log.warning(f"Chunking timed out after {CHUNK_TIMEOUT}s.", guild=guild)
            return False
        except discord.ClientException as exc:
            log.warning(f"Unable to chunk guild members: {exc}", guild=guild)
            return False
        return True

    async def _resolve_members_by_id(
        self,
        guild: discord.Guild,
        ids: list[int],
        fetch_limit: int = MEMBER_FETCH_LIMIT,
    ) -> tuple[list[discord.Member], list[int], list[int]]:
        """Split discord IDs into DM-able members, players who left, and lookup failures.

        `get_member` is a free cache read but returns None on a cold or partial
        member cache, which would silently drop players who should be DMed. The
        `fetch_member` fallback only costs HTTP on an actual miss, and its
        NotFound cleanly means "left the guild".

        `fetch_limit` bounds the HTTP fallback. The default is sized for a DM
        batch inside a slash command; a league-wide sweep passes a larger cap
        because every genuine departure is necessarily a cache miss.
        """
        # A failed chunk is not fatal here: the per-player `fetch_member` fallback
        # below still resolves everyone, it just costs HTTP instead of a cache read.
        await self._ensure_chunked(guild)

        found: list[discord.Member] = []
        left_guild: list[int] = []
        lookup_failed: list[int] = []
        fetched = 0
        overflow = 0

        for pid in ids:
            member = guild.get_member(pid)
            if member:
                found.append(member)
                continue

            # Bound the per-player HTTP fallback. Anything past the cap is reported
            # as a lookup failure rather than silently dropped.
            if fetched >= fetch_limit:
                overflow += 1
                lookup_failed.append(pid)
                continue

            fetched += 1
            try:
                found.append(await guild.fetch_member(pid))
            except discord.NotFound:
                left_guild.append(pid)
            except discord.HTTPException as exc:
                log.warning(f"Unable to fetch member {pid}: {exc}", guild=guild)
                lookup_failed.append(pid)

        # Only warn when the cap actually cost us something. Hitting it exactly,
        # with nothing left over, degraded nothing.
        if overflow:
            log.warning(
                f"Hit the member fetch limit ({fetch_limit}). {overflow} cache miss(es) reported as lookup failures.",
                guild=guild,
            )

        return found, left_guild, lookup_failed

    async def _get_activity_check_missing_role(self, guild: discord.Guild) -> discord.Role | None:
        role_id = self.store.settings.get(AdminSettings, guild.id).activity_check_missing_role
        if not role_id:
            return None
        return guild.get_role(role_id)

    @staticmethod
    def _format_truncated_list(lines: list[str]) -> str:
        if not lines:
            return "None"

        value = "\n".join(lines)
        if len(value) <= 1024:
            return value

        visible_lines: list[str] = []
        remaining_count = len(lines)
        for line in lines:
            suffix = f"\n...and {remaining_count - 1} more"
            candidate = "\n".join([*visible_lines, line])
            if len(candidate) + len(suffix) > 1024:
                break
            visible_lines.append(line)
            remaining_count -= 1

        return "\n".join(visible_lines) + f"\n...and {remaining_count} more"
