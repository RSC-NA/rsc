"""Startup path: cache preparation and guild isolation. The API client lifetime is in test_api_service.py."""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord
import pytest
from aiohttp.test_utils import TestClient, TestServer

from rsc.bot import GuildRefresh
from rsc.admin.views import ActivityCheckDMButton, IntentDMButton, PermFAPollButton
from rsc.combines.guide import ReplayLocationButton
from rsc.combines.runner import CombinesLeague
from rsc.core import RSC
from rsc.db import CombinesSettings, DevLeagueSettings
from rsc.developer.recorder import ExceptionRecorder
from rsc.devleague.runner import DevLeague
from rsc.lobbies.runner import LobbyRunner
from rsc.matches.views import MatchRefreshButton
from rsc.members.views import PlayerCardButton, PlayerInfoButton, PlayerTeamButton, PlayerTrackersButton
from rsc.tiers.tiers import TierMixIn
from tests.memory_store import MemoryStore, api_bot


def _create_cog(**attrs):
    """Create an RSC instance bypassing ABC restrictions and __init__."""
    saved = RSC.__abstractmethods__
    RSC.__abstractmethods__ = frozenset()
    try:
        cog = object.__new__(RSC)
    finally:
        RSC.__abstractmethods__ = saved
    for k, v in attrs.items():
        setattr(cog, k, v)
    return cog


def _create_tier_mixin(**attrs):
    saved = TierMixIn.__abstractmethods__
    TierMixIn.__abstractmethods__ = frozenset()
    try:
        m = object.__new__(TierMixIn)
    finally:
        TierMixIn.__abstractmethods__ = saved
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


def _logged(caplog) -> list[tuple[int, str]]:
    """What the cog logged, without the guild prefix the adapter adds."""
    return [(record.levelno, record.getMessage().partition("] ")[2] or record.getMessage()) for record in caplog.records]


def _make_guild(guild_id: int, name: str = "Guild"):
    guild = MagicMock()
    guild.id = guild_id
    guild.name = name
    return guild


# --- Per guild setup ---


