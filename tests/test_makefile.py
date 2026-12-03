"""The Makefile at the root, and scripts/update_by_hand.sh behind `make update` and `make update-by-hand`.

Nothing here touches systemd, Docker, sudo or a database. `make -n` prints recipes without running
them, and the update runs in a throwaway clone with stand-ins for sudo, systemctl, uv, python and alembic.
"""

import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
MAKEFILE = REPO / "Makefile"
UPDATE_SCRIPT = REPO / "scripts" / "update_by_hand.sh"
UNIT_NAME = "rsc-bot"
COMPLETION = Path("/usr/share/bash-completion/completions/make")

PASSWORD = "made-up-password-4f1c"
TOKEN = "made.up.discord-token-9e2b"
ENV_FILE = f"""\
DISCORD_TOKEN={TOKEN}
POSTGRES_PASSWORD={PASSWORD}
DATABASE_URL=postgresql://rsc:{PASSWORD}@127.0.0.1:5432/rsc
OWNER_IDS=1
"""
SECRETS = (PASSWORD, TOKEN)

# Commands that destroy the database, its volume, a commit or a backup.
FORBIDDEN = {
    "compose down with volumes": re.compile(r"\bdown\b.*(\s-v\b|--volumes)"),
    "dropdb": re.compile(r"\bdropdb\b|DROP\s+DATABASE", re.IGNORECASE),
    "volume removal": re.compile(r"\bvolume\s+(rm|prune)\b|\bsystem\s+prune\b"),
    "git reset --hard": re.compile(r"\breset\s+--hard\b"),
    "file removal": re.compile(r"(^|[\s;&|(])\\?rm\s"),
}

pytestmark = [
    pytest.mark.timeout(60),
    pytest.mark.skipif(shutil.which("make") is None and not os.environ.get("CI"), reason="make is not installed"),
]

RULE = re.compile(r"^([A-Za-z0-9][\w.-]*)\s*:(?!=)(.*)$")


def _rules() -> dict[str, str]:
    """Each target the Makefile defines, with the help text after `## ` (empty when there is none)."""
    found = {}
    for line in MAKEFILE.read_text().splitlines():
        if match := RULE.match(line):
            _, _, help_text = match[2].partition("## ")
            found[match[1]] = help_text.strip()
    return found


def _without_make_variables(env: dict[str, str] | os._Environ[str]) -> dict[str, str]:
    """`env` without the variables a make that runs pytest would pass on to the make under test."""
    return {name: value for name, value in env.items() if name not in {"MAKEFLAGS", "MFLAGS", "MAKELEVEL"}}


