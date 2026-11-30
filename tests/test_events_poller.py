"""Integration-shaped tests for `EventMixIn.poll_league_events`.

`plan_batch` is covered directly in `test_events.py`. These exercise the whole
poll: config reads and writes, dispatch, handler invocation, and Discord output,
with the API and Red's Config faked out.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from redbot.core import Config
from rscapi import Configuration

from rsc.enums import EventAction
from rsc.events import handlers
from rsc.events.events import EventMixIn, defaults_guild
from rsc.events.models import MAX_BACKLOG, MAX_EVENTS_PER_TICK, EventPage, EventPollState, LeagueEventData

from .test_events_fetch import FakeApi, stub_api


class FakeValue:
    """Stands in for a redbot Config value proxy."""

    def __init__(self, store: dict, key: str):
        self._store, self._key = store, key

    async def __call__(self):
        return self._store[self._key]

    async def set(self, value):
        self._store[self._key] = value


class FakeGroup:
    def __init__(self, store: dict):
        self._store = store

    def __getattr__(self, name: str) -> FakeValue:
        return FakeValue(self._store, name)

    async def all(self) -> dict:
        return dict(self._store)


def fake_config(store: dict) -> MagicMock:
    config = MagicMock(spec=Config)
    config.custom.side_effect = lambda *_args: FakeGroup(store)
    return config


class Poller(EventMixIn):
    """Minimal harness: no Red bot, no task loop, no live API."""

    def __init__(self, store: dict, events: list[LeagueEventData]):
        self.config = fake_config(store)
        self.bot = MagicMock()
        self.bot.dispatch = MagicMock()
        self._api_conf = {1: MagicMock(spec=Configuration)}
        self._league = {1: 1}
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


# RSCMixIn declares ~100 abstractmethods purely for cross-mixin type hinting.
# Only the events ones matter here, and ABCMeta recomputes this set at class
# creation, so it has to be cleared afterwards.
Poller.__abstractmethods__ = frozenset()


class RequestPoller(Poller):
    """`Poller` with the real request layer, so a test sees what is sent to the API."""

    fetch_league_events = EventMixIn.fetch_league_events
    newest_league_event = EventMixIn.newest_league_event


def make_poller(store: dict, events: list[LeagueEventData]) -> Poller:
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


def enabled_store(**overrides) -> dict:
    store = dict(defaults_guild)
    store["EventsEnabled"] = True
    store.update(overrides)
    return store


def primed_store(confirmed_id: int = 5, **overrides) -> dict:
    """A guild that has already bootstrapped."""
    return enabled_store(
        ConfirmedId=confirmed_id,
        ConfirmedCreatedAt=(datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
        **overrides,
    )


class TestBootstrap:
    async def test_seeds_cursor_without_processing(self, guild):
        """A fresh guild must not dump its whole history into the channel."""
        store = enabled_store()
        poller = make_poller(store, [evt(i) for i in range(1, 6)])

        await poller.poll_league_events(guild, EventPollState())

        assert store["ConfirmedId"] == 5
        assert store["ConfirmedCreatedAt"] is not None
        assert poller.sent == []
        assert poller.bot.dispatch.call_count == 0

    async def test_empty_api_still_records_a_timestamp(self, guild):
        """Otherwise it would re-bootstrap forever and never bound its fetches."""
        store = enabled_store()
        poller = make_poller(store, [])

        await poller.poll_league_events(guild, EventPollState())

        assert store["ConfirmedId"] == 0
        assert store["ConfirmedCreatedAt"] is not None


class TestSteadyState:
    async def test_processes_dispatches_and_posts_new_events(self, guild):
        store = primed_store()
        poller = make_poller(store, [evt(i) for i in range(1, 9)])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.bot.dispatch.call_count == 3
        assert sum(len(call["embeds"]) for call in poller.sent) == 3
        assert store["SeenIds"] == [6, 7, 8]
        assert store["TotalProcessed"] == 3

    async def test_dispatches_the_local_dataclass(self, guild):
        """Consumers must not be coupled to the generated client model."""
        store = primed_store()
        poller = make_poller(store, [evt(6)])

        await poller.poll_league_events(guild, EventPollState())

        event_name, _guild, event = poller.bot.dispatch.call_args.args
        assert event_name == "rsc_league_event"
        assert isinstance(event, LeagueEventData)

    async def test_watermark_lags_behind_processed_events(self, guild):
        store = primed_store()
        poller = make_poller(store, [evt(i) for i in range(1, 9)])

        await poller.poll_league_events(guild, EventPollState())

        assert store["ConfirmedId"] == 5, "watermark must not jump to the newest id"

    async def test_repolling_the_same_response_does_not_duplicate(self, guild):
        """The dedup set is persisted precisely so this cannot happen."""
        store = primed_store()
        events = [evt(i) for i in range(1, 9)]
        state = EventPollState()

        await make_poller(store, events).poll_league_events(guild, state)
        second = make_poller(store, events)
        await second.poll_league_events(guild, state)

        assert second.bot.dispatch.call_count == 0
        assert second.sent == []


class TestDiscordOutput:
    async def test_every_send_suppresses_mentions(self, guild):
        """`payload` is untrusted API JSON and could contain @everyone."""
        store = primed_store()
        poller = make_poller(store, [evt(6, payload={"msg": "@everyone"})])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.sent
        for call in poller.sent:
            mentions = call["allowed_mentions"]
            assert mentions.everyone is False
            assert mentions.roles is False
            assert mentions.users is False

    async def test_filters_suppress_posting_but_not_processing(self, guild):
        store = primed_store(CategoryFilter=["ANN"])
        poller = make_poller(store, [evt(6, category="TRN")])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.sent == [], "filtered event must not be posted"
        assert poller.bot.dispatch.call_count == 1, "filtered event must still dispatch"
        assert store["SeenIds"] == [6], "filtered event must still advance the cursor"

    async def test_unconfigured_channel_still_advances(self, guild):
        """Configuring a channel later must not replay everything into it."""
        store = primed_store()
        poller = make_poller(store, [evt(i) for i in range(1, 9)])
        poller._get_event_channel = AsyncMock(return_value=None)

        await poller.poll_league_events(guild, EventPollState())

        assert poller.bot.dispatch.call_count == 3
        assert store["SeenIds"] == [6, 7, 8]

    async def test_oversized_backlog_posts_a_summary_instead(self, guild):
        store = primed_store()
        poller = make_poller(store, [evt(i) for i in range(6, 1000)])

        await poller.poll_league_events(guild, EventPollState())

        embeds = [e for call in poller.sent for e in call["embeds"]]
        assert len(embeds) == 1
        assert embeds[0].title == "League Event Backlog Skipped"

    async def test_oversized_backlog_skips_to_the_newest_id(self, guild):
        """Safe from a partial walk: the feed is newest-first, so page one
        carries the maximum id."""
        store = primed_store()
        poller = make_poller(store, [evt(i) for i in range(6, 1000)])

        await poller.poll_league_events(guild, EventPollState())

        assert store["ConfirmedId"] == 999
        assert store["SeenIds"] == []
        assert poller.bot.dispatch.call_count == 0, "skipped events must not be dispatched"


class TestScope:
    """`league=` is an inner join and cannot reach global (null-league) events."""

    @staticmethod
    def scope_kwargs(poller: "Poller") -> dict:
        return poller.fetch_calls[-1]

    async def test_league_scope_when_global_is_disabled(self, guild):
        store = primed_store(IncludeGlobal=False)
        poller = make_poller(store, [evt(6)])

        await poller.poll_league_events(guild, EventPollState())

        assert self.scope_kwargs(poller)["include_global"] is False

    async def test_global_scope_is_the_default(self, guild):
        """Off by default, the entire `SYS` error stream is unreachable: every
        event the nightly pull emits is global, because it runs across all
        leagues at once. Sibling leagues that come with guild scoping are
        dropped by `_in_scope`, so this costs nothing."""
        store = primed_store()
        poller = make_poller(store, [evt(6)])

        await poller.poll_league_events(guild, EventPollState())

        assert self.scope_kwargs(poller)["include_global"] is True

    async def test_include_global_is_passed_through(self, guild):
        store = primed_store(IncludeGlobal=True)
        poller = make_poller(store, [evt(6)])

        await poller.poll_league_events(guild, EventPollState())

        assert self.scope_kwargs(poller)["include_global"] is True

    async def test_cursor_is_the_lagged_watermark(self, guild):
        """Not the highest id seen. Re-reading the lag window is what catches a
        transaction that committed after a higher id was already visible."""
        store = primed_store(confirmed_id=5, SeenIds=[6, 7, 8])
        poller = make_poller(store, [evt(i) for i in range(1, 12)])

        await poller.poll_league_events(guild, EventPollState())

        assert self.scope_kwargs(poller)["id__gt"] == 5

    async def test_window_covers_the_dedup_set_plus_a_batch(self, guild):
        """The window opens at the watermark, so its oldest rows are ids already
        handled. Requesting only a batch's worth would return nothing new and
        the poller would stall."""
        store = primed_store(confirmed_id=5, SeenIds=list(range(6, 106)))
        poller = make_poller(store, [evt(i) for i in range(1, 200)])

        await poller.poll_league_events(guild, EventPollState())

        call = self.scope_kwargs(poller)
        assert call["limit"] >= 100 + MAX_EVENTS_PER_TICK

    async def test_makes_progress_with_a_large_dedup_set(self, guild):
        """The stall this guards against is silent, so assert on the outcome."""
        store = primed_store(confirmed_id=5, SeenIds=list(range(6, 106)))
        poller = make_poller(store, [evt(i) for i in range(1, 200)])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.bot.dispatch.call_count == MAX_EVENTS_PER_TICK
        dispatched = [c.args[2].id for c in poller.bot.dispatch.call_args_list]
        assert dispatched == list(range(106, 106 + MAX_EVENTS_PER_TICK))

    async def test_global_events_are_processed_when_returned(self, guild):
        store = primed_store(IncludeGlobal=True)
        poller = make_poller(store, [LeagueEventData(id=6, league=None, category="SYS", action="MPF", severity="ERR")])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.bot.dispatch.call_count == 1
        _name, _guild, event = poller.bot.dispatch.call_args.args
        assert event.is_global


class TestLeagueScoping:
    """`IncludeGlobal` widens the query from `league=` to `guild_id=`, which is an
    inner join on `league.guild_id` - so another league sharing this guild comes
    back too. Those must not reach dispatch or a handler."""

    @staticmethod
    def foreign(event_id: int) -> LeagueEventData:
        return evt(event_id, league=999)

    async def test_other_league_is_not_dispatched(self, guild):
        store = primed_store(IncludeGlobal=True)
        poller = make_poller(store, [self.foreign(6)])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.bot.dispatch.call_count == 0

    async def test_other_league_does_not_run_handlers(self, guild, monkeypatch):
        """The concrete hazard: a sibling league's `PTR` announcing a foreign
        trade into this guild's transaction channel."""
        ran = []

        async def record(_cog, _guild, event):
            ran.append(event.id)

        monkeypatch.setitem(handlers.EVENT_HANDLERS, EventAction.PLAYER_SIGNED, record)

        store = primed_store(IncludeGlobal=True)
        poller = make_poller(store, [self.foreign(6), evt(7)])

        await poller.poll_league_events(guild, EventPollState())

        assert ran == [7]

    async def test_other_league_is_not_posted(self, guild):
        store = primed_store(IncludeGlobal=True)
        poller = make_poller(store, [self.foreign(6)])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.sent == []

    async def test_other_league_still_advances_the_cursor(self, guild):
        """Out of scope means "not ours to act on", never "not yet read".
        Re-reading it every tick would wedge the watermark behind it forever."""
        store = primed_store(confirmed_id=5, IncludeGlobal=True)
        poller = make_poller(store, [self.foreign(6), self.foreign(7)])

        await poller.poll_league_events(guild, EventPollState())

        assert store["SeenIds"] == [6, 7]

    async def test_global_events_are_always_in_scope(self, guild):
        """The whole point of `IncludeGlobal`. A null league is not a mismatch."""
        store = primed_store(IncludeGlobal=True)
        poller = make_poller(store, [LeagueEventData(id=6, league=None, category="SYS", action="TMF", severity="ERR")])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.bot.dispatch.call_count == 1

    async def test_own_league_is_in_scope(self, guild):
        store = primed_store(IncludeGlobal=True)
        poller = make_poller(store, [evt(6)])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.bot.dispatch.call_count == 1


