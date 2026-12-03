"""`ApiService`: what it reads from the settings, and how long each guild's API client lives."""

from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from aiohttp import ClientConnectorError, ClientOSError, ServerDisconnectedError, ServerTimeoutError, web
from aiohttp.test_utils import TestServer
from aiohttp_retry import ExponentialRetry
from pydantic import SecretStr
from rscapi import ApiClient, LeaguesApi
from rscapi.exceptions import ApiException
from rscapi.models.error_code_enum import ErrorCodeEnum
from rscapi.rest import ALLOW_RETRY_METHODS

from rsc.api import ApiService, NotConfiguredError
from rsc.db import GuildSettings
from rsc.exceptions import ApiError, NotFoundError, RscException
from tests.memory_store import API_KEY, API_URL, api_bot
from tests.utils import api_exception

GUILD = 1
OTHER_GUILD = 2


def _service(**settings) -> ApiService:
    return api_bot(GUILD, **settings).api


@pytest.fixture
def built(monkeypatch) -> list[AsyncMock]:
    """Every API client the service builds, oldest first. Each records whether it was closed."""
    clients: list[AsyncMock] = []

    def build(configuration) -> AsyncMock:
        clients.append(AsyncMock(spec=ApiClient, configuration=configuration))
        return clients[-1]

    monkeypatch.setattr("rsc.api.ApiClient", build)
    return clients


class TestWhatTheSettingsSay:
    def test_a_guild_with_a_url_and_a_key_has_the_api(self):
        assert _service().has_api(GUILD)

    @pytest.mark.parametrize("missing", [{"url": None}, {"key": None}, {"url": ""}, {"key": ""}])
    def test_a_guild_missing_the_url_or_the_key_does_not(self, missing):
        service = _service(**missing)

        assert not service.has_api(GUILD)
        assert service.base_url(GUILD) is None

    def test_a_guild_nobody_configured_has_neither_api_nor_league(self):
        service = _service(league=3)

        assert not service.has_api(OTHER_GUILD)
        assert not service.has_league(OTHER_GUILD)
        assert service.find_league_id(OTHER_GUILD) is None
        assert service.base_url(OTHER_GUILD) is None

    def test_the_league_id_is_the_one_in_the_settings(self):
        service = _service(league=3)

        assert service.has_league(GUILD)
        assert service.league_id(GUILD) == 3
        assert service.find_league_id(GUILD) == 3

    def test_asking_for_the_league_of_a_guild_without_one_raises_a_key_error(self):
        """The wrappers used to index a dictionary here, and callers still see the same error."""
        service = _service()

        assert not service.has_league(GUILD)
        assert service.find_league_id(GUILD) is None
        with pytest.raises(KeyError) as caught:
            service.league_id(GUILD)
        assert type(caught.value) is NotConfiguredError
        assert not isinstance(caught.value, RscException)
        assert str(caught.value) == str(KeyError(GUILD))

    def test_the_base_url_is_the_api_url(self):
        assert _service().base_url(GUILD) == API_URL

    async def test_a_changed_league_applies_to_the_next_read(self):
        bot = api_bot(GUILD, league=3)

        await bot.store.settings.update(GuildSettings, GUILD, lambda s: s.replace(league=4))
        assert bot.api.league_id(GUILD) == 4

        await bot.store.settings.update(GuildSettings, GUILD, lambda s: s.replace(league=None))
        assert not bot.api.has_league(GUILD)

    async def test_another_process_changing_the_settings_is_seen_after_the_refresh(self, store, second_store):
        service = ApiService(store.settings)
        assert not service.has_api(GUILD)

        await second_store.settings.update(GuildSettings, GUILD, lambda s: s.replace(api_url=API_URL, api_key=SecretStr(API_KEY), league=3))
        await store.settings.refresh()

        assert service.has_api(GUILD)
        assert service.base_url(GUILD) == API_URL
        assert service.league_id(GUILD) == 3


