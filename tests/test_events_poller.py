"""Integration-shaped tests for `EventMixIn.poll_league_events`.

`plan_batch` is covered directly in `test_events.py`. These exercise the whole
poll: settings reads, cursor writes, dispatch, handler invocation, and Discord
output, against the real store with the API faked out.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from tests.memory_store import api_bot

from rsc.db import EventSettings, Store
from rsc.db.state.event_cursor import Cursor
from rsc.enums import EventAction
from rsc.events import handlers
from rsc.events.events import EventMixIn
from rsc.events.models import MAX_BACKLOG, MAX_EVENTS_PER_TICK, EventPage, EventPollState, LeagueEventData
from tests.utils import command_callback

from .test_events_fetch import FakeApi, stub_api


class Poller(EventMixIn):
    """Minimal harness: no real bot, no task loop, no live API."""

    def __init__(self, store: Store, events: list[LeagueEventData]):
        self.store = store
        self.dispatch = MagicMock()
        self.bot = MagicMock(dispatch=self.dispatch, api=api_bot(1, league=1).api, is_owner=AsyncMock(return_value=True))
        self._event_state = {}
        self._events = events
        self.sent: list[dict] = []
        self.fetch_calls: list[dict] = []

    async def fetch_league_events(self, guild, *, id__gt, limit, include_global=False):
        """Stand-in for the real request.

        Mirrors the contract that matters to the caller: ascending by id,
        exclusive cursor, `limit` bounds the slice, and `count` is the size of
        the whole backlog above the cursor rather than of the slice.
        """
        self.fetch_calls.append(
            {
                "id__gt": id__gt,
                "limit": limit,
                "include_global": include_global,
            }
        )
        matched = sorted((e for e in self._events if e.id > id__gt), key=lambda e: e.id)
        return EventPage(events=matched[:limit], count=len(matched))

    async def newest_league_event(self, guild, *, include_global=False):
        return max(self._events, key=lambda e: e.id, default=None)

    async def _get_event_channel(self, guild):
        channel = MagicMock()
        channel.send = AsyncMock(side_effect=lambda **kwargs: self.sent.append(kwargs))
        return channel

    def cards(self) -> list[discord.ui.Container]:
        """Every event card posted, across however many messages they were packed into."""
        return [card for call in self.sent for card in call["view"].children if isinstance(card, discord.ui.Container)]


# RSCMixIn declares ~100 abstractmethods purely for cross-mixin type hinting.
# Only the events ones matter here, and ABCMeta recomputes this set at class
# creation, so it has to be cleared afterwards.
Poller.__abstractmethods__ = frozenset()


class RequestPoller(Poller):
    """`Poller` with the real request layer, so a test sees what is sent to the API."""

    fetch_league_events = EventMixIn.fetch_league_events
    newest_league_event = EventMixIn.newest_league_event


def make_poller(store: Store, events: list[LeagueEventData]) -> Poller:
    """Build a `Poller`. ty cannot see the cleared abstract set, so `Poller(...)` reads as abstract."""
    poller = object.__new__(Poller)
    poller.__init__(store, events)
    return poller


@pytest.fixture
def guild() -> MagicMock:
    g = MagicMock()
    g.id = 1
    g.name = "Test Guild"
    return g


def evt(event_id: int, **kwargs) -> LeagueEventData:
    kwargs.setdefault("category", "TRN")
    kwargs.setdefault("action", "PSG")
    kwargs.setdefault("created_at", datetime.now(UTC) - timedelta(seconds=30))
    kwargs.setdefault("payload", {"n": event_id})
    kwargs.setdefault("league", 1)
    kwargs.setdefault("is_public", True)
    return LeagueEventData(id=event_id, **kwargs)


async def enable(store: Store, **settings) -> Store:
    await store.settings.update(EventSettings, 1, lambda s: s.replace(enabled=True, **settings))
    return store


async def prime(store: Store, confirmed_id: int = 5, seen_ids: list[int] | None = None, **settings) -> Store:
    """A guild that has already bootstrapped."""
    await enable(store, **settings)
    cursor = await store.event_cursors.move(1, confirmed_id=confirmed_id, confirmed_created_at=datetime.now(UTC) - timedelta(minutes=1))
    if seen_ids:
        await store.event_cursors.advance(
            1,
            expect=cursor,
            confirmed_id=confirmed_id,
            confirmed_created_at=cursor.confirmed_created_at,
            seen_ids=frozenset(seen_ids),
            processed=0,
        )
    return store


async def cursor_of(store: Store) -> Cursor:
    cursor = await store.event_cursors.get(1)
    assert cursor is not None
    return cursor


class TestBootstrap:
    async def test_seeds_cursor_without_processing(self, guild, store):
        """A fresh guild must not dump its whole history into the channel."""
        await enable(store)
        poller = make_poller(store, [evt(i) for i in range(1, 6)])

        await poller.poll_league_events(guild, EventPollState())

        assert (await cursor_of(store)).confirmed_id == 5
        assert (await cursor_of(store)).confirmed_created_at is not None
        assert poller.sent == []
        assert poller.dispatch.call_count == 0

    async def test_empty_api_still_records_a_timestamp(self, guild, store):
        """Otherwise it would re-bootstrap forever and never bound its fetches."""
        await enable(store)
        poller = make_poller(store, [])

        await poller.poll_league_events(guild, EventPollState())

        assert (await cursor_of(store)).confirmed_id == 0
        assert (await cursor_of(store)).confirmed_created_at is not None


class TestSteadyState:
    async def test_processes_dispatches_and_posts_new_events(self, guild, store):
        await prime(store)
        poller = make_poller(store, [evt(i) for i in range(1, 9)])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.dispatch.call_count == 3
        assert len(poller.cards()) == 3
        assert sorted((await cursor_of(store)).seen_ids) == [6, 7, 8]
        assert (await cursor_of(store)).total_processed == 3

    async def test_dispatches_the_local_dataclass(self, guild, store):
        """Consumers must not be coupled to the generated client model."""
        await prime(store)
        poller = make_poller(store, [evt(6)])

        await poller.poll_league_events(guild, EventPollState())

        event_name, _guild, event = poller.dispatch.call_args.args
        assert event_name == "rsc_league_event"
        assert isinstance(event, LeagueEventData)

    async def test_watermark_lags_behind_processed_events(self, guild, store):
        await prime(store)
        poller = make_poller(store, [evt(i) for i in range(1, 9)])

        await poller.poll_league_events(guild, EventPollState())

        assert (await cursor_of(store)).confirmed_id == 5, "watermark must not jump to the newest id"

    async def test_repolling_the_same_response_does_not_duplicate(self, guild, store):
        """The dedup set is persisted precisely so this cannot happen."""
        await prime(store)
        events = [evt(i) for i in range(1, 9)]
        state = EventPollState()

        await make_poller(store, events).poll_league_events(guild, state)
        second = make_poller(store, events)
        await second.poll_league_events(guild, state)

        assert second.dispatch.call_count == 0
        assert second.sent == []


class TestDiscordOutput:
    async def test_every_send_suppresses_mentions(self, guild, store):
        """`payload` is untrusted API JSON and could contain @everyone."""
        await prime(store)
        poller = make_poller(store, [evt(6, payload={"msg": "@everyone"})])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.sent
        for call in poller.sent:
            mentions = call["allowed_mentions"]
            assert mentions.everyone is False
            assert mentions.roles is False
            assert mentions.users is False

    async def test_filters_suppress_posting_but_not_processing(self, guild, store):
        await prime(store, category_filter=["ANN"])
        poller = make_poller(store, [evt(6, category="TRN")])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.sent == [], "filtered event must not be posted"
        assert poller.dispatch.call_count == 1, "filtered event must still dispatch"
        assert sorted((await cursor_of(store)).seen_ids) == [6], "filtered event must still advance the cursor"

    async def test_unconfigured_channel_still_advances(self, guild, store):
        """Configuring a channel later must not replay everything into it."""
        await prime(store)
        poller = make_poller(store, [evt(i) for i in range(1, 9)])
        poller._get_event_channel = AsyncMock(return_value=None)

        await poller.poll_league_events(guild, EventPollState())

        assert poller.dispatch.call_count == 3
        assert sorted((await cursor_of(store)).seen_ids) == [6, 7, 8]

    async def test_oversized_backlog_posts_a_summary_instead(self, guild, store):
        await prime(store)
        poller = make_poller(store, [evt(i) for i in range(6, 1000)])

        await poller.poll_league_events(guild, EventPollState())

        cards = poller.cards()
        assert len(cards) == 1
        heading = next(item for item in cards[0].walk_children() if isinstance(item, discord.ui.TextDisplay))
        assert heading.content == "## League Event Backlog Skipped"

    async def test_oversized_backlog_skips_to_the_newest_id(self, guild, store):
        """Safe from a partial walk: the feed is newest-first, so page one
        carries the maximum id."""
        await prime(store)
        poller = make_poller(store, [evt(i) for i in range(6, 1000)])

        await poller.poll_league_events(guild, EventPollState())

        assert (await cursor_of(store)).confirmed_id == 999
        assert sorted((await cursor_of(store)).seen_ids) == []
        assert poller.dispatch.call_count == 0, "skipped events must not be dispatched"


class TestScope:
    """`league=` is an inner join and cannot reach global (null-league) events."""

    @staticmethod
    def scope_kwargs(poller: "Poller") -> dict:
        return poller.fetch_calls[-1]

    async def test_league_scope_when_global_is_disabled(self, guild, store):
        await prime(store, include_global=False)
        poller = make_poller(store, [evt(6)])

        await poller.poll_league_events(guild, EventPollState())

        assert self.scope_kwargs(poller)["include_global"] is False

    async def test_global_scope_is_the_default(self, guild, store):
        """Off by default, the entire `SYS` error stream is unreachable: every
        event the nightly pull emits is global, because it runs across all
        leagues at once. Sibling leagues that come with guild scoping are
        dropped by `_in_scope`, so this costs nothing."""
        await prime(store)
        poller = make_poller(store, [evt(6)])

        await poller.poll_league_events(guild, EventPollState())

        assert self.scope_kwargs(poller)["include_global"] is True

    async def test_include_global_is_passed_through(self, guild, store):
        await prime(store, include_global=True)
        poller = make_poller(store, [evt(6)])

        await poller.poll_league_events(guild, EventPollState())

        assert self.scope_kwargs(poller)["include_global"] is True

    async def test_cursor_is_the_lagged_watermark(self, guild, store):
        """Not the highest id seen. Re-reading the lag window is what catches a
        transaction that committed after a higher id was already visible."""
        await prime(store, confirmed_id=5, seen_ids=[6, 7, 8])
        poller = make_poller(store, [evt(i) for i in range(1, 12)])

        await poller.poll_league_events(guild, EventPollState())

        assert self.scope_kwargs(poller)["id__gt"] == 5

    async def test_window_covers_the_dedup_set_plus_a_batch(self, guild, store):
        """The window opens at the watermark, so its oldest rows are ids already
        handled. Requesting only a batch's worth would return nothing new and
        the poller would stall."""
        await prime(store, confirmed_id=5, seen_ids=list(range(6, 106)))
        poller = make_poller(store, [evt(i) for i in range(1, 200)])

        await poller.poll_league_events(guild, EventPollState())

        call = self.scope_kwargs(poller)
        assert call["limit"] >= 100 + MAX_EVENTS_PER_TICK

    async def test_makes_progress_with_a_large_dedup_set(self, guild, store):
        """The stall this guards against is silent, so assert on the outcome."""
        await prime(store, confirmed_id=5, seen_ids=list(range(6, 106)))
        poller = make_poller(store, [evt(i) for i in range(1, 200)])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.dispatch.call_count == MAX_EVENTS_PER_TICK
        dispatched = [c.args[2].id for c in poller.dispatch.call_args_list]
        assert dispatched == list(range(106, 106 + MAX_EVENTS_PER_TICK))

    async def test_global_events_are_processed_when_returned(self, guild, store):
        await prime(store, include_global=True)
        poller = make_poller(store, [LeagueEventData(id=6, league=None, category="SYS", action="MPF", severity="ERR")])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.dispatch.call_count == 1
        _name, _guild, event = poller.dispatch.call_args.args
        assert event.is_global


class TestLeagueScoping:
    """`include_global` widens the query from `league=` to `guild_id=`, which is an
    inner join on `league.guild_id` - so another league sharing this guild comes
    back too. Those must not reach dispatch or a handler."""

    @staticmethod
    def foreign(event_id: int) -> LeagueEventData:
        return evt(event_id, league=999)

    async def test_other_league_is_not_dispatched(self, guild, store):
        await prime(store, include_global=True)
        poller = make_poller(store, [self.foreign(6)])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.dispatch.call_count == 0

    async def test_other_league_does_not_run_handlers(self, guild, store, monkeypatch):
        """The concrete hazard: a sibling league's `PTR` announcing a foreign
        trade into this guild's transaction channel."""
        ran = []

        async def record(_cog, _guild, event):
            ran.append(event.id)

        monkeypatch.setitem(handlers.EVENT_HANDLERS, EventAction.PLAYER_SIGNED, record)

        await prime(store, include_global=True)
        poller = make_poller(store, [self.foreign(6), evt(7)])

        await poller.poll_league_events(guild, EventPollState())

        assert ran == [7]

    async def test_other_league_is_not_posted(self, guild, store):
        await prime(store, include_global=True)
        poller = make_poller(store, [self.foreign(6)])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.sent == []

    async def test_other_league_still_advances_the_cursor(self, guild, store):
        """Out of scope means "not ours to act on", never "not yet read".
        Re-reading it every tick would wedge the watermark behind it forever."""
        await prime(store, confirmed_id=5, include_global=True)
        poller = make_poller(store, [self.foreign(6), self.foreign(7)])

        await poller.poll_league_events(guild, EventPollState())

        assert sorted((await cursor_of(store)).seen_ids) == [6, 7]

    async def test_global_events_are_always_in_scope(self, guild, store):
        """The whole point of `include_global`. A null league is not a mismatch."""
        await prime(store, include_global=True)
        poller = make_poller(store, [LeagueEventData(id=6, league=None, category="SYS", action="TMF", severity="ERR")])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.dispatch.call_count == 1

    async def test_own_league_is_in_scope(self, guild, store):
        await prime(store, include_global=True)
        poller = make_poller(store, [evt(6)])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.dispatch.call_count == 1


