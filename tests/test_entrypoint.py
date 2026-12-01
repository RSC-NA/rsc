"""`python -m rsc`, run as the operator and CI run it."""

import asyncio
import io
import logging
import os
import signal
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import discord
import pytest
import sentry_sdk
from pydantic import SecretStr
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport
from sqlalchemy.engine import URL

import rsc.launch
import rsc.tree
from rsc import command_limits
from rsc.__main__ import main
from rsc.bootguard import UpdateState
from rsc.bot import RSCBot
from rsc.config import BotSettings
from rsc.launch import Stopped, serve
from rsc.sentry import init_sentry

from .update_repos import Checkout

REPO = Path(__file__).resolve().parent.parent
BOT_VARIABLES = (
    "DISCORD_TOKEN",
    "DATABASE_URL",
    "OWNER_IDS",
    "LOG_DIR",
    "LOG_LEVEL",
    "WEB_HOST",
    "WEB_PORT",
    "SENTRY_DSN",
    "STATE_DIRECTORY",
)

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

    def test_check_fails_and_names_a_command_discord_would_refuse(self, monkeypatch, capsys):
        """`/admin` is by far the largest command, so a lower limit puts it over."""
        monkeypatch.setattr(command_limits, "MAX_COMMAND_SIZE", 5000)

        assert main(["--check"]) == 1

        captured = capsys.readouterr()
        (problem,) = captured.err.splitlines()
        assert problem.startswith("Discord would refuse the command list. /admin is ")
        assert problem.endswith("characters, over Discord's 5000")
        assert "Preflight passed" not in captured.out


class TestImportWeight:
    def test_the_migration_environment_does_not_import_discord(self, tmp_path):
        """Alembic imports `rsc.db.tables`. It took 2.5 s while the package root pulled in the whole bot."""
        code = "import rsc.db.tables, sys; sys.exit('discord' in sys.modules)"

        result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=_clean_env(), capture_output=True, text=True, check=False)

        assert result.returncode == 0, result.stderr

    def test_the_update_guard_runs_before_anything_outside_the_standard_library_is_imported(self, tmp_path):
        """A build whose dependencies cannot be imported must still be counted and rolled back."""
        code = (
            "import sys, rsc.__main__, rsc.bootguard\n"
            "print(sorted({name.split('.')[0] for name, module in sys.modules.items()\n"
            "    if 'site-packages' in (getattr(module, '__file__', None) or '')}))\n"
        )

        result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=_clean_env(), capture_output=True, text=True, check=False)

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "[]"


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
            stopped = await serve(RSCBot(settings), connect)
        return stopped.code, [record for record in caplog.records if record.name == "rsc.main"]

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

        assert (await serve(RSCBot(settings), connect)).code == 0
        assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []


async def _run_offline_bot(*args: str, cwd: Path, stop_after: str, **env: str) -> tuple[int | None, str]:
    """Start tests/offline_bot.py, wait for a line containing `stop_after`, send SIGTERM, and return the exit code and the output.

    A process that exits by itself is returned as it ended.
    """
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(REPO / "tests" / "offline_bot.py"),
        *args,
        cwd=cwd,
        env=_clean_env(**env),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    assert process.stdout is not None
    output = ""
    try:
        while stop_after not in output:
            line = await asyncio.wait_for(process.stdout.readline(), timeout=30)
            if not line:
                break
            output += line.decode()
        if process.returncode is None and stop_after in output:
            process.send_signal(signal.SIGTERM)
        rest, _ = await asyncio.wait_for(process.communicate(), timeout=20)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    return process.returncode, output + rest.decode()


