"""Throwaway git repositories and stand-in tools for the `/dev update` tests.

git is real. `uv` and the interpreter are small scripts that record how they were called and
fail on request, so a test decides which step of an update breaks.
"""

import dataclasses
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from rsc.bootguard import PendingUpdate, Tools, UpdateState, read_pending, write_pending

from .postgres import REPO

REAL_GIT = shutil.which("git") or "git"

# Each stand-in appends its command line to `calls` and writes its environment to `<name>.env`.
# `<name>.fail` makes every run fail with the file's text. `<name>.fail-once` fails the next run only.
_STAND_IN = """#!/bin/sh
here=$(dirname "$0")
echo "{label}" >> "$here/calls"
env > "$here/{name}.env"
if [ -f "$here/{name}.fail-once" ]; then cat "$here/{name}.fail-once"; rm -f "$here/{name}.fail-once"; exit 1; fi
if [ -f "$here/{name}.fail" ]; then cat "$here/{name}.fail"; exit 1; fi
"""
_GIT_WRAPPER = f"""#!/bin/sh
env > "$(dirname "$0")/git.env"
exec {REAL_GIT} "$@"
"""


def git(folder: Path, *args: str) -> str:
    """Run real git in a throwaway folder, with an identity of its own and none of the developer's configuration."""
    assert folder.resolve() != REPO and REPO not in folder.resolve().parents, f"{folder} is inside the project"
    env = os.environ | {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    result = subprocess.run([REAL_GIT, *args], cwd=folder, env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, f"git {' '.join(args)} failed:\n{result.stdout}{result.stderr}"
    return result.stdout.strip()


@dataclass
class Checkout:
    """A bot's checkout (`repo`), the bare repository it follows (`origin`), and a second clone that pushes to it."""

    repo: Path
    origin: Path
    upstream: Path
    bin: Path
    state: Path

    @property
    def tools(self) -> Tools:
        return Tools(git=str(self.bin / "git"), uv=str(self.bin / "uv"), python=str(self.bin / "python"))

    def push(self, files: dict[str, str], message: str = "Change something") -> str:
        """Commit `files` in the other clone and push them to origin. Returns the new commit."""
        for name, text in files.items():
            path = self.upstream / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-m", message)
        git(self.upstream, "push", "origin", "HEAD")
        return git(self.upstream, "rev-parse", "HEAD")

    def head(self) -> str:
        return git(self.repo, "rev-parse", "HEAD")

    def status(self) -> str:
        return git(self.repo, "status", "--porcelain")

    def fail(self, name: str, output: str, *, once: bool = False) -> None:
        """Make the stand-in `name` (`uv`, `rsc` for the preflight, `alembic` for the migration) fail and print `output`."""
        (self.bin / f"{name}.fail{'-once' if once else ''}").write_text(output)

    def mend(self, name: str) -> None:
        (self.bin / f"{name}.fail").unlink()

    def calls(self) -> list[str]:
        """Every run of `uv` and the interpreter so far, as command lines. git is not listed."""
        calls = self.bin / "calls"
        return calls.read_text().splitlines() if calls.exists() else []

    def environment_of(self, name: str) -> dict[str, str]:
        """The environment the last run of `git`, `uv`, `rsc` or `alembic` was given."""
        lines = (self.bin / f"{name}.env").read_text().splitlines()
        return dict(line.split("=", 1) for line in lines if "=" in line)

    def move_to(self, files: dict[str, str], message: str = "Change something") -> str:
        """Push a commit and bring the checkout to it, as a finished `git merge --ff-only` leaves it. Returns the commit."""
        new = self.push(files, message)
        git(self.repo, "pull", "--ff-only")
        return new

    def pending(self, **changes: Any) -> PendingUpdate:
        """Write the record of an update from the checkout's first commit to its current one, and return it."""
        pending = PendingUpdate(
            channel_id=11,
            requested_by=1001,
            old_sha=git(self.repo, "rev-list", "--max-parents=0", "HEAD"),
            new_sha=self.head(),
            started_at=1_800_000_000.0,
            commits=1,
            dependencies_changed=False,
            schema_changed=False,
            state=UpdateState.RESTARTING,
        )
        pending = dataclasses.replace(pending, **changes)
        write_pending(self.state, pending)
        return pending

    def recorded(self) -> PendingUpdate | None:
        return read_pending(self.state)

    def recorded_or_fail(self) -> PendingUpdate:
        recorded = self.recorded()
        assert recorded is not None, "no update is recorded"
        return recorded


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Checkout:
    """A checkout on `master`, level with its origin, holding one commit."""
    # The code under test runs git through the wrapper with the test process's environment.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    made = Checkout(tmp_path / "repo", tmp_path / "origin.git", tmp_path / "upstream", tmp_path / "bin", tmp_path / "state")

    made.bin.mkdir()
    scripts = {
        "git": _GIT_WRAPPER,
        "uv": _STAND_IN.format(label="uv $*", name="uv"),
        # Called as `python -m rsc --check` and `python -m alembic upgrade head`, so $2 names the step.
        "python": _STAND_IN.format(label="python $*", name="$2"),
    }
    for name, text in scripts.items():
        (made.bin / name).write_text(text)
        (made.bin / name).chmod(0o755)

    made.origin.mkdir()
    git(made.origin, "init", "--bare", "--initial-branch=master")
    git(tmp_path, "clone", str(made.origin), str(made.upstream))
    git(made.upstream, "checkout", "-b", "master")
    made.push({"README.md": "one\n", "uv.lock": "lock one\n", ".gitignore": "__pycache__/\n"}, "First commit")
    git(tmp_path, "clone", str(made.origin), str(made.repo))
    return made
