"""The state directory, the record of an update in progress, and the guard that undoes an update that will not start.

Standard library only. `python -m rsc` runs `guard_start()` before it imports discord.py, the
settings or the bot, so a build whose imports fail is still counted and still rolled back.

An update moves through these states, kept in `pending_update.json`:

    applying      `/dev update` is changing the checkout. The old process is still serving.
    restarting    The new build is on disk and has not reported in yet. Each start is counted.
    rolling_back  The old build is being put back. A start in this state finishes the job first.
    rolled_back   The old build is on disk. The report is owed.

The record is written before each change it describes, so a process that dies at any point leaves
a state the next start can act on.
"""

import contextlib
import dataclasses
import enum
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import types
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self, get_type_hints

# The checkout this code runs from. Only the entry point passes it on. Everything else takes a path.
REPO_ROOT = Path(__file__).resolve().parent.parent

STATE_VARIABLE = "STATE_DIRECTORY"
DEFAULT_STATE_DIRECTORY = Path("state")
PENDING_UPDATE_FILE = "pending_update.json"

# The start on which a build that has not reported in is given up on.
MAX_BOOT_ATTEMPTS = 3

# Never handed to a subprocess. None of them needs the token, and only the migration is given the database URL.
WITHHELD_VARIABLES = frozenset({"DISCORD_TOKEN", "DATABASE_URL"})

RESET_TIMEOUT = 60.0
SYNC_TIMEOUT = 600.0
_SHA = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
_ERROR_LIMIT = 300


class CorruptStateError(Exception):
    """The pending-update file exists and cannot be read as one."""


class MissingToolsError(Exception):
    """A program the update needs is not on PATH. `names` lists each one."""

    def __init__(self, names: Sequence[str]) -> None:
        super().__init__(f"{' and '.join(names)} not found on PATH")
        self.names = tuple(names)


@dataclass(frozen=True)
class Tools:
    """The programs an update runs, as paths. Resolved once so a missing one is reported before anything changes."""

    git: str
    uv: str
    # The interpreter of the environment `uv sync` maintains. The preflight and the migration run on it.
    python: str = sys.executable


def find_tools() -> Tools:
    git, uv = shutil.which("git"), shutil.which("uv")
    if git is None or uv is None:
        raise MissingToolsError([name for name, path in (("git", git), ("uv", uv)) if path is None])
    return Tools(git=git, uv=uv)


@dataclass(frozen=True)
class CommandResult:
    # None when the program could not be started or ran out of time.
    returncode: int | None
    output: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def run_command(argv: Sequence[str], *, cwd: Path, timeout: float, env: Mapping[str, str] | None = None) -> CommandResult:
    """Run one program with no shell and no terminal. Returns its exit code and its stdout and stderr together.

    The environment is this process's without `WITHHELD_VARIABLES`, plus `env`.
    """
    environment = {name: value for name, value in os.environ.items() if name not in WITHHELD_VARIABLES}
    # git must fail on a remote that wants a password, because nobody is there to type one.
    environment |= {"GIT_TERMINAL_PROMPT": "0"} | dict(env or {})
    try:
        process = subprocess.Popen(  # noqa: S603 an argument list built by this package, never a shell string
            list(argv),
            cwd=cwd,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            # Its own process group, so a timeout can also stop whatever the program started.
            start_new_session=True,
        )
    except OSError as exc:
        return CommandResult(None, f"{argv[0]} could not be started ({exc.strerror}).")
    try:
        output, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        output, _ = process.communicate()
        return CommandResult(None, f"{output.rstrip()}\nStopped after {timeout:g} s without finishing.".lstrip())
    return CommandResult(process.returncode, output)


def state_directory(environ: Mapping[str, str] = os.environ, env_file: Path | None = Path(".env")) -> Path:
    """The folder for the bot's state files: `STATE_DIRECTORY` from the environment, then from `.env`, then `state`.

    systemd sets the variable for a unit with `StateDirectory=`. `BotSettings.load()` calls this
    too, so the guard and the bot can never look in two different folders.
    """
    value = environ.get(STATE_VARIABLE) or (_dotenv_value(env_file, STATE_VARIABLE) if env_file else None)
    if not value:
        return DEFAULT_STATE_DIRECTORY
    # systemd separates several state directories with colons. The first one is the bot's.
    return Path(value.split(":")[0])


