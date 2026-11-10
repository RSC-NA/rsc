"""PermFA: the per-(guild, tier) lock is now a row lock, and the sweep holds no transaction across Discord I/O."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from rsc.db import Store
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
    PollRecipient,
    PollResponse,
    Recorded,
    StillOpen,
    SweepPlan,
)

G, TIER = 1, 77
T0 = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)


def poll(poll_id: int = 5001, *, users=(10, 11, 12), now: datetime = T0) -> PermFAPoll:
    return PermFAPoll(
        poll_id=poll_id,
        guild_id=G,
        tier_id=TIER,
        tier_name="Elite",
        season=25,
        created_at=now,
        expires_at=now + timedelta(hours=48),
        created_by=1,
        recipients={u: PollRecipient(name=f"p{u}") for u in users},
    )


def never_blocked(existing: PermFAPoll | None) -> str | None:
    return None


async def test_two_admins_confirming_at_once_start_one_poll(store: Store):
    def blocked_if_any(existing):
        return "already open" if existing else None

    results = await asyncio.gather(
        store.permfa_polls.start(poll(5001), blocked_if_any), store.permfa_polls.start(poll(5002), blocked_if_any)
    )
    assert sum(isinstance(r, Blocked) for r in results) == 1
    assert (await store.permfa_polls.get(G, TIER)) is not None


async def test_concurrent_clicks_each_record_and_none_is_lost(store: Store):
    await store.permfa_polls.start(poll(), never_blocked)
    out = await asyncio.gather(*(store.permfa_polls.answer(G, 5001, u, PollResponse.YES, T0 + timedelta(minutes=1)) for u in (10, 11, 12)))
    assert all(isinstance(o, Answered) for o in out)
    current = await store.permfa_polls.get(G, TIER)
    assert current is not None
    assert {u: r.response for u, r in current.recipients.items()} == {10: "yes", 11: "yes", 12: "yes"}


async def test_repeat_click_keeps_first_time_and_other_outcomes(store: Store):
    await store.permfa_polls.start(poll(), never_blocked)
    first = await store.permfa_polls.answer(G, 5001, 10, PollResponse.YES, T0 + timedelta(minutes=1))
    again = await store.permfa_polls.answer(G, 5001, 10, PollResponse.YES, T0 + timedelta(minutes=9))
    assert isinstance(first, Answered) and isinstance(again, Answered)
    assert again.recipient.responded_at == first.recipient.responded_at
    assert isinstance(await store.permfa_polls.answer(G, 5001, 99, PollResponse.NO, T0), NotRecipient)
    assert isinstance(await store.permfa_polls.answer(G, 4040, 10, PollResponse.NO, T0), Inactive)
    assert isinstance(await store.permfa_polls.answer(G, 5001, 10, PollResponse.NO, T0 + timedelta(hours=49)), Closed)


async def test_dm_delivered_after_close_is_handed_back_not_stored(store: Store):
    await store.permfa_polls.start(poll(), never_blocked)
    ok = await store.permfa_polls.record_delivery(G, 5001, 10, DeliveryOutcome.SENT, DmRef(1, 2), T0)
    assert isinstance(ok, Recorded)
    late = await store.permfa_polls.record_delivery(G, 5001, 11, DeliveryOutcome.SENT, DmRef(3, 4), T0 + timedelta(hours=50))
    assert isinstance(late, CloseThisDm)
    stored = await store.permfa_polls.get(G, TIER)
    assert stored is not None
    assert stored.recipients[10].messages == (DmRef(1, 2),) and stored.recipients[11].messages == ()


async def test_sweep_is_resumable_and_a_replaced_poll_swallows_stale_writes(store: Store):
    await store.permfa_polls.start(poll(), never_blocked)
    await store.permfa_polls.record_delivery(G, 5001, 10, DeliveryOutcome.SENT, DmRef(1, 2), T0)
    after_expiry = T0 + timedelta(hours=49)
    assert isinstance(await store.permfa_polls.begin_sweep(G, TIER, T0), StillOpen)
    plan = await store.permfa_polls.begin_sweep(G, TIER, after_expiry)
    assert isinstance(plan, SweepPlan) and plan.poll.closed_at == plan.poll.expires_at
    # An admin replaces the poll while the sweep is off editing DMs (no transaction is open).
    started = await store.permfa_polls.start(poll(6001, users=(10,), now=after_expiry), lambda e: None)
    assert isinstance(started, PermFAPoll)
    await store.permfa_polls.forget_dm(5001, 10, DmRef(1, 2))  # keyed by the old poll_id: matches nothing
    await store.permfa_polls.finish_sweep(5001)
    fresh = await store.permfa_polls.get(G, TIER)
    assert fresh is not None
    assert fresh.poll_id == 6001 and fresh.dms_cleaned is False


async def test_start_raises_a_constraint_failure_that_is_not_the_tier_race(store: Store):
    await store.permfa_polls.start(poll(5001), lambda _: None)
    same_id_other_tier = replace(poll(5001), tier_id=TIER + 1)
    with pytest.raises(IntegrityError):
        await store.permfa_polls.start(same_id_other_tier, lambda _: None)


async def test_start_refuses_an_async_blocked_check(store: Store):
    async def blocked(existing: PermFAPoll | None) -> str | None:
        return None

    with pytest.raises(TypeError, match="coroutine function"):
        await store.permfa_polls.start(poll(), blocked)  # ty: ignore[invalid-argument-type]

    def returns_a_coroutine(existing: PermFAPoll | None):
        return blocked(existing)

    with pytest.raises(TypeError, match="returned an awaitable"):
        await store.permfa_polls.start(poll(), returns_a_coroutine)
    assert await store.permfa_polls.get(G, TIER) is None


async def test_in_guild_and_find_read_every_tier(store: Store):
    other = replace(poll(6001, users=(20,)), tier_id=78, tier_name="Master", created_at=T0 + timedelta(hours=1))
    await store.permfa_polls.start(poll(), never_blocked)
    await store.permfa_polls.start(other, never_blocked)
    assert [p.poll_id for p in await store.permfa_polls.in_guild(G)] == [6001, 5001]
    assert await store.permfa_polls.in_guild(G + 1) == []
    found = await store.permfa_polls.find(G, "eLiTe")
    assert found is not None and found.poll_id == 5001 and set(found.recipients) == {10, 11, 12}
    assert await store.permfa_polls.find(G, "Champion") is None


async def test_mark_reminded_only_while_open(store: Store):
    await store.permfa_polls.start(poll(), never_blocked)
    reminded = await store.permfa_polls.mark_reminded(G, 5001, T0 + timedelta(hours=1))
    assert reminded is not None and reminded.last_remind_at == T0 + timedelta(hours=1)
    stored = await store.permfa_polls.get(G, TIER)
    assert stored is not None and stored.last_remind_at == T0 + timedelta(hours=1)
    assert await store.permfa_polls.mark_reminded(G, 5001, T0 + timedelta(hours=49)) is None
    assert await store.permfa_polls.mark_reminded(G, 4040, T0) is None


async def test_close_is_one_shot(store: Store):
    await store.permfa_polls.start(poll(), never_blocked)
    closed = await store.permfa_polls.close(G, 5001, closed_by=42, now=T0 + timedelta(hours=2))
    assert closed is not None and (closed.closed_at, closed.closed_by) == (T0 + timedelta(hours=2), 42)
    assert await store.permfa_polls.close(G, 5001, closed_by=43, now=T0 + timedelta(hours=3)) is None
    stored = await store.permfa_polls.get(G, TIER)
    assert stored is not None and stored.closed_by == 42 and not stored.is_open(T0 + timedelta(hours=3))
    late = await store.permfa_polls.answer(G, 5001, 10, PollResponse.YES, T0 + timedelta(hours=3))
    assert isinstance(late, Closed)