class TestGating:
    async def test_disabled_guild_is_a_no_op(self, guild, store):
        poller = make_poller(store, [evt(i) for i in range(1, 9)])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.dispatch.call_count == 0
        assert await store.event_cursors.get(1) is None

    async def test_unconfigured_api_is_a_no_op(self, guild, store):
        await enable(store)
        poller = make_poller(store, [evt(1)])
        poller.bot.api = api_bot(1, url=None, league=1).api

        await poller.poll_league_events(guild, EventPollState())

        assert await store.event_cursors.get(1) is None

    async def test_unconfigured_league_is_a_no_op(self, guild, store):
        await enable(store)
        poller = make_poller(store, [evt(1)])
        poller.bot.api = api_bot(1).api

        await poller.poll_league_events(guild, EventPollState())

        assert await store.event_cursors.get(1) is None


class TestHandlers:
    async def test_a_failing_handler_does_not_block_the_cursor(self, guild, store, monkeypatch):
        async def boom(_cog, _guild, _event):
            raise RuntimeError("handler exploded")

        monkeypatch.setitem(handlers.EVENT_HANDLERS, EventAction.PLAYER_SIGNED, boom)

        await prime(store)
        poller = make_poller(store, [evt(6)])

        await poller.poll_league_events(guild, EventPollState())

        assert sorted((await cursor_of(store)).seen_ids) == [6]
        assert poller.dispatch.call_count == 1


