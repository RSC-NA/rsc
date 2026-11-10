import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from rsc.admin.permfa_poll import (
    CURRENT_ANSWER_FIELD,
    POLL_DURATION,
    PREVIEW_POLL_ID,
    AdminPermFAPollMixIn,
    PollClickResult,
)
from rsc.admin.views import PERMFA_POLL_DM_TEMPLATE, PermFAPollButton, build_permfa_poll_view
from rsc.db import Store
from rsc.db.state.permfa import DeliveryOutcome, DmRef, PermFAPoll, PollDelivery, PollRecipient, PollResponse
from rsc.embeds import EmbedLimits
from rsc.exceptions import RscException
from rsc.utils.dm import DMOutcome

from .memory_store import MemoryStore
from .utils import command_callback, custom_ids

TEMPLATE = PermFAPollButton.__discord_ui_compiled_template__

GUILD_ID = 395806681994493955
TIER_ID = 7
POLL_ID = 1289451234567890123
ADMIN_ID = 999
SECOND = timedelta(seconds=1)
NOW = datetime.fromtimestamp(1_800_000_000, UTC)
EXPIRES = NOW + POLL_DURATION


@pytest.fixture
def clock():
    """Controllable wall clock for the poll module."""
    state = {"now": NOW}
    with patch("rsc.admin.permfa_poll._now", side_effect=lambda: state["now"]):
        yield state


@pytest.fixture(autouse=True)
def no_sweep_delay():
    with patch("rsc.admin.permfa_poll.SWEEP_EDIT_DELAY", 0):
        yield


def _guild():
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD_ID
    guild.name = "RSC 3v3"
    guild.icon = None
    return guild


def _mixin(store: Store | None = None, guild=None):
    """Pass the real `store` for tests that read or write a poll. The default has no polls at all."""
    saved = AdminPermFAPollMixIn.__abstractmethods__
    AdminPermFAPollMixIn.__abstractmethods__ = frozenset()
    try:
        m = object.__new__(AdminPermFAPollMixIn)
    finally:
        AdminPermFAPollMixIn.__abstractmethods__ = saved
    m.store = store or MemoryStore(GUILD_ID)
    m._permfa_poll_timers = {}
    m.bot = MagicMock()
    m.bot.wait_until_ready = AsyncMock()
    m.bot.get_guild.return_value = guild
    m._dm_helper = MagicMock()
    m._dm_helper.enqueue = AsyncMock()
    return m


def _poll(**overrides) -> PermFAPoll:
    fields: dict[str, Any] = {
        "poll_id": POLL_ID,
        "guild_id": GUILD_ID,
        "tier_id": TIER_ID,
        "tier_name": "Elite",
        "season": 24,
        "created_at": NOW,
        "expires_at": EXPIRES,
        "created_by": ADMIN_ID,
        "recipients": {
            1: PollRecipient(name="Alpha", mmr=1500, delivery=PollDelivery.SENT),
            2: PollRecipient(name="Bravo", mmr=1400, delivery=PollDelivery.SENT),
        },
    }
    fields.update(overrides)
    return PermFAPoll(**fields)


def _answered(poll: PermFAPoll, user_id: int, response: PollResponse, at: datetime = NOW) -> PermFAPoll:
    return poll.with_recipient(user_id, replace(poll.recipients[user_id], response=response, responded_at=at))


def _with_dms(poll: PermFAPoll, user_id: int, *refs: tuple[int, int]) -> PermFAPoll:
    return poll.with_recipient(user_id, replace(poll.recipients[user_id], messages=tuple(DmRef(c, m) for c, m in refs)))


async def _store(store: Store, poll: PermFAPoll) -> None:
    """Bring a poll to the given state through the same operations the bot uses."""
    polls = store.permfa_polls
    await polls.start(poll, lambda existing: None)
    for uid, r in poll.recipients.items():
        for ref in r.messages:
            await polls.record_delivery(GUILD_ID, poll.poll_id, uid, DeliveryOutcome.SENT, ref, poll.created_at)
        if r.delivery != PollDelivery.QUEUED:
            await polls.record_delivery(GUILD_ID, poll.poll_id, uid, DeliveryOutcome(r.delivery.value), None, poll.created_at)
        if r.response and r.responded_at:
            await polls.answer(GUILD_ID, poll.poll_id, uid, r.response, r.responded_at)
    if poll.last_remind_at:
        await polls.mark_reminded(GUILD_ID, poll.poll_id, poll.last_remind_at)
    if poll.closed_at:
        await polls.close(GUILD_ID, poll.poll_id, poll.closed_by or ADMIN_ID, poll.closed_at)
    if poll.dms_cleaned:
        await polls.finish_sweep(poll.poll_id)


async def _load(store: Store) -> PermFAPoll:
    poll = await store.permfa_polls.get(GUILD_ID, TIER_ID)
    assert poll is not None
    return poll


def _message(channel_id=500, message_id=600):
    message = MagicMock(spec=discord.Message)
    message.id = message_id
    message.channel = MagicMock()
    message.channel.id = channel_id
    message.edit = AsyncMock()
    return message


# --- Template and view ---