class TestSetupGuild:
    async def test_skips_api_caches_without_an_api(self, mock_guild, caplog):
        cog = _create_cog(
            bot=api_bot(mock_guild.id, url=None, league=1),
            tiers=AsyncMock(),
            franchises=AsyncMock(),
            teams=AsyncMock(),
            load_season_cache=AsyncMock(),
            setup_permfa_poll_timers=AsyncMock(),
            prepare_ballchasing=AsyncMock(),
            setup_persistent_activity_check=AsyncMock(),
        )

        with caplog.at_level(logging.DEBUG, logger="rsc.core"):
            await cog._setup_guild(mock_guild)

        cog.tiers.assert_not_awaited()
        cog.prepare_ballchasing.assert_not_awaited()
        assert _logged(caplog) == [
            (logging.DEBUG, "Preparing RSC API configuration"),
            (logging.WARNING, "RSC API key or url has not been configured!"),
            (logging.DEBUG, "Guild has no API configuration. Skipping API caches."),
            (logging.DEBUG, "Preparing caches"),
        ]

    async def test_rearms_permfa_poll_timers_without_an_api(self, mock_guild):
        """Store only. A poll that expired while the bot was down must still close."""
        cog = _create_cog(
            bot=api_bot(mock_guild.id, url=None),
            setup_permfa_poll_timers=AsyncMock(),
        )

        await cog._setup_guild(mock_guild)

        cog.setup_permfa_poll_timers.assert_awaited_once_with(mock_guild)

    async def test_skips_league_caches_without_league(self, mock_guild, caplog):
        """tiers/franchises/teams raise for a guild with no league, so they must not run."""
        cog = _create_cog(
            bot=api_bot(mock_guild.id),
            tiers=AsyncMock(),
            franchises=AsyncMock(),
            teams=AsyncMock(),
            load_season_cache=AsyncMock(),
            setup_permfa_poll_timers=AsyncMock(),
            prepare_ballchasing=AsyncMock(),
            setup_persistent_activity_check=AsyncMock(),
        )

        with caplog.at_level(logging.DEBUG, logger="rsc.core"):
            await cog._setup_guild(mock_guild)

        cog.tiers.assert_not_awaited()
        cog.franchises.assert_not_awaited()
        cog.teams.assert_not_awaited()
        cog.setup_persistent_activity_check.assert_not_awaited()
        # League independent, so it must still run.
        cog.prepare_ballchasing.assert_awaited_once_with(mock_guild)
        assert _logged(caplog) == [
            (logging.DEBUG, "Preparing RSC API configuration"),
            (logging.WARNING, "RSC API league has not been configured!"),
            (logging.WARNING, "Guild has no league configured. Skipping league caches."),
            (logging.DEBUG, "Preparing caches"),
        ]

    async def test_running_it_again_keeps_the_api_client_open(self, mock_guild):
        """setup() re-runs on every on_ready(). Closing the client there would cut off requests in flight."""
        bot = api_bot(mock_guild.id, league=1)
        cog = _create_cog(
            bot=bot,
            tiers=AsyncMock(),
            franchises=AsyncMock(),
            teams=AsyncMock(),
            load_season_cache=AsyncMock(),
            setup_permfa_poll_timers=AsyncMock(),
            prepare_ballchasing=AsyncMock(),
            setup_persistent_activity_check=AsyncMock(),
        )
        with patch("rsc.api.ApiClient", side_effect=lambda configuration: AsyncMock()) as built:
            async with bot.api.client(mock_guild.id) as before:
                pass

            await cog._setup_guild(mock_guild)
            await cog._setup_guild(mock_guild)
            async with bot.api.client(mock_guild.id) as after:
                pass

        assert after is before
        assert built.call_count == 1
        before.close.assert_not_awaited()

    async def test_populates_caches_when_configured(self, mock_guild):
        cog = _create_cog(
            bot=api_bot(mock_guild.id, league=1),
            tiers=AsyncMock(),
            franchises=AsyncMock(),
            teams=AsyncMock(),
            load_season_cache=AsyncMock(),
            setup_permfa_poll_timers=AsyncMock(),
            prepare_ballchasing=AsyncMock(),
            setup_persistent_activity_check=AsyncMock(),
        )

        await cog._setup_guild(mock_guild)

        cog.tiers.assert_awaited_once_with(mock_guild)
        cog.franchises.assert_awaited_once_with(mock_guild)
        cog.teams.assert_awaited_once_with(mock_guild)
        cog.load_season_cache.assert_awaited_once_with(mock_guild)
        cog.setup_persistent_activity_check.assert_awaited_once_with(mock_guild)
        cog.prepare_ballchasing.assert_awaited_once_with(mock_guild)

    @pytest.mark.parametrize(
        "exc",
        [
            RuntimeError("boom"),
            KeyError("league"),
            AttributeError("API returned a team with no name."),
        ],
    )
    async def test_swallows_cache_errors(self, mock_guild, exc):
        """RscException in particular used to escape every except* handler."""
        cog = _create_cog(
            bot=api_bot(mock_guild.id, league=1),
            tiers=AsyncMock(side_effect=exc),
            franchises=AsyncMock(),
            teams=AsyncMock(),
            load_season_cache=AsyncMock(),
            setup_permfa_poll_timers=AsyncMock(),
            prepare_ballchasing=AsyncMock(),
            setup_persistent_activity_check=AsyncMock(),
        )

        await cog._setup_guild(mock_guild)

    async def test_it_reports_how_much_each_league_cache_loaded(self, mock_guild):
        cog = _create_cog(
            bot=api_bot(mock_guild.id, league=1),
            tiers=AsyncMock(return_value=["Premier", "Elite"]),
            franchises=AsyncMock(return_value=["The Ocean"]),
            teams=AsyncMock(return_value=["Sharks", "Whales", "Eels"]),
            load_season_cache=AsyncMock(return_value={24: 11}),
            setup_permfa_poll_timers=AsyncMock(return_value=None),
            prepare_ballchasing=AsyncMock(return_value=None),
            setup_persistent_activity_check=AsyncMock(return_value=None),
        )

        result = await cog._setup_guild(mock_guild)

        assert result == GuildRefresh(mock_guild, {"tiers": 2, "franchises": 1, "teams": 3, "seasons": 1}, {})

    async def test_a_read_that_fails_is_reported_and_the_caches_beside_it_still_load(self, mock_guild):
        down = RuntimeError("the teams read failed")
        cog = _create_cog(
            bot=api_bot(mock_guild.id, league=1),
            tiers=AsyncMock(return_value=["Premier"]),
            franchises=AsyncMock(return_value=["The Ocean"]),
            teams=AsyncMock(side_effect=down),
            load_season_cache=AsyncMock(return_value={24: 11}),
            setup_permfa_poll_timers=AsyncMock(return_value=None),
            prepare_ballchasing=AsyncMock(return_value=None),
            setup_persistent_activity_check=AsyncMock(return_value=None),
        )

        result = await cog._setup_guild(mock_guild)

        assert result == GuildRefresh(mock_guild, {"tiers": 1, "franchises": 1, "seasons": 1}, {"teams": down})

    @pytest.mark.parametrize(("league", "url", "unset"), [(None, "https://api.example.test", "a league"), (1, None, "an API url and key")])
    async def test_a_guild_that_is_not_configured_reports_what_it_has_not_set(self, mock_guild, league, url, unset):
        cog = _create_cog(
            bot=api_bot(mock_guild.id, league=league, url=url),
            setup_permfa_poll_timers=AsyncMock(return_value=None),
            prepare_ballchasing=AsyncMock(return_value=None),
        )

        result = await cog._setup_guild(mock_guild)

        assert result == GuildRefresh(mock_guild, {}, {}, unset)


