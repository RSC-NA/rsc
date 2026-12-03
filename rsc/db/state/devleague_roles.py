"""Dev League role users (Red: DevLeague.DevLeagueRoleUsers). Fixes the AUDIT H-7 race.

The set means "users the bot has already decided on; never grant the role again".
`mark` is an idempotent insert, so concurrent signup and nightly sync cannot drop each
other's entries. (H-7's other half, that signup never calls `mark`, is a behaviour fix
and lands with the port: `add_devleague_role` and `remove_devleague_role` already call it.)
"""

from sqlalchemy import text

from rsc.db.engine import Database


class DevLeagueRoleUsers:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def mark(self, guild_id: int, user_id: int) -> bool:
        """True if newly recorded. Safe to call twice and from two tasks."""
        async with self._db.begin() as tx:
            result = await tx.execute(
                text("INSERT INTO devleague_role_users (guild_id, user_id) VALUES (:g, :u) ON CONFLICT DO NOTHING"),
                {"g": guild_id, "u": user_id},
            )
        return result.rowcount == 1

    async def contains(self, guild_id: int, user_id: int) -> bool:
        async with self._db.begin() as tx:
            row = (
                await tx.execute(
                    text("SELECT 1 FROM devleague_role_users WHERE guild_id = :g AND user_id = :u"),
                    {"g": guild_id, "u": user_id},
                )
            ).first()
        return row is not None

    async def snapshot(self, guild_id: int) -> frozenset[int]:
        """Every recorded user in one query. The nightly sync takes this once and tests
        membership in memory, instead of one query per league member."""
        async with self._db.begin() as tx:
            rows = (await tx.execute(text("SELECT user_id FROM devleague_role_users WHERE guild_id = :g"), {"g": guild_id})).all()
        return frozenset(r.user_id for r in rows)