class TestTemplate:
    def test_template_constant_matches_compiled_pattern(self):
        assert TEMPLATE.pattern == PERMFA_POLL_DM_TEMPLATE

    @pytest.mark.parametrize("yes", [True, False])
    def test_generated_custom_id_round_trips(self, yes):
        button = PermFAPollButton(guild_id=GUILD_ID, tier_id=TIER_ID, poll_id=POLL_ID, yes=yes)
        match = TEMPLATE.fullmatch(button.custom_id)
        assert match
        assert int(match["guild"]) == GUILD_ID
        assert int(match["tier"]) == TIER_ID
        assert int(match["poll"]) == POLL_ID
        assert match["choice"] == ("yes" if yes else "no")

    @pytest.mark.parametrize(
        "custom_id",
        [
            "pfa_poll:1:2:3:maybe",
            "pfa_poll:1:2:yes",
            "pfa_poll:a:2:3:yes",
            "intent_dm:1:2:yes",
            "pfa_poll:1:2:3:yes:extra",
        ],
    )
    def test_rejects_malformed_custom_id(self, custom_id):
        assert TEMPLATE.fullmatch(custom_id) is None

    def test_custom_id_fits_discord_limit(self):
        button = PermFAPollButton(guild_id=2**64 - 1, tier_id=2**64 - 1, poll_id=2**64 - 1, yes=True)
        assert len(button.custom_id) <= 100

    async def test_from_custom_id_parses_all_fields(self):
        match = TEMPLATE.fullmatch(f"pfa_poll:{GUILD_ID}:{TIER_ID}:{POLL_ID}:no")
        assert match
        button = await PermFAPollButton.from_custom_id(MagicMock(), MagicMock(), match)
        assert (button.guild_id, button.tier_id, button.poll_id, button.yes) == (GUILD_ID, TIER_ID, POLL_ID, False)

    def test_view_has_yes_and_no_and_never_times_out(self):
        view = build_permfa_poll_view(GUILD_ID, TIER_ID, POLL_ID)
        assert view.timeout is None
        ids = custom_ids(view)
        assert ids == [f"pfa_poll:{GUILD_ID}:{TIER_ID}:{POLL_ID}:yes", f"pfa_poll:{GUILD_ID}:{TIER_ID}:{POLL_ID}:no"]


# --- Model ---


class TestPollModel:
    def test_open_until_the_deadline(self):
        poll = _poll()
        assert poll.is_open(EXPIRES - SECOND)
        assert not poll.is_open(EXPIRES)

    def test_closed_early_is_not_open(self):
        assert not _poll(closed_at=NOW + 10 * SECOND).is_open(NOW + 20 * SECOND)

    def test_closed_time_falls_back_to_deadline(self):
        assert _poll().closed_time() == EXPIRES
        assert _poll(closed_at=NOW + 5 * SECOND).closed_time() == NOW + 5 * SECOND


# --- Recording answers ---


class TestClick:
    async def test_no_poll_is_inactive(self, clock, store):
        mixin = _mixin(store)
        result = await mixin.permfa_poll_click(_guild(), POLL_ID, 1, PollResponse.YES)
        assert result.keep_buttons is False
        assert "no longer active" in result.embed.description

    async def test_replaced_poll_is_inactive(self, clock, store):
        mixin = _mixin(store)
        await _store(store, _poll(poll_id=POLL_ID + 1))
        result = await mixin.permfa_poll_click(_guild(), POLL_ID, 1, PollResponse.YES)
        assert result.keep_buttons is False
        assert (await _load(store)).recipients[1].response is None

    async def test_non_recipient_is_turned_away(self, clock, store):
        mixin = _mixin(store)
        await _store(store, _poll())
        result = await mixin.permfa_poll_click(_guild(), POLL_ID, 12345, PollResponse.YES)
        assert result.keep_buttons is False
        assert 12345 not in (await _load(store)).recipients

    @pytest.mark.parametrize("closed_at", [None, NOW + 5 * SECOND])
    async def test_closed_or_expired_records_nothing(self, clock, store, closed_at):
        mixin = _mixin(store)
        await _store(store, _poll(closed_at=closed_at))
        clock["now"] = EXPIRES + SECOND

        result = await mixin.permfa_poll_click(_guild(), POLL_ID, 1, PollResponse.YES)

        assert result.keep_buttons is False
        assert "(Closed)" in result.embed.title
        assert (await _load(store)).recipients[1].response is None

    async def test_answer_can_be_changed(self, clock, store):
        mixin = _mixin(store)
        await _store(store, _poll())

        result = await mixin.permfa_poll_click(_guild(), POLL_ID, 1, PollResponse.YES)
        assert result.keep_buttons is True
        assert (await _load(store)).recipients[1].response == PollResponse.YES

        clock["now"] = NOW + 60 * SECOND
        result = await mixin.permfa_poll_click(_guild(), POLL_ID, 1, PollResponse.NO)
        recipient = (await _load(store)).recipients[1]
        assert result.keep_buttons is True
        assert recipient.response == PollResponse.NO
        assert recipient.responded_at == NOW + 60 * SECOND

    async def test_repeating_an_answer_keeps_its_first_come_time(self, clock, store):
        mixin = _mixin(store)
        await _store(store, _poll())
        await mixin.permfa_poll_click(_guild(), POLL_ID, 1, PollResponse.YES)
        clock["now"] = NOW + 60 * SECOND
        await mixin.permfa_poll_click(_guild(), POLL_ID, 1, PollResponse.YES)
        assert (await _load(store)).recipients[1].responded_at == NOW

    async def test_updated_dm_shows_current_answer(self, clock, store):
        mixin = _mixin(store)
        await _store(store, _poll())
        result = await mixin.permfa_poll_click(_guild(), POLL_ID, 1, PollResponse.NO)
        field = next(f for f in result.embed.fields if f.name == "Your current answer")
        assert "**No**" in field.value
        assert f"<t:{int(NOW.timestamp())}:R>" in field.value

    async def test_concurrent_clicks_and_deliveries_lose_nothing(self, clock, store):
        """Every recipient answers while their DMs report delivery. No write overwrites another."""
        recipients = {uid: PollRecipient(name=f"p{uid}") for uid in range(1, 11)}
        mixin = _mixin(store)
        await _store(store, _poll(recipients=recipients))

        await asyncio.gather(
            *(mixin.permfa_poll_click(_guild(), POLL_ID, uid, PollResponse.YES) for uid in recipients),
            *(mixin._record_permfa_poll_delivery(_guild(), POLL_ID, uid, DMOutcome.SENT, _message(uid, 600 + uid)) for uid in recipients),
        )

        stored = (await _load(store)).recipients
        assert all(r.response == PollResponse.YES for r in stored.values())
        assert all(r.delivery == PollDelivery.SENT for r in stored.values())
        assert {uid: r.messages for uid, r in stored.items()} == {uid: (DmRef(uid, 600 + uid),) for uid in recipients}


# --- Button adapter ---