class TestSetupIsolation:
    async def test_one_failing_guild_does_not_block_others(self):
        """Previously an unhandled error unwound the whole `for guild` loop."""
        g1, g2, g3 = _make_guild(1, "First"), _make_guild(2, "Second"), _make_guild(3, "Third")
        prepared = []

        async def fake_setup_guild(guild):
            if guild.id == 2:
                raise RuntimeError("API is down for this guild")
            prepared.append(guild.id)

        bot = MagicMock()
        bot.guilds = [g1, g2, g3]
        cog = _create_cog(
            bot=bot,
            _setup_lock=asyncio.Lock(),
            start_webapp=AsyncMock(),
            prepare_application_emojis=AsyncMock(),
            _setup_guild=fake_setup_guild,
        )

        await cog.setup()

        assert prepared == [1, 3]
        # Every DM button template must register, or clicks on those DMs die
        # silently after a restart.
        bot.add_dynamic_items.assert_called_once_with(
            IntentDMButton,
            ActivityCheckDMButton,
            PermFAPollButton,
            PlayerCardButton,
            PlayerInfoButton,
            PlayerTeamButton,
            PlayerTrackersButton,
            ReplayLocationButton,
            MatchRefreshButton,
        )

    async def test_prepares_guilds_concurrently(self):
        """Startup latency should be the slowest guild, not the sum."""
        g1, g2, g3 = _make_guild(1), _make_guild(2), _make_guild(3)
        in_flight = 0
        peak = 0

        async def fake_setup_guild(guild):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0)
            in_flight -= 1

        bot = MagicMock()
        bot.guilds = [g1, g2, g3]
        cog = _create_cog(
            bot=bot,
            _setup_lock=asyncio.Lock(),
            start_webapp=AsyncMock(),
            prepare_application_emojis=AsyncMock(),
            _setup_guild=fake_setup_guild,
        )

        await cog.setup()

        assert peak == 3


def _unloadable_cog(**attrs):
    defaults = {
        "bot": MagicMock(),
        "expire_sub_contract_loop": MagicMock(),
        "expire_free_agent_checkins_loop": MagicMock(),
        "sync_discord_roles": MagicMock(),
        "rsc_events_loop": MagicMock(),
        "retire_audit_loop": MagicMock(),
        "cancel_permfa_poll_timers": MagicMock(),
        "_dm_helper": AsyncMock(),
        "_combines_runner": AsyncMock(),
        "_devleague_runner": AsyncMock(),
        "_exception_recorder": ExceptionRecorder(),
        "close_ballchasing_sessions": AsyncMock(),
        "_web_runner": None,
        "store": MagicMock(close=AsyncMock()),
    }
    return _create_cog(**(defaults | attrs))


