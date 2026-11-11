"""`python -m rsc`, run as the operator and CI run it."""

import asyncio
import logging
import os
import signal
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import discord
import pytest
from pydantic import SecretStr
from sqlalchemy.engine import URL

import rsc.tree
from rsc.__main__ import main, serve
from rsc.bot import RSCBot
from rsc.config import BotSettings
from rsc.sentry import init_sentry

REPO = Path(__file__).resolve().parent.parent
BOT_VARIABLES = ("DISCORD_TOKEN", "DATABASE_URL", "OWNER_IDS", "LOG_DIR", "LOG_LEVEL", "WEB_HOST", "WEB_PORT", "SENTRY_DSN")

# Each of these starts a Python process that imports the whole bot.
pytestmark = pytest.mark.timeout(60)


def _clean_env(**extra: str) -> dict[str, str]:
    env = {name: value for name, value in os.environ.items() if name not in BOT_VARIABLES}
    return env | {"PYTHONPATH": str(REPO)} | extra


def _run_module(*args: str, cwd: Path, **env: str) -> subprocess.CompletedProcess[str]:
    # cwd is an empty folder, so no developer .env is read.
    return subprocess.run([sys.executable, "-m", "rsc", *args], cwd=cwd, env=_clean_env(**env), capture_output=True, text=True, check=False)


class TestMissingSettings:
    def test_a_missing_variable_is_one_clear_line_and_a_failed_exit(self, tmp_path):
        result = _run_module(cwd=tmp_path, DATABASE_URL="postgresql://db.invalid/rsc", OWNER_IDS="1")

        assert result.returncode == 2
        assert result.stderr.strip() == (
            "Cannot start the bot. DISCORD_TOKEN is not set. Fix the environment or the .env file, as docs/configuration.md describes."
        )
        assert result.stdout == ""

    def test_nothing_is_written_before_the_settings_are_valid(self, tmp_path):
        _run_module(cwd=tmp_path)

        assert list(tmp_path.iterdir()) == []


class TestPreflight:
    def test_check_passes_with_no_database_or_discord_whatever_the_environment_holds(self, tmp_path):
        result = _run_module("--check", cwd=tmp_path, LOG_LEVEL="loud", WEB_PORT="not-a-port")

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "Preflight passed. Every command loaded and the command lists match."
        assert list(tmp_path.iterdir()) == []

    def test_check_fails_and_says_why_when_a_command_has_no_decision(self, monkeypatch, capsys):
        monkeypatch.setattr(rsc.tree, "UNPUBLISHED_COMMANDS", rsc.tree.UNPUBLISHED_COMMANDS - {"devtest"})

        assert main(["--check"]) == 1

        captured = capsys.readouterr()
        assert "/devtest is defined but is in neither" in captured.err
        assert "Preflight passed" not in captured.out


class TestImportWeight:
    def test_the_migration_environment_does_not_import_discord(self, tmp_path):
        """Alembic imports `rsc.db.tables`. It took 2.5 s while the package root pulled in the whole bot."""
        code = "import rsc.db.tables, sys; sys.exit('discord' in sys.modules)"

        result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=_clean_env(), capture_output=True, text=True, check=False)

        assert result.returncode == 0, result.stderr


class TestStopSignals:
    @pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
    async def test_a_stop_signal_unloads_the_cog_closes_the_pool_and_exits_cleanly(self, migrated_url: URL, tmp_path, signum):
        dsn = migrated_url.set(drivername="postgresql").render_as_string(hide_password=False)
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(REPO / "tests" / "offline_bot.py"),
            dsn,
            str(tmp_path / "logs"),
            cwd=tmp_path,
            env=_clean_env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        assert process.stdout is not None
        try:
            started = ""
            while "READY" not in started:
                line = await asyncio.wait_for(process.stdout.readline(), timeout=30)
                assert line, f"the bot exited before it was ready:\n{started}"
                started += line.decode()

            process.send_signal(signum)
            rest, _ = await asyncio.wait_for(process.communicate(), timeout=20)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        output = started + rest.decode()

        assert "READY cog_loaded=True" in output
        assert "Stop signal received. Closing the bot." in output
        assert "Cancelling task loops due to cog_unload()" in output
        assert "STOPPED cog_loaded=False bot_database_connections=0" in output
        assert "Traceback" not in output
        assert process.returncode == 0