def _button_interaction(cog, guild):
    client = MagicMock()
    client.get_cog.return_value = cog
    client.get_guild.return_value = guild

    interaction = MagicMock(spec=discord.Interaction)
    interaction.client = client
    interaction.user = MagicMock()
    interaction.user.id = 1
    interaction.response = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


class TestButton:
    def _button(self, yes=True):
        return PermFAPollButton(guild_id=GUILD_ID, tier_id=TIER_ID, poll_id=POLL_ID, yes=yes)

    async def test_defers_before_any_work(self):
        order = []
        cog = MagicMock()

        async def click(*args, **kwargs):
            order.append("click")
            return PollClickResult(embed=discord.Embed(), keep_buttons=True)

        cog.permfa_poll_click = click
        interaction = _button_interaction(cog, _guild())
        interaction.response.defer.side_effect = lambda *a, **k: order.append("defer")

        await self._button().callback(interaction)

        assert order == ["defer", "click"]

    async def test_missing_cog_asks_to_retry(self):
        interaction = _button_interaction(None, _guild())
        await self._button().callback(interaction)
        interaction.followup.send.assert_awaited_once()
        interaction.edit_original_response.assert_not_awaited()

    async def test_keeps_buttons_so_the_answer_can_change(self):
        cog = MagicMock()
        embed = discord.Embed(title="updated")
        cog.permfa_poll_click = AsyncMock(return_value=PollClickResult(embed=embed, keep_buttons=True))
        interaction = _button_interaction(cog, _guild())

        await self._button(yes=False).callback(interaction)

        assert cog.permfa_poll_click.call_args.kwargs["response"] == PollResponse.NO
        interaction.edit_original_response.assert_awaited_once_with(embed=embed)

    async def test_final_outcome_strips_buttons(self):
        cog = MagicMock()
        embed = discord.Embed(title="closed")
        cog.permfa_poll_click = AsyncMock(return_value=PollClickResult(embed=embed, keep_buttons=False))
        interaction = _button_interaction(cog, _guild())

        await self._button().callback(interaction)

        interaction.edit_original_response.assert_awaited_once_with(embed=embed, view=None)

    async def test_unexpected_exception_is_caught_and_surfaced(self):
        cog = MagicMock()
        cog.permfa_poll_click = AsyncMock(side_effect=RuntimeError("boom"))
        interaction = _button_interaction(cog, _guild())

        await self._button().callback(interaction)

        interaction.followup.send.assert_awaited_once()
        assert interaction.followup.send.call_args.kwargs["ephemeral"] is True

    async def test_end_to_end_click_through_the_real_mixin(self, clock, store):
        guild = _guild()
        mixin = _mixin(store, guild)
        await _store(store, _poll())
        interaction = _button_interaction(mixin, guild)

        await self._button().callback(interaction)

        assert (await _load(store)).recipients[1].response == PollResponse.YES
        assert "view" not in interaction.edit_original_response.call_args.kwargs


# --- Delivery callback ---


class TestRecordDelivery:
    async def test_sent_while_open_stores_the_message(self, clock, store):
        mixin = _mixin(store)
        await _store(store, _poll(recipients={1: PollRecipient(name="Alpha")}))
        message = _message()

        await mixin._permfa_poll_on_result(_guild(), POLL_ID, 1)(DMOutcome.SENT, message)

        recipient = (await _load(store)).recipients[1]
        assert recipient.delivery == PollDelivery.SENT
        assert recipient.messages == (DmRef(500, 600),)
        message.edit.assert_not_awaited()

    async def test_failed_reminder_does_not_hide_a_delivered_dm(self, clock, store):
        mixin = _mixin(store)
        await _store(store, _poll())
        await mixin._record_permfa_poll_delivery(_guild(), POLL_ID, 1, DMOutcome.FAILED, None)
        assert (await _load(store)).recipients[1].delivery == PollDelivery.SENT

    async def test_failed_first_dm_is_recorded(self, clock, store):
        mixin = _mixin(store)
        await _store(store, _poll(recipients={1: PollRecipient(name="Alpha")}))
        await mixin._record_permfa_poll_delivery(_guild(), POLL_ID, 1, DMOutcome.FAILED, None)
        assert (await _load(store)).recipients[1].delivery == PollDelivery.FAILED

    async def test_skip_only_marks_undelivered_recipients(self, clock, store):
        mixin = _mixin(store)
        await _store(store, _poll(recipients={1: PollRecipient(name="Alpha"), 2: PollRecipient(name="Bravo", delivery=PollDelivery.SENT)}))
        await mixin._record_permfa_poll_delivery(_guild(), POLL_ID, 1, DMOutcome.SKIPPED, None)
        await mixin._record_permfa_poll_delivery(_guild(), POLL_ID, 2, DMOutcome.SKIPPED, None)
        poll = await _load(store)
        assert poll.recipients[1].delivery == PollDelivery.SKIPPED
        assert poll.recipients[2].delivery == PollDelivery.SENT

    async def test_sent_after_close_is_closed_immediately(self, clock, store):
        """The sweep may already have copied its refs, so this one would keep live buttons."""
        mixin = _mixin(store)
        await _store(store, _poll(closed_at=NOW + SECOND))
        clock["now"] = NOW + 2 * SECOND
        message = _message()

        await mixin._record_permfa_poll_delivery(_guild(), POLL_ID, 1, DMOutcome.SENT, message)

        assert (await _load(store)).recipients[1].messages == ()
        message.edit.assert_awaited_once()
        assert message.edit.call_args.kwargs["view"] is None
        assert f"<t:{int((NOW + SECOND).timestamp())}:F>" in message.edit.call_args.kwargs["embed"].description

    async def test_sent_for_a_replaced_poll_is_closed_immediately(self, clock, store):
        mixin = _mixin(store)
        await _store(store, _poll(poll_id=POLL_ID + 1))
        message = _message()

        await mixin._record_permfa_poll_delivery(_guild(), POLL_ID, 1, DMOutcome.SENT, message)

        message.edit.assert_awaited_once()
        assert "no longer active" in message.edit.call_args.kwargs["embed"].description


# --- Send-time precheck ---