class TestCursorRace:
    async def test_an_admin_move_during_a_poll_is_not_overwritten(self, guild, store, monkeypatch):
        """`/rsc events cursor` used to lose to a poll that read the cursor before the move and saved after it."""

        async def admin_moves_the_cursor(_cog, _guild, _event):
            await store.event_cursors.move(1, confirmed_id=50, confirmed_created_at=datetime.now(UTC))

        monkeypatch.setitem(handlers.EVENT_HANDLERS, EventAction.PLAYER_SIGNED, admin_moves_the_cursor)
        await prime(store)
        poller = make_poller(store, [evt(6)])

        await poller.poll_league_events(guild, EventPollState())

        cursor = await cursor_of(store)
        assert (cursor.confirmed_id, cursor.seen_ids, cursor.total_processed) == (50, frozenset(), 0)


class TestPrivateEvents:
    """`include_private` decides what is posted, never what is read or acted on."""

    @staticmethod
    async def requested_visibility(store: Store, total: int) -> list:
        """Poll once through the real request layer and return the `is_public` of every request."""
        poller = object.__new__(RequestPoller)
        poller.__init__(store, [])
        api = FakeApi(total=total)
        client_patch, api_patch = stub_api(api)
        with client_patch as client_cls, api_patch:
            client_cls.return_value.__aenter__.return_value = MagicMock()
            client_cls.return_value.__aexit__.return_value = False
            await poller.poll_league_events(MagicMock(id=1), EventPollState())
        return [call["is_public"] for call in api.calls]

    async def test_bootstrap_reads_private_events(self, store):
        assert await self.requested_visibility(await enable(store), total=3) == [None]

    async def test_poll_reads_private_events(self, store):
        assert await self.requested_visibility(await prime(store, confirmed_id=0), total=3) == [None]

    async def test_backlog_skip_reads_private_events(self, store):
        """The skip jumps to the newest id, which must be the newest the poll can see."""
        assert await self.requested_visibility(await prime(store, confirmed_id=0), total=MAX_BACKLOG + 1) == [None, None]

    async def test_private_event_runs_its_handler_but_is_not_posted(self, guild, store, monkeypatch):
        ran = []

        async def record(_cog, _guild, event):
            ran.append(event.id)

        monkeypatch.setitem(handlers.EVENT_HANDLERS, EventAction.PLAYER_SIGNED, record)
        poller = make_poller(await prime(store), [evt(6, is_public=False), evt(7)])

        await poller.poll_league_events(guild, EventPollState())

        assert ran == [6, 7]
        assert poller.dispatch.call_count == 2
        assert len(poller.cards()) == 1

    async def test_private_event_is_posted_when_included(self, guild, store):
        poller = make_poller(await prime(store, include_private=True), [evt(6, is_public=False), evt(7)])

        await poller.poll_league_events(guild, EventPollState())

        assert len(poller.cards()) == 2


