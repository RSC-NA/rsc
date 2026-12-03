"""Announced trades dedup (Red: Transactions.AnnouncedTrades).

The old code read the list, tested membership, appended, trimmed, wrote. Here the test
and the append are one INSERT .. ON CONFLICT, so exactly one caller wins a given
transaction id, even across processes. The caller announces only if `claim` returned True.
Claim-before-send is the contract the old comment describes: a crash between the two
costs one missed announcement, never a duplicate.
"""

from sqlalchemy import text

from rsc.db.engine import Database

ANNOUNCED_TRADES_MAX = 200


class AnnouncedTrades:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def claim(self, guild_id: int, transaction_id: int) -> bool:
        """True if this call recorded the id (go ahead and announce), False if it was already recorded."""
        async with self._db.begin() as tx:
            result = await tx.execute(
                text("INSERT INTO announced_trades (guild_id, transaction_id) VALUES (:g, :t) ON CONFLICT DO NOTHING"),
                {"g": guild_id, "t": transaction_id},
            )
            claimed = result.rowcount == 1
            if claimed:
                await tx.execute(
                    text(
                        "DELETE FROM announced_trades WHERE guild_id = :g AND seq <= ("
                        "  SELECT seq FROM announced_trades WHERE guild_id = :g ORDER BY seq DESC OFFSET :keep LIMIT 1)"
                    ),
                    {"g": guild_id, "keep": ANNOUNCED_TRADES_MAX},
                )
        return claimed

    async def contains(self, guild_id: int, transaction_id: int) -> bool:
        """Read-only check for `/transactions announce` to warn about a repeat."""
        async with self._db.begin() as tx:
            row = (
                await tx.execute(
                    text("SELECT 1 FROM announced_trades WHERE guild_id = :g AND transaction_id = :t"),
                    {"g": guild_id, "t": transaction_id},
                )
            ).first()
        return row is not None
