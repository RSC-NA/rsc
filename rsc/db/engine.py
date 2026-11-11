"""Engine and transaction wiring. Nothing here imports discord."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine


@dataclass(frozen=True, slots=True)
class DatabaseConfig:
    """`url` is a PostgreSQL URL such as `postgresql://user:pass@host/db`. The asyncpg driver is
    filled in. The bot passes the `DATABASE_URL` setting (`rsc.config.BotSettings`)."""

    url: str
    pool_size: int = 5
    max_overflow: int = 5
    echo: bool = False


class Database:
    """The engine, and the single way to open a transaction.

    Core only. There is no ORM session, no identity map and no lazy loading, so a
    row cannot leak out of a repository holding a live connection. Repositories
    use `begin()`. Feature code never sees this class (`rsc.db` does not export it).
    """

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    @classmethod
    def create(cls, config: DatabaseConfig) -> "Database":
        return cls(
            create_async_engine(
                make_url(config.url).set(drivername="postgresql+asyncpg"),
                pool_size=config.pool_size,
                max_overflow=config.max_overflow,
                pool_pre_ping=True,
                echo=config.echo,
                connect_args={
                    "server_settings": {
                        "application_name": "rsc-bot",
                        # A migration holding an ACCESS EXCLUSIVE lock makes a command fail fast
                        # instead of hanging past its interaction deadline.
                        "lock_timeout": "2s",
                        "statement_timeout": "10s",
                    }
                },
            )
        )

    @asynccontextmanager
    async def begin(self) -> AsyncGenerator[AsyncConnection]:
        """One transaction. Commits on exit, rolls back on exception.

        Rule for every caller inside `rsc.db`: no Discord, HTTP or sleep inside the
        `async with`. Take the lock, decide, write, leave. Slow work happens before or
        after, keyed by ids the transaction returned.
        """
        async with self._engine.begin() as conn:
            yield conn

    async def ping(self) -> None:
        """Raise unless the database answers a trivial query. The connection is back in the pool when this returns."""
        async with self._engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    async def close(self) -> None:
        await self._engine.dispose()
