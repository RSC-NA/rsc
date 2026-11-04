"""PostgreSQL for tests.

Each test that asks for ``database_url`` gets a fresh, empty database. The server
comes from ``TEST_DATABASE_URL`` when it is set (CI runs a service container). Otherwise
each pytest worker starts a throwaway cluster with the local ``initdb`` and ``pg_ctl``,
and tests that need it are skipped when no PostgreSQL install is found.
"""

import asyncio
import os
import shutil
import socket
import subprocess
import tempfile
import uuid
from collections.abc import Coroutine, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from sqlalchemy.engine import URL, make_url


def _find_pg_bin() -> Path | None:
    if found := shutil.which("pg_ctl"):
        return Path(found).parent
    candidates = sorted(Path("/usr/lib/postgresql").glob("*/bin/pg_ctl"), key=lambda p: int(p.parts[-3]))
    return candidates[-1].parent if candidates else None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run(coro: Coroutine[Any, Any, None]) -> None:
    # A private loop on another thread, so pytest-asyncio's per-test loop is never touched.
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(asyncio.run, coro).result()


@pytest.fixture(scope="session")
def postgres_server() -> Iterator[URL]:
    """The admin URL of a server this test session may create databases on."""
    if url := os.environ.get("TEST_DATABASE_URL"):
        yield make_url(url).set(drivername="postgresql+asyncpg")
        return

    pg_bin = _find_pg_bin()
    if pg_bin is None:
        pytest.skip("PostgreSQL not found. Install it or set TEST_DATABASE_URL.")

    with tempfile.TemporaryDirectory(prefix="rsc-pg-") as tmp:
        data, port = Path(tmp) / "data", _free_port()
        subprocess.run(
            [pg_bin / "initdb", "-D", data, "-U", "postgres", "--auth=trust", "-E", "UTF8", "--no-sync"],
            check=True,
            capture_output=True,
        )
        # No Unix socket: temp paths can exceed its 107-byte limit.
        options = f"-p {port} -k '' -c listen_addresses=127.0.0.1 -c fsync=off -c full_page_writes=off"
        subprocess.run(
            [pg_bin / "pg_ctl", "-D", data, "-l", Path(tmp) / "log", "-o", options, "-w", "start"],
            check=True,
            capture_output=True,
        )
        try:
            yield URL.create("postgresql+asyncpg", username="postgres", host="127.0.0.1", port=port, database="postgres")
        finally:
            subprocess.run([pg_bin / "pg_ctl", "-D", data, "-m", "immediate", "stop"], check=False, capture_output=True)


@pytest.fixture
def database_url(postgres_server: URL) -> Iterator[URL]:
    """A new empty database, dropped after the test."""
    name = f"test_{uuid.uuid4().hex}"
    admin_dsn = postgres_server.set(drivername="postgresql").render_as_string(hide_password=False)

    async def admin(sql: str) -> None:
        conn = await asyncpg.connect(admin_dsn)
        try:
            await conn.execute(sql)
        finally:
            await conn.close()

    _run(admin(f'CREATE DATABASE "{name}"'))
    try:
        yield postgres_server.set(database=name)
    finally:
        _run(admin(f'DROP DATABASE "{name}" WITH (FORCE)'))