class TestUpdateAcrossARestart:
    """The process that starts after `/dev update`, run for real with no Discord connection."""

    def _env(self, checkout: Checkout) -> dict[str, str]:
        return {"STATE_DIRECTORY": str(checkout.state), "PATH": f"{checkout.bin}{os.pathsep}{os.environ['PATH']}"}

    async def test_the_start_after_an_update_is_counted_and_reports_once_ready(self, checkout: Checkout, migrated_url: URL, tmp_path):
        dsn = migrated_url.set(drivername="postgresql").render_as_string(hide_password=False)
        new = checkout.move_to({"rsc/feature.py": "x = 1\n"})
        pending = checkout.pending(commits=4, dependencies_changed=True)

        code, output = await _run_offline_bot(
            dsn, str(tmp_path / "logs"), str(checkout.repo), cwd=tmp_path, stop_after="REPORTED", **self._env(checkout)
        )

        assert "READY cog_loaded=True" in output
        assert "POSTED https://discord.com/api/v10/channels/11/messages" in output
        assert f"<@1001> Updated `{pending.old_sha[:7]}..{new[:7]}`, 4 commits. The restart took " in output
        assert "Dependencies changed and were installed. No migration ran." in output
        assert code == 0
        assert checkout.recorded() is None
        assert checkout.head() == new

    async def test_the_third_start_restores_the_old_commit_and_exits_before_the_bot_is_built(self, checkout: Checkout, tmp_path):
        old = checkout.head()
        checkout.move_to({"rsc/feature.py": "x = 1\n"})
        checkout.pending(boot_attempts=2)

        code, output = await _run_offline_bot(
            "postgresql://never.invalid/used",
            str(tmp_path / "logs"),
            str(checkout.repo),
            cwd=tmp_path,
            stop_after="READY",
            **self._env(checkout),
        )

        assert code == 1
        assert f"rsc update guard: The update to {checkout.recorded_or_fail().new_sha[:7]} was rolled back to {old[:7]}." in output
        assert "READY" not in output
        assert not (tmp_path / "logs").exists()
        assert checkout.head() == old
        assert checkout.status() == ""
        assert checkout.recorded_or_fail().state is UpdateState.ROLLED_BACK