class TestPrecheck:
    async def test_open_poll_sends(self, clock, store):
        mixin = _mixin(store)
        await _store(store, _poll())
        assert await mixin._permfa_poll_precheck(GUILD_ID, TIER_ID, POLL_ID)()

    async def test_closed_poll_does_not_send(self, clock, store):
        mixin = _mixin(store)
        await _store(store, _poll(closed_at=NOW))
        assert not await mixin._permfa_poll_precheck(GUILD_ID, TIER_ID, POLL_ID)()

    async def test_replaced_poll_does_not_send(self, clock, store):
        mixin = _mixin(store)
        await _store(store, _poll(poll_id=POLL_ID + 1))
        assert not await mixin._permfa_poll_precheck(GUILD_ID, TIER_ID, POLL_ID)()

    async def test_reminder_dropped_once_the_player_answers(self, clock, store):
        mixin = _mixin(store)
        await _store(store, _answered(_poll(), 1, PollResponse.NO))
        assert not await mixin._permfa_poll_precheck(GUILD_ID, TIER_ID, POLL_ID, unanswered_by=1)()
        assert await mixin._permfa_poll_precheck(GUILD_ID, TIER_ID, POLL_ID, unanswered_by=2)()


# --- Close sweep ---


def _partial_message(mixin, **edit) -> MagicMock:
    partial_message = MagicMock()
    partial_message.edit = AsyncMock(**edit)
    mixin.bot.get_partial_messageable.return_value.get_partial_message.return_value = partial_message
    return partial_message


class TestSweep:
    async def test_still_open_returns_remaining_time_and_edits_nothing(self, clock, store):
        mixin = _mixin(store, _guild())
        await _store(store, _poll())
        clock["now"] = EXPIRES - 30 * SECOND

        assert await mixin._sweep_permfa_poll(GUILD_ID, TIER_ID) == 30
        mixin.bot.get_partial_messageable.assert_not_called()

    async def test_expiry_edits_every_dm_and_marks_cleaned(self, clock, store):
        mixin = _mixin(store, _guild())
        await _store(store, _with_dms(_with_dms(_poll(), 1, (11, 101), (11, 102)), 2, (22, 201)))
        partial_message = _partial_message(mixin)
        clock["now"] = EXPIRES + 100 * SECOND

        assert await mixin._sweep_permfa_poll(GUILD_ID, TIER_ID) is None

        assert partial_message.edit.await_count == 3
        assert all(c.kwargs["view"] is None for c in partial_message.edit.call_args_list)
        assert all(f"<t:{int(EXPIRES.timestamp())}:F>" in c.kwargs["embed"].description for c in partial_message.edit.call_args_list)
        stored = await _load(store)
        # Natural expiry closes at the deadline, not when the sweep noticed
        assert stored.closed_at == EXPIRES
        assert stored.dms_cleaned is True
        assert all(r.messages == () for r in stored.recipients.values())

    async def test_edit_failure_does_not_block_cleanup(self, clock, store):
        mixin = _mixin(store, _guild())
        await _store(store, _with_dms(_poll(closed_at=NOW + SECOND), 1, (11, 101)))
        _partial_message(mixin, side_effect=discord.HTTPException(MagicMock(status=500), "server error"))
        clock["now"] = NOW + 2 * SECOND

        await mixin._sweep_permfa_poll(GUILD_ID, TIER_ID)

        stored = await _load(store)
        assert stored.dms_cleaned is True
        assert stored.recipients[1].messages == ()

    async def test_cleaned_poll_is_not_swept_again(self, clock, store):
        mixin = _mixin(store, _guild())
        await _store(store, _with_dms(_poll(closed_at=NOW + SECOND, dms_cleaned=True), 1, (11, 101)))
        clock["now"] = NOW + 2 * SECOND

        assert await mixin._sweep_permfa_poll(GUILD_ID, TIER_ID) is None
        mixin.bot.get_partial_messageable.assert_not_called()

    async def test_clicks_and_deliveries_during_the_dm_edits_are_answered(self, clock, store):
        """The sweep holds no transaction while it edits Discord, so a click or a late DM is not stuck behind it."""
        mixin = _mixin(store, _guild())
        await _store(store, _with_dms(_poll(closed_at=NOW + SECOND), 1, (11, 101)))
        clock["now"] = NOW + 2 * SECOND
        late_dm = _message(22, 202)
        during_edit: list[PollClickResult] = []

        async def edit(**kwargs):
            during_edit.append(await mixin.permfa_poll_click(_guild(), POLL_ID, 2, PollResponse.YES))
            await mixin._record_permfa_poll_delivery(_guild(), POLL_ID, 2, DMOutcome.SENT, late_dm)

        _partial_message(mixin, side_effect=edit)

        await asyncio.wait_for(mixin._sweep_permfa_poll(GUILD_ID, TIER_ID), timeout=5)

        [click] = during_edit
        assert click.keep_buttons is False
        assert click.embed.title == "Free Agent Conversion - Elite (Closed)"
        late_dm.edit.assert_awaited_once()
        assert late_dm.edit.call_args.kwargs["view"] is None
        stored = await _load(store)
        assert stored.dms_cleaned is True
        assert stored.recipients[2].response is None
        assert stored.recipients[2].messages == ()


# --- Timers ---


