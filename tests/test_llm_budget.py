"""Tests for the agent's spend controls.

None of this existed under the RAG pipeline: the mention listener answered every
mention with no rate limit, no cap, and no record of what it cost.
"""

import asyncio
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from openai.types.responses import ResponseUsage
from openai.types.responses.response_usage import InputTokensDetails, OutputTokensDetails
from sqlalchemy import text

from rsc.db.state.llm_usage import GUILD_BUCKET

from rsc.llm.agent.budget import CooldownTracker, UsageAccumulator, usage_day
from rsc.llm.agent.cache import ToolCache, cache_key
from rsc.llm.agent.service import check_budget, is_budget_exempt, record_usage, usage_today

NOW = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)


@pytest.fixture
def guild():
    mock = MagicMock()
    mock.id = 1
    return mock


@pytest.fixture
def member():
    # spec= matters: the elevated-role bypass is guarded by
    # isinstance(member, discord.Member), which a bare MagicMock fails.
    mock = MagicMock(spec=discord.Member)
    mock.id = 100
    # A bare mock attribute is truthy, which would silently exempt every test
    # member from the spend controls.
    mock.guild_permissions = discord.Permissions.none()
    return mock


@pytest.fixture
def cog(store):
    mock = MagicMock()
    mock.store = store
    mock.elevated_positions = AsyncMock(return_value=frozenset())
    return mock


async def seed_usage(cog, guild_id: int, user_id: int, *, day: date, count: int) -> None:
    async with cog.store._db.begin() as tx:
        await tx.execute(
            text("INSERT INTO llm_usage (guild_id, user_id, day, count, tokens) VALUES (:g, :u, :d, :c, 0)"),
            {"g": guild_id, "u": user_id, "d": day, "c": count},
        )


# Cooldown


def test_cooldown_blocks_then_expires(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr("rsc.llm.agent.budget.time.monotonic", lambda: clock["now"])
    tracker = CooldownTracker(seconds=20)

    assert tracker.retry_after(1, 100) == 0
    tracker.start(1, 100)
    assert tracker.retry_after(1, 100) == pytest.approx(20)

    clock["now"] += 21
    assert tracker.retry_after(1, 100) == 0


def test_cooldown_is_per_user(monkeypatch):
    monkeypatch.setattr("rsc.llm.agent.budget.time.monotonic", lambda: 1000.0)
    tracker = CooldownTracker(seconds=20)

    tracker.start(1, 100)

    assert tracker.retry_after(1, 200) == 0


def test_cooldown_can_be_cleared(monkeypatch):
    """A failed question should not burn the asker's cooldown."""
    monkeypatch.setattr("rsc.llm.agent.budget.time.monotonic", lambda: 1000.0)
    tracker = CooldownTracker(seconds=20)

    tracker.start(1, 100)
    tracker.clear(1, 100)

    assert tracker.retry_after(1, 100) == 0


async def test_check_budget_reports_cooldown(cog, guild, member, monkeypatch):
    monkeypatch.setattr("rsc.llm.agent.budget.time.monotonic", lambda: 1000.0)
    tracker = CooldownTracker(seconds=20)
    tracker.start(guild.id, member.id)

    verdict = await check_budget(cog, guild, member, cooldown=tracker, user_cap=15, guild_cap=400, now=NOW)

    assert not verdict.allowed
    assert verdict.reason == "cooldown"
    assert verdict.rate_limited


# Daily caps


async def test_user_cap_blocks_at_the_limit(cog, guild, member):
    await seed_usage(cog, guild.id, member.id, day=usage_day(NOW), count=15)

    verdict = await check_budget(cog, guild, member, cooldown=CooldownTracker(seconds=0), user_cap=15, guild_cap=400, now=NOW)

    assert not verdict.allowed
    assert verdict.reason == "user_cap"


async def test_usage_resets_on_a_new_day(cog, guild, member):
    """Counters key off the day, so yesterday's total must not carry over."""
    yesterday = usage_day(NOW - timedelta(days=1))
    await seed_usage(cog, guild.id, member.id, day=yesterday, count=15)

    verdict = await check_budget(cog, guild, member, cooldown=CooldownTracker(seconds=0), user_cap=15, guild_cap=400, now=NOW)

    assert verdict.allowed


async def test_guild_cap_blocks_everyone(cog, guild, member):
    await seed_usage(cog, guild.id, GUILD_BUCKET, day=usage_day(NOW), count=400)

    verdict = await check_budget(cog, guild, member, cooldown=CooldownTracker(seconds=0), user_cap=15, guild_cap=400, now=NOW)

    assert not verdict.allowed
    assert verdict.reason == "guild_cap"


async def test_elevated_members_bypass_the_user_cap(cog, guild, member):
    await seed_usage(cog, guild.id, member.id, day=usage_day(NOW), count=999)
    cog.elevated_positions.return_value = frozenset({"ADM"})

    verdict = await check_budget(cog, guild, member, cooldown=CooldownTracker(seconds=0), user_cap=15, guild_cap=400, now=NOW)

    assert verdict.allowed


async def test_elevated_members_do_not_bypass_the_guild_cap(cog, guild, member):
    """Staff should not be able to exhaust the whole budget alone."""
    await seed_usage(cog, guild.id, GUILD_BUCKET, day=usage_day(NOW), count=400)
    cog.elevated_positions.return_value = frozenset({"ADM"})

    verdict = await check_budget(cog, guild, member, cooldown=CooldownTracker(seconds=0), user_cap=15, guild_cap=400, now=NOW)

    assert not verdict.allowed


async def test_manage_guild_bypasses_every_limit(cog, guild, member, monkeypatch):
    """Whoever configures the limits is not subject to them."""
    monkeypatch.setattr("rsc.llm.agent.budget.time.monotonic", lambda: 1000.0)
    member.guild_permissions = discord.Permissions(manage_guild=True)
    await seed_usage(cog, guild.id, member.id, day=usage_day(NOW), count=999)
    await seed_usage(cog, guild.id, GUILD_BUCKET, day=usage_day(NOW), count=999)
    tracker = CooldownTracker(seconds=20)
    tracker.start(guild.id, member.id)

    verdict = await check_budget(cog, guild, member, cooldown=tracker, user_cap=15, guild_cap=400, now=NOW)

    assert verdict.allowed


async def test_recorded_questions_count_toward_both_caps(cog, guild, member):
    for _ in range(15):
        await record_usage(cog, guild, member.id, tokens=10, now=NOW)

    user = await check_budget(cog, guild, member, cooldown=CooldownTracker(seconds=0), user_cap=15, guild_cap=400, now=NOW)
    server = await check_budget(cog, guild, member, cooldown=CooldownTracker(seconds=0), user_cap=0, guild_cap=15, now=NOW)

    assert (user.reason, server.reason) == ("user_cap", "guild_cap")


async def test_concurrent_answers_lose_no_usage(cog, guild, member):
    """Red's read, add and write per counter dropped increments when two answers finished together."""
    other = 200
    await asyncio.gather(
        *(record_usage(cog, guild, member.id, tokens=10, now=NOW) for _ in range(20)),
        *(record_usage(cog, guild, other, tokens=1, now=NOW) for _ in range(20)),
    )

    assert await usage_today(cog, guild, member.id, NOW) == (20, 200)
    assert await usage_today(cog, guild, other, NOW) == (20, 20)
    assert await usage_today(cog, guild, GUILD_BUCKET, NOW) == (40, 220)


async def test_usage_today_is_zero_before_the_first_question_of_the_day(cog, guild, member):
    await record_usage(cog, guild, member.id, tokens=10, now=NOW - timedelta(days=1))

    assert await usage_today(cog, guild, member.id, NOW) == (0, 0)


def test_users_outside_a_guild_are_not_exempt():
    """A discord.User has no guild permissions to check."""
    assert not is_budget_exempt(MagicMock(spec=discord.User))


async def test_zero_cap_disables_the_limit(cog, guild, member):
    await seed_usage(cog, guild.id, member.id, day=usage_day(NOW), count=9999)

    verdict = await check_budget(cog, guild, member, cooldown=CooldownTracker(seconds=0), user_cap=0, guild_cap=0, now=NOW)

    assert verdict.allowed


async def test_role_lookup_failure_does_not_block_the_question(cog, guild, member):
    """An elevated-role lookup is an optimisation, not a gate."""
    cog.elevated_positions.side_effect = RuntimeError("api down")

    verdict = await check_budget(cog, guild, member, cooldown=CooldownTracker(seconds=0), user_cap=15, guild_cap=400, now=NOW)

    assert verdict.allowed


# Usage accounting


def test_usage_accumulator_sums_across_calls():
    usage = UsageAccumulator()

    usage.record(
        ResponseUsage(
            input_tokens=100,
            output_tokens=10,
            total_tokens=110,
            input_tokens_details=InputTokensDetails(cached_tokens=90),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=5),
        )
    )
    usage.record(
        ResponseUsage(
            input_tokens=200,
            output_tokens=20,
            total_tokens=220,
            input_tokens_details=InputTokensDetails(cached_tokens=180),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=0),
        )
    )

    assert usage.total == 330
    assert usage.cached_tokens == 270
    assert usage.reasoning_tokens == 5
    assert usage.calls == 2


