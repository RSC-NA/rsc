"""`GET /healthz`, asked over HTTP with a real database behind it."""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.engine import URL

from rsc.db import DatabaseConfig, Store
from rsc.health import healthz

from .postgres import _admin, _dsn

OK = (200, {"status": "ok", "failed": []})
# A Unix socket folder that does not exist. The connection fails at once on every machine.
UNREACHABLE = "postgresql://nobody@/nothing?host=/nonexistent-rsc-postgres-socket"


async def _ask(gateway_ready: bool, ping: Callable[[], Awaitable[None]], **options: float) -> tuple[int, Any]:
    app = web.Application()
    app.router.add_get("/healthz", healthz(lambda: gateway_ready, ping, **options))
    async with TestClient(TestServer(app)) as client:
        response = await client.get("/healthz")
        return response.status, await response.json()


@pytest.fixture
async def one_connection(database_url: URL) -> AsyncIterator[Store]:
    """A store whose pool holds a single connection, so a probe that kept one would starve the next."""
    store = Store.create(DatabaseConfig(_dsn(database_url), pool_size=1, max_overflow=0))
    yield store
    await store.close()


class TestHealthz:
    async def test_it_is_ok_when_the_gateway_is_ready_and_the_database_answers(self, one_connection: Store):
        assert await _ask(True, one_connection.ping) == OK

    async def test_a_gateway_that_is_not_ready_is_named_and_answers_503(self, one_connection: Store):
        assert await _ask(False, one_connection.ping) == (503, {"status": "unavailable", "failed": ["gateway"]})

    async def test_a_database_that_went_away_is_named_and_answers_503(self, postgres_server: URL):
        name = f"test_{uuid.uuid4().hex}"
        _admin(postgres_server, f'CREATE DATABASE "{name}"')
        store = Store.create(DatabaseConfig(_dsn(postgres_server.set(database=name))))
        try:
            assert await _ask(True, store.ping) == OK
            _admin(postgres_server, f'DROP DATABASE "{name}" WITH (FORCE)')

            assert await _ask(True, store.ping) == (503, {"status": "unavailable", "failed": ["database"]})
        finally:
            await store.close()

    async def test_a_database_nothing_listens_on_answers_503(self):
        store = Store.create(DatabaseConfig(UNREACHABLE))
        try:
            assert await _ask(True, store.ping) == (503, {"status": "unavailable", "failed": ["database"]})
        finally:
            await store.close()

    async def test_both_failures_are_named_together(self):
        store = Store.create(DatabaseConfig(UNREACHABLE))
        try:
            assert await _ask(False, store.ping) == (503, {"status": "unavailable", "failed": ["gateway", "database"]})
        finally:
            await store.close()

    async def test_a_database_slower_than_the_timeout_answers_503_and_the_probe_gives_up(self, one_connection: Store):
        # The pool's only connection is busy, so the probe waits for one as it would behind a stuck query.
        async with one_connection._db.begin():
            slow = await _ask(True, one_connection.ping, database_timeout=0.2)

        assert slow == (503, {"status": "unavailable", "failed": ["database"]})
        assert await _ask(True, one_connection.ping) == OK

    async def test_the_answer_does_not_wait_for_a_probe_that_is_slow_to_give_up(self):
        """A driver can take seconds to drop a connection to a database that stopped answering."""
        gave_up = asyncio.Event()

        async def ping() -> None:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                await asyncio.sleep(1.0)
                gave_up.set()
                raise

        started = time.monotonic()
        answer = await _ask(True, ping, database_timeout=0.1)
        took = time.monotonic() - started

        assert answer == (503, {"status": "unavailable", "failed": ["database"]})
        assert took < 0.8
        assert not gave_up.is_set()
        await asyncio.wait_for(gave_up.wait(), timeout=5)

    async def test_a_probe_gives_its_connection_back(self, one_connection: Store):
        # With one connection in the pool, a probe that kept it would make the next one time out.
        for _ in range(3):
            assert await _ask(True, one_connection.ping, database_timeout=1.0) == OK