class TestTimers:
    async def test_arming_skips_a_live_timer(self):
        mixin = _mixin()
        mixin._sweep_permfa_poll = AsyncMock(return_value=None)
        mixin._arm_permfa_poll_timer(GUILD_ID, TIER_ID, 1000)
        first = mixin._permfa_poll_timers[(GUILD_ID, TIER_ID)]

        mixin._arm_permfa_poll_timer(GUILD_ID, TIER_ID, 0)

        assert mixin._permfa_poll_timers[(GUILD_ID, TIER_ID)] is first
        mixin.cancel_permfa_poll_timers()

    async def test_replace_cancels_and_sweeps_now(self):
        mixin = _mixin()
        mixin._sweep_permfa_poll = AsyncMock(return_value=None)
        mixin._arm_permfa_poll_timer(GUILD_ID, TIER_ID, 1000)
        first = mixin._permfa_poll_timers[(GUILD_ID, TIER_ID)]

        mixin._arm_permfa_poll_timer(GUILD_ID, TIER_ID, 0, replace=True)
        second = mixin._permfa_poll_timers[(GUILD_ID, TIER_ID)]
        await asyncio.wait_for(second, timeout=1)
        await asyncio.sleep(0)

        assert first.cancelled()
        mixin._sweep_permfa_poll.assert_awaited_once_with(GUILD_ID, TIER_ID)
        # The done callback cleaned up its own entry
        assert (GUILD_ID, TIER_ID) not in mixin._permfa_poll_timers

    async def test_stale_done_callback_leaves_the_new_timer(self):
        mixin = _mixin()
        mixin._sweep_permfa_poll = AsyncMock(return_value=None)
        mixin._arm_permfa_poll_timer(GUILD_ID, TIER_ID, 1000)
        mixin._arm_permfa_poll_timer(GUILD_ID, TIER_ID, 1000, replace=True)
        second = mixin._permfa_poll_timers[(GUILD_ID, TIER_ID)]
        # Let the cancelled first timer's done callback run
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert mixin._permfa_poll_timers[(GUILD_ID, TIER_ID)] is second
        mixin.cancel_permfa_poll_timers()

    async def test_early_wake_sleeps_the_remainder(self):
        mixin = _mixin()
        mixin._sweep_permfa_poll = AsyncMock(side_effect=[0.0, None])
        await mixin._permfa_poll_timer(GUILD_ID, TIER_ID, 0)
        assert mixin._sweep_permfa_poll.await_count == 2

    async def test_cancel_stops_every_timer(self):
        mixin = _mixin()
        mixin._sweep_permfa_poll = AsyncMock(return_value=None)
        mixin._arm_permfa_poll_timer(GUILD_ID, 1, 1000)
        mixin._arm_permfa_poll_timer(GUILD_ID, 2, 1000)
        tasks = list(mixin._permfa_poll_timers.values())

        mixin.cancel_permfa_poll_timers()
        await asyncio.sleep(0)

        assert all(t.cancelled() for t in tasks)
        assert mixin._permfa_poll_timers == {}

    async def test_setup_rearms_only_polls_that_need_cleaning(self, clock, store):
        mixin = _mixin(store)
        await _store(store, _poll(poll_id=POLL_ID + 1, tier_id=1))
        await _store(store, _poll(poll_id=POLL_ID + 2, tier_id=2, closed_at=NOW + 10 * SECOND))
        await _store(store, _poll(poll_id=POLL_ID + 3, tier_id=3, closed_at=NOW + 10 * SECOND, dms_cleaned=True))
        mixin._arm_permfa_poll_timer = MagicMock()
        clock["now"] = NOW + 100 * SECOND

        await mixin.setup_permfa_poll_timers(_guild())

        calls = {c.args[1]: c.args[2] for c in mixin._arm_permfa_poll_timer.call_args_list}
        assert calls == {1: (EXPIRES - (NOW + 100 * SECOND)).total_seconds(), 2: 0}


# --- Results ---


class TestResults:
    def test_groups_and_first_come_order(self, clock):
        poll = _poll(
            recipients={
                1: PollRecipient(
                    name="Late", mmr=1500, delivery=PollDelivery.SENT, response=PollResponse.YES, responded_at=NOW + 50 * SECOND
                ),
                2: PollRecipient(
                    name="Early", mmr=1400, delivery=PollDelivery.SENT, response=PollResponse.YES, responded_at=NOW + 10 * SECOND
                ),
                3: PollRecipient(name="Nope", delivery=PollDelivery.SENT, response=PollResponse.NO, responded_at=NOW + 5 * SECOND),
                4: PollRecipient(name="Quiet", delivery=PollDelivery.SENT),
                5: PollRecipient(name="Closed", delivery=PollDelivery.FAILED),
                6: PollRecipient(name="Queued"),
            }
        )
        embeds = _mixin()._permfa_poll_results_embeds(poll)
        fields = {f.name: f.value for e in embeds for f in e.fields}

        yes = next(v for k, v in fields.items() if k.startswith("\N{WHITE HEAVY CHECK MARK}"))
        assert yes.index("Early") < yes.index("Late")
        assert yes.startswith("1. <@2>")
        assert "1400 MMR" in yes
        assert any("No (1)" in k for k in fields)
        assert any("No Response (1)" in k for k in fields)
        undelivered = next(v for k, v in fields.items() if "Not Delivered (2)" in k)
        assert "DM failed" in undelivered
        assert "not sent" in undelivered
        assert "**Open**" in embeds[0].description
        assert f"<t:{int((NOW + 10 * SECOND).timestamp())}:R>" in yes
        assert f"closes <t:{int(EXPIRES.timestamp())}:F> (<t:{int(EXPIRES.timestamp())}:R>)" in embeds[0].description
        assert f"on <t:{int(NOW.timestamp())}:F>" in embeds[0].description

    def test_large_tier_splits_across_embeds_within_limits(self, clock):
        recipients = {
            uid: PollRecipient(name=f"Player With A Long Name {uid}", mmr=1000 + uid, delivery=PollDelivery.SENT) for uid in range(1, 301)
        }
        embeds = _mixin()._permfa_poll_results_embeds(_poll(recipients=recipients))

        assert len(embeds) > 1
        for embed in embeds:
            assert len(embed) <= EmbedLimits.Total
            assert len(embed.fields) <= EmbedLimits.Fields
            assert all(len(f.value or "") <= EmbedLimits.Field.Value for f in embed.fields)
        text = "\n".join(f.value or "" for e in embeds for f in e.fields)
        assert all(f"Player With A Long Name {uid} ·" in text for uid in recipients)

    def test_pack_lines_never_splits_a_line(self):
        lines = [f"line {i} " + "x" * 90 for i in range(40)]
        chunks = AdminPermFAPollMixIn._pack_lines(lines)
        assert all(len(c) <= EmbedLimits.Field.Value for c in chunks)
        assert "\n".join(chunks).split("\n") == lines


# --- Commands ---