class TestClientLifetime:
    async def test_every_call_gets_the_same_client(self, built):
        service = _service()

        async with service.client(GUILD) as first:
            pass
        async with service.client(GUILD) as second:
            pass

        assert first is second
        # One construction, therefore one aiohttp session.
        assert len(built) == 1

    async def test_leaving_the_block_does_not_close_the_client(self, built):
        service = _service()

        async with service.client(GUILD):
            pass

        built[0].close.assert_not_awaited()

    async def test_each_guild_gets_its_own_client(self, built):
        bot = api_bot(GUILD)
        await bot.store.settings.update(
            GuildSettings, OTHER_GUILD, lambda s: s.replace(api_url="https://other.example.test", api_key=SecretStr("b"))
        )

        async with bot.api.client(GUILD) as first, bot.api.client(OTHER_GUILD) as second:
            pass

        assert first is not second
        assert (first.configuration.host, second.configuration.host) == (API_URL, "https://other.example.test")

    @pytest.mark.parametrize(
        "change",
        [
            lambda s: s.replace(league=9),
            lambda s: s.replace(time_zone=ZoneInfo("America/New_York")),
            lambda s: s.replace(api_url=API_URL, api_key=SecretStr(API_KEY)),
        ],
        ids=["league", "time zone", "same url and key written again"],
    )
    async def test_a_settings_change_that_keeps_the_url_and_key_keeps_the_client(self, built, change):
        """Closing it would cut off requests that are still in flight."""
        bot = api_bot(GUILD, league=1)
        async with bot.api.client(GUILD) as before:
            pass

        await bot.store.settings.update(GuildSettings, GUILD, change)
        async with bot.api.client(GUILD) as after:
            pass

        assert after is before
        built[0].close.assert_not_awaited()

    @pytest.mark.parametrize(
        ("url", "key"),
        [(API_URL, "rotated"), ("https://other.example.test", API_KEY)],
        ids=["new key", "new url"],
    )
    async def test_a_new_url_or_key_replaces_the_client_and_closes_the_old_one(self, built, url, key):
        bot = api_bot(GUILD)
        async with bot.api.client(GUILD) as stale:
            pass

        await bot.store.settings.update(GuildSettings, GUILD, lambda s: s.replace(api_url=url, api_key=SecretStr(key)))
        async with bot.api.client(GUILD) as fresh:
            pass

        assert fresh is not stale
        built[0].close.assert_awaited_once()
        built[1].close.assert_not_awaited()
        assert fresh.configuration.host == url
        assert fresh.configuration.api_key == {"Api-Key": key}

    async def test_a_key_another_process_rotated_replaces_the_client_after_the_refresh(self, built, store, second_store):
        await store.settings.update(GuildSettings, GUILD, lambda s: s.replace(api_url=API_URL, api_key=SecretStr(API_KEY)))
        service = ApiService(store.settings)
        async with service.client(GUILD) as stale:
            pass

        await second_store.settings.update(GuildSettings, GUILD, lambda s: s.replace(api_key=SecretStr("rotated")))
        async with service.client(GUILD) as not_refreshed_yet:
            pass
        await store.settings.refresh()
        async with service.client(GUILD) as fresh:
            pass

        assert not_refreshed_yet is stale
        assert fresh is not stale
        built[0].close.assert_awaited_once()
        assert fresh.configuration.api_key == {"Api-Key": "rotated"}

    async def test_a_change_to_another_setting_in_the_database_keeps_the_client(self, built, store, second_store):
        await store.settings.update(GuildSettings, GUILD, lambda s: s.replace(api_url=API_URL, api_key=SecretStr(API_KEY)))
        service = ApiService(store.settings)
        async with service.client(GUILD) as before:
            pass

        await second_store.settings.update(GuildSettings, GUILD, lambda s: s.replace(league=5))
        await store.settings.refresh()
        async with service.client(GUILD) as after:
            pass

        assert service.league_id(GUILD) == 5
        assert after is before
        built[0].close.assert_not_awaited()

    async def test_a_failure_closing_the_stale_client_does_not_fail_the_call(self, built):
        bot = api_bot(GUILD)
        async with bot.api.client(GUILD) as stale:
            pass
        built[0].close.side_effect = OSError("socket already gone")

        await bot.store.settings.update(GuildSettings, GUILD, lambda s: s.replace(api_key=SecretStr("rotated")))
        async with bot.api.client(GUILD) as fresh:
            pass

        assert fresh is not stale

    async def test_close_closes_every_client(self, built):
        bot = api_bot(GUILD)
        await bot.store.settings.update(GuildSettings, OTHER_GUILD, lambda s: s.replace(api_url=API_URL, api_key=SecretStr("b")))
        async with bot.api.client(GUILD), bot.api.client(OTHER_GUILD):
            pass
        built[0].close.side_effect = OSError("socket already gone")

        await bot.api.close()

        assert len(built) == 2
        for client in built:
            client.close.assert_awaited_once()

    async def test_closing_twice_closes_each_client_once(self, built):
        service = _service()
        async with service.client(GUILD):
            pass

        await service.close()
        await service.close()

        built[0].close.assert_awaited_once()

    async def test_close_also_reaches_a_client_that_replaced_a_stale_one(self, built):
        bot = api_bot(GUILD)
        async with bot.api.client(GUILD):
            pass
        await bot.store.settings.update(GuildSettings, GUILD, lambda s: s.replace(api_key=SecretStr("rotated")))
        async with bot.api.client(GUILD):
            pass

        await bot.api.close()

        stale, fresh = built
        stale.close.assert_awaited_once()
        fresh.close.assert_awaited_once()


