"""Lobby records (Red: Combines.LobbyMessages and DevLeague.LobbyMessages).

Red edited one dict per guild under a per-value asyncio lock. Here a lobby is a row, its
DM copies are child rows, and the race the lock existed for (a DM delivered while the
lobby is being torn down) is decided by a row lock in the database:

  * `record_dm` takes `FOR SHARE` on the lobby row, then inserts. If teardown already
    removed the lobby, the row is gone and the call returns False, so the callback edits
    its own DM to Final, as the old `else` branch did.
  * `finish` takes `FOR UPDATE` on the lobby row, which waits for in-flight `record_dm`
    transactions and blocks new ones, then reads the DMs and deletes the lobby. The DM list
    it returns is complete as of the instant the lobby disappears.

Each is one short transaction. Every Discord call (send the card, send a DM, edit to
Final) happens before or after, never inside.

The card is stored as JSONB and is opaque to SQL. The book is generic over the card's
pydantic type, so this module does not import the Combines feature.
"""

import logging
from dataclasses import dataclass
from enum import StrEnum
from collections.abc import Sequence
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ValidationError
from sqlalchemy import Row, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import bindparam

from rsc.db.engine import Database

log = logging.getLogger("rsc.db.lobbies")

C = TypeVar("C", bound=BaseModel)


class LobbyKind(StrEnum):
    COMBINE = "combine"
    DEV_LEAGUE = "devleague"


class LobbyTeam(StrEnum):
    HOME = "Home"
    AWAY = "Away"


@dataclass(frozen=True, slots=True)
class LobbyDm:
    channel_id: int
    message_id: int
    team: LobbyTeam


@dataclass(frozen=True, slots=True)
class LobbyRecord(Generic[C]):
    card: C
    channel_id: int
    message_id: int
    executor_id: int | None
    dms: tuple[LobbyDm, ...] = ()


class LobbyBook(Generic[C]):
    """The lobbies of one kind. `Store.lobby_book(kind, CardType)` builds one."""

    def __init__(self, db: Database, kind: LobbyKind, card_type: type[C]) -> None:
        self._db = db
        self._kind = kind
        self._card_type = card_type

    async def save(self, guild_id: int, record: LobbyRecord[C]) -> None:
        """Upsert the lobby. A duplicate webhook re-saves the same card harmlessly."""
        async with self._db.begin() as tx:
            await tx.execute(
                text(
                    "INSERT INTO lobbies (guild_id, kind, lobby_id, channel_id, message_id, executor_id, card) "
                    "VALUES (:g, :k, :id, :ch, :msg, :ex, :card) "
                    "ON CONFLICT (guild_id, kind, lobby_id) DO UPDATE SET channel_id = EXCLUDED.channel_id, "
                    "message_id = EXCLUDED.message_id, executor_id = EXCLUDED.executor_id, card = EXCLUDED.card"
                ).bindparams(bindparam("card", type_=JSONB)),
                {
                    "g": guild_id,
                    "k": self._kind.value,
                    "id": self._lobby_id(record.card),
                    "ch": record.channel_id,
                    "msg": record.message_id,
                    "ex": record.executor_id,
                    "card": record.card.model_dump(mode="json"),
                },
            )

    async def record_dm(self, guild_id: int, lobby_id: int, dm: LobbyDm) -> bool:
        """Attach a delivered DM to its lobby. False if the lobby is already finished."""
        async with self._db.begin() as tx:
            alive = (
                await tx.execute(
                    text("SELECT 1 FROM lobbies WHERE guild_id = :g AND kind = :k AND lobby_id = :id FOR SHARE"),
                    {"g": guild_id, "k": self._kind.value, "id": lobby_id},
                )
            ).first()
            if alive is None:
                return False
            await tx.execute(
                text(
                    "INSERT INTO lobby_dms (guild_id, kind, lobby_id, channel_id, message_id, team) "
                    "VALUES (:g, :k, :id, :ch, :msg, :team) ON CONFLICT DO NOTHING"
                ),
                {"g": guild_id, "k": self._kind.value, "id": lobby_id, "ch": dm.channel_id, "msg": dm.message_id, "team": dm.team.value},
            )
        return True

    async def finish(self, guild_id: int, lobby_id: int) -> LobbyRecord[C] | None:
        """Remove the lobby and return it with every DM recorded so far; None if already finished.

        Idempotent: a second concurrent teardown gets None and does nothing.
        """
        async with self._db.begin() as tx:
            locked = (
                await tx.execute(
                    text(
                        "SELECT card, channel_id, message_id, executor_id FROM lobbies "
                        "WHERE guild_id = :g AND kind = :k AND lobby_id = :id FOR UPDATE"
                    ).columns(card=JSONB),
                    {"g": guild_id, "k": self._kind.value, "id": lobby_id},
                )
            ).one_or_none()
            if locked is None:
                return None
            dm_rows = (
                await tx.execute(
                    text(
                        "DELETE FROM lobby_dms WHERE guild_id = :g AND kind = :k AND lobby_id = :id RETURNING channel_id, message_id, team"
                    ),
                    {"g": guild_id, "k": self._kind.value, "id": lobby_id},
                )
            ).all()
            await tx.execute(
                text("DELETE FROM lobbies WHERE guild_id = :g AND kind = :k AND lobby_id = :id"),
                {"g": guild_id, "k": self._kind.value, "id": lobby_id},
            )
        return self._record(locked, dm_rows, lobby_id)

    async def get(self, guild_id: int, lobby_id: int) -> LobbyRecord[C] | None:
        """The lobby, or None if absent or its stored card no longer validates (logged and ignored, as before)."""
        params = {"g": guild_id, "k": self._kind.value, "id": lobby_id}
        async with self._db.begin() as tx:
            row = (
                await tx.execute(
                    text(
                        "SELECT card, channel_id, message_id, executor_id FROM lobbies WHERE guild_id = :g AND kind = :k AND lobby_id = :id"
                    ).columns(card=JSONB),
                    params,
                )
            ).one_or_none()
            if row is None:
                return None
            dm_rows = (
                await tx.execute(
                    text(
                        "SELECT channel_id, message_id, team FROM lobby_dms WHERE guild_id = :g AND kind = :k AND lobby_id = :id "
                        "ORDER BY message_id"
                    ),
                    params,
                )
            ).all()
        return self._record(row, dm_rows, lobby_id)

    async def open_ids(self, guild_id: int) -> list[int]:
        """Lobby ids still open, for `/..manager teardown`. Replaces the `k.isdigit()` filter."""
        async with self._db.begin() as tx:
            rows = (
                await tx.execute(
                    text("SELECT lobby_id FROM lobbies WHERE guild_id = :g AND kind = :k ORDER BY lobby_id"),
                    {"g": guild_id, "k": self._kind.value},
                )
            ).all()
        return [r.lobby_id for r in rows]

    def _record(self, row: Row[Any], dm_rows: Sequence[Row[Any]], lobby_id: int) -> LobbyRecord[C] | None:
        try:
            card = self._card_type.model_validate(row.card)
        except ValidationError as exc:
            log.warning("Discarding unreadable lobby record %s: %s", lobby_id, exc)
            return None
        dms = tuple(LobbyDm(d.channel_id, d.message_id, LobbyTeam(d.team)) for d in dm_rows)
        return LobbyRecord(card, row.channel_id, row.message_id, row.executor_id, dms)

    @staticmethod
    def _lobby_id(card: BaseModel) -> int:
        lobby_id = getattr(card, "lobby_id", None)
        if not isinstance(lobby_id, int):
            raise TypeError(f"{type(card).__name__} needs an int `lobby_id` field")
        return lobby_id
