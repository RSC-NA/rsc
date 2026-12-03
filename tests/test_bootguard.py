"""The state directory, the pending-update record, and the guard that runs before the bot is imported."""

import dataclasses
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from rsc import bootguard
from rsc.bootguard import MAX_BOOT_ATTEMPTS, PENDING_UPDATE_FILE, CorruptStateError, PendingUpdate, UpdateState
from rsc.config import BotSettings

from .postgres import REPO
from .update_repos import REAL_GIT, Checkout

OLD = "a" * 40
NEW = "b" * 40


def _guard(checkout: Checkout) -> bool:
    return bootguard.guard_start(checkout.state, checkout.repo, lambda: checkout.tools)


class TestTheTestGuard:
    """The commands here only print a version, so a guard that failed to stop one would change nothing."""

    def test_a_test_that_points_git_at_the_project_fails(self):
        with pytest.raises(AssertionError, match="in the project root"):
            bootguard.run_command(["git", "--version"], cwd=REPO, timeout=5)

    def test_a_test_that_points_uv_at_the_project_fails(self):
        with pytest.raises(AssertionError, match="in the project root"):
            subprocess.run([shutil.which("uv") or "uv", "--version"], cwd=REPO, check=False)

    def test_git_with_no_working_directory_or_with_dash_c_is_caught_too(self, tmp_path):
        with pytest.raises(AssertionError, match="in the project root"):
            subprocess.run([REAL_GIT, "--version"], check=False)
        with pytest.raises(AssertionError, match="in the project root"):
            subprocess.run([REAL_GIT, "-C", str(REPO), "--version"], cwd=tmp_path, check=False)

    def test_git_in_a_throwaway_folder_runs(self, tmp_path):
        assert bootguard.run_command(["git", "init"], cwd=tmp_path, timeout=10).ok


class TestStateDirectory:
    def test_the_default_is_a_local_folder_that_git_ignores(self, tmp_path):
        assert bootguard.state_directory({}, tmp_path / ".env") == Path("state")
        # Anchored to the root. A bare `state/` would also hide the code in rsc/db/state/ from git and the linters.
        assert "/state/" in (REPO / ".gitignore").read_text().splitlines()
        assert "state/" not in (REPO / ".gitignore").read_text().splitlines()

    def test_the_variable_systemd_exports_wins_over_the_env_file(self, tmp_path):
        (tmp_path / ".env").write_text("STATE_DIRECTORY=/from/the/file\n")

        assert bootguard.state_directory({"STATE_DIRECTORY": "/var/lib/rsc-bot"}, tmp_path / ".env") == Path("/var/lib/rsc-bot")

    def test_systemd_lists_several_directories_and_the_first_is_used(self):
        assert bootguard.state_directory({"STATE_DIRECTORY": "/var/lib/rsc-bot:/var/lib/other"}, None) == Path("/var/lib/rsc-bot")

    def test_an_empty_value_counts_as_unset(self, tmp_path):
        assert bootguard.state_directory({"STATE_DIRECTORY": ""}, tmp_path / ".env") == Path("state")

    @pytest.mark.parametrize(
        "line",
        [
            "STATE_DIRECTORY=/srv/state",
            "STATE_DIRECTORY = /srv/state",
            'STATE_DIRECTORY="/srv/state"',
            "STATE_DIRECTORY='/srv/state'",
            "export STATE_DIRECTORY=/srv/state",
            "STATE_DIRECTORY=/srv/state # where the bot keeps its files",
            "# STATE_DIRECTORY=/commented/out\nSTATE_DIRECTORY=/srv/state",
            "STATE_DIRECTORY=/first\nSTATE_DIRECTORY=/srv/state",
            "OTHER=1",
            "STATE_DIRECTORY=",
        ],
    )
    def test_the_guard_reads_the_env_file_the_way_the_settings_do(self, tmp_path, monkeypatch, line):
        """The guard cannot import pydantic, so it parses `.env` itself. Both must name the same folder."""
        monkeypatch.delenv("STATE_DIRECTORY")
        env_file = tmp_path / ".env"
        env_file.write_text(f"DISCORD_TOKEN=x\nDATABASE_URL=postgresql://db.invalid/rsc\nOWNER_IDS=1\n{line}\n")
        by_pydantic = BotSettings(_env_file=str(env_file)).state_directory

        assert bootguard.state_directory({}, env_file) == by_pydantic

    def test_the_settings_take_the_folder_from_the_guard(self, tmp_path, monkeypatch):
        for name, value in {"DISCORD_TOKEN": "x", "DATABASE_URL": "postgresql://db.invalid/rsc", "OWNER_IDS": "1"}.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setenv("STATE_DIRECTORY", "/var/lib/rsc-bot:/var/lib/other")

        assert BotSettings.load(env_file=None).state_directory == Path("/var/lib/rsc-bot")


