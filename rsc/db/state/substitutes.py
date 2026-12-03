"""Substitutes (Red: Transactions.Substitutes).

Rows have a surrogate id so removal is "delete this id", not whole-dict equality. The
loop reads due rows, does its Discord I/O with no transaction open, then removes each
by id. `remove` is idempotent, so a crash between announce and remove re-announces
once on the next run (at-least-once), exactly as today.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text

from rsc.db._util import aware
from rsc.db.engine import Database


@dataclass(frozen=True, slots=True)
class Substitute:
    franchise: str
    gm: int
    player_in: int
    player_out: int
    team: str
    tier: str | None
    date: datetime  # aware
    id: int | None = None  # None until stored


_COLS = "id, subbed_at AS date, franchise, gm_id AS gm, player_in_id AS player_in, player_out_id AS player_out, team, tier"


class Substitutes:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def add(self, guild_id: int, sub: Substitute) -> Substitute:
        """Insert. A repeat of the same (players, instant) returns the stored row."""
        async with self._db.begin() as tx:
            row = (
                await tx.execute(
                    text(
                        "INSERT INTO substitutes (guild_id, subbed_at, franchise, gm_id, player_in_id, player_out_id, team, tier) "
                        "VALUES (:g, :at, :fr, :gm, :pin, :pout, :team, :tier) "
                        "ON CONFLICT ON CONSTRAINT uq_substitutes_natural DO UPDATE SET team = EXCLUDED.team "
                        f"RETURNING {_COLS}"
                    ),
                    {
                        "g": guild_id,
                        "at": aware(sub.date),
                        "fr": sub.franchise,
                        "gm": sub.gm,
                        "pin": sub.player_in,
                        "pout": sub.player_out,
                        "team": sub.team,
                        "tier": sub.tier,
                    },
                )
            ).one()
        return Substitute(**row._mapping)

    async def due(self, guild_id: int, cutoff: datetime) -> list[Substitute]:
        """Subs made before `cutoff` (midnight today in the guild's zone), oldest first."""
        async with self._db.begin() as tx:
            rows = (
                await tx.execute(
                    text(f"SELECT {_COLS} FROM substitutes WHERE guild_id = :g AND subbed_at < :cutoff ORDER BY subbed_at, id"),
                    {"g": guild_id, "cutoff": aware(cutoff, "cutoff")},
                )
            ).all()
        return [Substitute(**r._mapping) for r in rows]

    async def remove(self, sub: Substitute) -> bool:
        """Idempotent delete of a stored sub by its id. False if it was already gone or never stored."""
        if sub.id is None:
            return False
        async with self._db.begin() as tx:
            result = await tx.execute(text("DELETE FROM substitutes WHERE id = :id"), {"id": sub.id})
        return result.rowcount == 1

    async def clear(self, guild_id: int) -> int:
        """Delete every sub in the guild. Returns how many."""
        async with self._db.begin() as tx:
            result = await tx.execute(text("DELETE FROM substitutes WHERE guild_id = :g"), {"g": guild_id})
        return result.rowcount

    async def in_guild(self, guild_id: int) -> list[Substitute]:
        """Every stored sub in the guild, oldest first."""
        async with self._db.begin() as tx:
            rows = (
                await tx.execute(text(f"SELECT {_COLS} FROM substitutes WHERE guild_id = :g ORDER BY subbed_at, id"), {"g": guild_id})
            ).all()
        return [Substitute(**r._mapping) for r in rows]
