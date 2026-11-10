import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import discord
from discord.utils import format_dt
from redbot.core import app_commands

from rsc.admin import AdminMixIn
from rsc.admin.views import DMConfirmView, build_permfa_poll_view
from rsc.db.state.permfa import (
    Answered,
    Blocked,
    Closed,
    CloseThisDm,
    DeliveryOutcome,
    DmRef,
    Inactive,
    NotRecipient,
    PermFAPoll,
    PollDelivery,
    PollRecipient,
    PollResponse,
    StillOpen,
)
from rsc.embeds import (
    ApiExceptionErrorEmbed,
    BlueEmbed,
    EmbedLimits,
    ErrorEmbed,
    GreenEmbed,
    OrangeEmbed,
    YellowEmbed,
)
from rsc.enums import Status
from rsc.exceptions import RscException
from rsc.logs import GuildLogAdapter
from rsc.tiers import TierMixIn
from rsc.utils.dm import DMOutcome

logger = logging.getLogger("red.rsc.admin.permfa_poll")
log = GuildLogAdapter(logger)

POLL_CONFIG_GROUP = "PermFAPoll"
POLL_DURATION = timedelta(hours=72)
# Pause between DM edits while closing a poll. Edits are cheap but a large tier
# should not burst dozens of requests at Discord at once.
SWEEP_EDIT_DELAY = 1.0

# Embeds are sent one per followup, so each only has to fit its own 6000 limit.
# Leave headroom for the title and "(cont.)" field names.
RESULTS_EMBED_BUDGET = EmbedLimits.Total - 500

# Tier and poll id used by `/admin permfa dmtest` buttons. Real tier ids are
# positive and real poll ids are snowflakes, so a preview never matches a poll.
PREVIEW_POLL_ID = 0
CURRENT_ANSWER_FIELD = "Your current answer"


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass
class PollClickResult:
    """What a button press should do to the DM it was pressed on."""

    embed: discord.Embed
    keep_buttons: bool


defaults_poll: dict[str, Any] = {
    "PollId": None,
    "TierId": None,
    "TierName": None,
    "Season": None,
    "CreatedAt": None,
    "ExpiresAt": None,
    "CreatedBy": None,
    "ClosedAt": None,
    "ClosedBy": None,
    "LastRemindAt": None,
    "DmsCleaned": False,
    "Recipients": {},
}