def _make(folder: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """make in `folder`, in the environment `env` or this one."""
    return subprocess.run(
        ["make", *args],  # noqa: S607
        cwd=folder,
        capture_output=True,
        text=True,
        check=False,
        env=_without_make_variables(env or os.environ),
    )


class TestHelp:
    def test_every_target_has_a_help_line(self):
        rules = _rules()

        assert len(rules) > 20
        assert [name for name, text in rules.items() if not text] == []

    def test_make_with_no_target_lists_every_target_with_its_help_under_a_group(self):
        result = _make(REPO)

        assert result.returncode == 0, result.stderr
        listed = dict(re.findall(r"^  (\S+)\s+(.+)$", result.stdout, re.MULTILINE))
        assert listed == _rules()
        groups = [line for line in result.stdout.splitlines() if line and not line.startswith(" ")]
        assert groups == ["The bot on the production host", "The database", "Development"]

    def test_every_target_is_phony_so_a_file_of_that_name_cannot_stop_it(self):
        phony = re.search(r"^\.PHONY:((?:.*\\\n)*.*)$", MAKEFILE.read_text(), re.MULTILINE)

        assert phony is not None
        assert set(phony[1].replace("\\\n", " ").split()) == set(_rules())


def test_the_operations_page_describes_every_target():
    page = (REPO / "docs" / "operations.md").read_text()
    section = page.partition("## Commands with `make`")[2].partition("\n## ")[0]
    first_cells = re.findall(r"^\| ([^|]+) \|", section, re.MULTILINE)

    described = {name for cell in first_cells for name in re.findall(r"`([a-z-]+)`", cell)}

    assert described == set(_rules()) - {"help"}


@pytest.mark.skipif(not COMPLETION.exists(), reason="bash-completion is not installed")
def test_bash_completion_offers_every_target_and_nothing_else():
    # bash-completion 2.12 renamed _make to _comp_cmd_make, so the function is read from `complete -p`.
    script = f"""
        . /usr/share/bash-completion/bash_completion
        . {COMPLETION}
        completer=$(complete -p make | sed -E 's/.* -F ([^ ]+) .*/\\1/')
        COMP_WORDS=(make ""); COMP_CWORD=1; COMP_LINE="make "; COMP_POINT=5; COMP_TYPE=9
        "$completer" make "" make
        printf '%s\\n' "${{COMPREPLY[@]}}"
    """
    result = subprocess.run(["bash", "-c", script], cwd=REPO, capture_output=True, text=True, check=False)  # noqa: S607

    assert sorted(result.stdout.split()) == sorted(_rules()), result.stderr


def test_no_target_runs_a_command_that_destroys_data():
    """Every recipe as make would run it, plus the update script it calls."""
    printed = _make(REPO, "-n", *_rules())
    assert printed.returncode == 0, printed.stderr
    texts = {"make -n": printed.stdout, UPDATE_SCRIPT.name: UPDATE_SCRIPT.read_text()}

    found = [
        (name, source)
        for source, text in texts.items()
        for name, pattern in FORBIDDEN.items()
        for line in text.splitlines()
        if pattern.search(line)
    ]

    assert found == []


def test_the_database_is_stopped_and_never_taken_down():
    assert _make(REPO, "-n", "db-down").stdout.strip() == "docker compose stop db"


def test_the_defaults_name_the_unit_and_the_folders_it_gives_the_bot():
    unit = (REPO / "deploy" / "rsc-bot.service").read_text()
    makefile = MAKEFILE.read_text()

    def setting(pattern: str, text: str) -> str:
        found = re.search(pattern, text, re.MULTILINE)
        assert found is not None, pattern
        return found[1]

    assert setting(r"^SERVICE \?= (\S+)\.service$", makefile) == UNIT_NAME
    assert setting(r"^STATE_DIR \?= /var/lib/(\S+)$", makefile) == setting(r"^StateDirectory=(\S+)$", unit)
    assert setting(r"wildcard /var/log/(\S+?)\)", makefile) == setting(r"^LogsDirectory=(\S+)$", unit)


def test_a_makefile_run_from_another_folder_refuses(tmp_path):
    result = _make(tmp_path, "-f", str(MAKEFILE), "db-down")

    assert result.returncode != 0
    assert f"make -C {REPO}" in result.stderr


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


class Host:
    """A clone of a throwaway origin that holds the Makefile, with every outside program replaced by a stand-in.

    Each stand-in appends what it was asked to do to `calls`. `systemctl` keeps whether the unit runs
    in a file. `python -m rsc --check` fails while `check-fails` exists. The bot itself exits with the
    code in `bot-exit` (0 when there is none), or waits while `bot-waits` exists. `pgrep` finds a
    bot while `other-bot` exists.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.origin = root / "origin.git"
        self.checkout = root / "rsc"
        self.state = root / "state"
        self.calls = root / "calls.log"
        self.flags = root / "flags"
        self.flags.mkdir()
        bin_dir = root / "bin"
        log = f'echo "$(basename "$0") $*" >> {self.calls}'
        _write(bin_dir / "sudo", '#!/bin/sh\nexec "$@"\n')
        _write(
            bin_dir / "systemctl",
            f"#!/bin/sh\ncase $1 in\n  is-active) test -e {self.flags}/active ;;\n"
            f"  start) {log}; touch {self.flags}/active ;;\n  stop) {log}; rm -f {self.flags}/active ;;\nesac\n",
        )
        _write(bin_dir / "uv", f'#!/bin/sh\necho "uv $* UV_NO_DEV=$UV_NO_DEV" >> {self.calls}\n')
        _write(bin_dir / "compose", f"#!/bin/sh\n{log}\n")
        _write(bin_dir / "pgrep", f"#!/bin/sh\ntest -e {self.flags}/other-bot\n")
        self.env = os.environ | {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "STATE_DIR": str(self.state),
            "COMPOSE": "compose",
        }
        self.git(root, "init", "--quiet", "--bare", "--initial-branch=master", str(self.origin))
        self.git(root, "clone", "--quiet", str(self.origin), str(self.checkout))
        shutil.copy(MAKEFILE, self.checkout / "Makefile")
        (self.checkout / "scripts").mkdir()
        shutil.copy(UPDATE_SCRIPT, self.checkout / "scripts" / UPDATE_SCRIPT.name)
        (self.checkout / ".gitignore").write_text(".env\n.venv/\n")
        self.commit("The first commit")
        self.git(self.checkout, "push", "--quiet", "origin", "master")
        (self.checkout / ".env").write_text(ENV_FILE)
        _write(
            self.checkout / ".venv" / "bin" / "python",
            f'#!/bin/sh\n{log}\nif [ "$*" = "-m rsc --check" ]; then test ! -e {self.flags}/check-fails; exit; fi\n'
            f"test -e {self.flags}/bot-waits && exec sleep 30\nexit $(cat {self.flags}/bot-exit 2>/dev/null || echo 0)\n",
        )
        _write(
            self.checkout / ".venv" / "bin" / "alembic",
            f'#!/bin/sh\nurl=missing\n[ "$DATABASE_URL" = "postgresql://rsc:{PASSWORD}@127.0.0.1:5432/rsc" ] && url=from-env-file\n'
            f'echo "alembic $* url=$url" >> {self.calls}\n',
        )

    def git(self, folder: Path, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True, check=True, env=self.env).stdout.strip()  # noqa: S607

    def commit(self, subject: str, file: str = "notes.txt") -> None:
        path = self.checkout / file
        path.write_text(f"{path.read_text() if path.exists() else ''}{subject}\n")
        self.git(self.checkout, "add", "-A")
        self.git(self.checkout, "commit", "--quiet", "-m", subject)

    def push_from_elsewhere(self, subject: str, file: str = "notes.txt") -> str:
        """A commit on origin that the checkout does not have yet."""
        other = self.root / "other"
        if not other.exists():
            self.git(self.root, "clone", "--quiet", str(self.origin), str(other))
        self.git(other, "pull", "--quiet")
        path = other / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{path.read_text() if path.exists() else ''}{subject}\n")
        self.git(other, "add", "-A")
        self.git(other, "commit", "--quiet", "-m", subject)
        self.git(other, "push", "--quiet", "origin", "master")
        return self.git(other, "rev-parse", "HEAD")

    def head(self) -> str:
        return self.git(self.checkout, "rev-parse", "HEAD")

    def running(self) -> None:
        (self.flags / "active").touch()

    def make(self, *args: str) -> subprocess.CompletedProcess[str]:
        result = _make(self.checkout, *args, env=self.env)
        for secret in SECRETS:
            assert secret not in result.stdout + result.stderr
        return result

    def called(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


class TestUpdateByHand:
    def test_it_stops_the_bot_fast_forwards_installs_checks_migrates_and_starts_it(self, host):
        host.running()
        new = host.push_from_elsewhere("A fix")

        result = host.make("update-by-hand")

        assert result.returncode == 0, result.stderr
        assert host.head() == new
        assert host.called() == [
            "systemctl stop rsc-bot.service",
            "uv sync --locked UV_NO_DEV=1",
            "python -m rsc --check",
            "alembic upgrade head url=from-env-file",
            "systemctl start rsc-bot.service",
        ]

    def test_a_running_bot_on_the_newest_commit_is_left_alone(self, host):
        host.running()

        result = host.make("update-by-hand")

        assert result.returncode == 0, result.stderr
        assert "Already up to date." in result.stdout
        assert host.called() == []

    def test_a_failed_check_leaves_the_bot_stopped_and_a_second_run_finishes_the_job(self, host):
        host.running()
        new = host.push_from_elsewhere("A broken build")
        (host.flags / "check-fails").touch()

        failed = host.make("update-by-hand")

        assert failed.returncode != 0
        assert "The update failed at python -m rsc --check" in failed.stderr
        assert host.called()[-1] == "python -m rsc --check"
        assert "systemctl start rsc-bot.service" not in host.called()

        (host.flags / "check-fails").unlink()
        host.calls.unlink()
        finished = host.make("update-by-hand")

        assert finished.returncode == 0, finished.stderr
        assert host.head() == new
        assert host.called() == [
            "systemctl stop rsc-bot.service",
            "uv sync --locked UV_NO_DEV=1",
            "python -m rsc --check",
            "alembic upgrade head url=from-env-file",
            "systemctl start rsc-bot.service",
        ]

    @pytest.mark.parametrize("target", ["update", "update-by-hand"])
    def test_an_update_in_progress_from_discord_is_refused(self, host, target):
        host.running()
        before = host.head()
        host.push_from_elsewhere("A fix")
        host.state.mkdir()
        (host.state / "pending_update.json").write_text("{}")

        result = host.make(target)

        assert result.returncode != 0
        assert "An update from /dev update is in progress" in result.stderr
        assert (host.head(), host.called()) == (before, [])

    @pytest.mark.parametrize("target", ["update", "update-by-hand"])
    def test_a_checkout_with_changes_is_refused(self, host, target):
        host.running()
        before = host.head()
        host.push_from_elsewhere("A fix")
        (host.checkout / "edited-on-the-host.txt").write_text("x")

        result = host.make(target)

        assert result.returncode != 0
        assert "?? edited-on-the-host.txt" in result.stderr
        assert (host.head(), host.called()) == (before, [])

    @pytest.mark.parametrize("target", ["update", "update-by-hand"])
    def test_a_detached_head_is_refused(self, host, target):
        host.running()
        host.push_from_elsewhere("A fix")
        host.git(host.checkout, "checkout", "--quiet", "--detach")

        result = host.make(target)

        assert result.returncode != 0
        assert "detached HEAD" in result.stderr
        assert host.called() == []

    @pytest.mark.parametrize("target", ["update", "update-by-hand"])
    def test_a_checkout_with_its_own_commit_is_not_merged(self, host, target):
        host.running()
        host.push_from_elsewhere("A fix")
        host.commit("A commit made on the host")
        before = host.head()

        result = host.make(target)

        assert result.returncode != 0
        assert "History diverged." in result.stderr
        assert (host.head(), host.called()) == (before, [])


class TestRun:
    def test_make_n_shows_the_database_started_the_bot_run_and_the_database_stopped_on_any_exit(self):
        printed = _make(REPO, "-n", "run", "ARGS=--debug").stdout

        assert "trap 'docker compose stop db' EXIT; docker compose up -d --wait db; .venv/bin/python -m rsc --debug" in printed

    def test_the_database_runs_only_while_the_bot_does(self, host):
        result = host.make("run", "ARGS=--debug")

        assert result.returncode == 0, result.stderr
        assert host.called() == ["compose up -d --wait db", "python -m rsc --debug", "compose stop db"]

    def test_a_bot_that_fails_still_stops_the_database_and_make_reports_its_exit_code(self, host):
        (host.flags / "bot-exit").write_text("3")

        result = host.make("run")

        assert result.returncode != 0
        assert "Error 3" in result.stderr
        assert host.called() == ["compose up -d --wait db", "python -m rsc", "compose stop db"]

    def test_ctrl_c_stops_the_database(self, host):
        (host.flags / "bot-waits").touch()
        # Its own process group, which is what a terminal sends Ctrl+C to.
        make = subprocess.Popen(
            ["make", "run"],  # noqa: S607
            cwd=host.checkout,
            env=_without_make_variables(host.env),
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        try:
            for _ in range(100):
                if "python -m rsc" in host.called():
                    break
                time.sleep(0.05)
            os.killpg(make.pid, signal.SIGINT)
            make.communicate(timeout=10)
        finally:
            if make.poll() is None:
                os.killpg(make.pid, signal.SIGKILL)

        assert host.called() == ["compose up -d --wait db", "python -m rsc", "compose stop db"]

    def test_with_another_bot_running_it_refuses_and_leaves_the_database_alone(self, host):
        (host.flags / "other-bot").touch()

        result = host.make("run")

        assert result.returncode != 0
        assert "A bot already runs on this machine." in result.stderr
        assert host.called() == []


class TestUpdatePlan:
    def test_it_lists_the_new_commits_and_changes_nothing(self, host):
        host.running()
        before = host.head()
        host.push_from_elsewhere("Add a migration", file="rsc/db/migrations/versions/0002_more.py")

        result = host.make("update")

        assert result.returncode == 0, result.stderr
        assert "Add a migration" in result.stdout
        assert "The database schema changes." in result.stdout
        assert "Run /dev update in a staff channel" in result.stdout
        assert (host.head(), host.called()) == (before, [])

    def test_a_new_python_version_is_sent_to_the_update_by_hand(self, host):
        host.running()
        host.push_from_elsewhere("Python 3.12", file=".python-version")

        result = host.make("update")

        assert result.returncode == 0, result.stderr
        assert "/dev update refuses it. Run make update-by-hand." in result.stdout


@pytest.mark.parametrize("target", ["migrate", "db-current"])
def test_the_database_url_reaches_alembic_and_is_never_printed(host, target):
    result = host.make(target)

    assert result.returncode == 0, result.stderr
    assert host.called()[-1].endswith("url=from-env-file")


def test_no_recipe_prints_a_secret_from_env(host):
    """`Host.make` fails the test when a secret from the stand-in .env shows in make's output."""
    result = host.make("-n", *_rules())

    assert result.returncode == 0, result.stderr
    assert "DATABASE_URL" in result.stdout