class TestGating:
    async def test_disabled_guild_is_a_no_op(self, guild):
        store = dict(defaults_guild)
        poller = make_poller(store, [evt(i) for i in range(1, 9)])

        await poller.poll_league_events(guild, EventPollState())

        assert poller.bot.dispatch.call_count == 0
        assert store["ConfirmedId"] == 0

    async def test_unconfigured_api_is_a_no_op(self, guild):
        store = enabled_store()
        poller = make_poller(store, [evt(1)])
        poller._api_conf = {}

        await poller.poll_league_events(guild, EventPollState())

        assert store["ConfirmedId"] == 0

    async def test_unconfigured_league_is_a_no_op(self, guild):
        """`_league` is a plain dict only populated on successful setup."""
        store = enabled_store()
        poller = make_poller(store, [evt(1)])
        poller._league = {}

        await poller.poll_league_events(guild, EventPollState())

        assert store["ConfirmedId"] == 0


class TestHandlers:
    async def test_a_failing_handler_does_not_block_the_cursor(self, guild, monkeypatch):
        async def boom(_cog, _guild, _event):
            raise RuntimeError("handler exploded")

        monkeypatch.setitem(handlers.EVENT_HANDLERS, EventAction.PLAYER_SIGNED, boom)

        store = primed_store()
        poller = make_poller(store, [evt(6)])

        await poller.poll_league_events(guild, EventPollState())

        assert store["SeenIds"] == [6]
        assert poller.bot.dispatch.call_count == 1