class AdminPermFAPollMixIn(AdminMixIn):
    """Poll a tier's Permanent Free Agents on converting to regular Free Agents.

    One poll is stored per (guild, tier). Answers are recorded from DM buttons
    (`PermFAPollButton`) and can be changed until the poll closes, 72 hours after
    it starts or earlier through `close`. When a poll closes, every DM it sent is
    edited to remove the buttons.

    Closing is driven by one asyncio timer per poll rather than a recurring
    loop, so nothing runs while no poll is waiting to close. Timers are re-armed
    from the database on startup by `setup_permfa_poll_timers`.
    """

    def __init__(self):
        log.debug("Initializing AdminMixIn:PermFAPoll")

        self.config.init_custom(POLL_CONFIG_GROUP, 2)
        self.config.register_custom(POLL_CONFIG_GROUP, **defaults_poll)
        self._permfa_poll_timers: dict[tuple[int, int], asyncio.Task] = {}
        super().__init__()

    _permfa = app_commands.Group(
        name="permfa",
        description="Poll Permanent Free Agents about converting to Free Agents",
        parent=AdminMixIn._admin,
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    # Startup

    async def setup_permfa_poll_timers(self, guild: discord.Guild) -> None:
        """Re-arm close timers for polls that still need their DMs cleaned up.

        Runs from every `setup()`, including reconnects, so arming never
        replaces a live timer. A poll that expired while the bot was down is
        swept straight away.
        """
        now = _now()
        for poll in await self.store.permfa_polls.in_guild(guild.id):
            if poll.dms_cleaned:
                continue
            delay = (poll.expires_at - now).total_seconds() if poll.is_open(now) else 0
            log.debug(f"Arming PermFA poll timer for {poll.tier_name} in {delay}s", guild=guild)
            self._arm_permfa_poll_timer(guild.id, poll.tier_id, delay)

    def cancel_permfa_poll_timers(self) -> None:
        """Cancel every pending close timer. Interrupted sweeps resume on the next load."""
        for task in self._permfa_poll_timers.values():
            task.cancel()
        self._permfa_poll_timers.clear()

    # Commands

    @_permfa.command(name="poll", description="DM a tier's PermFAs asking if they want to convert to Free Agents")
    @app_commands.describe(tier='Tier to poll (Ex: "Elite")')
    @app_commands.autocomplete(tier=TierMixIn.tier_autocomplete)
    async def _permfa_poll_cmd(self, interaction: discord.Interaction, tier: str):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=True)

        tier = tier.capitalize()
        if not await self.is_valid_tier(guild, tier):
            return await interaction.followup.send(embed=ErrorEmbed(description=f"**{tier}** is not a valid tier."), ephemeral=True)

        try:
            tier_id = await self.tier_id_by_name(guild, tier)
            season = await self.current_season(guild)
            players = [p async for p in self.paged_players(guild, status=Status.PERM_FA, tier_name=tier)]
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)
        except ValueError as exc:
            return await interaction.followup.send(embed=ErrorEmbed(description=str(exc)), ephemeral=True)

        existing = await self.store.permfa_polls.get(guild.id, tier_id)
        blocked = self._permfa_poll_blocked_reason(existing)
        if blocked:
            return await interaction.followup.send(embed=ErrorEmbed(description=blocked), ephemeral=True)

        # Keyed by discord id. PermFAs with no discord id cannot be DMed at all.
        by_id = {p.player.discord_id: p for p in players if p.player.discord_id}
        no_discord_id = [p.player.name or f"League player {p.id}" for p in players if not p.player.discord_id]

        if not players:
            return await interaction.followup.send(
                embed=YellowEmbed(title="No PermFAs", description=f"There are no Permanent Free Agents in **{tier}**."),
                ephemeral=True,
            )

        to_dm, left_guild, lookup_failed = await self._resolve_members_by_id(guild, list(by_id))
        if not to_dm:
            return await interaction.followup.send(
                embed=YellowEmbed(
                    title="Nobody To DM",
                    description=(
                        f"All **{len(players)}** PermFA(s) in **{tier}** are unreachable. "
                        "They have left the server, could not be looked up, or have no Discord ID in the API."
                    ),
                ),
                ephemeral=True,
            )

        # Confirmation gate. Nothing is stored or queued until Confirm is pressed.
        desc = (
            f"About to DM **{len(to_dm)}** PermFA(s) in **{tier}** asking if they want to convert to a Free Agent. "
            f"The poll closes **{int(POLL_DURATION.total_seconds() // 3600)} hours** after you confirm.\n\n"
            f"Skipped (left the server): **{len(left_guild)}**\n"
            f"Skipped (lookup failed): **{len(lookup_failed)}**\n"
            f"Skipped (no Discord ID in the API): **{len(no_discord_id)}**"
        )
        if existing:
            desc += (
                f"\n\n\N{WARNING SIGN} This replaces the results of the previous **{tier}** poll started "
                f"{format_dt(existing.created_at, 'F')} by <@{existing.created_by}>."
            )

        confirm_embed = BlueEmbed(title="Confirm PermFA Conversion Poll", description=desc)
        confirm_embed.add_field(
            name="Recipients",
            value=self._format_truncated_list([m.mention for m in to_dm]),
            inline=False,
        )
        if no_discord_id:
            confirm_embed.add_field(name="No Discord ID", value=self._format_truncated_list(no_discord_id), inline=False)

        confirm_view = DMConfirmView(interaction, confirm_embed, loading_title="Queueing PermFA Poll DMs")
        await confirm_view.prompt()
        await confirm_view.wait()

        if not confirm_view.result:
            return

        now = _now()
        poll = PermFAPoll(
            # The command's interaction id is a unique snowflake, so a replaced
            # poll's buttons can never match the new one.
            poll_id=interaction.id,
            guild_id=guild.id,
            tier_id=tier_id,
            tier_name=tier,
            season=season.number if season else None,
            created_at=now,
            expires_at=now + POLL_DURATION,
            created_by=interaction.user.id,
            recipients={m.id: PollRecipient(name=by_id[m.id].player.name or m.display_name, mmr=by_id[m.id].current_mmr) for m in to_dm},
        )

        # Checked again as the poll is stored. The confirm prompt can sit open for a
        # while, and two admins confirming at once must not both start a poll.
        started = await self.store.permfa_polls.start(poll, self._permfa_poll_blocked_reason)
        if isinstance(started, Blocked):
            return await interaction.edit_original_response(embed=ErrorEmbed(description=started.reason), view=None)

        self._arm_permfa_poll_timer(guild.id, tier_id, (poll.expires_at - now).total_seconds(), replace=True)
        log.info(f"{interaction.user} started a PermFA conversion poll for {tier} with {len(to_dm)} recipient(s)", guild=guild)

        for member in to_dm:
            # A fresh view per DM. `send()` stores the view against the message id,
            # so a shared instance would have its cache key rewritten on every send.
            await self._dm_helper.enqueue(
                member,
                embed=self._permfa_poll_dm_embed(guild, poll, poll.recipients[member.id]),
                view=build_permfa_poll_view(guild.id, tier_id, poll.poll_id),
                precheck=self._permfa_poll_precheck(guild.id, tier_id, poll.poll_id),
                on_result=self._permfa_poll_on_result(guild, poll.poll_id, member.id),
            )

        await interaction.edit_original_response(
            embed=GreenEmbed(
                title="PermFA Poll Started",
                description=(
                    f"**{len(to_dm)}** DMs queued for **{tier}**. "
                    f"The poll closes {format_dt(poll.expires_at, 'F')} ({format_dt(poll.expires_at, 'R')}).\n\n"
                    "Use `/admin permfa responses` to see answers and `/admin dmstatus` to track delivery."
                ),
            ),
            view=None,
        )

    @_permfa.command(name="dmtest", description="Send a preview of the PermFA conversion poll DM to a member")
    @app_commands.describe(
        member="Member to send the preview to (yourself, for example)",
        reminder="Preview the reminder version of the DM",
    )
    async def _permfa_dm_test_cmd(self, interaction: discord.Interaction, member: discord.Member, reminder: bool = False):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=True)

        # The preview uses the member's own tier, as the real poll would
        try:
            players = await self.players(guild, discord_id=member.id, limit=1)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)

        league_player = players[0] if players else None
        tier_name = league_player.tier.name if league_player and league_player.tier else None
        if not (league_player and tier_name):
            return await interaction.followup.send(
                embed=ErrorEmbed(description=f"{member.mention} does not have a tier in the API, so there is no tier to preview."),
                ephemeral=True,
            )

        # Only used for the "Season N" wording, so an API failure is not fatal
        try:
            season = await self.current_season(guild)
        except RscException:
            season = None

        now = _now()
        preview = PermFAPoll(
            poll_id=PREVIEW_POLL_ID,
            guild_id=guild.id,
            tier_id=PREVIEW_POLL_ID,
            tier_name=tier_name,
            season=season.number if season else None,
            created_at=now,
            expires_at=now + POLL_DURATION,
            created_by=interaction.user.id,
        )
        embed = self._permfa_poll_dm_embed(
            guild, preview, PollRecipient(name=league_player.player.name or member.display_name), reminder=reminder
        )
        embed.set_footer(text=f"{guild.name} · Test preview, answers are not recorded")

        try:
            # Same view players receive. The preview ids route clicks to
            # `permfa_poll_preview_click`, which never touches a real poll.
            await member.send(embed=embed, view=build_permfa_poll_view(guild.id, PREVIEW_POLL_ID, PREVIEW_POLL_ID))
        except discord.Forbidden:
            return await interaction.followup.send(
                embed=ErrorEmbed(description=f"Unable to DM {member.mention}. Their DMs may be closed."),
                ephemeral=True,
            )

        log.debug(f"{interaction.user} sent a PermFA poll test DM to {member}", guild=guild)
        await interaction.followup.send(
            embed=GreenEmbed(description=f"Test DM sent to {member.mention}. The buttons work, but answers are not recorded."),
            ephemeral=True,
        )

    @_permfa.command(name="responses", description="Show PermFA answers for a tier's conversion poll")
    @app_commands.describe(tier='Tier to show (Ex: "Elite")')
    @app_commands.autocomplete(tier=TierMixIn.tier_autocomplete)
    async def _permfa_responses_cmd(self, interaction: discord.Interaction, tier: str):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=True)

        poll = await self.store.permfa_polls.find(guild.id, tier)
        if not poll:
            return await interaction.followup.send(
                embed=YellowEmbed(description=f"There is no PermFA conversion poll for **{tier.capitalize()}**."),
                ephemeral=True,
            )

        # One embed per message. The 6000 character limit is per message, not per embed.
        for embed in self._permfa_poll_results_embeds(poll):
            await interaction.followup.send(embed=embed, ephemeral=True)

    @_permfa.command(name="remind", description="Re-DM PermFAs who have not answered the conversion poll")
    @app_commands.describe(tier='Tier to remind (Ex: "Elite")')
    @app_commands.autocomplete(tier=TierMixIn.tier_autocomplete)
    async def _permfa_remind_cmd(self, interaction: discord.Interaction, tier: str):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=True)

        poll = await self.store.permfa_polls.find(guild.id, tier)
        if not (poll and poll.is_open(_now())):
            return await interaction.followup.send(
                embed=ErrorEmbed(description=f"There is no open PermFA conversion poll for **{tier.capitalize()}**."),
                ephemeral=True,
            )

        unanswered = [uid for uid, r in poll.recipients.items() if r.response is None]
        if not unanswered:
            return await interaction.followup.send(
                embed=GreenEmbed(description=f"Every PermFA polled in **{poll.tier_name}** has answered."),
                ephemeral=True,
            )

        to_dm, left_guild, lookup_failed = await self._resolve_members_by_id(guild, unanswered)
        if not to_dm:
            return await interaction.followup.send(
                embed=YellowEmbed(
                    title="Nobody To DM",
                    description=(
                        f"All **{len(unanswered)}** PermFA(s) without an answer are unreachable. "
                        "They have left the server or could not be looked up."
                    ),
                ),
                ephemeral=True,
            )

        desc = (
            f"About to remind **{len(to_dm)}** PermFA(s) in **{poll.tier_name}** who have not answered. "
            f"The poll still closes {format_dt(poll.expires_at, 'F')}.\n\n"
            f"Skipped (left the server): **{len(left_guild)}**\n"
            f"Skipped (lookup failed): **{len(lookup_failed)}**"
        )
        if poll.last_remind_at:
            desc += f"\n\n\N{WARNING SIGN} A reminder was already sent {format_dt(poll.last_remind_at, 'R')}."

        confirm_embed = BlueEmbed(title="Confirm PermFA Poll Reminder", description=desc)
        confirm_embed.add_field(name="Recipients", value=self._format_truncated_list([m.mention for m in to_dm]), inline=False)

        confirm_view = DMConfirmView(interaction, confirm_embed, loading_title="Queueing PermFA Poll Reminders")
        await confirm_view.prompt()
        await confirm_view.wait()

        if not confirm_view.result:
            return

        reminded = await self.store.permfa_polls.mark_reminded(guild.id, poll.poll_id, _now())
        if not reminded:
            return await interaction.edit_original_response(
                embed=ErrorEmbed(description=f"The **{poll.tier_name}** poll closed before the reminder was confirmed."),
                view=None,
            )
        poll = reminded

        log.info(f"{interaction.user} queued PermFA poll reminders for {poll.tier_name} to {len(to_dm)} player(s)", guild=guild)

        for member in to_dm:
            await self._dm_helper.enqueue(
                member,
                embed=self._permfa_poll_dm_embed(guild, poll, poll.recipients[member.id], reminder=True),
                view=build_permfa_poll_view(guild.id, poll.tier_id, poll.poll_id),
                precheck=self._permfa_poll_precheck(guild.id, poll.tier_id, poll.poll_id, unanswered_by=member.id),
                on_result=self._permfa_poll_on_result(guild, poll.poll_id, member.id),
            )

        await interaction.edit_original_response(
            embed=GreenEmbed(title="PermFA Poll Reminders Queued", description=f"**{len(to_dm)}** reminder DMs queued."),
            view=None,
        )

    @_permfa.command(name="close", description="Close a tier's PermFA conversion poll early")
    @app_commands.describe(tier='Tier to close (Ex: "Elite")')
    @app_commands.autocomplete(tier=TierMixIn.tier_autocomplete)
    async def _permfa_close_cmd(self, interaction: discord.Interaction, tier: str):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=True)

        poll = await self.store.permfa_polls.find(guild.id, tier)
        closed = await self.store.permfa_polls.close(guild.id, poll.poll_id, interaction.user.id, _now()) if poll else None

        if not closed:
            return await interaction.followup.send(
                embed=ErrorEmbed(description=f"There is no open PermFA conversion poll for **{tier.capitalize()}**."),
                ephemeral=True,
            )

        # Swap the sleeping deadline timer for an immediate sweep
        self._arm_permfa_poll_timer(guild.id, closed.tier_id, 0, replace=True)
        log.info(f"{interaction.user} closed the PermFA conversion poll for {closed.tier_name}", guild=guild)

        await interaction.followup.send(
            embed=GreenEmbed(
                title="PermFA Poll Closed",
                description=(
                    f"The **{closed.tier_name}** poll is closed and no longer accepts answers. "
                    "Buttons are being removed from the DMs in the background.\n\n"
                    "Use `/admin permfa responses` to see the results."
                ),
            ),
            ephemeral=True,
        )

    # Button handling

    def permfa_poll_preview_click(self, message: discord.Message | None, response: PollResponse) -> PollClickResult:
        """Answer a `dmtest` preview. Shows what a player would see and records nothing."""
        base = message.embeds[0] if message and message.embeds else BlueEmbed(title="Free Agent Conversion")
        embed = discord.Embed.from_dict(base.to_dict())
        value = f"**{response.capitalize()}** ({format_dt(_now(), 'R')})"
        idx = next((i for i, f in enumerate(embed.fields) if f.name == CURRENT_ANSWER_FIELD), None)
        if idx is None:
            embed.add_field(name=CURRENT_ANSWER_FIELD, value=value, inline=False)
        else:
            embed.set_field_at(idx, name=CURRENT_ANSWER_FIELD, value=value, inline=False)
        return PollClickResult(embed=embed, keep_buttons=True)

    async def permfa_poll_click(
        self,
        guild: discord.Guild,
        poll_id: int,
        user_id: int,
        response: PollResponse,
    ) -> PollClickResult:
        """Record an answer from a DM button. Database only, so it works before the API is ready."""
        match await self.store.permfa_polls.answer(guild.id, poll_id, user_id, response, _now()):
            case Inactive():
                return PollClickResult(self._permfa_poll_inactive_embed(guild), keep_buttons=False)
            case NotRecipient():
                return PollClickResult(
                    YellowEmbed(title="Free Agent Conversion", description="This poll was not sent to you."),
                    keep_buttons=False,
                )
            case Closed(poll, recipient):
                return PollClickResult(self._permfa_poll_closed_embed(guild, poll, recipient), keep_buttons=False)
            case Answered(poll, recipient):
                log.debug(f"PermFA poll {poll.tier_name}: {user_id} answered {response}", guild=guild)
                return PollClickResult(self._permfa_poll_dm_embed(guild, poll, recipient), keep_buttons=True)

    # DM callbacks

    def _permfa_poll_precheck(
        self,
        guild_id: int,
        tier_id: int,
        poll_id: int,
        unanswered_by: int | None = None,
    ) -> Callable[[], Awaitable[bool]]:
        """Build a send-time check that the poll is still open.

        A batch can sit in the queue for minutes. With `unanswered_by`, a
        reminder is also dropped if that player answered in the meantime.
        """

        async def check() -> bool:
            poll = await self.store.permfa_polls.get(guild_id, tier_id)
            if not (poll and poll.poll_id == poll_id and poll.is_open(_now())):
                return False
            if unanswered_by is not None:
                recipient = poll.recipients.get(unanswered_by)
                return bool(recipient and recipient.response is None)
            return True

        return check

    def _permfa_poll_on_result(
        self,
        guild: discord.Guild,
        poll_id: int,
        user_id: int,
    ) -> Callable[[DMOutcome, discord.Message | None], Awaitable[None]]:
        """Build the DMHelper callback that records delivery and keeps the message id."""

        async def on_result(outcome: DMOutcome, message: discord.Message | None) -> None:
            await self._record_permfa_poll_delivery(guild, poll_id, user_id, outcome, message)

        return on_result

    async def _record_permfa_poll_delivery(
        self,
        guild: discord.Guild,
        poll_id: int,
        user_id: int,
        outcome: DMOutcome,
        message: discord.Message | None,
    ) -> None:
        ref = DmRef(message.channel.id, message.id) if message else None
        match await self.store.permfa_polls.record_delivery(guild.id, poll_id, user_id, DeliveryOutcome(outcome.value), ref, _now()):
            case CloseThisDm(poll, recipient):
                # Sent just as the poll closed. The sweep may already have read its
                # refs, so close this DM here instead of storing it.
                close_now = self._permfa_poll_closed_embed(guild, poll, recipient)
            case Inactive():
                # The poll this DM belongs to was replaced before it went out
                close_now = self._permfa_poll_inactive_embed(guild)
            case _:
                return

        if message:
            with contextlib.suppress(discord.HTTPException):
                await message.edit(embed=close_now, view=None)

    # Close timers and sweep

    def _arm_permfa_poll_timer(self, guild_id: int, tier_id: int, delay: float, *, replace: bool = False) -> None:
        """Schedule the close sweep for a poll.

        A live timer for the same poll is left alone unless `replace` is set,
        so a reconnect re-running `setup()` never interrupts a sweep.
        """
        key = (guild_id, tier_id)
        existing = self._permfa_poll_timers.get(key)
        if existing and not existing.done():
            if not replace:
                return
            existing.cancel()

        task = asyncio.create_task(
            self._permfa_poll_timer(guild_id, tier_id, delay),
            name=f"permfa-poll-close:{guild_id}:{tier_id}",
        )
        self._permfa_poll_timers[key] = task
        task.add_done_callback(partial(self._permfa_poll_timer_done, key))

    async def _permfa_poll_timer(self, guild_id: int, tier_id: int, delay: float) -> None:
        remaining: float | None = delay
        # Loops because the sleep runs on the monotonic clock while the deadline
        # is wall clock time. If they drift and we wake early, sleep the rest.
        while remaining is not None:
            await asyncio.sleep(max(0.0, remaining))
            await self.bot.wait_until_ready()
            remaining = await self._sweep_permfa_poll(guild_id, tier_id)

    def _permfa_poll_timer_done(self, key: tuple[int, int], task: asyncio.Task) -> None:
        if self._permfa_poll_timers.get(key) is task:
            del self._permfa_poll_timers[key]
        if task.cancelled():
            return
        if exc := task.exception():
            # The record stays uncleaned, so the next setup() or close re-arms it
            logger.error(f"PermFA poll close timer failed for guild {key[0]} tier {key[1]}", exc_info=exc)

    async def _sweep_permfa_poll(self, guild_id: int, tier_id: int) -> float | None:
        """Close a poll and strip the buttons from every DM it sent.

        Returns the seconds left if the poll turns out to still be open, or
        None once there is nothing more to do. Safe to re-run: message refs are
        cleared as they are edited, so an interrupted sweep picks up where it
        stopped.
        """
        guild = self.bot.get_guild(guild_id)
        start = await self.store.permfa_polls.begin_sweep(guild_id, tier_id, _now())
        if start is None:
            return None
        if isinstance(start, StillOpen):
            return start.seconds_left
        poll = start.poll

        log.info(f"Closing PermFA poll for {poll.tier_name}. Editing DMs for {len(start.refs)} player(s).", guild=guild)

        # No transaction is open while Discord is edited, so clicks and the DM queue
        # never wait behind a long sweep.
        for uid, refs in start.refs.items():
            embed = self._permfa_poll_closed_embed(guild, poll, poll.recipients[uid])
            for ref in refs:
                try:
                    await self.bot.get_partial_messageable(ref.channel_id).get_partial_message(ref.message_id).edit(embed=embed, view=None)
                except discord.HTTPException as exc:
                    # Any failure is final for this message. Retrying forever
                    # would leave the tier unable to start a new poll.
                    log.debug(f"Unable to close PermFA poll DM {ref.message_id} for {uid}: {exc}", guild=guild)
                await self.store.permfa_polls.forget_dm(poll.poll_id, uid, ref)
                await asyncio.sleep(SWEEP_EDIT_DELAY)

        await self.store.permfa_polls.finish_sweep(poll.poll_id)
        return None

    # Embeds

    def _permfa_poll_dm_embed(
        self,
        guild: discord.Guild,
        poll: PermFAPoll,
        recipient: PollRecipient,
        reminder: bool = False,
    ) -> discord.Embed:
        season = f"Season {poll.season}" if poll.season else "the current season"
        title = f"Free Agent Conversion - {poll.tier_name}"
        embed = BlueEmbed(
            title=f"Reminder: {title}" if reminder else title,
            description=(
                f"Hi **{recipient.name}**, the **{poll.tier_name}** tier in **{guild.name}** is running low on Free Agents. "
                f"We're looking for Permanent Free Agents who want to **convert to a regular Free Agent** for {season}.\n\n"
                "As a regular Free Agent you'll be **eligible to be signed to a team** and would be expected to play that team's matches."
            ),
        )
        embed.add_field(
            name="\N{WARNING SIGN} Please read before answering",
            value=(
                "Only select **Yes** if you are willing to be signed to a team and play full time. "
                "If you'd prefer to keep subbing as a PermFA, **No** is completely fine and there's no penalty for choosing it. "
                "Honest answers help us match teams with players who are ready to commit."
            ),
            inline=False,
        )
        embed.add_field(
            name="How to respond",
            value=(
                f"Press **Yes** or **No** below. You can change your answer until {format_dt(poll.expires_at, 'F')} "
                f"({format_dt(poll.expires_at, 'R')}). After that the poll closes."
            ),
            inline=False,
        )
        if recipient.response:
            answered = f" ({format_dt(recipient.responded_at, 'R')})" if recipient.responded_at else ""
            embed.add_field(name=CURRENT_ANSWER_FIELD, value=f"**{recipient.response.capitalize()}**{answered}", inline=False)
        self._decorate_permfa_poll_embed(embed, guild)
        return embed

    def _permfa_poll_closed_embed(self, guild: discord.Guild | None, poll: PermFAPoll, recipient: PollRecipient) -> discord.Embed:
        answer = f"**{recipient.response.capitalize()}**" if recipient.response else "*No response*"
        embed = OrangeEmbed(
            title=f"Free Agent Conversion - {poll.tier_name} (Closed)",
            description=f"This poll closed {format_dt(poll.closed_time(), 'F')}.\n\nYour final answer: {answer}",
        )
        self._decorate_permfa_poll_embed(embed, guild)
        return embed

    def _permfa_poll_inactive_embed(self, guild: discord.Guild | None) -> discord.Embed:
        embed = YellowEmbed(
            title="Free Agent Conversion",
            description="This poll is no longer active. A newer poll may have replaced it.",
        )
        self._decorate_permfa_poll_embed(embed, guild)
        return embed

    @staticmethod
    def _decorate_permfa_poll_embed(embed: discord.Embed, guild: discord.Guild | None) -> None:
        if not guild:
            return
        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)
        embed.set_footer(text=guild.name)

    def _permfa_poll_results_embeds(self, poll: PermFAPoll) -> list[discord.Embed]:
        """Render a poll's answers. Yes is ordered by answer time: first come, first served."""
        now = _now()
        items = list(poll.recipients.items())
        by_time = lambda item: item[1].responded_at or poll.created_at  # noqa: E731

        yes = sorted([i for i in items if i[1].response == PollResponse.YES], key=by_time)
        no = sorted([i for i in items if i[1].response == PollResponse.NO], key=by_time)
        waiting = [i for i in items if i[1].response is None and i[1].delivery == PollDelivery.SENT]
        undelivered = [i for i in items if i[1].response is None and i[1].delivery != PollDelivery.SENT]

        def line(uid: int, r: PollRecipient, detail: str | None = None) -> str:
            text = f"<@{uid}> - {r.name}"
            if r.mmr is not None:
                text += f" · {r.mmr} MMR"
            if detail:
                text += f" · {detail}"
            return text

        sections: list[tuple[str, list[str]]] = [
            (
                f"\N{WHITE HEAVY CHECK MARK} Yes - first come, first served ({len(yes)})",
                [f"{n}. {line(uid, r, format_dt(r.responded_at, 'R') if r.responded_at else None)}" for n, (uid, r) in enumerate(yes, 1)],
            ),
            (
                f"\N{CROSS MARK} No ({len(no)})",
                [line(uid, r, format_dt(r.responded_at, "R") if r.responded_at else None) for uid, r in no],
            ),
            (f"\N{HOURGLASS WITH FLOWING SAND} No Response ({len(waiting)})", [line(uid, r) for uid, r in waiting]),
            (
                f"\N{WARNING SIGN} Not Delivered ({len(undelivered)})",
                [line(uid, r, "DM failed" if r.delivery == PollDelivery.FAILED else "not sent") for uid, r in undelivered],
            ),
        ]

        if poll.is_open(now):
            status = f"**Open** - closes {format_dt(poll.expires_at, 'F')} ({format_dt(poll.expires_at, 'R')})"
        else:
            by = f" by <@{poll.closed_by}>" if poll.closed_by else " (expired)"
            status = f"**Closed** {format_dt(poll.closed_time(), 'F')}{by}"

        desc = f"{status}\nStarted by <@{poll.created_by}> on {format_dt(poll.created_at, 'F')}"
        if poll.season:
            desc += f"\nSeason {poll.season}"
        if poll.last_remind_at:
            desc += f"\nReminder sent {format_dt(poll.last_remind_at, 'R')}"

        title = f"PermFA Conversion Poll - {poll.tier_name}"
        embeds: list[discord.Embed] = [BlueEmbed(title=title, description=desc)]
        used = len(title) + len(desc)

        for name, lines in sections:
            for idx, value in enumerate(self._pack_lines(lines or ["None"])):
                fname = name if idx == 0 else f"{name} (cont.)"
                size = len(fname) + len(value)
                if len(embeds[-1].fields) >= EmbedLimits.Fields or used + size > RESULTS_EMBED_BUDGET:
                    embeds.append(BlueEmbed(title=f"{title} (cont.)"))
                    used = len(title) + 7
                embeds[-1].add_field(name=fname, value=value, inline=False)
                used += size

        return embeds

    @staticmethod
    def _pack_lines(lines: list[str], limit: int = EmbedLimits.Field.Value) -> list[str]:
        """Join lines into chunks that each fit in one embed field, never splitting a line."""
        chunks: list[str] = []
        current = ""
        for line in lines:
            line = line[:limit]
            candidate = f"{current}\n{line}" if current else line
            if len(candidate) > limit:
                chunks.append(current)
                current = line
            else:
                current = candidate
        if current:
            chunks.append(current)
        return chunks

    # Policy

    @staticmethod
    def _permfa_poll_blocked_reason(poll: PermFAPoll | None) -> str | None:
        """Why a new poll cannot start for this tier, or None if it can."""
        if not poll:
            return None
        if poll.is_open(_now()):
            return (
                f"A PermFA conversion poll for **{poll.tier_name}** is already open until {format_dt(poll.expires_at, 'F')}. "
                "Use `/admin permfa close` to end it first."
            )
        if not poll.dms_cleaned:
            return f"The previous **{poll.tier_name}** poll is still closing. Try again in a few minutes."
        return None
