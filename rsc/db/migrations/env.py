"""Async Alembic environment.

`/dev update` runs `alembic upgrade head` in a subprocess with DATABASE_URL set, while the bot keeps
its own pool open. The test fixtures pass `-x url=...` instead.
"""

import asyncio
import os

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import create_async_engine

from rsc.db.tables import metadata


def _url() -> str:
    url = context.get_x_argument(as_dictionary=True).get("url") or os.environ["DATABASE_URL"]
    return make_url(url).set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)


def _run(connection: Connection) -> None:
    # The bot is connected while this runs. Give up on a table lock after 5 s rather than queue an
    # ACCESS EXCLUSIVE request that stalls every command behind it. `/dev update` then reports and resets.
    connection.exec_driver_sql("SET lock_timeout = '5s'")
    connection.commit()
    context.configure(
        connection=connection,
        target_metadata=metadata,
        compare_type=True,
        # A failed revision leaves the earlier ones applied and alembic_version on the last good one.
        transaction_per_migration=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def _run_online() -> None:
    engine = create_async_engine(_url(), poolclass=pool.NullPool)
    async with engine.connect() as connection:
        await connection.run_sync(_run)
    await engine.dispose()


asyncio.run(_run_online())
