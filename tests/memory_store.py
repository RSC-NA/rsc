"""`Store.settings` in memory, for tests that never touch the database.

It keeps `SettingsStore`'s contract: `get` never awaits and reads an unset document as its
defaults, `update` applies a pure function and then calls the subscribed listeners. Only the
settings exist. Tests that need the real database use the `store` fixture from
tests/postgres.py instead.

`api_bot` is how a test gives a mixin its API state. It sets `GuildSettings`, and the real
`ApiService` reads them, as it does on the running bot.
"""

from collections.abc import Callable
from typing import TypeVar
from unittest.mock import MagicMock

from pydantic import SecretStr

from rsc.api import ApiService
from rsc.db import GuildSettings, Store
from rsc.db.settings import Settings, SettingsStore

S = TypeVar("S", bound=Settings)

API_URL = "https://api.example.test/api/v1"
API_KEY = "test-key"


class MemorySettings(SettingsStore):
    def __init__(self, guild_id: int, docs: tuple[Settings, ...]) -> None:
        self._docs: dict[tuple[int, str], Settings] = {(guild_id, doc.kind): doc for doc in docs}
        self._listeners = {}

    def get(self, kind: type[S], guild_id: int) -> S:
        doc = self._docs.get((guild_id, kind.kind))
        return doc if isinstance(doc, kind) else kind()

    async def update(self, kind: type[S], guild_id: int, change: Callable[[S], S]) -> S:
        new = change(self.get(kind, guild_id))
        self._docs[(guild_id, kind.kind)] = new
        for listener in self._listeners.get(kind.kind, ()):
            await listener(guild_id, new)
        return new


class MemoryStore(Store):
    def __init__(self, guild_id: int, *docs: Settings) -> None:
        self.settings = MemorySettings(guild_id, docs)


def api_bot(guild_id: int, *, league: int | None = None, url: str | None = API_URL, key: str | None = API_KEY) -> MagicMock:
    """A stand-in bot for a mixin under test. It has `store` and `api`, and any other attribute raises.

    The guild has the API configured unless `url` or `key` is None, and has no league unless
    one is given. Change `bot.store.settings` to change what `bot.api` answers. A test with a
    bot of its own takes the service from this one, as `bot.api = api_bot(...).api`.
    """
    bot = MagicMock(spec=["store", "api"])
    bot.store = MemoryStore(guild_id, GuildSettings(api_url=url, api_key=SecretStr(key) if key else None, league=league))
    bot.api = ApiService(bot.store.settings)
    return bot
