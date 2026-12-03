"""The race fixes, exercised for real: concurrent tasks on separate connections."""

import asyncio
from collections import Counter
from datetime import UTC, date, datetime, timedelta

from rsc.db import LLMSettings, Store
from rsc.db.state.checkins import CheckIn
from rsc.db.state.dm_runs import Claimed, DmRunKind, Superseded
from rsc.db.state.llm_usage import GUILD_BUCKET, Cap
from rsc.db.state.lobbies import LobbyDm, LobbyKind, LobbyRecord, LobbyTeam
from pydantic import BaseModel

G = 100
NOW = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)


async def test_double_click_checks_in_once(store: Store):
    results = await asyncio.gather(*(store.checkins.add(G, CheckIn(player=7, tier="Elite", date=NOW)) for _ in range(20)))
    assert results.count(True) == 1
    assert len(await store.checkins.in_guild(G)) == 1


async def test_expire_is_one_statement_and_idempotent(store: Store):
    await store.checkins.add(G, CheckIn(player=1, tier="A", date=NOW - timedelta(days=2)))
    await store.checkins.add(G, CheckIn(player=2, tier="A", date=NOW))
    gone = await store.checkins.expire_before(G, NOW - timedelta(days=1))
    assert [c.player for c in gone] == [1]
    assert await store.checkins.expire_before(G, NOW - timedelta(days=1)) == []


async def test_role_users_concurrent_marks_keep_every_entry(store: Store):
    await asyncio.gather(*(store.devleague_roles.mark(G, uid) for uid in range(1, 51)))
    assert await store.devleague_roles.snapshot(G) == frozenset(range(1, 51))


async def test_llm_counters_do_not_lose_increments(store: Store):
    day = date(2026, 11, 4)

    async def question(user: int) -> None:
        await store.llm_usage.reserve(G, user, day, guild_cap=None, user_cap=None)
        await store.llm_usage.add_tokens(G, user, day, 10)

    await asyncio.gather(*(question(5 + i % 3) for i in range(60)))
    guild = await store.llm_usage.today(G, GUILD_BUCKET, day)
    assert (guild.count, guild.tokens) == (60, 600)
    per_user = [await store.llm_usage.today(G, u, day) for u in (5, 6, 7)]
    assert [(u.count, u.tokens) for u in per_user] == [(20, 200)] * 3


async def test_llm_guild_cap_admits_exactly_the_cap(store: Store):
    day = date(2026, 11, 4)
    refusals = await asyncio.gather(*(store.llm_usage.reserve(G, 5 + i, day, guild_cap=7, user_cap=None) for i in range(25)))
    assert Counter(refusals) == {None: 7, Cap.GUILD: 18}
    assert (await store.llm_usage.today(G, GUILD_BUCKET, day)).count == 7


async def test_llm_user_cap_admits_exactly_the_cap_and_refusals_leave_the_guild_count(store: Store):
    day = date(2026, 11, 4)
    for other in (6, 7, 8):
        await store.llm_usage.reserve(G, other, day, guild_cap=None, user_cap=None)
    refusals = await asyncio.gather(*(store.llm_usage.reserve(G, 5, day, guild_cap=None, user_cap=4) for _ in range(25)))
    assert Counter(refusals) == {None: 4, Cap.USER: 21}
    assert (await store.llm_usage.today(G, 5, day)).count == 4
    assert (await store.llm_usage.today(G, GUILD_BUCKET, day)).count == 3 + 4


async def test_llm_released_reservation_frees_its_slot(store: Store):
    day = date(2026, 11, 4)
    assert await store.llm_usage.reserve(G, 5, day, guild_cap=1, user_cap=1) is None
    assert await store.llm_usage.reserve(G, 5, day, guild_cap=None, user_cap=1) is Cap.USER
    assert await store.llm_usage.reserve(G, 6, day, guild_cap=1, user_cap=None) is Cap.GUILD
    await store.llm_usage.release(G, 5, day)
    assert await store.llm_usage.reserve(G, 6, day, guild_cap=1, user_cap=1) is None
    assert (await store.llm_usage.today(G, 5, day)).count == 0
    assert (await store.llm_usage.today(G, GUILD_BUCKET, day)).count == 1


async def test_trade_announced_exactly_once_and_bounded(store: Store):
    wins = await asyncio.gather(*(store.trades.claim(G, 9001) for _ in range(10)))
    assert wins.count(True) == 1
    for tid in range(1, 260):
        await store.trades.claim(G, tid)
    assert not await store.trades.claim(G, 259)  # newest survive the prune
    assert await store.trades.claim(G, 1)  # oldest was pruned, as the list's last-200 trim did


async def test_dm_run_claim_has_one_winner(store: Store):
    first = await store.dm_runs.claim(G, DmRunKind.INTENT, seen=None, season=25, executor_id=1, now=NOW)
    assert isinstance(first, Claimed)
    seen = first.run
    outcomes = await asyncio.gather(
        *(store.dm_runs.claim(G, DmRunKind.INTENT, seen=seen, season=25, executor_id=u, now=NOW) for u in (2, 3, 4))
    )
    assert sum(isinstance(o, Claimed) for o in outcomes) == 1
    assert sum(isinstance(o, Superseded) for o in outcomes) == 2


async def test_dm_run_blind_claim_loses_to_existing_run(store: Store):
    await store.dm_runs.claim(G, DmRunKind.INTENT, seen=None, season=25, executor_id=1, now=NOW)
    again = await store.dm_runs.claim(G, DmRunKind.INTENT, seen=None, season=25, executor_id=2, now=NOW)
    assert isinstance(again, Superseded) and again.current.executor_id == 1


async def test_event_cursor_cas_rejects_a_stale_poll(store: Store):
    cur = await store.event_cursors.move(G, confirmed_id=10, confirmed_created_at=NOW)
    # an admin moves the cursor while a poll is in flight
    await store.event_cursors.move(G, confirmed_id=500, confirmed_created_at=NOW)
    stale = await store.event_cursors.advance(
        G, expect=cur, confirmed_id=12, confirmed_created_at=NOW, seen_ids=frozenset({11}), processed=2
    )
    assert stale is None
    cursor = await store.event_cursors.get(G)
    assert cursor is not None and cursor.confirmed_id == 500


class Card(BaseModel):
    lobby_id: int
    name: str


async def test_late_dm_after_finish_is_reported_not_lost(store: Store):
    book = store.lobby_book(LobbyKind.COMBINE, Card)
    await book.save(G, LobbyRecord(Card(lobby_id=1, name="x"), channel_id=2, message_id=3, executor_id=None))
    assert await book.record_dm(G, 1, LobbyDm(10, 11, LobbyTeam.HOME))
    done, late = await asyncio.gather(book.finish(G, 1), book.record_dm(G, 1, LobbyDm(20, 21, LobbyTeam.AWAY)))
    assert done is not None
    # Either the DM made it into teardown's list, or record_dm saw the lobby gone and said so.
    assert (LobbyDm(20, 21, LobbyTeam.AWAY) in done.dms) == late
    assert await book.finish(G, 1) is None


async def test_settings_updates_compose_under_the_row_lock(store: Store):
    await asyncio.gather(
        *(store.settings.update(LLMSettings, G, lambda s, i=i: s.replace(blacklist=(*s.blacklist, i + 1))) for i in range(30))
    )
    assert sorted(store.settings.get(LLMSettings, G).blacklist) == list(range(1, 31))