class TestGuardInMain:
    """`main()` with an update waiting on the start. The checkout is a throwaway one, passed in."""

    @pytest.fixture
    def start(self, checkout: Checkout, monkeypatch, tmp_path):
        """Call `main()` as the process does: programs from PATH, the state directory from the environment, no `.env`."""
        for name in BOT_VARIABLES:
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("PATH", f"{checkout.bin}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("STATE_DIRECTORY", str(checkout.state))
        monkeypatch.chdir(tmp_path)
        return lambda *argv: main(argv, checkout=checkout.repo)

    def _valid_settings(self, monkeypatch, tmp_path) -> None:
        for name, value in {"DISCORD_TOKEN": "the-token", "DATABASE_URL": "postgresql://offline.invalid/rsc", "OWNER_IDS": "1"}.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
        # The bot itself is replaced in these tests, so the process-wide logging and Sentry setup is left out too.
        monkeypatch.setattr(rsc.launch, "configure_logging", MagicMock())
        monkeypatch.setattr(rsc.launch, "init_sentry", MagicMock())

    def _stops_with(self, monkeypatch, stopped: Stopped) -> None:
        async def _run(*args, **kwargs) -> Stopped:
            return stopped

        monkeypatch.setattr(rsc.launch, "_run", _run)

    def test_the_third_start_rolls_back_and_exits_without_running_the_bot(self, start, checkout: Checkout, monkeypatch):
        old = checkout.head()
        checkout.move_to({"rsc/feature.py": "x = 1\n"})
        checkout.pending(boot_attempts=2)
        monkeypatch.setattr(rsc.launch, "run", MagicMock(side_effect=AssertionError("the bot was started")))

        assert start() == 1

        assert checkout.head() == old
        assert checkout.recorded_or_fail().state is UpdateState.ROLLED_BACK

    def test_the_preflight_never_counts_as_a_start(self, start, checkout: Checkout):
        checkout.move_to({"rsc/feature.py": "x = 1\n"})
        before = checkout.pending(boot_attempts=2)

        assert start("--check") == 0

        assert checkout.recorded() == before

    def test_settings_the_new_build_cannot_start_with_roll_it_back_at_once_and_ask_for_a_restart(self, start, checkout: Checkout, capsys):
        """Exit code 2 tells the service manager not to retry. With an update waiting, the old build is what should start."""
        old = checkout.head()
        checkout.move_to({"rsc/feature.py": "x = 1\n"})
        checkout.pending()

        assert start() == 1

        assert checkout.head() == old
        recorded = checkout.recorded_or_fail()
        assert (recorded.state, recorded.boot_attempts) == (UpdateState.ROLLED_BACK, 1)
        assert recorded.reason is not None and recorded.reason.startswith(
            "Cannot start the bot. DISCORD_TOKEN, DATABASE_URL and OWNER_IDS are not set."
        )
        assert "Cannot start the bot." in capsys.readouterr().err

    def test_missing_settings_with_no_update_waiting_still_exit_with_the_do_not_retry_code(self, start, checkout: Checkout):
        head = checkout.move_to({"rsc/feature.py": "x = 1\n"})

        assert start() == 2

        assert checkout.head() == head
        assert checkout.calls() == []

    def test_a_login_discord_refuses_rolls_the_update_back_at_once(self, start, checkout: Checkout, monkeypatch, tmp_path):
        old = checkout.head()
        checkout.move_to({"rsc/feature.py": "x = 1\n"})
        checkout.pending()
        self._valid_settings(monkeypatch, tmp_path)
        self._stops_with(monkeypatch, Stopped(2, "Cannot start the bot. Discord refused the privileged intents."))

        assert start() == 1

        assert checkout.head() == old
        assert checkout.recorded_or_fail().reason == "Cannot start the bot. Discord refused the privileged intents."

    def test_a_crash_is_kept_for_the_report_and_the_new_build_gets_another_start(self, start, checkout: Checkout, monkeypatch, tmp_path):
        new = checkout.move_to({"rsc/feature.py": "x = 1\n"})
        checkout.pending()
        self._valid_settings(monkeypatch, tmp_path)
        self._stops_with(monkeypatch, Stopped(1, "OSError: the database refused the connection"))

        assert start() == 1

        assert checkout.head() == new
        recorded = checkout.recorded_or_fail()
        assert (recorded.state, recorded.boot_attempts) == (UpdateState.RESTARTING, 1)
        assert recorded.last_error == "OSError: the database refused the connection"

    def test_a_build_that_cannot_even_be_imported_is_counted_and_its_error_kept(self, start, checkout: Checkout, monkeypatch):
        checkout.move_to({"rsc/feature.py": "x = 1\n"})
        checkout.pending()
        # Python raises ImportError for a module whose entry is None, which is what a broken import in the new build does.
        monkeypatch.setitem(sys.modules, "rsc.launch", None)

        with pytest.raises(ImportError):
            start()

        recorded = checkout.recorded_or_fail()
        assert recorded.boot_attempts == 1
        assert recorded.last_error == "ModuleNotFoundError: import of rsc.launch halted; None in sys.modules"

    def test_a_clean_stop_leaves_the_record_as_it_was_counted(self, start, checkout: Checkout, monkeypatch, tmp_path):
        checkout.move_to({"rsc/feature.py": "x = 1\n"})
        checkout.pending()
        self._valid_settings(monkeypatch, tmp_path)
        self._stops_with(monkeypatch, Stopped(0))

        assert start() == 0

        recorded = checkout.recorded_or_fail()
        assert (recorded.state, recorded.boot_attempts, recorded.last_error) == (UpdateState.RESTARTING, 1, None)


class TestDebugFlag:
    """`--debug`, with the real logging setup and a bot that logs one DEBUG line and stops."""

    @pytest.fixture
    def start(self, monkeypatch, tmp_path, clean_logging):
        """Call `main()` with `LOG_LEVEL=WARNING`. Returns the call, and the `sync` each start gave the bot."""
        settings = {
            "DISCORD_TOKEN": "the-token",
            "DATABASE_URL": "postgresql://offline.invalid/rsc",
            "OWNER_IDS": "1",
            "LOG_LEVEL": "WARNING",
            "LOG_DIR": str(tmp_path / "logs"),
            "STATE_DIRECTORY": str(tmp_path / "state"),
        }
        for name in BOT_VARIABLES:
            monkeypatch.delenv(name, raising=False)
        for name, value in settings.items():
            monkeypatch.setenv(name, value)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(sys, "stdout", io.StringIO())
        monkeypatch.setattr(rsc.launch, "init_sentry", MagicMock())
        synced: list[bool] = []

        async def _run(settings, log_files, *, sync: bool, checkout: Path) -> Stopped:
            synced.append(sync)
            logging.getLogger("rsc.core").debug("a detail only DEBUG shows")
            logging.getLogger("rsc.llm").debug("Original Question: private text")
            log_files.main.flush()
            return Stopped(0)

        monkeypatch.setattr(rsc.launch, "_run", _run)
        return (lambda *argv: main(argv, checkout=tmp_path)), synced

    def _log(self, tmp_path) -> str:
        return (tmp_path / "logs" / "rsc.log").read_text(encoding="utf-8")

    def test_debug_logs_at_debug_whatever_log_level_says(self, start, tmp_path):
        run, _ = start

        assert run("--debug") == 0

        assert "[DEBUG] rsc.core: a detail only DEBUG shows" in self._log(tmp_path)

    def test_without_debug_the_level_is_the_one_log_level_names(self, start, tmp_path):
        run, _ = start

        assert run() == 0

        assert "a detail only DEBUG shows" not in self._log(tmp_path)

    def test_debug_writes_the_llm_payloads_to_their_own_file(self, start, tmp_path):
        run, _ = start

        assert run("--debug") == 0

        assert "[DEBUG] rsc.llm: Original Question: private text" in (tmp_path / "logs" / "llm-debug.log").read_text(encoding="utf-8")
        assert "private text" not in self._log(tmp_path)

    def test_a_debug_log_level_writes_the_llm_payloads_without_the_flag(self, start, tmp_path, monkeypatch):
        run, _ = start
        monkeypatch.setenv("LOG_LEVEL", "DEBUG")

        assert run() == 0

        assert "[DEBUG] rsc.llm: Original Question: private text" in (tmp_path / "logs" / "llm-debug.log").read_text(encoding="utf-8")
        assert "private text" not in self._log(tmp_path)

    @pytest.mark.parametrize("level", ["INFO", "WARNING"])
    def test_without_debug_no_llm_payload_file_is_created(self, start, tmp_path, monkeypatch, level):
        run, _ = start
        monkeypatch.setenv("LOG_LEVEL", level)

        assert run() == 0

        assert [path.name for path in (tmp_path / "logs").iterdir()] == ["rsc.log"]

    def test_debug_can_be_combined_with_sync(self, start, tmp_path):
        run, synced = start

        assert run("--debug", "--sync") == 0

        assert synced == [True]
        assert "[DEBUG] rsc.core: a detail only DEBUG shows" in self._log(tmp_path)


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

    def test_an_llm_debug_record_is_never_sent_to_sentry(self, monkeypatch, clean_logging):
        sent: list[Envelope] = []

        class Kept(Transport):
            def capture_envelope(self, envelope: Envelope) -> None:
                sent.append(envelope)

        start = sentry_sdk.init
        # The real SDK with only the integrations the bot names, so it patches nothing else in the test process.
        monkeypatch.setattr("rsc.sentry.sentry_sdk.init", lambda **options: start(**options, transport=Kept(), default_integrations=False))
        logging.getLogger("rsc").setLevel(logging.DEBUG)
        try:
            with sentry_sdk.isolation_scope():
                assert init_sentry(self._settings(sentry_dsn="https://public@sentry.invalid/1", sentry_release="abc123")) is True
                logging.getLogger("rsc.llm").debug("Original Question: private text")
                logging.getLogger("rsc.llm.usage").info("guild=1 tokens=20")
                logging.getLogger("rsc.core").error("the lookup failed")
                sentry_sdk.flush()
        finally:
            sentry_sdk.get_global_scope().set_client(None)

        (event,) = [event for envelope in sent if (event := envelope.get_event()) is not None]
        assert "the lookup failed" in str(event.get("logentry"))
        assert "guild=1 tokens=20" in str(event.get("breadcrumbs"))
        assert "private text" not in str(event)