class TestUnconfiguredGuild:
    @pytest.mark.parametrize("missing", [{"url": None}, {"key": None}])
    async def test_asking_for_a_client_raises_a_key_error_and_builds_nothing(self, built, missing):
        """What the cog's dictionary of configurations raised. It is not an RscException, so no handler shows it as an API error."""
        service = _service(**missing)

        with pytest.raises(KeyError) as caught:
            async with service.client(GUILD):
                pytest.fail("the block must not run")

        assert type(caught.value) is NotConfiguredError
        assert not isinstance(caught.value, RscException)
        assert str(caught.value) == str(KeyError(GUILD))
        assert built == []

    async def test_removing_the_url_closes_the_open_client_and_then_raises(self, built):
        bot = api_bot(GUILD)
        async with bot.api.client(GUILD):
            pass

        await bot.store.settings.update(GuildSettings, GUILD, lambda s: s.replace(api_url=None))

        assert not bot.api.has_api(GUILD)
        with pytest.raises(NotConfiguredError):
            async with bot.api.client(GUILD):
                pytest.fail("the block must not run")
        built[0].close.assert_awaited_once()


class TestErrorTranslation:
    async def test_an_api_exception_leaves_the_block_as_an_api_error(self, built):
        service = _service()

        with pytest.raises(NotFoundError) as caught:
            async with service.client(GUILD):
                raise api_exception(404, "League not found", code=ErrorCodeEnum.NOT_FOUND)

        assert caught.value.status == 404
        assert caught.value.message == "League not found"
        assert isinstance(caught.value.__cause__, ApiException)

    async def test_other_exceptions_leave_unchanged(self, built):
        service = _service()

        with pytest.raises(TimeoutError):
            async with service.client(GUILD):
                raise TimeoutError

    async def test_a_failed_call_keeps_the_client(self, built):
        service = _service()

        with pytest.raises(ApiError):
            async with service.client(GUILD) as failed:
                raise api_exception(500, "Error")
        async with service.client(GUILD) as after:
            pass

        assert after is failed
        built[0].close.assert_not_awaited()


class TestConfiguration:
    async def test_the_client_sends_the_guild_url_and_key(self):
        async with _service().client(GUILD) as client:
            configuration = client.configuration

        assert configuration.host == API_URL
        assert configuration.api_key == {"Api-Key": API_KEY}
        assert configuration.api_key_prefix == {"Api-Key": "Api-Key"}

    async def test_retries_cover_stale_pooled_sockets(self):
        """Long lived clients can hand out a socket the server already closed.

        aiohttp_retry re-raises any exception not named in `exceptions`, so a
        bare int for `retries` would retry 5xx responses but not this.
        """
        async with _service().client(GUILD) as client:
            retries = client.configuration.retries

        assert isinstance(retries, ExponentialRetry)
        assert retries.attempts == 3
        assert ServerDisconnectedError in retries.exceptions
        assert ClientOSError in retries.exceptions
        # A refused connection arrives as a ClientOSError subclass.
        assert any(issubclass(ClientConnectorError, exc) for exc in retries.exceptions)
        # Retrying a timeout would multiply API_TIMEOUT by the attempt count.
        assert not any(issubclass(ServerTimeoutError, exc) for exc in retries.exceptions)
        # 5xx responses stay covered by the built in flag.
        assert retries.retry_all_server_errors is True

    async def test_post_is_never_retried(self):
        """Transactions must not be replayed, whatever the retry config says."""
        assert "POST" not in ALLOW_RETRY_METHODS


class TestAgainstAnHttpServer:
    """The real `ApiClient` against a local server, so the session and the wire are the real ones."""

    @pytest.fixture
    async def server(self):
        seen: list[web.Request] = []

        async def leagues(request: web.Request) -> web.Response:
            seen.append(request)
            return web.json_response([])

        async def missing_league(request: web.Request) -> web.Response:
            seen.append(request)
            body = {"message": "League not found", "extra": {}, "type": "NotFound", "status_code": 404, "code": "not_found"}
            return web.json_response(body, status=404)

        app = web.Application()
        app.router.add_get("/api/v1/leagues/", leagues)
        app.router.add_get("/api/v1/leagues/{id}/", missing_league)
        async with TestServer(app) as running:
            yield running, seen

    async def test_calls_share_one_session_which_close_ends(self, server):
        running, seen = server
        bot = api_bot(GUILD, url=str(running.make_url("/api/v1")), key="sent-key")

        async with bot.api.client(GUILD) as client:
            first = await LeaguesApi(client).leagues_list()
            session = client.rest_client.pool_manager
        async with bot.api.client(GUILD) as client:
            await LeaguesApi(client).leagues_list()
            assert client.rest_client.pool_manager is session

        assert first == []
        assert [request.headers["Api-Key"] for request in seen] == ["Api-Key sent-key"] * 2
        assert session is not None
        assert not session.closed

        await bot.api.close()

        assert session.closed

    async def test_an_error_response_is_raised_as_its_api_error(self, server):
        running, _ = server
        bot = api_bot(GUILD, url=str(running.make_url("/api/v1")))

        with pytest.raises(NotFoundError) as caught:
            async with bot.api.client(GUILD) as client:
                await LeaguesApi(client).leagues_retrieve(7)
        await bot.api.close()

        assert caught.value.message == "League not found"
        assert caught.value.code is ErrorCodeEnum.NOT_FOUND