class TestCogUnload:
    async def test_stops_both_lobby_queues(self):
        """A reloaded cog builds new runners, so the old workers must not keep creating lobbies."""
        cog = _unloadable_cog()

        await cog.cog_unload()

        cog._combines_runner.stop.assert_awaited_once()
        cog._devleague_runner.stop.assert_awaited_once()

    async def test_removes_dm_button_templates(self):
        """Templates live on the bot, so a reload would otherwise keep the old classes."""
        bot = MagicMock()
        cog = _unloadable_cog(bot=bot)

        await cog.cog_unload()

        bot.remove_dynamic_items.assert_called_once_with(
            IntentDMButton,
            ActivityCheckDMButton,
            PermFAPollButton,
            PlayerCardButton,
            PlayerInfoButton,
            PlayerTeamButton,
            PlayerTrackersButton,
            ReplayLocationButton,
            MatchRefreshButton,
        )

    async def test_detaches_exception_recorder_from_root_logger(self):
        """The root logger outlives the cog, so a reload would otherwise stack recorders."""
        recorder = ExceptionRecorder()
        root = logging.getLogger()
        root.addHandler(recorder)
        try:
            cog = _unloadable_cog(_exception_recorder=recorder)

            await cog.cog_unload()

            assert recorder not in root.handlers
        finally:
            root.removeHandler(recorder)

    async def test_leaves_the_store_open_for_the_bot(self):
        """The bot owns the store and closes it after the cog is gone."""
        cog = _unloadable_cog()

        await cog.cog_unload()

        cog.store.close.assert_not_awaited()


class TestStartWebapp:
    async def test_is_idempotent(self):
        """on_ready re-runs setup() on every reconnect; rebinding orphans the runner."""
        existing = MagicMock()
        cog = _create_cog(_web_runner=existing, _web_site=MagicMock())

        with patch("rsc.core.web") as mock_web:
            await cog.start_webapp()

        mock_web.AppRunner.assert_not_called()
        assert cog._web_runner is existing

    async def test_bind_failure_is_not_fatal(self):
        """A dead webhook listener must not stop the guild caches from loading."""
        cog = _create_cog(bot=MagicMock(), _web_runner=None, _web_site=None, _combines_runner=MagicMock(), _devleague_runner=MagicMock())

        runner = AsyncMock()
        site = AsyncMock()
        site.start.side_effect = OSError("address already in use")

        with patch("rsc.core.web") as mock_web:
            mock_web.AppRunner.return_value = runner
            mock_web.TCPSite.return_value = site
            await cog.start_webapp()

        runner.cleanup.assert_awaited_once()
        assert cog._web_runner is None

    async def test_listens_on_the_host_and_port_from_the_settings(self):
        bot = MagicMock(settings=MagicMock(web_host="127.0.0.2", web_port=9123))
        cog = _create_cog(bot=bot, _web_runner=None, _web_site=None, _combines_runner=MagicMock(), _devleague_runner=MagicMock())

        with patch("rsc.core.web") as mock_web:
            runner = mock_web.AppRunner.return_value = AsyncMock()
            mock_web.TCPSite.return_value = AsyncMock()
            await cog.start_webapp()

        mock_web.TCPSite.assert_called_once_with(runner, "127.0.0.2", 9123)

    async def test_registers_lobby_routes_on_each_systems_runner(self):
        combines, devleague = MagicMock(), MagicMock()
        cog = _create_cog(bot=MagicMock(), _web_runner=None, _web_site=None, _combines_runner=combines, _devleague_runner=devleague)

        with patch("rsc.core.web") as mock_web:
            mock_web.AppRunner.return_value = AsyncMock()
            mock_web.TCPSite.return_value = AsyncMock()
            await cog.start_webapp()

        routes = {c.args[0]: c.args[1] for c in mock_web.Application.return_value.router.add_post.call_args_list}
        assert routes["/combines_match"] is combines.start_game
        assert routes["/combines_event"] is combines.handle_event
        assert routes["/devleague_match"] is devleague.start_game
        assert routes["/devleague_event"] is devleague.handle_event

    async def test_lobby_urls_reach_the_right_systems_runner_over_http(self):
        # Combines is on and Dev League is off, so each URL's answer shows whose runner took it
        guild = MagicMock(spec=discord.Guild)
        guild.id = 1
        cog = _create_cog(_web_runner=None, _web_site=None)
        cog.bot = MagicMock()
        cog.bot.get_guild.return_value = guild
        cog.store = MemoryStore(guild.id, CombinesSettings(active=True), DevLeagueSettings(active=False))
        cog._combines_runner = LobbyRunner(cog, CombinesLeague(cog))
        cog._devleague_runner = LobbyRunner(cog, DevLeague(cog))
        cog._combines_runner.create_channels = AsyncMock(return_value=[])
        lobby = {
            "id": 101,
            "lobby_user": "rsc",
            "lobby_pass": "rsc",
            "home_wins": 0,
            "away_wins": 0,
            "reported_rsc_id": None,
            "confirmed_rsc_id": None,
            "completed": False,
            "cancelled": False,
            "tier": "Elite",
            "guild_id": "1",
            "home": [],
            "away": [],
        }

        with patch("rsc.core.web.TCPSite", return_value=AsyncMock()):
            await cog.start_webapp()
        async with TestClient(TestServer(cog._web_app)) as client:
            combines_match = await client.post("/combines_match", json={"101": lobby})
            devleague_match = await client.post("/devleague_match", json={"101": lobby})
            combines_event = await client.post("/combines_event", data="not json")
            devleague_event = await client.post("/devleague_event", data="not json")
        await cog._web_runner.cleanup()
        await asyncio.gather(*cog._combines_runner.background_tasks)

        assert (combines_match.status, devleague_match.status) == (200, 503)
        assert (combines_event.status, devleague_event.status) == (400, 400)

    async def test_the_listener_serves_healthz_from_the_bots_gateway_and_database_and_only_logs_a_failing_probe(self, caplog):
        bot = MagicMock()
        bot.settings.web_host, bot.settings.web_port = "127.0.0.1", 0
        bot.is_ready.return_value = True
        bot.store.ping = AsyncMock()
        cog = _create_cog(bot=bot, _web_runner=None, _web_site=None, _combines_runner=AsyncMock(), _devleague_runner=AsyncMock())

        with caplog.at_level(logging.INFO, logger="aiohttp.access"):
            await cog.start_webapp()
            try:
                host, port = cog._web_runner.addresses[0][:2]
                async with aiohttp.ClientSession() as session:
                    async with session.get(f"http://{host}:{port}/healthz") as passing:
                        passed = await passing.json()
                    bot.is_ready.return_value = False
                    async with session.get(f"http://{host}:{port}/healthz") as failing:
                        failed = await failing.json()
            finally:
                await cog._web_runner.cleanup()

        assert (passing.status, passed) == (200, {"status": "ok", "failed": []})
        assert (failing.status, failed) == (503, {"status": "unavailable", "failed": ["gateway"]})
        assert bot.store.ping.await_count == 2
        (logged,) = [record.getMessage() for record in caplog.records if record.name == "aiohttp.access"]
        assert '"GET /healthz HTTP/1.1" 503' in logged


