"""The plain reads and writes of the state repositories. The races live in test_db_races.py."""

from datetime import UTC, date, datetime, timedelta

import pytest
from pydantic import BaseModel

from rsc.db import Store
from rsc.db.state.checkins import CheckIn
from rsc.db.state.llm_usage import GUILD_BUCKET
from rsc.db.state.lobbies import LobbyDm, LobbyKind, LobbyRecord, LobbyTeam
from rsc.db.state.substitutes import Substitute

G = 100
NOW = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)


async def test_checkin_remove_is_idempotent(store: Store):
    await store.checkins.add(G, CheckIn(player=7, tier="Elite", date=NOW))
    assert await store.checkins.remove(G, 7) is True
    assert await store.checkins.remove(G, 7) is False
    assert await store.checkins.get(G, 7) is None


async def test_checkin_set_visible(store: Store):
    await store.checkins.add(G, CheckIn(player=7, tier="Elite", date=NOW))
    assert await store.checkins.set_visible(G, 7, False) is True
    stored = await store.checkins.get(G, 7)
    assert stored is not None and stored.visible is False
    assert await store.checkins.set_visible(G, 8, False) is False


async def test_checkin_clear_by_tier_then_all(store: Store):
    for player, tier in ((1, "Elite"), (2, "Elite"), (3, "Master")):
        await store.checkins.add(G, CheckIn(player=player, tier=tier, date=NOW))
    await store.checkins.add(G + 1, CheckIn(player=1, tier="Elite", date=NOW))
    assert await store.checkins.clear(G, tier="Elite") == 2
    assert [c.player for c in await store.checkins.in_guild(G)] == [3]
    assert await store.checkins.clear(G) == 1
    assert await store.checkins.in_guild(G) == []
    assert len(await store.checkins.in_guild(G + 1)) == 1


async def test_checkin_rejects_a_naive_datetime(store: Store):
    with pytest.raises(ValueError, match="timezone-aware"):
        await store.checkins.add(G, CheckIn(player=7, tier="Elite", date=datetime(2026, 11, 4, 12, 0)))  # noqa: DTZ001


def sub(player_in: int, at: datetime, tier: str | None = "Elite") -> Substitute:
    return Substitute(franchise="Franchise", gm=1, player_in=player_in, player_out=2, team="Team", tier=tier, date=at)


async def test_substitute_add_stores_and_a_repeat_returns_the_same_row(store: Store):
    first = await store.substitutes.add(G, sub(10, NOW))
    assert first.id is not None and first.player_in == 10 and first.date == NOW
    again = await store.substitutes.add(G, sub(10, NOW))
    assert again.id == first.id
    assert await store.substitutes.in_guild(G) == [first]


async def test_substitutes_due_remove_and_in_guild(store: Store):
    old = await store.substitutes.add(G, sub(10, NOW - timedelta(days=1)))
    new = await store.substitutes.add(G, sub(11, NOW, tier=None))
    await store.substitutes.add(G + 1, sub(12, NOW - timedelta(days=2)))
    assert await store.substitutes.due(G, NOW - timedelta(hours=1)) == [old]
    assert [s.player_in for s in await store.substitutes.in_guild(G)] == [10, 11]
    assert await store.substitutes.remove(old) is True
    assert await store.substitutes.remove(old) is False
    assert await store.substitutes.remove(sub(13, NOW)) is False  # never stored
    assert await store.substitutes.in_guild(G) == [new]
    assert await store.substitutes.clear(G) == 1
    assert await store.substitutes.in_guild(G) == []
    assert [s.player_in for s in await store.substitutes.in_guild(G + 1)] == [12]


async def test_llm_usage_prune_drops_only_old_days(store: Store):
    for day in (date(2026, 8, 1), date(2026, 11, 3), date(2026, 11, 4)):
        await store.llm_usage.reserve(G, 5, day, guild_cap=None, user_cap=None)
    await store.llm_usage.reserve(G + 1, 5, date(2026, 8, 1), guild_cap=None, user_cap=None)
    assert await store.llm_usage.prune(G, date(2026, 11, 3)) == 2  # the user row and the guild bucket
    assert (await store.llm_usage.today(G, GUILD_BUCKET, date(2026, 8, 1))).count == 0
    assert (await store.llm_usage.today(G, 5, date(2026, 11, 3))).count == 1
    assert (await store.llm_usage.today(G + 1, 5, date(2026, 8, 1))).count == 1


async def test_llm_usage_refuses_the_guild_bucket_as_a_user(store: Store):
    with pytest.raises(ValueError, match="guild bucket"):
        await store.llm_usage.reserve(G, GUILD_BUCKET, date(2026, 11, 4), guild_cap=None, user_cap=None)


async def test_announced_trade_contains(store: Store):
    assert await store.trades.contains(G, 9001) is False
    await store.trades.claim(G, 9001)
    assert await store.trades.contains(G, 9001) is True
    assert await store.trades.contains(G + 1, 9001) is False


class Card(BaseModel):
    lobby_id: int
    name: str


async def test_lobby_get_returns_the_card_and_its_dms(store: Store):
    book = store.lobby_book(LobbyKind.COMBINE, Card)
    await book.save(G, LobbyRecord(Card(lobby_id=1, name="Lobby 1"), channel_id=2, message_id=3, executor_id=4))
    await book.record_dm(G, 1, LobbyDm(20, 22, LobbyTeam.AWAY))
    await book.record_dm(G, 1, LobbyDm(10, 11, LobbyTeam.HOME))
    record = await book.get(G, 1)
    assert record is not None
    assert (record.card, record.channel_id, record.message_id, record.executor_id) == (Card(lobby_id=1, name="Lobby 1"), 2, 3, 4)
    assert record.dms == (LobbyDm(10, 11, LobbyTeam.HOME), LobbyDm(20, 22, LobbyTeam.AWAY))
    assert await book.get(G, 99) is None
    assert await store.lobby_book(LobbyKind.DEV_LEAGUE, Card).get(G, 1) is None


async def test_lobby_get_skips_an_unreadable_card(store: Store):
    class Wider(BaseModel):
        lobby_id: int
        name: str
        tier: str

    await store.lobby_book(LobbyKind.COMBINE, Card).save(
        G, LobbyRecord(Card(lobby_id=1, name="x"), channel_id=2, message_id=3, executor_id=None)
    )
    assert await store.lobby_book(LobbyKind.COMBINE, Wider).get(G, 1) is None


async def test_lobby_open_ids_per_kind(store: Store):
    combines = store.lobby_book(LobbyKind.COMBINE, Card)
    for lobby_id in (3, 1):
        await combines.save(G, LobbyRecord(Card(lobby_id=lobby_id, name="x"), channel_id=2, message_id=3, executor_id=None))
    await store.lobby_book(LobbyKind.DEV_LEAGUE, Card).save(
        G, LobbyRecord(Card(lobby_id=7, name="y"), channel_id=2, message_id=3, executor_id=None)
    )
    assert await combines.open_ids(G) == [1, 3]
    await combines.finish(G, 1)
    assert await combines.open_ids(G) == [3]
    assert await store.lobby_book(LobbyKind.DEV_LEAGUE, Card).open_ids(G) == [7]
