"""The RSC API for every guild. The bot owns one `ApiService`, as `bot.api`.

    async with bot.api.client(guild.id) as client:
        tiers = await TiersApi(client).tiers_list(league=bot.api.league_id(guild.id))

Every answer is read from the in-memory settings when it is asked for, which is a dictionary
lookup. So a change to `GuildSettings` applies to the next call, nothing here needs rebuilding,
and no call queries the database. The only state is each guild's open HTTP client.
"""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import NamedTuple

from aiohttp_retry import ExponentialRetry
from pydantic import SecretStr
from rscapi import ApiClient, Configuration
from rscapi.exceptions import ApiException

from rsc.const import API_RETRIES, API_RETRY_EXCEPTIONS
from rsc.db import GuildSettings
from rsc.db.settings import SettingsStore
from rsc.exceptions import ApiError

log = logging.getLogger("rsc.api")


class NotConfiguredError(KeyError):
    """The guild has no API url and key, or no league.

    A `KeyError` because the dictionary lookups this replaced raised one. Every handler that
    catches `KeyError`, and the reply to a failed command, treat it as they did.
    """


class _Credentials(NamedTuple):
    url: str
    # Kept wrapped, so a traceback or a log line that shows this tuple does not show the key.
    key: SecretStr


class _OpenClient(NamedTuple):
    credentials: _Credentials
    client: ApiClient


class ApiService:
    def __init__(self, settings: SettingsStore) -> None:
        self._settings = settings
        self._open: dict[int, _OpenClient] = {}

    def has_api(self, guild_id: int) -> bool:
        """Whether the guild has both an API url and an API key."""
        return self._credentials(guild_id) is not None

    def has_league(self, guild_id: int) -> bool:
        return self.find_league_id(guild_id) is not None

    def league_id(self, guild_id: int) -> int:
        """The guild's league id. Raises `NotConfiguredError` when none is set."""
        league = self.find_league_id(guild_id)
        if league is None:
            raise NotConfiguredError(guild_id)
        return league

    def find_league_id(self, guild_id: int) -> int | None:
        """The guild's league id, or None when none is set."""
        return self._settings.get(GuildSettings, guild_id).league or None

    def base_url(self, guild_id: int) -> str | None:
        """The API url of a guild that has the API configured, or None."""
        credentials = self._credentials(guild_id)
        return credentials.url if credentials else None

    @asynccontextmanager
    async def client(self, guild_id: int) -> AsyncGenerator[ApiClient]:
        """Yield the guild's long-lived API client. Raises `NotConfiguredError` for a guild with no url or key.

        The client is not closed on exit. `ApiClient` owns an `aiohttp.ClientSession` that it
        opens on the first request, so closing it after every block would pay a TCP and TLS
        handshake on every call. The session is safe for concurrent use, and `close()` ends it.

        Every `ApiException` raised inside the block leaves it as an `ApiError`, so this is the
        one place the API's error responses are parsed.
        """
        client = await self._client(guild_id)
        try:
            yield client
        except ApiException as exc:
            raise ApiError.from_exception(exc) from exc

    async def close(self) -> None:
        """Close every open client. The bot calls this on shutdown, once the cog has unloaded."""
        while self._open:
            guild_id, (_, client) = self._open.popitem()
            await _close(guild_id, client)

    def _credentials(self, guild_id: int) -> _Credentials | None:
        settings = self._settings.get(GuildSettings, guild_id)
        if settings.api_url and settings.api_key:
            return _Credentials(settings.api_url, settings.api_key)
        return None

    async def _client(self, guild_id: int) -> ApiClient:
        credentials = self._credentials(guild_id)
        current = self._open.get(guild_id)
        # The same url and key keep the same client, however often this runs. Replacing it
        # would close the session under requests that are still in flight.
        if current is not None and current.credentials == credentials:
            return current.client

        # The table changes before the first await, so no other caller is handed the stale client.
        if credentials is None:
            fresh = None
            self._open.pop(guild_id, None)
        else:
            fresh = ApiClient(_configuration(credentials))
            self._open[guild_id] = _OpenClient(credentials, fresh)
        if current is not None:
            await _close(guild_id, current.client)

        if fresh is None:
            raise NotConfiguredError(guild_id)
        return fresh


def _configuration(credentials: _Credentials) -> Configuration:
    return Configuration(
        host=credentials.url,
        api_key={"Api-Key": credentials.key.get_secret_value()},
        api_key_prefix={"Api-Key": "Api-Key"},
        # Built explicitly rather than passing a bare int. rscapi's int path leaves
        # `exceptions` empty, which retries 5xx responses but re-raises the stale-socket
        # errors that connection reuse makes possible. retry_all_server_errors stays on by default.
        #
        # ALLOW_RETRY_METHODS excludes POST, so no transaction is ever replayed regardless
        # of what is listed here.
        retries=ExponentialRetry(attempts=API_RETRIES, exceptions=set(API_RETRY_EXCEPTIONS)),
    )


async def _close(guild_id: int, client: ApiClient) -> None:
    try:
        await client.close()
    except Exception as exc:
        log.warning(f"Error closing API client for guild {guild_id}: {exc}")