class TestPrivateFiles:
    def test_the_file_and_a_folder_it_creates_are_for_the_owner_only(self, tmp_path):
        path = tmp_path / "state" / "record.json"

        bootguard.write_private(path, "one")

        assert path.read_text() == "one"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

    def test_a_write_that_fails_leaves_the_old_file_whole_and_nothing_else(self, tmp_path, monkeypatch):
        path = tmp_path / "record.json"
        bootguard.write_private(path, "old")

        def fail(descriptor: int) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(os, "fsync", fail)
        with pytest.raises(OSError, match="No space left"):
            bootguard.write_private(path, "new and longer")

        assert path.read_text() == "old"
        assert [entry.name for entry in tmp_path.iterdir()] == ["record.json"]


def _record(**changes) -> PendingUpdate:
    base = PendingUpdate(
        channel_id=11,
        requested_by=1001,
        old_sha=OLD,
        new_sha=NEW,
        started_at=1_800_000_000.5,
        commits=3,
        dependencies_changed=True,
        schema_changed=False,
        compare_url="https://github.com/example/repo/compare/a...b",
    )
    return dataclasses.replace(base, **changes)


class TestPendingRecord:
    def test_it_reads_back_what_was_written(self, tmp_path):
        record = _record(state=UpdateState.ROLLED_BACK, boot_attempts=3, reason="It did not come up in 2 starts.", last_error="OSError: no")

        bootguard.write_pending(tmp_path, record)

        assert bootguard.read_pending(tmp_path) == record
        assert stat.S_IMODE((tmp_path / PENDING_UPDATE_FILE).stat().st_mode) == 0o600

    def test_no_file_is_no_update(self, tmp_path):
        assert bootguard.read_pending(tmp_path / "never-made") is None

    def test_a_key_from_another_build_is_ignored_and_a_missing_optional_one_is_defaulted(self, tmp_path):
        raw = json.loads(_record().to_json()) | {"added_by_a_newer_build": True}
        del raw["last_error"], raw["boot_attempts"]

        assert PendingUpdate.from_json(json.dumps(raw)) == _record()

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "not json",
            "[]",
            "7",
            json.dumps({"state": "restarting"}),
            json.dumps(json.loads(_record().to_json()) | {"state": "exploded"}),
            json.dumps(json.loads(_record().to_json()) | {"channel_id": "11"}),
            json.dumps(json.loads(_record().to_json()) | {"boot_attempts": True}),
            json.dumps(json.loads(_record().to_json()) | {"old_sha": "--hard"}),
            json.dumps(json.loads(_record().to_json()) | {"new_sha": "abc1234"}),
            json.dumps(json.loads(_record().to_json()) | {"reason": 5}),
        ],
    )
    def test_anything_else_is_corrupt(self, text):
        with pytest.raises(CorruptStateError):
            PendingUpdate.from_json(text)


