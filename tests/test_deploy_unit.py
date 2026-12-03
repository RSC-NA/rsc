"""deploy/rsc-bot.service. `/dev update` and its rollback only work under a unit with these settings."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from rsc import bootguard
from rsc.launch import EXIT_CONFIG

REPO = Path(__file__).resolve().parent.parent
UNIT = REPO / "deploy" / "rsc-bot.service"


def _settings(section: str) -> dict[str, list[str]]:
    """Every value of every key in one section. A key such as `Environment=` can be given more than once."""
    found: dict[str, list[str]] = {}
    current = None
    for raw in UNIT.read_text().splitlines():
        line = raw.strip()
        if line.startswith("["):
            current = line.strip("[]")
        elif line and not line.startswith("#") and current == section:
            key, _, value = line.partition("=")
            found.setdefault(key, []).append(value)
    return found


def _one(section: str, key: str) -> str:
    (value,) = _settings(section)[key]
    return value


class TestRestarts:
    def test_the_bot_is_started_again_after_any_exit_because_an_update_ends_with_code_0(self):
        assert _one("Service", "Restart") == "always"

    def test_the_exit_code_for_a_wrong_environment_is_the_one_code_that_is_not_retried(self):
        assert _one("Service", "RestartPreventExitStatus") == str(EXIT_CONFIG)

    def test_no_start_limit_can_leave_the_unit_failed_before_the_guards_third_start(self):
        assert _one("Unit", "StartLimitIntervalSec") == "0"
        assert float(_one("Service", "RestartSec")) >= 1

    def test_a_stop_also_ends_the_update_step_that_is_running(self):
        assert _settings("Service").get("KillMode", ["control-group"]) == ["control-group"]


class TestWhatTheBotIsGiven:
    def test_the_environments_own_interpreter_runs_the_bot_from_the_checkout_with_no_optimise_flag(self):
        command = _one("Service", "ExecStart").split()

        assert command[-3:] == [".venv/bin/python", "-m", "rsc"]
        assert "WorkingDirectory" in _settings("Service")

    def test_git_and_uv_are_on_the_path(self):
        (path,) = [word.removeprefix("PATH=") for word in _one("Service", "ExecStart").split() if word.startswith("PATH=")]

        assert path.split(":") == ["${HOME}/.local/bin", "/usr/local/bin", "/usr/bin", "/bin"]

    def test_the_state_directory_is_private_and_is_the_variable_the_guard_reads(self):
        assert _one("Service", "StateDirectory") == "rsc-bot"
        assert _one("Service", "StateDirectoryMode") == "0700"
        # systemd names the variable after the setting. The guard must read the same name.
        assert bootguard.STATE_VARIABLE == "STATE_DIRECTORY"

    def test_the_logs_go_to_the_private_folder_the_unit_owns(self):
        assert _one("Service", "LogsDirectoryMode") == "0700"
        assert f"LOG_DIR=/var/log/{_one('Service', 'LogsDirectory')}" in _settings("Service")["Environment"]

    def test_an_update_installs_without_the_dev_group(self):
        assert "UV_NO_DEV=1" in _settings("Service")["Environment"]

    def test_the_token_is_not_in_the_unit(self):
        assert not any("DISCORD_TOKEN" in value or "DATABASE_URL" in value for value in _settings("Service").get("Environment", []))
        assert "EnvironmentFile" not in _settings("Service")

    def test_it_starts_after_the_network_and_docker(self):
        assert {"network-online.target", "docker.service"} <= set(_one("Unit", "After").split())


class TestHardening:
    def test_nothing_makes_the_checkout_the_environment_or_uvs_cache_read_only(self):
        service = _settings("Service")

        assert not {"ProtectHome", "ReadOnlyPaths", "InaccessiblePaths", "TemporaryFileSystem", "DynamicUser"} & set(service)
        assert service.get("ProtectSystem", ["full"]) in (["full"], ["true"], ["yes"])


def test_systemd_accepts_the_unit_with_no_warning():
    """`systemd-analyze verify` exits 0 on an unknown key and only prints a warning, so the output is checked too."""
    if shutil.which("systemd-analyze") is None:
        if os.environ.get("CI"):
            pytest.fail("systemd-analyze is not installed on the CI runner")
        pytest.skip("systemd-analyze is not installed")

    result = subprocess.run(["systemd-analyze", "verify", str(UNIT)], capture_output=True, text=True, check=False)  # noqa: S607

    # Lines about other units on this machine are not this unit's problem.
    about_this_unit = [line for line in (result.stdout + result.stderr).splitlines() if UNIT.name in line]
    assert (result.returncode, about_this_unit) == (0, [])
