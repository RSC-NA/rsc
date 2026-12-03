"""LLM usage counters (Red: LLMUsage, identifiers (guild, user | 0)).

One row per (guild, user, guild-local day). User id 0 is the guild-wide bucket
(`GUILD_BUCKET`). A new day inserts a new row, so the "if day != today: reset" step is gone.

A question is counted before it is answered. `reserve` adds it to both rows only while each
is below its cap, `release` takes it back when the answer never arrives, and `add_tokens`
adds the spend of one that did. Every write locks the bucket before the user's row.
"""

from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from sqlalchemy import text

from rsc.db.engine import Database

GUILD_BUCKET = 0

_RESERVE = text(
    "INSERT INTO llm_usage (guild_id, user_id, day, count, tokens) VALUES (:g, :u, :d, 1, 0) "
    "ON CONFLICT (guild_id, user_id, day) DO UPDATE SET count = llm_usage.count + 1 "
    "WHERE CAST(:cap AS integer) IS NULL OR llm_usage.count < CAST(:cap AS integer) "
    "RETURNING count"
)
_ADD = text("UPDATE llm_usage SET count = count + :c, tokens = tokens + :t WHERE guild_id = :g AND user_id = :u AND day = :d")


class Cap(StrEnum):
    """The daily cap that refused a question."""

    GUILD = "guild_cap"
    USER = "user_cap"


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

    async def reserve(self, guild_id: int, user_id: int, day: date, *, guild_cap: int | None, user_cap: int | None) -> Cap | None:
        """Count one question against the guild bucket and the user's row, unless a cap is reached.

        Returns the cap that refused it, or None when it is admitted. A cap of 0 or None is no
        cap. Each upsert locks its row and tests the cap in the same statement, so questions
        asked together cannot pass a cap together. A refusal rolls the transaction back, which
        takes the bucket's increment with it when the user cap is the one that refused.
        """
        if user_id == GUILD_BUCKET:
            raise ValueError("user id 0 is the guild bucket; reserve against a real user")
        async with self._db.begin() as tx:
            for uid, cap, refusal in ((GUILD_BUCKET, guild_cap, Cap.GUILD), (user_id, user_cap, Cap.USER)):
                admitted = await tx.execute(_RESERVE, {"g": guild_id, "u": uid, "d": day, "cap": cap or None})
                if admitted.one_or_none() is None:
                    await tx.rollback()
                    return refusal
        return None

    async def release(self, guild_id: int, user_id: int, day: date) -> None:
        """Take back a question `reserve` admitted."""
        await self._add(guild_id, user_id, day, count=-1, tokens=0)

    async def add_tokens(self, guild_id: int, user_id: int, day: date, tokens: int) -> None:
        """Add what a reserved question spent to the user's row and the guild bucket."""
        await self._add(guild_id, user_id, day, count=0, tokens=tokens)

    async def _add(self, guild_id: int, user_id: int, day: date, *, count: int, tokens: int) -> None:
        async with self._db.begin() as tx:
            for uid in (GUILD_BUCKET, user_id):
                await tx.execute(_ADD, {"g": guild_id, "u": uid, "d": day, "c": count, "t": tokens})

    async def prune(self, guild_id: int, before: date) -> int:
        """Delete the guild's rows older than `before`, a day in that guild's timezone. Returns how many."""
        async with self._db.begin() as tx:
            result = await tx.execute(text("DELETE FROM llm_usage WHERE guild_id = :g AND day < :d"), {"g": guild_id, "d": before})
        return result.rowcount