def _command_interaction(guild):
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.id = POLL_ID
    interaction.user = MagicMock()
    interaction.user.id = ADMIN_ID
    interaction.response = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    return interaction


def _league_player(discord_id, name, mmr=1500, lp_id=1):
    lp = MagicMock()
    lp.id = lp_id
    lp.player.discord_id = discord_id
    lp.player.name = name
    lp.current_mmr = mmr
    return lp


def _member(member_id):
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.mention = f"<@{member_id}>"
    member.display_name = f"member{member_id}"
    return member


class FakeConfirm:
    """Stands in for DMConfirmView. `before_result` runs while the prompt is open. `embed` is the last prompt shown."""

    result = True
    before_result = None
    embed: discord.Embed | None = None

    def __init__(self, interaction, embed, **kwargs):
        FakeConfirm.embed = embed

    async def prompt(self):
        pass

    async def wait(self):
        if FakeConfirm.before_result:
            await FakeConfirm.before_result()


@pytest.fixture
def confirm():
    FakeConfirm.result = True
    FakeConfirm.before_result = None
    FakeConfirm.embed = None
    with patch("rsc.admin.permfa_poll.DMConfirmView", FakeConfirm):
        yield FakeConfirm


def _poll_mixin(store, guild, players, found, left=(), failed=()):
    mixin = _mixin(store, guild)
    mixin.is_valid_tier = AsyncMock(return_value=True)
    mixin.tier_id_by_name = AsyncMock(return_value=TIER_ID)
    season = MagicMock()
    season.number = 24
    mixin.current_season = AsyncMock(return_value=season)

    async def paged_players(guild, **kwargs):
        for p in players:
            yield p

    mixin.paged_players = MagicMock(side_effect=paged_players)
    mixin._resolve_members_by_id = AsyncMock(return_value=(list(found), list(left), list(failed)))
    mixin._arm_permfa_poll_timer = MagicMock()
    return mixin


class TestPollCommand:
    async def test_invalid_tier(self, clock, confirm):
        guild = _guild()
        mixin = _poll_mixin(None, guild, [], [])
        mixin.is_valid_tier.return_value = False
        interaction = _command_interaction(guild)

        await command_callback(AdminPermFAPollMixIn._permfa_poll_cmd)(mixin, interaction, tier="nope")

        assert "not a valid tier" in interaction.followup.send.call_args.kwargs["embed"].description
        mixin._dm_helper.enqueue.assert_not_awaited()

    async def test_refuses_while_a_poll_is_open(self, clock, confirm, store):
        guild = _guild()
        mixin = _poll_mixin(store, guild, [_league_player(1, "Alpha")], [_member(1)])
        await _store(store, _poll(poll_id=POLL_ID - 1))
        interaction = _command_interaction(guild)

        await command_callback(AdminPermFAPollMixIn._permfa_poll_cmd)(mixin, interaction, tier="elite")

        assert "already open" in interaction.followup.send.call_args.kwargs["embed"].description
        mixin._dm_helper.enqueue.assert_not_awaited()

    async def test_queues_one_dm_per_reachable_permfa(self, clock, confirm, store):
        guild = _guild()
        players = [_league_player(1, "Alpha", 1500), _league_player(2, "Bravo", 1400), _league_player(None, "NoDiscord", lp_id=9)]
        mixin = _poll_mixin(store, guild, players, found=[_member(1)], left=[2])
        interaction = _command_interaction(guild)

        await command_callback(AdminPermFAPollMixIn._permfa_poll_cmd)(mixin, interaction, tier="elite")

        # Only PermFAs are polled, from the requested tier
        assert mixin.paged_players.call_args.kwargs == {"status": "PF", "tier_name": "Elite"}
        poll = await _load(store)
        assert poll.poll_id == POLL_ID
        assert poll.expires_at == EXPIRES
        assert list(poll.recipients) == [1]
        assert poll.recipients[1].mmr == 1500
        assert poll.recipients[1].delivery == PollDelivery.QUEUED

        mixin._dm_helper.enqueue.assert_awaited_once()
        kwargs = mixin._dm_helper.enqueue.call_args.kwargs
        assert callable(kwargs["precheck"])
        assert callable(kwargs["on_result"])
        assert all(str(POLL_ID) in child.item.custom_id for child in kwargs["view"].children)
        mixin._arm_permfa_poll_timer.assert_called_once_with(GUILD_ID, TIER_ID, (EXPIRES - NOW).total_seconds(), replace=True)
        expires = int(EXPIRES.timestamp())
        assert f"closes <t:{expires}:F> (<t:{expires}:R>)" in interaction.edit_original_response.call_args.kwargs["embed"].description

    async def test_declined_confirm_stores_nothing(self, clock, confirm, store):
        confirm.result = False
        guild = _guild()
        mixin = _poll_mixin(store, guild, [_league_player(1, "Alpha")], [_member(1)])

        await command_callback(AdminPermFAPollMixIn._permfa_poll_cmd)(mixin, _command_interaction(guild), tier="elite")

        assert await store.permfa_polls.get(GUILD_ID, TIER_ID) is None
        mixin._dm_helper.enqueue.assert_not_awaited()

    async def test_second_admin_confirming_concurrently_is_blocked(self, clock, confirm, store):
        guild = _guild()
        mixin = _poll_mixin(store, guild, [_league_player(1, "Alpha")], [_member(1)])

        async def other_admin_starts_a_poll():
            await _store(store, _poll(poll_id=POLL_ID - 1))

        confirm.before_result = other_admin_starts_a_poll
        interaction = _command_interaction(guild)

        await command_callback(AdminPermFAPollMixIn._permfa_poll_cmd)(mixin, interaction, tier="elite")

        assert (await _load(store)).poll_id == POLL_ID - 1
        mixin._dm_helper.enqueue.assert_not_awaited()
        final = interaction.edit_original_response.call_args.kwargs
        assert final["view"] is None
        assert "already open" in final["embed"].description

    async def test_two_admins_confirming_at_once_start_one_poll(self, clock, confirm, store):
        """Neither confirm sees an existing poll. One starts, the other is told the poll is already open."""
        guild = _guild()
        mixins = [_poll_mixin(store, guild, [_league_player(1, "Alpha")], [_member(1)]) for _ in range(2)]
        interactions = [_command_interaction(guild) for _ in range(2)]
        interactions[1].id = POLL_ID + 1
        confirm.before_result = asyncio.Barrier(2).wait

        await asyncio.gather(
            *(
                command_callback(AdminPermFAPollMixIn._permfa_poll_cmd)(m, i, tier="elite")
                for m, i in zip(mixins, interactions, strict=True)
            )
        )

        winner = (await _load(store)).poll_id
        assert winner in (POLL_ID, POLL_ID + 1)
        assert sum(m._dm_helper.enqueue.await_count for m in mixins) == 1
        loser = interactions[0] if winner == POLL_ID + 1 else interactions[1]
        assert "already open" in loser.edit_original_response.call_args.kwargs["embed"].description