class TestGuardStart:
    def test_with_no_record_it_does_nothing_at_all(self, checkout: Checkout):
        assert _guard(checkout) is False

        assert not checkout.state.exists()
        assert checkout.calls() == []

    def test_each_start_of_the_new_build_is_counted(self, checkout: Checkout):
        new = checkout.move_to({"rsc/new.py": "x = 1\n"})
        checkout.pending()

        assert _guard(checkout) is False
        assert _guard(checkout) is False

        recorded = checkout.recorded()
        assert recorded is not None
        assert (recorded.boot_attempts, recorded.state) == (2, UpdateState.RESTARTING)
        assert checkout.head() == new
        assert checkout.calls() == []

    def test_the_third_start_puts_the_old_commit_back_and_tells_the_process_to_exit(self, checkout: Checkout, capfd):
        old = checkout.head()
        checkout.move_to({"rsc/new.py": "x = 1\n", "uv.lock": "lock two\n"})
        checkout.pending()

        assert [_guard(checkout) for _ in range(MAX_BOOT_ATTEMPTS)] == [False, False, True]

        assert checkout.head() == old
        assert checkout.status() == ""
        assert not (checkout.repo / "rsc" / "new.py").exists()
        assert checkout.calls() == ["uv sync --locked"]
        recorded = checkout.recorded()
        assert recorded is not None
        assert (recorded.state, recorded.boot_attempts, recorded.reason) == (UpdateState.ROLLED_BACK, 3, "It did not come up in 2 starts.")
        assert f"was rolled back to {old[:7]}" in capfd.readouterr().err

    def test_the_start_after_a_rollback_runs_the_old_build_untouched(self, checkout: Checkout):
        checkout.move_to({"rsc/new.py": "x = 1\n"})
        checkout.pending(boot_attempts=2)
        assert _guard(checkout) is True
        before = checkout.recorded()

        assert _guard(checkout) is False

        assert checkout.recorded() == before
        assert checkout.calls() == ["uv sync --locked"]

    def test_a_checkout_someone_moved_by_hand_is_left_alone_and_the_record_is_dropped(self, checkout: Checkout, capfd):
        checkout.move_to({"rsc/new.py": "x = 1\n"})
        checkout.pending(boot_attempts=2)
        elsewhere = checkout.move_to({"rsc/newer.py": "y = 2\n"})

        assert _guard(checkout) is False

        assert checkout.head() == elsewhere
        assert checkout.recorded() is None
        assert checkout.calls() == []
        assert "neither side of the update" in capfd.readouterr().err

    def test_a_bot_that_died_while_applying_an_update_is_put_back_on_its_next_start(self, checkout: Checkout):
        old = checkout.head()
        checkout.move_to({"rsc/new.py": "x = 1\n"})
        checkout.pending(state=UpdateState.APPLYING)

        assert _guard(checkout) is True

        assert checkout.head() == old
        recorded = checkout.recorded()
        assert recorded is not None
        assert (recorded.state, recorded.reason) == (UpdateState.ROLLED_BACK, "The bot stopped while the update was being applied.")

    def test_a_bot_that_died_before_the_merge_still_has_its_environment_put_back(self, checkout: Checkout):
        old = checkout.head()
        checkout.pending(state=UpdateState.APPLYING, old_sha=old, new_sha=NEW)

        assert _guard(checkout) is True

        assert checkout.head() == old
        assert checkout.calls() == ["uv sync --locked"]
        recorded = checkout.recorded()
        assert recorded is not None and recorded.state is UpdateState.ROLLED_BACK

    def test_a_rollback_that_cannot_finish_is_tried_again_on_every_start_until_it_does(self, checkout: Checkout, capfd):
        old = checkout.head()
        checkout.move_to({"rsc/new.py": "x = 1\n"})
        checkout.pending(boot_attempts=2)
        checkout.fail("uv", "error: failed to download a wheel")

        assert _guard(checkout) is True
        assert _guard(checkout) is True

        stuck = checkout.recorded()
        assert stuck is not None
        assert (stuck.state, stuck.reason) == (UpdateState.ROLLING_BACK, "It did not come up in 2 starts.")
        assert checkout.head() == old
        assert "failed to download a wheel" in capfd.readouterr().err

        checkout.mend("uv")
        assert _guard(checkout) is True

        done = checkout.recorded()
        assert done is not None
        assert (done.state, done.reason) == (UpdateState.ROLLED_BACK, "It did not come up in 2 starts.")
        assert _guard(checkout) is False

    @pytest.mark.parametrize("text", ["{ half a record", json.dumps({"state": "restarting", "old_sha": "--hard"}), "\x00\xff"])
    def test_a_file_that_cannot_be_read_never_stops_a_start(self, checkout: Checkout, capfd, text):
        new = checkout.move_to({"rsc/new.py": "x = 1\n"})
        checkout.state.mkdir()
        (checkout.state / PENDING_UPDATE_FILE).write_bytes(text.encode("latin-1"))

        assert [_guard(checkout) for _ in range(4)] == [False] * 4

        assert checkout.head() == new
        assert checkout.calls() == []
        assert "cannot be read" in capfd.readouterr().err

    def test_a_missing_program_keeps_the_record_and_asks_for_another_start(self, checkout: Checkout, capfd):
        new = checkout.move_to({"rsc/new.py": "x = 1\n"})
        checkout.pending(boot_attempts=2)

        def find() -> bootguard.Tools:
            raise bootguard.MissingToolsError(["uv"])

        assert bootguard.guard_start(checkout.state, checkout.repo, find) is True

        assert checkout.head() == new
        assert checkout.recorded() is not None
        assert "uv not found on PATH" in capfd.readouterr().err