class TestFailedStart:
    """What the process prints and returns when `connect` fails. The exit code tells a service manager whether to retry."""

    TOKEN = "a-token-that-must-not-be-printed"

    async def _serve(self, error: Exception, caplog) -> tuple[int, list[logging.LogRecord]]:
        settings = BotSettings(
            discord_token=SecretStr(self.TOKEN),
            database_url=SecretStr("postgresql://offline.invalid/offline"),
            owner_ids=frozenset({1}),
            _env_file=None,
        )

        async def connect() -> None:
            raise error

        with caplog.at_level(logging.CRITICAL, logger="rsc.main"):
            code = await serve(RSCBot(settings), connect)
        return code, [record for record in caplog.records if record.name == "rsc.main"]

    async def test_a_missing_privileged_intent_is_one_line_naming_the_three_intents_and_is_not_retried(self, caplog):
        code, records = await self._serve(discord.PrivilegedIntentsRequired(None), caplog)

        assert code == 2
        (record,) = records
        assert "Presence, Server Members and Message Content intents" in record.getMessage()
        assert "Discord developer portal" in record.getMessage()
        assert record.exc_info is None

    async def test_a_rejected_token_is_one_line_that_never_shows_the_token_and_is_not_retried(self, caplog):
        code, records = await self._serve(discord.LoginFailure(f"Improper token {self.TOKEN} has been passed."), caplog)

        assert code == 2
        (record,) = records
        assert "Discord rejected DISCORD_TOKEN" in record.getMessage()
        assert record.exc_info is None
        assert self.TOKEN not in caplog.text

    async def test_any_other_error_is_logged_with_its_traceback_and_is_retried(self, caplog):
        code, records = await self._serve(RuntimeError("the gateway fell over"), caplog)

        assert code == 1
        (record,) = records
        assert record.getMessage() == "The bot stopped on an error."
        assert record.exc_info is not None

    async def test_a_bot_that_stops_without_an_error_exits_cleanly(self, caplog):
        settings = BotSettings(
            discord_token=SecretStr(self.TOKEN),
            database_url=SecretStr("postgresql://offline.invalid/offline"),
            owner_ids=frozenset({1}),
            _env_file=None,
        )

        async def connect() -> None:
            return None

        assert await serve(RSCBot(settings), connect) == 0
        assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []


class TestSentry:
    def _settings(self, **values) -> BotSettings:
        return BotSettings(
            discord_token=SecretStr("not-a-real-token"),
            database_url=SecretStr("postgresql://offline.invalid/offline"),
            owner_ids=frozenset({1}),
            _env_file=None,
            **values,
        )

    def test_it_stays_off_without_a_dsn(self, monkeypatch):
        init = MagicMock()
        monkeypatch.setattr("rsc.sentry.sentry_sdk.init", init)

        assert init_sentry(self._settings(sentry_dsn=None)) is False

        init.assert_not_called()

    def test_it_reports_with_the_configured_environment_release_and_scrubber(self, monkeypatch):
        init = MagicMock()
        monkeypatch.setattr("rsc.sentry.sentry_sdk.init", init)
        settings = self._settings(sentry_dsn="https://public@sentry.invalid/1", sentry_environment="staging", sentry_release="abc123")

        assert init_sentry(settings) is True

        options = init.call_args.kwargs
        assert (options["dsn"], options["environment"], options["release"]) == ("https://public@sentry.invalid/1", "staging", "abc123")
        assert {"key", "openai_key", "auth_key"} <= set(options["event_scrubber"].denylist)
        assert "send_default_pii" not in options