class TestRemindCommand:
    async def test_only_unanswered_players_are_reminded(self, clock, confirm, store):
        guild = _guild()
        mixin = _mixin(store, guild)
        await _store(store, _answered(_poll(), 1, PollResponse.YES))
        mixin._resolve_members_by_id = AsyncMock(return_value=([_member(2)], [], []))

        await command_callback(AdminPermFAPollMixIn._permfa_remind_cmd)(mixin, _command_interaction(guild), tier="elite")

        mixin._resolve_members_by_id.assert_awaited_once_with(guild, [2])
        mixin._dm_helper.enqueue.assert_awaited_once()
        assert mixin._dm_helper.enqueue.call_args.kwargs["embed"].title.startswith("Reminder:")
        assert (await _load(store)).last_remind_at == NOW

    async def test_repeat_reminder_warns_when_the_last_one_went_out(self, clock, confirm, store):
        guild = _guild()
        mixin = _mixin(store, guild)
        await _store(store, _poll(last_remind_at=NOW))
        clock["now"] = NOW + 60 * SECOND
        mixin._resolve_members_by_id = AsyncMock(return_value=([_member(1), _member(2)], [], []))

        await command_callback(AdminPermFAPollMixIn._permfa_remind_cmd)(mixin, _command_interaction(guild), tier="elite")

        assert confirm.embed is not None
        description = confirm.embed.description
        assert f"still closes <t:{int(EXPIRES.timestamp())}:F>" in description
        assert f"already sent <t:{int(NOW.timestamp())}:R>" in description
        assert (await _load(store)).last_remind_at == NOW + 60 * SECOND

    async def test_poll_closed_while_confirming_sends_no_reminder(self, clock, confirm, store):
        guild = _guild()
        mixin = _mixin(store, guild)
        await _store(store, _poll())
        mixin._resolve_members_by_id = AsyncMock(return_value=([_member(1)], [], []))

        async def other_admin_closes():
            await store.permfa_polls.close(GUILD_ID, POLL_ID, ADMIN_ID, NOW)

        confirm.before_result = other_admin_closes
        interaction = _command_interaction(guild)

        await command_callback(AdminPermFAPollMixIn._permfa_remind_cmd)(mixin, interaction, tier="elite")

        mixin._dm_helper.enqueue.assert_not_awaited()
        assert "closed before the reminder was confirmed" in interaction.edit_original_response.call_args.kwargs["embed"].description
        assert (await _load(store)).last_remind_at is None

    async def test_closed_poll_cannot_be_reminded(self, clock, confirm, store):
        guild = _guild()
        mixin = _mixin(store, guild)
        await _store(store, _poll(closed_at=NOW))
        interaction = _command_interaction(guild)

        await command_callback(AdminPermFAPollMixIn._permfa_remind_cmd)(mixin, interaction, tier="elite")

        assert "no open" in interaction.followup.send.call_args.kwargs["embed"].description
        mixin._dm_helper.enqueue.assert_not_awaited()


class TestCloseCommand:
    async def test_closes_and_sweeps_immediately(self, clock, store):
        guild = _guild()
        mixin = _mixin(store, guild)
        mixin._arm_permfa_poll_timer = MagicMock()
        await _store(store, _poll())
        clock["now"] = NOW + 30 * SECOND

        await command_callback(AdminPermFAPollMixIn._permfa_close_cmd)(mixin, _command_interaction(guild), tier="Elite")

        stored = await _load(store)
        assert stored.closed_at == NOW + 30 * SECOND
        assert stored.closed_by == ADMIN_ID
        mixin._arm_permfa_poll_timer.assert_called_once_with(GUILD_ID, TIER_ID, 0, replace=True)

    async def test_already_closed_poll_is_an_error(self, clock, store):
        guild = _guild()
        mixin = _mixin(store, guild)
        mixin._arm_permfa_poll_timer = MagicMock()
        await _store(store, _poll(closed_at=NOW))
        interaction = _command_interaction(guild)

        await command_callback(AdminPermFAPollMixIn._permfa_close_cmd)(mixin, interaction, tier="elite")

        assert "no open" in interaction.followup.send.call_args.kwargs["embed"].description
        mixin._arm_permfa_poll_timer.assert_not_called()


class TestResponsesCommand:
    async def test_no_poll(self, clock, store):
        guild = _guild()
        interaction = _command_interaction(guild)
        await command_callback(AdminPermFAPollMixIn._permfa_responses_cmd)(_mixin(store, guild), interaction, tier="elite")
        assert "no PermFA conversion poll" in interaction.followup.send.call_args.kwargs["embed"].description

    async def test_sends_each_embed_as_its_own_followup(self, clock, store):
        guild = _guild()
        mixin = _mixin(store, guild)
        await _store(store, _poll())
        interaction = _command_interaction(guild)

        await command_callback(AdminPermFAPollMixIn._permfa_responses_cmd)(mixin, interaction, tier="elite")

        for call in interaction.followup.send.call_args_list:
            assert "embeds" not in call.kwargs
            assert call.kwargs["ephemeral"] is True


# --- dmtest preview ---