class TestApplicationEmojis:
    """The LIVE dot is cosmetic, so resolving it must never fail setup."""

    def _cog(self, *, existing=(), create=None, fetch_exc=None):
        bot = MagicMock()
        bot.fetch_application_emojis = AsyncMock(return_value=list(existing), side_effect=fetch_exc)
        bot.create_application_emoji = AsyncMock(return_value=create)
        return _create_cog(bot=bot, _live_emoji=None)

    def _emoji(self, name="live"):
        emoji = MagicMock(spec=discord.Emoji)
        emoji.name = name
        emoji.__str__.return_value = f"<a:{name}:123>"
        return emoji

    async def test_uses_existing_emoji(self):
        live = self._emoji()
        cog = self._cog(existing=[self._emoji("other"), live])
        await cog.prepare_application_emojis()
        assert cog._live_emoji is live
        cog.bot.create_application_emoji.assert_not_awaited()
        assert cog.live_emoji() == "<a:live:123>"

    async def test_uploads_when_missing(self):
        created = self._emoji()
        cog = self._cog(create=created)
        await cog.prepare_application_emojis()
        kwargs = cog.bot.create_application_emoji.await_args.kwargs
        assert kwargs["name"] == "live"
        assert kwargs["image"].startswith(b"GIF89a")
        assert cog._live_emoji is created

    async def test_resolves_only_once(self):
        cog = self._cog(existing=[self._emoji()])
        await cog.prepare_application_emojis()
        await cog.prepare_application_emojis()
        cog.bot.fetch_application_emojis.assert_awaited_once()

    @pytest.mark.parametrize(
        "exc",
        [discord.MissingApplicationID(), discord.HTTPException(MagicMock(status=500, reason="Error"), "boom")],
    )
    async def test_failure_falls_back_to_no_emoji(self, exc):
        cog = self._cog(fetch_exc=exc)
        await cog.prepare_application_emojis()
        assert cog._live_emoji is None
        assert cog.live_emoji() == ""
