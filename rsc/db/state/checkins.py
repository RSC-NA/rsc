"""Free agent check-ins (Red: FreeAgents.CheckIns). Fixes AUDIT H-17.

H-17 was a list read, edited and written back with a cache beside it. Here the primary
key (guild_id, player_id) is the rule "a player holds at most one check-in", so the
double click that used to store a duplicate becomes `add() -> False`. There is no cache:
each read is one indexed query on a table of a few rows.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text

from rsc.db._util import aware
from rsc.db.engine import Database


@dataclass(frozen=True, slots=True)
class CheckIn:
    """Same field names as the TypedDict it replaces, so `c["player"]` becomes `c.player`."""

    player: int
    tier: str
    date: datetime  # aware; the instant of the check-in
    visible: bool = True


_COLS = "player_id AS player, tier, checked_in_at AS date, visible"


class CheckIns:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def add(self, guild_id: int, checkin: CheckIn) -> bool:
        """True if the player is now checked in by this call, False if they already were."""
        async with self._db.begin() as tx:
            result = await tx.execute(
                text(
                    "INSERT INTO fa_checkins (guild_id, player_id, tier, checked_in_at, visible) "
                    "VALUES (:g, :p, :tier, :at, :vis) ON CONFLICT (guild_id, player_id) DO NOTHING"
                ),
                {"g": guild_id, "p": checkin.player, "tier": checkin.tier, "at": aware(checkin.date), "vis": checkin.visible},
            )
        return result.rowcount == 1

    async def get(self, guild_id: int, player_id: int) -> CheckIn | None:
        async with self._db.begin() as tx:
            row = (
                await tx.execute(
                    text(f"SELECT {_COLS} FROM fa_checkins WHERE guild_id = :g AND player_id = :p"),
                    {"g": guild_id, "p": player_id},
                )
            ).one_or_none()
        return CheckIn(**row._mapping) if row else None

    async def in_guild(self, guild_id: int, *, tier: str | None = None) -> list[CheckIn]:
        async with self._db.begin() as tx:
            rows = (
                await tx.execute(
                    text(
                        f"SELECT {_COLS} FROM fa_checkins WHERE guild_id = :g AND (CAST(:tier AS text) IS NULL OR tier = :tier) "
                        "ORDER BY checked_in_at"
                    ),
                    {"g": guild_id, "tier": tier},
                )
            ).all()
        return [CheckIn(**r._mapping) for r in rows]

    async def remove(self, guild_id: int, player_id: int) -> bool:
        """Idempotent. False if there was nothing to remove (the old `list.remove` raised)."""
        async with self._db.begin() as tx:
            result = await tx.execute(
                text("DELETE FROM fa_checkins WHERE guild_id = :g AND player_id = :p"),
                {"g": guild_id, "p": player_id},
            )
        return result.rowcount == 1

    async def set_visible(self, guild_id: int, player_id: int, visible: bool) -> bool:
        """Show or hide one player's check-in. False if the player is not checked in."""
        async with self._db.begin() as tx:
            result = await tx.execute(
                text("UPDATE fa_checkins SET visible = :vis WHERE guild_id = :g AND player_id = :p"),
                {"g": guild_id, "p": player_id, "vis": visible},
            )
        return result.rowcount == 1

    async def clear(self, guild_id: int, *, tier: str | None = None) -> int:
        """Delete every check-in, or every one in `tier`. Returns how many."""
        async with self._db.begin() as tx:
            result = await tx.execute(
                text("DELETE FROM fa_checkins WHERE guild_id = :g AND (CAST(:tier AS text) IS NULL OR tier = :tier)"),
                {"g": guild_id, "tier": tier},
            )
        return result.rowcount

    async def expire_before(self, guild_id: int, cutoff: datetime) -> list[CheckIn]:
        """Delete and return every check-in older than `cutoff` in one statement.

        The daily loop passes midnight of today in the guild's zone. This replaces the
        per-row `remove_checkin` that crashed the loop with ValueError, and cannot be
        interleaved with a player checking out.
        """
        async with self._db.begin() as tx:
            rows = (
                await tx.execute(
                    text(f"DELETE FROM fa_checkins WHERE guild_id = :g AND checked_in_at < :cutoff RETURNING {_COLS}"),
                    {"g": guild_id, "cutoff": aware(cutoff, "cutoff")},
                )
            ).all()
        return [CheckIn(**r._mapping) for r in rows]
