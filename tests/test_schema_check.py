"""The schema check at startup, against real databases at, behind and ahead of the code's migrations."""

import logging
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest
from pydantic import SecretStr
from sqlalchemy.engine import URL

from rsc.bot import RSCBot
from rsc.config import BotSettings
from rsc.db import DatabaseConfig, SchemaBehindError, Store
from rsc.db.engine import Database
from rsc.db.schema import Schema, check_schema, compare
from rsc.launch import EXIT_CONFIG, EXIT_ERROR, serve

from .postgres import _dsn, run_sync

# A Unix socket folder that does not exist. The connection fails at once on every machine.
UNREACHABLE = "postgresql://nobody@/nothing?host=/nonexistent-rsc-postgres-socket"


def _stamp(url: URL, revision: str) -> None:
    """Record `revision` as the one the database is at, the way a migration from other code would have."""

    async def stamp() -> None:
        conn = await asyncpg.connect(_dsn(url.set(drivername="postgresql")))
        try:
            await conn.execute("CREATE TABLE IF NOT EXISTS alembic_version (version_num varchar(32) PRIMARY KEY)")
            await conn.execute("DELETE FROM alembic_version")
            await conn.execute("INSERT INTO alembic_version VALUES ($1)", revision)
        finally:
            await conn.close()

    run_sync(stamp())


@pytest.fixture
def two_revisions(tmp_path: Path) -> Path:
    """A migrations folder whose history is `older`, then `newer`."""
    versions = tmp_path / "migrations" / "versions"
    versions.mkdir(parents=True)
    for revision, parent in (("older", None), ("newer", "older")):
        (versions / f"{revision}.py").write_text(f"revision = {revision!r}\ndown_revision = {parent!r}\n")
    return versions.parent


@pytest.fixture
async def database(database_url: URL) -> AsyncIterator[Database]:
    db = Database.create(DatabaseConfig(_dsn(database_url)))
    yield db
    await db.close()


class TestCheckSchema:
    async def test_a_database_at_the_codes_newest_revision_is_current(self, database: Database, database_url: URL, two_revisions: Path):
        _stamp(database_url, "newer")

        assert await check_schema(database, two_revisions) is Schema.CURRENT

    async def test_a_database_at_an_older_revision_is_refused_with_the_command_to_run(
        self, database: Database, database_url: URL, two_revisions: Path
    ):
        _stamp(database_url, "older")

        with pytest.raises(SchemaBehindError) as caught:
            await check_schema(database, two_revisions)

        message = str(caught.value)
        assert "\n" not in message
        assert "at older and this code needs newer" in message
        assert "`alembic upgrade head`" in message

    async def test_a_database_that_was_never_migrated_is_refused(self, database: Database, two_revisions: Path):
        with pytest.raises(SchemaBehindError, match="at no revision and this code needs newer"):
            await check_schema(database, two_revisions)

    async def test_a_database_at_a_revision_the_code_does_not_have_is_ahead_and_logged_once(
        self, database: Database, database_url: URL, two_revisions: Path, caplog
    ):
        _stamp(database_url, "from_a_later_build")

        with caplog.at_level(logging.INFO, logger="rsc.db.schema"):
            state = await check_schema(database, two_revisions)

        assert state is Schema.AHEAD
        (record,) = caplog.records
        assert record.levelno == logging.INFO
        assert "from_a_later_build" in record.getMessage()
        assert "rollback" in record.getMessage()

    def test_a_database_that_holds_a_known_and_an_unknown_revision_is_ahead(self):
        assert compare(frozenset({"older", "later"}), frozenset({"newer"}), frozenset({"older", "newer"})) is Schema.AHEAD


class TestStoreStart:
    """`Store.start()` runs the check against the bot's real migrations."""

    async def test_a_migrated_database_starts(self, migrated_url: URL):
        store = await Store.open(DatabaseConfig(_dsn(migrated_url)), sweep_interval=None)
        await store.close()

    async def test_an_empty_database_is_refused_before_any_table_is_read(self, database_url: URL):
        with pytest.raises(SchemaBehindError, match="alembic upgrade head"):
            await Store.open(DatabaseConfig(_dsn(database_url)), sweep_interval=None)

    async def test_a_database_left_ahead_by_a_rollback_starts_and_says_so(self, migrated_url: URL, caplog):
        _stamp(migrated_url, "9999_rolled_back_build")

        with caplog.at_level(logging.INFO, logger="rsc.db.schema"):
            store = await Store.open(DatabaseConfig(_dsn(migrated_url)), sweep_interval=None)
        await store.close()

        assert [record.levelno for record in caplog.records] == [logging.INFO]

    async def test_an_unreachable_database_raises_the_connection_error_not_the_schema_one(self):
        with pytest.raises(OSError):
            await Store.open(DatabaseConfig(UNREACHABLE), sweep_interval=None)


class TestExitCode:
    """What the process returns when the bot's setup meets the database. Exit code 2 is not retried by the service manager."""

    async def _start(self, database_url: str, caplog) -> tuple[int, str | None, list[logging.LogRecord]]:
        settings = BotSettings(
            discord_token=SecretStr("not-a-token"), database_url=SecretStr(database_url), owner_ids=frozenset({1}), _env_file=None
        )
        bot = RSCBot(settings)
        with caplog.at_level(logging.CRITICAL, logger="rsc.main"):
            stopped = await serve(bot, bot.setup_hook)
        return stopped.code, stopped.problem, [record for record in caplog.records if record.name == "rsc.main"]

    async def test_a_schema_that_is_behind_is_one_line_and_the_do_not_retry_code(self, database_url: URL, caplog):
        code, problem, records = await self._start(_dsn(database_url), caplog)

        assert code == EXIT_CONFIG
        assert problem is not None and "`alembic upgrade head`" in problem
        (record,) = records
        assert record.getMessage() == problem
        assert record.exc_info is None

    async def test_an_unreachable_database_is_retried(self, caplog):
        code, _, records = await self._start(UNREACHABLE, caplog)

        assert code == EXIT_ERROR
        (record,) = records
        assert record.exc_info is not None