def _preview_message(mixin):
    """A DM as `dmtest` sends it, for the preview click to update."""
    preview = _poll(poll_id=PREVIEW_POLL_ID, tier_id=PREVIEW_POLL_ID, recipients={})
    message = MagicMock(spec=discord.Message)
    message.embeds = [mixin._permfa_poll_dm_embed(_guild(), preview, PollRecipient(name="Admin"))]
    return message


class TestPreviewClick:
    async def test_adds_current_answer_and_keeps_buttons(self, clock, store):
        mixin = _mixin(store)
        result = mixin.permfa_poll_preview_click(_preview_message(mixin), PollResponse.YES)

        assert result.keep_buttons is True
        answers = [f for f in result.embed.fields if f.name == CURRENT_ANSWER_FIELD]
        assert len(answers) == 1
        assert "**Yes**" in answers[0].value
        # Nothing is ever stored for a preview
        assert await store.permfa_polls.in_guild(GUILD_ID) == []

    def test_changing_the_answer_replaces_the_field(self, clock):
        mixin = _mixin()
        message = _preview_message(mixin)
        message.embeds = [mixin.permfa_poll_preview_click(message, PollResponse.YES).embed]

        result = mixin.permfa_poll_preview_click(message, PollResponse.NO)

        answers = [f for f in result.embed.fields if f.name == CURRENT_ANSWER_FIELD]
        assert len(answers) == 1
        assert "**No**" in answers[0].value

    def test_missing_message_still_answers(self, clock):
        result = _mixin().permfa_poll_preview_click(None, PollResponse.NO)
        assert result.keep_buttons is True

    async def test_button_routes_preview_without_a_guild_or_poll(self, clock):
        mixin = _mixin()
        mixin.permfa_poll_click = AsyncMock()
        interaction = _button_interaction(mixin, None)
        interaction.message = _preview_message(mixin)
        button = PermFAPollButton(guild_id=GUILD_ID, tier_id=PREVIEW_POLL_ID, poll_id=PREVIEW_POLL_ID, yes=False)

        await button.callback(interaction)

        mixin.permfa_poll_click.assert_not_awaited()
        interaction.followup.send.assert_not_awaited()
        kwargs = interaction.edit_original_response.call_args.kwargs
        assert "view" not in kwargs
        assert any(f.name == CURRENT_ANSWER_FIELD and "**No**" in f.value for f in kwargs["embed"].fields)


class TestDmTestCommand:
    def _mixin(self, guild, tier_name="Elite", store=None):
        mixin = _mixin(store, guild)
        season = MagicMock()
        season.number = 24
        mixin.current_season = AsyncMock(return_value=season)
        league_player = _league_player(4242, "RSC Tester")
        league_player.tier.name = tier_name
        mixin.players = AsyncMock(return_value=[league_player])
        return mixin

    def _target(self):
        member = _member(4242)
        member.display_name = "Tester"
        member.send = AsyncMock()
        return member

    @pytest.mark.parametrize("reminder", [False, True])
    async def test_sends_preview_to_the_chosen_member(self, clock, store, reminder):
        guild = _guild()
        mixin = self._mixin(guild, store=store)
        interaction = _command_interaction(guild)
        interaction.user.send = AsyncMock()
        target = self._target()

        await command_callback(AdminPermFAPollMixIn._permfa_dm_test_cmd)(mixin, interaction, member=target, reminder=reminder)

        # Goes to the member picked, not whoever ran the command
        interaction.user.send.assert_not_awaited()
        kwargs = target.send.call_args.kwargs
        embed = kwargs["embed"]
        mixin.players.assert_awaited_once_with(guild, discord_id=target.id, limit=1)
        assert embed.title.startswith("Reminder:") is reminder
        # The member's tier and RSC name, as a real poll DM would show
        assert "Free Agent Conversion - Elite" in embed.title
        assert "**RSC Tester**" in embed.description
        assert "Season 24" in embed.description
        assert "not recorded" in embed.footer.text
        ids = custom_ids(kwargs["view"])
        assert ids == [f"pfa_poll:{GUILD_ID}:0:0:yes", f"pfa_poll:{GUILD_ID}:0:0:no"]
        assert await store.permfa_polls.in_guild(GUILD_ID) == []
        assert target.mention in interaction.followup.send.call_args.kwargs["embed"].description

    async def test_season_lookup_failure_is_not_fatal(self, clock):
        guild = _guild()
        mixin = self._mixin(guild)
        mixin.current_season.side_effect = RscException(message="down")
        target = self._target()

        await command_callback(AdminPermFAPollMixIn._permfa_dm_test_cmd)(mixin, _command_interaction(guild), member=target)

        assert "the current season" in target.send.call_args.kwargs["embed"].description

    async def test_closed_dms_are_reported(self, clock):
        guild = _guild()
        mixin = self._mixin(guild)
        interaction = _command_interaction(guild)
        target = self._target()
        target.send.side_effect = discord.Forbidden(MagicMock(), "Cannot DM")

        await command_callback(AdminPermFAPollMixIn._permfa_dm_test_cmd)(mixin, interaction, member=target)

        assert f"Unable to DM {target.mention}" in interaction.followup.send.call_args.kwargs["embed"].description

    @pytest.mark.parametrize("found", [False, True])
    async def test_member_without_a_tier_is_an_error(self, clock, found):
        guild = _guild()
        mixin = self._mixin(guild, tier_name=None)
        if not found:
            mixin.players.return_value = []
        interaction = _command_interaction(guild)
        target = self._target()

        await command_callback(AdminPermFAPollMixIn._permfa_dm_test_cmd)(mixin, interaction, member=target)

        target.send.assert_not_awaited()
        assert "does not have a tier" in interaction.followup.send.call_args.kwargs["embed"].description

    async def test_api_error_is_reported(self, clock):
        guild = _guild()
        mixin = self._mixin(guild)
        mixin.players.side_effect = RscException(message="down")
        interaction = _command_interaction(guild)
        target = self._target()

        await command_callback(AdminPermFAPollMixIn._permfa_dm_test_cmd)(mixin, interaction, member=target)

        target.send.assert_not_awaited()
        interaction.followup.send.assert_awaited_once()
