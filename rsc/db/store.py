"""Store: the one object feature code holds (`cog.store`). It imports nothing from discord.

    store = await Store.open(DatabaseConfig(url), sweep_interval=5.0)
    store.settings.get(LLMSettings, guild.id).active      # sync, memory
    await store.checkins.add(guild.id, CheckIn(...))      # one short transaction

The repositories share the engine. Each method is one transaction that it opens and
closes itself, so a caller cannot hold one open across Discord I/O, and a session or
row cannot leak out. `Database` is deliberately not exported from `rsc.db`.
"""

from typing import Self, TypeVar

from pydantic import BaseModel

from rsc.db.engine import Database, DatabaseConfig
from rsc.db.schema import check_schema
from rsc.db.settings import SettingsStore
from rsc.db.state.checkins import CheckIns
from rsc.db.state.devleague_roles import DevLeagueRoleUsers
from rsc.db.state.dm_runs import DmRuns
from rsc.db.state.event_cursor import EventCursors
from rsc.db.state.llm_usage import LlmUsage
from rsc.db.state.lobbies import LobbyBook, LobbyKind
from rsc.db.state.permfa import PermFAPolls
from rsc.db.state.substitutes import Substitutes
from rsc.db.state.trades import AnnouncedTrades

C = TypeVar("C", bound=BaseModel)


class Store:
    settings: SettingsStore
    checkins: CheckIns
    substitutes: Substitutes
    devleague_roles: DevLeagueRoleUsers
    dm_runs: DmRuns
    llm_usage: LlmUsage
    trades: AnnouncedTrades
    event_cursors: EventCursors
    permfa_polls: PermFAPolls

    def __init__(self, db: Database, *, sweep_interval: float | None) -> None:
        self._db = db
        self.settings = SettingsStore(db, sweep_interval=sweep_interval)
        self.checkins = CheckIns(db)
        self.substitutes = Substitutes(db)
        self.devleague_roles = DevLeagueRoleUsers(db)
        self.dm_runs = DmRuns(db)
        self.llm_usage = LlmUsage(db)
        self.trades = AnnouncedTrades(db)
        self.event_cursors = EventCursors(db)
        self.permfa_polls = PermFAPolls(db)

    @classmethod
    def create(cls, config: DatabaseConfig, *, sweep_interval: float | None = 5.0) -> Self:
        """Build the store without connecting. `start()` connects and fills the settings cache."""
        return cls(Database.create(config), sweep_interval=sweep_interval)

    @classmethod
    async def open(cls, config: DatabaseConfig, *, sweep_interval: float | None = 5.0) -> Self:
        """`create()` then `start()`. Pass `sweep_interval=None` in tests that drive
        `settings.refresh()` by hand."""
        store = cls.create(config, sweep_interval=sweep_interval)
        await store.start()
        return store

    async def start(self) -> None:
        """Connect, check the schema and load every settings document.

        Raises if the database is unreachable, and `SchemaBehindError` if it lacks a migration
        this code has, so the bot fails at startup instead of on the first command."""
        try:
            await check_schema(self._db)
            await self.settings.start()
        except BaseException:
            await self._db.close()
            raise

    async def ping(self) -> None:
        """Raise unless the database answers. `/healthz` calls this."""
        await self._db.ping()

    def lobby_book(self, kind: LobbyKind, card_type: type[C]) -> LobbyBook[C]:
        return LobbyBook(self._db, kind, card_type)

    async def close(self) -> None:
        await self.settings.close()
        await self._db.close()