class TestPrivateEvents:
    """`IncludePrivate` decides what is posted, never what is read or acted on."""

    @staticmethod
    async def requested_visibility(store: dict, total: int) -> list:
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

    async def test_bootstrap_reads_private_events(self):
        assert await self.requested_visibility(enabled_store(), total=3) == [None]

    async def test_poll_reads_private_events(self):
        assert await self.requested_visibility(primed_store(confirmed_id=0), total=3) == [None]

    async def test_backlog_skip_reads_private_events(self):
        """The skip jumps to the newest id, which must be the newest the poll can see."""
        assert await self.requested_visibility(primed_store(confirmed_id=0), total=MAX_BACKLOG + 1) == [None, None]

    async def test_private_event_runs_its_handler_but_is_not_posted(self, guild, monkeypatch):
        ran = []

        async def record(_cog, _guild, event):
            ran.append(event.id)

        monkeypatch.setitem(handlers.EVENT_HANDLERS, EventAction.PLAYER_SIGNED, record)
        poller = make_poller(primed_store(), [evt(6, is_public=False), evt(7)])

        await poller.poll_league_events(guild, EventPollState())

        assert ran == [6, 7]
        assert poller.bot.dispatch.call_count == 2
        assert sum(len(call["embeds"]) for call in poller.sent) == 1

    async def test_private_event_is_posted_when_included(self, guild):
        poller = make_poller(primed_store(IncludePrivate=True), [evt(6, is_public=False), evt(7)])

        await poller.poll_league_events(guild, EventPollState())

        assert sum(len(call["embeds"]) for call in poller.sent) == 2
