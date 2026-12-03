"""SettingsStore: the owner of the in-memory settings cache.

Reads are synchronous dictionary lookups and never touch the database.
Writes go through one method, `update`, which holds a row lock for the read-modify-write.

Cache contract
  * Fill: `start()` loads the whole `guild_settings` table (about 30 rows). There is no
    miss path. A (guild, kind) with no row reads as the document's defaults.
  * Own writes: `update()` publishes the committed document to the cache before it
    returns, so the caller reads its own write.
  * Other writers (a script, `alembic upgrade head` running a data migration, psql): the
    table's trigger bumps `version` on every UPDATE. `refresh()` compares versions and
    reloads what changed. It runs every `sweep_interval` seconds, so a foreign write is
    visible within that interval (5 s by default). Nothing else is needed for
    correctness: no LISTEN/NOTIFY connection to keep alive.
  * Ordering: a publish is accepted only if its version is newer than the cached one, so
    a slow sweep that read version 5 can never overwrite our own commit of version 6.
  * Rows are never deleted by the bot, so the sweep never evicts. To reset a guild, write
    the defaults back with `update`.
  * A document that fails validation (someone wrote garbage by hand) is logged and the
    last good value stays cached. The sweep never crashes the bot.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, TypeVar

from pydantic import SecretStr, ValidationError
from sqlalchemy import select, update as sa_update
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert

from rsc.db._util import require_not_awaitable, require_sync
from rsc.db.engine import Database
from rsc.db.settings.base import Settings
from rsc.db.tables import guild_settings as t

log = logging.getLogger("rsc.db.settings")

S = TypeVar("S", bound=Settings)
Listener = Callable[[int, S], Awaitable[None]]


class SettingsCorruptError(Exception):
    """A stored document no longer validates against its model."""


@dataclass(frozen=True, slots=True)
class _Entry:
    version: int
    value: Settings


class SettingsStore:
    def __init__(self, db: Database, *, sweep_interval: float | None = 5.0) -> None:
        self._db = db
        self._sweep_interval = sweep_interval
        self._cache: dict[tuple[int, str], _Entry] = {}
        self._defaults: dict[str, Settings] = {}
        self._listeners: dict[str, list[Listener[Any]]] = {}
        self._sweeper: asyncio.Task[None] | None = None

    async def start(self) -> None:
        await self.refresh()
        if self._sweep_interval is not None:
            self._sweeper = asyncio.create_task(self._sweep_forever(self._sweep_interval), name="settings-sweep")

    async def close(self) -> None:
        if self._sweeper is not None:
            self._sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sweeper
            self._sweeper = None

    def get(self, kind: type[S], guild_id: int) -> S:
        """The current document. Never awaits, never raises for an unconfigured guild."""
        entry = self._cache.get((guild_id, kind.kind))
        if entry is not None:
            return _narrow(kind, entry.value)
        default = self._defaults.get(kind.kind)
        if default is None:
            default = self._defaults[kind.kind] = kind()
        return _narrow(kind, default)

    def secrets(self) -> frozenset[str]:
        """Every secret value in the cached documents, for taking them out of text that is about to be shown."""
        values = (value for entry in self._cache.values() for value in dict(entry.value).values())
        return frozenset(value.get_secret_value() for value in values if isinstance(value, SecretStr))

    async def update(self, kind: type[S], guild_id: int, change: Callable[[S], S]) -> S:
        """Apply a pure function to the document under a row lock and commit it.

        `change` receives the committed document read inside the transaction (not the
        cache), so two concurrent updates compose instead of overwriting each other, and
        a stale cache can never feed a write. It must be pure, fast and synchronous, because it
        runs while the row is locked. A coroutine function or an awaitable result raises
        TypeError. Only the top-level keys that changed are written (`doc || patch`), so a key
        this commit has never heard of survives the write.
        """
        require_sync(change, "settings update")
        async with self._db.begin() as tx:
            await tx.execute(pg_insert(t).values(guild_id=guild_id, kind=kind.kind).on_conflict_do_nothing())
            row = (await tx.execute(select(t.c.doc).where(t.c.guild_id == guild_id, t.c.kind == kind.kind).with_for_update())).one()
            old = self._parse(kind, row.doc)
            new = change(old)
            require_not_awaitable(new, "settings update")
            before, after = old.model_dump(mode="json"), new.model_dump(mode="json")
            patch = {k: v for k, v in after.items() if before.get(k) != v}
            for new_key, old_key in kind.mirrors.items():
                if new_key in patch:
                    patch[old_key] = patch[new_key]
            if not patch:
                return old
            saved = (
                await tx.execute(
                    sa_update(t)
                    .where(t.c.guild_id == guild_id, t.c.kind == kind.kind)
                    .values(doc=t.c.doc.op("||", return_type=JSONB)(patch))
                    .returning(t.c.doc, t.c.version)
                )
            ).one()
        value = self._parse(kind, saved.doc)
        await self._publish(guild_id, kind.kind, saved.version, value)
        return value

    def subscribe(self, kind: type[S], listener: Listener[S]) -> None:
        """Call `listener(guild_id, new_value)` whenever a document changes, whether this
        process wrote it or the sweep noticed another writer. Derived state (the ballchasing
        client) rebuilds here, so it follows a script's edit with no extra code."""
        self._listeners.setdefault(kind.kind, []).append(listener)

    async def refresh(self) -> None:
        """Reload every row whose version moved. Also callable from `/rsc settings reload`."""
        async with self._db.begin() as tx:
            rows = (await tx.execute(select(t.c.guild_id, t.c.kind, t.c.doc, t.c.version))).all()
        for row in rows:
            key = (row.guild_id, row.kind)
            kind = Settings.registry.get(row.kind)
            if kind is None:  # a newer commit's document kind: not ours to read
                continue
            cached = self._cache.get(key)
            if cached is not None and cached.version >= row.version:
                continue
            try:
                value = self._parse(kind, row.doc)
            except SettingsCorruptError:
                log.exception("Keeping the last good %s settings for guild %s", row.kind, row.guild_id)
                continue
            await self._publish(row.guild_id, row.kind, row.version, value)

    async def _publish(self, guild_id: int, kind: str, version: int, value: Settings) -> None:
        key = (guild_id, kind)
        cached = self._cache.get(key)
        if cached is not None and cached.version >= version:
            return
        self._cache[key] = _Entry(version, value)
        for listener in self._listeners.get(kind, ()):
            try:
                await listener(guild_id, value)
            except Exception:
                log.exception("Settings listener failed for %s in guild %s", kind, guild_id)

    async def _sweep_forever(self, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await self.refresh()
            except Exception:
                log.exception("Settings sweep failed; retrying")

    @staticmethod
    def _parse(kind: type[S], doc: object) -> S:
        try:
            return kind.model_validate(doc)
        except ValidationError as exc:
            raise SettingsCorruptError(f"{kind.kind}: {exc}") from exc


def _narrow(kind: type[S], value: Settings) -> S:
    if not isinstance(value, kind):
        raise TypeError(f"the cached {kind.kind!r} document is a {type(value).__name__}, not a {kind.__name__}")
    return value