def _dotenv_value(path: Path, name: str) -> str | None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    value = None
    for line in lines:
        key, found, raw = line.strip().removeprefix("export ").partition("=")
        if not found or key.strip() != name:
            continue
        raw = raw.strip()
        quoted = len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'"
        value = raw[1:-1] if quoted else raw.split(" #")[0].strip()
    return value


def write_private(path: Path, text: str) -> None:
    """Write `text` to `path` readable by the owner only. A reader sees the old file or the new one, never part of either."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # mkstemp creates the file with mode 0600.
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        Path(temporary).replace(path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


class UpdateState(enum.StrEnum):
    APPLYING = "applying"
    RESTARTING = "restarting"
    ROLLING_BACK = "rolling_back"
    ROLLED_BACK = "rolled_back"


@dataclass(frozen=True)
class PendingUpdate:
    """One update from `/dev update`, from the moment it touches the checkout until its report is posted."""

    # Where the report goes and who is told.
    channel_id: int
    requested_by: int
    old_sha: str
    new_sha: str
    # Unix time. When the update began, and from `restarting` on, when the restart began.
    started_at: float
    commits: int
    dependencies_changed: bool
    schema_changed: bool
    compare_url: str | None = None
    state: UpdateState = UpdateState.APPLYING
    # Starts of the new build so far.
    boot_attempts: int = 0
    # Why the update was rolled back.
    reason: str | None = None
    # What stopped the new build the last time it failed to start.
    last_error: str | None = None

    def to_json(self) -> str:
        return json.dumps(dataclasses.asdict(self), indent=2) + "\n"

    @classmethod
    def from_json(cls, text: str) -> Self:
        """Parse the file. Unknown keys are ignored, so a build can read what a newer or older one wrote."""
        try:
            raw = json.loads(text)
            known: dict[str, Any] = {field.name: raw[field.name] for field in dataclasses.fields(cls) if field.name in raw}
            known["state"] = UpdateState(known["state"])
            pending = cls(**known)
        except (ValueError, TypeError, KeyError) as exc:
            raise CorruptStateError(f"{type(exc).__name__}: {exc}") from None
        wrong = [name for name, expected in get_type_hints(cls).items() if not _has_type(getattr(pending, name), expected)]
        # Both commits become git arguments, so nothing but a full hash is accepted.
        wrong += [name for name in ("old_sha", "new_sha") if name not in wrong and not _SHA.fullmatch(getattr(pending, name))]
        if wrong:
            raise CorruptStateError(f"invalid {', '.join(wrong)}")
        return pending


def _has_type(value: object, expected: type | types.UnionType) -> bool:
    # A bool is an int to isinstance, and json reads a whole number as an int.
    if isinstance(value, bool):
        return expected is bool
    if expected is float:
        return isinstance(value, int | float)
    return isinstance(value, expected)


def read_pending(state_dir: Path) -> PendingUpdate | None:
    """The update in progress, or None when there is none. Raises `CorruptStateError` for a file that cannot be read."""
    try:
        text = (state_dir / PENDING_UPDATE_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise CorruptStateError(f"{type(exc).__name__}: {exc}") from None
    return PendingUpdate.from_json(text)


def write_pending(state_dir: Path, pending: PendingUpdate) -> None:
    write_private(state_dir / PENDING_UPDATE_FILE, pending.to_json())


def delete_pending(state_dir: Path) -> None:
    (state_dir / PENDING_UPDATE_FILE).unlink(missing_ok=True)


def restore(repo: Path, sha: str, tools: Tools) -> str | None:
    """Put the checkout and its environment back at `sha`. Returns what went wrong, or None. Safe to run again."""
    reset = run_command([tools.git, "reset", "--hard", sha], cwd=repo, timeout=RESET_TIMEOUT)
    if not reset.ok:
        return f"`git reset --hard` failed, so the checkout is not back at the old commit.\n{reset.output}"
    sync = run_command([tools.uv, "sync", "--locked"], cwd=repo, timeout=SYNC_TIMEOUT)
    if not sync.ok:
        return f"`uv sync --locked` failed, so the environment may not match the old commit.\n{sync.output}"
    return None


def guard_start(state_dir: Path, repo: Path, find: Callable[[], Tools] = find_tools) -> bool:
    """Count this start against an update in progress, and put the old build back when the new one is given up on.

    Returns True when the process must exit instead of starting the bot, so that the service
    manager starts the build that is now on disk. A file that cannot be read never stops a start.
    """
    try:
        pending = read_pending(state_dir)
    except CorruptStateError as exc:
        _say(f"{state_dir / PENDING_UPDATE_FILE} cannot be read ({exc}). Starting without it.")
        return False
    if pending is None or pending.state is UpdateState.ROLLED_BACK:
        return False
    if pending.state is UpdateState.APPLYING:
        return roll_back(state_dir, repo, pending, "The bot stopped while the update was being applied.", find)
    if pending.state is UpdateState.ROLLING_BACK:
        return roll_back(state_dir, repo, pending, pending.reason or "The rollback was interrupted.", find)

    pending = dataclasses.replace(pending, boot_attempts=pending.boot_attempts + 1)
    try:
        write_pending(state_dir, pending)
    except OSError as exc:
        _say(f"{state_dir / PENDING_UPDATE_FILE} cannot be written ({exc.strerror}). This start is not counted.")
        return False
    if pending.boot_attempts < MAX_BOOT_ATTEMPTS:
        return False
    return roll_back(state_dir, repo, pending, f"It did not come up in {MAX_BOOT_ATTEMPTS - 1} starts.", find)


def roll_back(state_dir: Path, repo: Path, pending: PendingUpdate, reason: str, find: Callable[[], Tools] = find_tools) -> bool:
    """Put the old build back and record it. Returns True when the process must exit so the old build can start.

    Every step can be repeated. A rollback that cannot finish stays `rolling_back`, and the next start tries again.
    """
    old, new = pending.old_sha, pending.new_sha
    try:
        tools = find()
    except MissingToolsError as exc:
        _say(f"The update to {new[:7]} cannot be rolled back. {exc}. The next start tries again.")
        return True
    head = run_command([tools.git, "rev-parse", "HEAD"], cwd=repo, timeout=RESET_TIMEOUT)
    if not head.ok:
        _say(f"The update to {new[:7]} cannot be rolled back. git could not read the checkout.\n{head.output}")
        return True
    if head.output.strip() not in (old, new):
        _say(
            f"The checkout is at {head.output.strip()[:7]}, which is neither side of the update {old[:7]}..{new[:7]}. "
            "Someone changed it by hand, so it is left as it is and the update record is dropped."
        )
        delete_pending(state_dir)
        return False

    pending = dataclasses.replace(pending, state=UpdateState.ROLLING_BACK, reason=reason)
    with contextlib.suppress(OSError):
        write_pending(state_dir, pending)
    problem = restore(repo, old, tools)
    if problem is not None:
        _say(f"The update to {new[:7]} is not rolled back yet. {problem}\nThe next start tries again.")
        return True
    with contextlib.suppress(OSError):
        write_pending(state_dir, dataclasses.replace(pending, state=UpdateState.ROLLED_BACK))
    _say(f"The update to {new[:7]} was rolled back to {old[:7]}. {reason}")
    return True


def roll_back_failed_start(state_dir: Path, repo: Path, reason: str, find: Callable[[], Tools] = find_tools) -> bool:
    """Undo an update at once, for a start that failed in a way another attempt cannot fix.

    Does nothing and returns False unless an update is waiting on this start.
    """
    try:
        pending = read_pending(state_dir)
    except CorruptStateError:
        return False
    if pending is None or pending.state is not UpdateState.RESTARTING:
        return False
    return roll_back(state_dir, repo, pending, reason, find)


def record_failed_start(state_dir: Path, error: str) -> None:
    """Keep what stopped this start, for the report, when an update is waiting on it."""
    with contextlib.suppress(CorruptStateError, OSError):
        pending = read_pending(state_dir)
        if pending is not None and pending.state is UpdateState.RESTARTING:
            write_pending(state_dir, dataclasses.replace(pending, last_error=error[:_ERROR_LIMIT]))


def _say(text: str) -> None:
    # Logging is not configured yet when the guard runs. stderr reaches the terminal or the journal.
    print(f"rsc update guard: {text}", file=sys.stderr, flush=True)