def test_usage_accumulator_tolerates_missing_usage():
    usage = UsageAccumulator()

    usage.record(None)

    assert usage.total == 0
    assert usage.calls == 0


# Tool cache


async def test_cache_serves_repeats_without_refetching():
    cache = ToolCache(ttl=60, maxsize=8)
    fetch = AsyncMock(return_value="value")
    key = cache_key(1, "list_franchises", {})

    assert await cache.get_or_fetch(key, fetch) == "value"
    assert await cache.get_or_fetch(key, fetch) == "value"
    assert fetch.await_count == 1


async def test_cache_expires_entries(monkeypatch):
    clock = {"now": 0.0}
    monkeypatch.setattr("rsc.llm.agent.cache.time.monotonic", lambda: clock["now"])
    cache = ToolCache(ttl=60, maxsize=8)
    fetch = AsyncMock(side_effect=["first", "second"])
    key = cache_key(1, "list_franchises", {})

    assert await cache.get_or_fetch(key, fetch) == "first"
    clock["now"] = 61
    assert await cache.get_or_fetch(key, fetch) == "second"


async def test_cache_separates_guilds_and_arguments():
    cache = ToolCache(ttl=60, maxsize=8)
    fetch = AsyncMock(side_effect=["a", "b", "c"])

    assert await cache.get_or_fetch(cache_key(1, "t", {}), fetch) == "a"
    assert await cache.get_or_fetch(cache_key(2, "t", {}), fetch) == "b"
    assert await cache.get_or_fetch(cache_key(1, "t", {"tier": "Master"}), fetch) == "c"


async def test_cache_evicts_beyond_maxsize():
    cache = ToolCache(ttl=60, maxsize=2)
    fetch = AsyncMock(return_value="v")

    for i in range(3):
        await cache.get_or_fetch(cache_key(1, "t", {"i": i}), fetch)

    assert len(cache._entries) == 2
