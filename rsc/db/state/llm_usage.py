"""LLM usage counters (Red: LLMUsage, identifiers (guild, user | 0)).

One row per (guild, user, guild-local day). User id 0 is the guild-wide bucket
(`GUILD_BUCKET`). `record` is a single upsert statement that increments both buckets, so
the lost-update race on the 3-key read-modify-write is gone, and a new day inserts a new
row, so the "if day != today: reset" step is gone too.
"""

from dataclasses import dataclass
from datetime import date

from sqlalchemy import text

from rsc.db.engine import Database

GUILD_BUCKET = 0


@dataclass(frozen=True, slots=True)
class Usage:
    count: int
    tokens: int


class LlmUsage:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def today(self, guild_id: int, user_id: int, day: date) -> Usage:
        """Zero when there is no row yet. Pass `GUILD_BUCKET` for the guild total."""
        async with self._db.begin() as tx:
            row = (
                await tx.execute(
                    text("SELECT count, tokens FROM llm_usage WHERE guild_id = :g AND user_id = :u AND day = :d"),
                    {"g": guild_id, "u": user_id, "d": day},
                )
            ).one_or_none()
        return Usage(row.count, row.tokens) if row else Usage(0, 0)

    async def record(self, guild_id: int, user_id: int, day: date, *, tokens: int) -> None:
        """Add one question and `tokens` to the user's row and the guild bucket, atomically.

        Rows are listed bucket-first so every concurrent call locks them in the same order.
        """
        if user_id == GUILD_BUCKET:
            raise ValueError("user id 0 is the guild bucket; record against a real user")
        async with self._db.begin() as tx:
            await tx.execute(
                text(
                    "INSERT INTO llm_usage (guild_id, user_id, day, count, tokens) "
                    "VALUES (:g, 0, :d, 1, :t), (:g, :u, :d, 1, :t) "
                    "ON CONFLICT (guild_id, user_id, day) DO UPDATE "
                    "SET count = llm_usage.count + 1, tokens = llm_usage.tokens + EXCLUDED.tokens"
                ),
                {"g": guild_id, "u": user_id, "d": day, "t": tokens},
            )

    async def prune(self, before: date) -> int:
        """Delete rows older than `before` in every guild. Returns how many."""
        async with self._db.begin() as tx:
            result = await tx.execute(text("DELETE FROM llm_usage WHERE day < :d"), {"d": before})
        return result.rowcount