class TestFailedStart:
    def test_a_start_that_cannot_be_retried_puts_the_old_commit_back_at_once(self, checkout: Checkout):
        old = checkout.head()
        checkout.move_to({"rsc/new.py": "x = 1\n"})
        checkout.pending(boot_attempts=1)

        rolled_back = bootguard.roll_back_failed_start(checkout.state, checkout.repo, "The RSC cog failed to load.", lambda: checkout.tools)

        assert rolled_back is True
        assert checkout.head() == old
        assert checkout.status() == ""
        recorded = checkout.recorded()
        assert recorded is not None
        assert (recorded.state, recorded.reason, recorded.boot_attempts) == (UpdateState.ROLLED_BACK, "The RSC cog failed to load.", 1)

    @pytest.mark.parametrize("state", [None, UpdateState.ROLLED_BACK, UpdateState.APPLYING])
    def test_a_failed_start_that_no_update_is_waiting_on_changes_nothing(self, checkout: Checkout, state):
        new = checkout.move_to({"rsc/new.py": "x = 1\n"})
        if state is not None:
            checkout.pending(state=state)
        before = checkout.recorded()

        assert bootguard.roll_back_failed_start(checkout.state, checkout.repo, "Broken.", lambda: checkout.tools) is False

        assert checkout.head() == new
        assert checkout.recorded() == before
        assert checkout.calls() == []

    def test_the_error_that_stopped_a_start_is_kept_for_the_report(self, checkout: Checkout):
        checkout.move_to({"rsc/new.py": "x = 1\n"})
        checkout.pending(boot_attempts=1)

        bootguard.record_failed_start(checkout.state, "OSError: connection refused " + "x" * 500)

        recorded = checkout.recorded()
        assert recorded is not None and recorded.last_error is not None
        assert recorded.last_error.startswith("OSError: connection refused")
        assert len(recorded.last_error) == 300
        assert recorded.state is UpdateState.RESTARTING

    def test_an_error_with_no_update_waiting_writes_nothing(self, checkout: Checkout):
        bootguard.record_failed_start(checkout.state, "OSError: connection refused")

        assert not checkout.state.exists()


class TestCommands:
    def test_the_token_and_the_database_url_are_kept_from_a_subprocess(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DISCORD_TOKEN", "a-token")
        monkeypatch.setenv("DATABASE_URL", "postgresql://bot:hunter2@db.invalid/rsc")
        monkeypatch.setenv("KEPT_FOR_THE_TOOL", "yes")

        result = bootguard.run_command(["/usr/bin/env"], cwd=tmp_path, timeout=10)

        assert result.ok
        environment = dict(line.split("=", 1) for line in result.output.splitlines() if "=" in line)
        assert "DISCORD_TOKEN" not in environment
        assert "DATABASE_URL" not in environment
        assert "a-token" not in result.output and "hunter2" not in result.output
        assert environment["KEPT_FOR_THE_TOOL"] == "yes"
        assert environment["GIT_TERMINAL_PROMPT"] == "0"

    def test_a_program_that_runs_too_long_is_stopped_with_everything_it_started(self, tmp_path):
        marker = tmp_path / "survived"
        script = f"(sleep 1; touch {marker}) & echo started; sleep 30"

        result = bootguard.run_command(["/bin/sh", "-c", script], cwd=tmp_path, timeout=0.3)

        assert result.returncode is None
        assert result.output == "started\nStopped after 0.3 s without finishing."
        subprocess.run(["/bin/sleep", "1.2"], check=True)
        assert not marker.exists()

    def test_a_program_that_is_not_there_is_a_failed_result_not_an_exception(self, tmp_path):
        result = bootguard.run_command([str(tmp_path / "no-such-program")], cwd=tmp_path, timeout=5)

        assert result.returncode is None
        assert "could not be started" in result.output

    def test_no_shell_reads_the_arguments(self, tmp_path):
        result = bootguard.run_command(["/bin/echo", "$HOME; touch pwned"], cwd=tmp_path, timeout=5)

        assert result.output == "$HOME; touch pwned\n"
        assert not (tmp_path / "pwned").exists()

    def test_finding_the_programs_names_each_missing_one(self, tmp_path, monkeypatch):
        (tmp_path / "git").write_text("#!/bin/sh\n")
        (tmp_path / "git").chmod(0o755)
        monkeypatch.setenv("PATH", str(tmp_path))

        with pytest.raises(bootguard.MissingToolsError) as caught:
            bootguard.find_tools()

        assert caught.value.names == ("uv",)

    def test_the_programs_are_found_on_the_path_and_the_interpreter_is_this_one(self, checkout: Checkout, monkeypatch):
        monkeypatch.setenv("PATH", str(checkout.bin))

        assert bootguard.find_tools() == bootguard.Tools(git=str(checkout.bin / "git"), uv=str(checkout.bin / "uv"), python=sys.executable)
