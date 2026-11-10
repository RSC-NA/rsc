"""League events poller cursor (Red: Events.ConfirmedId, ConfirmedCreatedAt, SeenIds, TotalProcessed).

The four keys were four separate Red sets and could be left half-written by a crash.
They are one row, written by one statement. `advance` is a compare-and-set on `rev`, so a
poll that was in flight when an admin ran `/rsc events cursor` discards its persist
instead of overwriting the admin's move. (The batch's handlers already ran; they are
idempotent by contract, see AnnouncedTrades, so the next tick replaying is safe.)

`confirmed_id` is a lagged watermark, not the last id seen. Postgres hands out sequence values
before commit, so a lower id can become visible after a higher one was read. `seen_ids` holds
the ids above it that were already processed, or a restart replays the lag window into the log
channel. It is a bigint[] on the row, not a child table: it is only ever loaded whole and
replaced whole (bounded by the watermark lag), so one array column is the right shape.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Row, text

from rsc.db._util import aware
from rsc.db.engine import Database


@dataclass(frozen=True, slots=True)
class Cursor:
    confirmed_id: int
    confirmed_created_at: datetime | None  # aware
    seen_ids: frozenset[int]
    total_processed: int
    rev: int  # compare-and-set token


_COLS = "confirmed_id, confirmed_created_at, seen_ids, total_processed, rev"


def _cursor(row: Row[Any]) -> Cursor:
    return Cursor(row.confirmed_id, row.confirmed_created_at, frozenset(row.seen_ids), row.total_processed, row.rev)


class EventCursors:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, guild_id: int) -> Cursor | None:
        """None means the guild was never bootstrapped (Red's `ConfirmedId == 0 and no timestamp`)."""
        async with self._db.begin() as tx:
            row = (await tx.execute(text(f"SELECT {_COLS} FROM event_cursors WHERE guild_id = :g"), {"g": guild_id})).one_or_none()
        return _cursor(row) if row else None

    async def move(self, guild_id: int, *, confirmed_id: int, confirmed_created_at: datetime | None) -> Cursor:
        """Unconditional: bootstrap, backlog skip, and the manual `/rsc events cursor`. Clears
        seen ids, keeps the counter, and bumps `rev` so any in-flight `advance` loses."""
        async with self._db.begin() as tx:
            row = (
                await tx.execute(
                    text(
                        "INSERT INTO event_cursors (guild_id, confirmed_id, confirmed_created_at) VALUES (:g, :id, :at) "
                        "ON CONFLICT (guild_id) DO UPDATE SET confirmed_id = EXCLUDED.confirmed_id, "
                        "confirmed_created_at = EXCLUDED.confirmed_created_at, seen_ids = '{}', "
                        f"rev = event_cursors.rev + 1 RETURNING {_COLS}"
                    ),
                    {"g": guild_id, "id": confirmed_id, "at": aware(confirmed_created_at) if confirmed_created_at else None},
                )
            ).one()
        return _cursor(row)

    async def advance(
        self,
        guild_id: int,
        *,
        expect: Cursor,
        confirmed_id: int,
        confirmed_created_at: datetime | None,
        seen_ids: frozenset[int],
        processed: int,
    ) -> Cursor | None:
        """Persist one poll's result iff the cursor is still `expect`. None = lost the race."""
        async with self._db.begin() as tx:
            row = (
                await tx.execute(
                    text(
                        "UPDATE event_cursors SET confirmed_id = :id, confirmed_created_at = :at, "
                        "seen_ids = CAST(:seen AS bigint[]), total_processed = total_processed + :n, rev = rev + 1 "
                        f"WHERE guild_id = :g AND rev = :rev RETURNING {_COLS}"
                    ),
                    {
                        "g": guild_id,
                        "rev": expect.rev,
                        "id": confirmed_id,
                        "at": aware(confirmed_created_at) if confirmed_created_at else None,
                        "seen": sorted(seen_ids),
                        "n": processed,
                    },
                )
            ).one_or_none()
        return _cursor(row) if row else None