class TestStatus:
    async def _fields(self, poller: Poller, guild) -> dict[str, str | None]:
        interaction = MagicMock(guild=guild)
        interaction.response.send_message = AsyncMock()
        await command_callback(EventMixIn._rsc_events_status)(poller, interaction)
        sent = interaction.response.send_message.await_args
        assert sent is not None
        return {f.name: f.value for f in sent.kwargs["embed"].fields}

    async def test_shows_the_cursor(self, guild, store):
        await prime(store, confirmed_id=5, seen_ids=[6, 7])
        await store.event_cursors.advance(
            1,
            expect=await cursor_of(store),
            confirmed_id=5,
            confirmed_created_at=None,
            seen_ids=frozenset({6, 7}),
            processed=4,
        )

        fields = await self._fields(make_poller(store, []), guild)

        assert (fields["Confirmed Event ID"], fields["Pending Dedup IDs"], fields["Lifetime Processed"]) == ("5", "2", "4")
        assert fields["Latest Event Time"] == "Never"

    async def test_a_guild_never_bootstrapped_shows_zeroes(self, guild, store):
        fields = await self._fields(make_poller(store, []), guild)

        assert (fields["Confirmed Event ID"], fields["Pending Dedup IDs"], fields["Lifetime Processed"]) == ("0", "0", "0")
        assert fields["Latest Event Time"] == "Never"
