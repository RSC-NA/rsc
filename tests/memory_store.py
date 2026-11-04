"""`Store.settings` in memory, for tests that never touch the database.

It keeps `SettingsStore`'s contract: `get` never awaits and reads an unset document as its
defaults, `update` applies a pure function and then calls the subscribed listeners. Only the
settings exist. Tests that need the real database use the `store` fixture from
tests/postgres.py instead.
"""

from collections.abc import Callable
from typing import TypeVar

from rsc.db import Store
from rsc.db.settings import Settings, SettingsStore

S = TypeVar("S", bound=Settings)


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
