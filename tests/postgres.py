"""PostgreSQL for tests.

Each test that asks for ``database_url`` gets a fresh, empty database, and each test that
asks for ``migrated_url`` (or ``store``) gets a fresh database at ``alembic upgrade head``.
The server comes from ``TEST_DATABASE_URL`` when it is set (CI runs a service container).
Otherwise each pytest worker starts a throwaway cluster with the local ``initdb`` and
``pg_ctl``, listening on a Unix socket in its own temp directory. Tests that need it are
skipped when no PostgreSQL install is found.

Migrations run once per pytest worker, into a template database, in a subprocess the way
``/dev update`` runs them. Each test then clones the template with ``CREATE DATABASE ..
TEMPLATE``, which copies files instead of replaying the migrations.
"""

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import AsyncIterator, Coroutine, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, TypeVar

import asyncpg
import pytest
from sqlalchemy.engine import URL, make_url

from rsc.db import DatabaseConfig, Store

REPO = Path(__file__).resolve().parent.parent
T = TypeVar("T")


def _find_pg_bin() -> Path | None:
    if found := shutil.which("pg_ctl"):
        return Path(found).parent
    candidates = sorted(Path("/usr/lib/postgresql").glob("*/bin/pg_ctl"), key=lambda p: int(p.parts[-3]))
    return candidates[-1].parent if candidates else None


def run_sync(coro: Coroutine[Any, Any, T]) -> T:
    # A private loop on another thread, so pytest-asyncio's per-test loop is never touched.
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(coro)).result()


def _admin(server: URL, sql: str) -> None:
    async def run() -> None:
        conn = await asyncpg.connect(server.set(drivername="postgresql").render_as_string(hide_password=False))
        try:
            await conn.execute(sql)
        finally:
            await conn.close()

    run_sync(run())


def _dsn(url: URL) -> str:
    return url.render_as_string(hide_password=False)


def alembic(url: URL, *args: str) -> None:
    """Run the alembic CLI against ``url`` from the repo root, as ``/dev update`` does."""
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "-x", f"url={_dsn(url)}", *args],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"alembic {' '.join(args)} failed:\n{result.stderr}")


@pytest.fixture(scope="session")
def postgres_server() -> Iterator[URL]:
    """The admin URL of a server this test session may create databases on."""
    if url := os.environ.get("TEST_DATABASE_URL"):
        yield make_url(url).set(drivername="postgresql+asyncpg")
        return

    pg_bin = _find_pg_bin()
    if pg_bin is None:
        pytest.skip("PostgreSQL not found. Install it or set TEST_DATABASE_URL.")

    # A short directory, because a Unix socket path is limited to about 107 bytes.
    with tempfile.TemporaryDirectory(prefix="rsc-pg-", dir="/tmp") as tmp:
        data = Path(tmp) / "data"
        subprocess.run(
            [pg_bin / "initdb", "-D", data, "-U", "postgres", "--auth=trust", "-E", "UTF8", "--no-sync"],
            check=True,
            capture_output=True,
        )
        # A socket in the worker's own directory and no TCP port. Workers that each picked
        # a free port could pick the same one, and the loser's cluster failed to start.
        options = f"-k {tmp} -c listen_addresses='' -c fsync=off -c full_page_writes=off"
        subprocess.run(
            [pg_bin / "pg_ctl", "-D", data, "-l", Path(tmp) / "log", "-o", options, "-w", "start"],
            check=True,
            capture_output=True,
        )
        try:
            yield URL.create("postgresql+asyncpg", username="postgres", database="postgres", query={"host": tmp})
        finally:
            subprocess.run([pg_bin / "pg_ctl", "-D", data, "-m", "immediate", "stop"], check=False, capture_output=True)


@pytest.fixture
def database_url(postgres_server: URL) -> Iterator[URL]:
    """A new empty database, dropped after the test."""
    name = f"test_{uuid.uuid4().hex}"
    _admin(postgres_server, f'CREATE DATABASE "{name}"')
    try:
        yield postgres_server.set(database=name)
    finally:
        _admin(postgres_server, f'DROP DATABASE "{name}" WITH (FORCE)')


@pytest.fixture(scope="session")
def migrated_template(postgres_server: URL) -> Iterator[str]:
    """A database at ``alembic upgrade head``, built once per worker for ``migrated_url`` to clone."""
    # Unique per worker, because CI's workers share one server.
    name = f"template_{uuid.uuid4().hex}"
    _admin(postgres_server, f'CREATE DATABASE "{name}"')
    try:
        alembic(postgres_server.set(database=name), "upgrade", "head")
        yield name
    finally:
        _admin(postgres_server, f'DROP DATABASE "{name}" WITH (FORCE)')


@pytest.fixture
def migrated_url(postgres_server: URL, migrated_template: str) -> Iterator[URL]:
    """A new database at ``alembic upgrade head``, dropped after the test."""
    name = f"test_{uuid.uuid4().hex}"
    _admin(postgres_server, f'CREATE DATABASE "{name}" TEMPLATE "{migrated_template}"')
    try:
        yield postgres_server.set(database=name)
    finally:
        _admin(postgres_server, f'DROP DATABASE "{name}" WITH (FORCE)')


@pytest.fixture
async def store(migrated_url: URL) -> AsyncIterator[Store]:
    """A Store with the sweep off. Tests call ``store.settings.refresh()`` when they want one."""
    s = await Store.open(DatabaseConfig(_dsn(migrated_url)), sweep_interval=None)
    yield s
    await s.close()


@pytest.fixture
async def second_store(migrated_url: URL) -> AsyncIterator[Store]:
    """Another process's view of the same database, such as a script or the migration subprocess."""
    s = await Store.open(DatabaseConfig(_dsn(migrated_url)), sweep_interval=None)
    yield s
    await s.close()
