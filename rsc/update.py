"""`/dev update`: move the checkout to the newest commit on its branch, prove it starts, and hand over to a restart.

`Updater.plan()` looks and changes nothing. `Updater.apply()` runs the steps in `Updater._steps()`,
and puts the old commit back when one fails. Each returns an outcome. `describe()` turns an outcome
into the text of the reply, and `status_of()` says how it went. After the restart, `report()` turns
the record the update left into the message posted in the channel.

Nothing here is given a URL, a branch or a commit by the caller. The update follows `origin` on the
branch that is checked out, so it can only deploy what is already there.
"""

import asyncio
import dataclasses
import enum
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, Self
from urllib.parse import unquote, urlsplit

from pydantic import SecretStr

from rsc import bootguard
from rsc.bootguard import CommandResult, MissingToolsError, PendingUpdate, Tools, UpdateState
from rsc.config import BotSettings

log = logging.getLogger("rsc.update")

DEPENDENCY_FILES = frozenset({"uv.lock", "pyproject.toml"})
# A change to this file makes `uv sync` build a new virtual environment in place of the one the bot runs from.
PYTHON_VERSION_FILE = ".python-version"
MIGRATIONS_FOLDER = "rsc/db/migrations/versions/"

REDACTED = "[redacted]"
# How much of a commit list or of a program's output a reply shows.
SHOWN_COMMITS = 15
TAIL_LINES = 15
TAIL_CHARACTERS = 1200

_GITHUB_REMOTE = re.compile(r"(?:https://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)([\w.-]+)/([\w.-]+?)(?:\.git)?/?")


class Step(enum.Enum):
    """One thing an update does. The value is how a reply names it."""

    CHECKOUT = "reading the checkout"
    FETCH = "git fetch"
    COMPARE = "comparing the two commits"
    RECORD = "writing the update record"
    MERGE = "git merge --ff-only"
    SYNC = "uv sync --locked"
    PREFLIGHT = "python -m rsc --check"
    MIGRATE = "alembic upgrade head"


# Seconds each step may take. A dependency install is the slow one.
TIMEOUTS: Mapping[Step, float] = {
    Step.CHECKOUT: 30,
    Step.FETCH: 120,
    Step.COMPARE: 30,
    Step.MERGE: 60,
    Step.SYNC: bootguard.SYNC_TIMEOUT,
    Step.PREFLIGHT: 120,
    Step.MIGRATE: 300,
}


@dataclass(frozen=True)
class Change:
    """What an update would bring in. Nothing has changed on disk when a plan returns this."""

    branch: str
    old: str
    new: str
    # `git log --oneline --no-merges old..new`, newest first.
    subjects: tuple[str, ...]
    dependencies_changed: bool
    schema_changed: bool
    compare_url: str | None
    # Whether a service manager starts the bot again after it stops. When none does, the replies say so.
    supervised: bool = True


@dataclass(frozen=True)
class NoCheckout:
    """The bot does not run from a git checkout. A container image is the usual case."""


@dataclass(frozen=True)
class MissingTools:
    names: tuple[str, ...]


@dataclass(frozen=True)
class DetachedHead:
    pass


@dataclass(frozen=True)
class DirtyCheckout:
    # `git status --porcelain` lines.
    files: tuple[str, ...]


@dataclass(frozen=True)
class AlreadyCurrent:
    branch: str
    sha: str


@dataclass(frozen=True)
class Diverged:
    branch: str
    local: str
    remote: str


@dataclass(frozen=True)
class PythonVersionChanged:
    branch: str
    # The commit on origin that the update would have moved to.
    new: str


@dataclass(frozen=True)
class StepFailed:
    step: Step
    # The end of the program's output, with secrets removed.
    output: str
    # The commit the checkout was put back to. None when the step failed before anything changed.
    restored_to: str | None = None
    # Set when putting the old commit back failed too.
    restore_problem: str | None = None


@dataclass(frozen=True)
class Restarting:
    change: Change


Refusal = NoCheckout | MissingTools | DetachedHead | DirtyCheckout | AlreadyCurrent | Diverged | PythonVersionChanged | StepFailed
Outcome = Change | Refusal | Restarting


class Runner(Protocol):
    def __call__(self, argv: Sequence[str], *, cwd: Path, timeout: float, env: Mapping[str, str] | None = None) -> CommandResult: ...


class _StepError(Exception):
    def __init__(self, failure: StepFailed) -> None:
        super().__init__(failure.step.value)
        self.failure = failure


def secrets_of(settings: BotSettings) -> tuple[str, ...]:
    """Every secret value in the process settings, plus the database password on its own, as written and decoded."""
    values = {value.get_secret_value() for value in dict(settings).values() if isinstance(value, SecretStr)}
    try:
        password = urlsplit(settings.database_url.get_secret_value()).password
    except ValueError:
        password = None
    if password:
        values |= {password, unquote(password)}
    return tuple(sorted(filter(None, values), key=len, reverse=True))


def scrub(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, REDACTED)
    return text


def tail(text: str, secrets: Sequence[str] = ()) -> str:
    """The end of a program's output, fit for a Discord code block. Secrets are removed before anything is cut."""
    lines = scrub(text, secrets).strip().splitlines()[-TAIL_LINES:]
    # A zero-width space keeps a line of output from closing the code block.
    return "\n".join(lines).replace("```", "`\u200b``")[-TAIL_CHARACTERS:]


def compare_url(remote: str, old: str, new: str) -> str | None:
    """The GitHub page that shows `old...new`, or None when `remote` is not a GitHub repository."""
    found = _GITHUB_REMOTE.fullmatch(remote.strip())
    return f"https://github.com/{found[1]}/{found[2]}/compare/{old}...{new}" if found else None


def started_by_service_manager(environ: Mapping[str, str] = os.environ) -> bool:
    """Whether systemd started this process. It sets `INVOCATION_ID` for every unit it runs.

    A bot started in a terminal or under a debugger has none, and nothing starts it again after
    an update stops it.
    """
    return bool(environ.get("INVOCATION_ID"))


@dataclass(frozen=True)
class Updater:
    """Updates one checkout. `repo` is always passed in, because the last resort here is `git reset --hard`."""

    repo: Path
    state_dir: Path
    # Given to the migration only.
    database_url: str
    # Removed from every output before it is returned.
    secrets: tuple[str, ...] = ()
    find_tools: Callable[[], Tools] = bootguard.find_tools
    run: Runner = bootguard.run_command
    clock: Callable[[], float] = time.time
    # Whether a service manager starts the bot again after an update stops it.
    supervised: bool = True

    @classmethod
    def for_settings(cls, repo: Path, settings: BotSettings, environ: Mapping[str, str] = os.environ) -> Self:
        return cls(
            repo=repo,
            state_dir=settings.state_directory,
            database_url=settings.database_url.get_secret_value(),
            secrets=secrets_of(settings),
            supervised=started_by_service_manager(environ),
        )

    async def plan(self) -> Change | Refusal:
        """Fetch, and say what an update would do. Changes nothing but the remote-tracking branch."""
        # Asked before the programs are looked for. An image has no checkout, and no git or uv either.
        if not (self.repo / ".git").exists():
            return NoCheckout()
        try:
            return await self._plan(self.find_tools())
        except MissingToolsError as exc:
            return MissingTools(exc.names)
        except _StepError as exc:
            return exc.failure

    async def _plan(self, tools: Tools) -> Change | Refusal:
        head = await self._run(Step.CHECKOUT, [tools.git, "symbolic-ref", "--quiet", "--short", "HEAD"])
        if head.returncode == 1:
            return DetachedHead()
        branch = self._checked(Step.CHECKOUT, head)
        if status := await self._git(tools, Step.CHECKOUT, "status", "--porcelain"):
            return DirtyCheckout(tuple(status.splitlines()))
        old = await self._git(tools, Step.CHECKOUT, "rev-parse", "HEAD")

        remote_ref = f"refs/remotes/origin/{branch}"
        await self._git(tools, Step.FETCH, "fetch", "origin", f"+refs/heads/{branch}:{remote_ref}")
        new = await self._git(tools, Step.COMPARE, "rev-parse", remote_ref)
        if new == old:
            return AlreadyCurrent(branch, old)
        ancestor = await self._run(Step.COMPARE, [tools.git, "merge-base", "--is-ancestor", old, new])
        if ancestor.returncode == 1:
            return Diverged(branch, old, new)
        self._checked(Step.COMPARE, ancestor)

        subjects = await self._git(tools, Step.COMPARE, "log", "--oneline", "--no-merges", f"{old}..{new}")
        changed = set((await self._git(tools, Step.COMPARE, "diff", "--name-only", old, new)).splitlines())
        if PYTHON_VERSION_FILE in changed:
            return PythonVersionChanged(branch, new)
        # The URL as the operator wrote it. `git remote get-url` would apply any `insteadOf` rewrite first.
        remote = await self._run(Step.COMPARE, [tools.git, "config", "--get", "remote.origin.url"])
        return Change(
            branch=branch,
            old=old,
            new=new,
            subjects=tuple(subjects.splitlines()),
            dependencies_changed=not DEPENDENCY_FILES.isdisjoint(changed),
            schema_changed=any(name.startswith(MIGRATIONS_FOLDER) for name in changed),
            compare_url=compare_url(remote.output, old, new) if remote.ok else None,
            supervised=self.supervised,
        )

    def _steps(self, tools: Tools, change: Change) -> list[tuple[Step, list[str], dict[str, str]]]:
        """What an update runs, in order: the step, its command and what it adds to the environment."""
        return [
            (Step.MERGE, [tools.git, "merge", "--ff-only", change.new], {}),
            (Step.SYNC, [tools.uv, "sync", "--locked"], {}),
            (Step.PREFLIGHT, [tools.python, "-m", "rsc", "--check"], {}),
            # alembic reads the database URL from the environment only, never from `.env`.
            (Step.MIGRATE, [tools.python, "-m", "alembic", "upgrade", "head"], {"DATABASE_URL": self.database_url}),
        ]

    async def apply(self, change: Change, *, channel_id: int, requested_by: int) -> Restarting | StepFailed:
        """Bring in `change`. On `Restarting` the caller closes the bot. On `StepFailed` the old commit is back."""
        try:
            tools = self.find_tools()
        except MissingToolsError as exc:
            return StepFailed(Step.CHECKOUT, f"{exc}.")
        pending = PendingUpdate(
            channel_id=channel_id,
            requested_by=requested_by,
            old_sha=change.old,
            new_sha=change.new,
            started_at=self.clock(),
            commits=len(change.subjects),
            dependencies_changed=change.dependencies_changed,
            schema_changed=change.schema_changed,
            compare_url=change.compare_url,
        )
        # Recorded before the checkout changes, so a bot that dies half way is put right by its next start.
        if problem := await self._record(pending):
            return StepFailed(Step.RECORD, problem)

        for step, argv, env in self._steps(tools, change):
            result = await self._run(step, argv, env)
            if not result.ok:
                return await self._undo(step, result.output, pending, tools)
        # From here the record times the restart, and the boot guard counts starts against it.
        restarting = dataclasses.replace(pending, state=UpdateState.RESTARTING, started_at=self.clock())
        if problem := await self._record(restarting):
            return await self._undo(Step.RECORD, problem, pending, tools)
        return Restarting(change)

    async def _undo(self, step: Step, output: str, pending: PendingUpdate, tools: Tools) -> StepFailed:
        log.warning(f"The update to {pending.new_sha[:7]} failed at {step.value}.\n{scrub(output, self.secrets)}")
        await self._record(dataclasses.replace(pending, state=UpdateState.ROLLING_BACK, reason=f"`{step.value}` failed."))
        problem = await asyncio.to_thread(bootguard.restore, self.repo, pending.old_sha, tools)
        if problem is None:
            await asyncio.to_thread(bootguard.delete_pending, self.state_dir)
        else:
            # The record stays `rolling_back`, so the next start finishes the rollback before the bot runs.
            log.error(f"The rollback to {pending.old_sha[:7]} did not finish. {scrub(problem, self.secrets)}")
        return StepFailed(
            step,
            tail(output, self.secrets),
            restored_to=pending.old_sha,
            restore_problem=None if problem is None else tail(problem, self.secrets),
        )

    async def _record(self, pending: PendingUpdate) -> str | None:
        try:
            await asyncio.to_thread(bootguard.write_pending, self.state_dir, pending)
        except OSError as exc:
            return f"The state directory {self.state_dir} cannot be written ({exc.strerror})."
        return None

    async def _run(self, step: Step, argv: Sequence[str], env: Mapping[str, str] | None = None) -> CommandResult:
        return await asyncio.to_thread(self.run, argv, cwd=self.repo, timeout=TIMEOUTS[step], env=env)

    async def _git(self, tools: Tools, step: Step, *args: str) -> str:
        return self._checked(step, await self._run(step, [tools.git, *args]))

    def _checked(self, step: Step, result: CommandResult) -> str:
        if not result.ok:
            raise _StepError(StepFailed(step, tail(result.output, self.secrets)))
        return result.output.rstrip()


def _short(sha: str) -> str:
    return sha[:7]


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _block(text: str) -> str:
    return f"\n```\n{text}\n```" if text else ""


def _effects(dependencies: bool, schema: bool, *, done: bool) -> str:
    if done:
        parts = ["Dependencies changed and were installed." if dependencies else "No dependency changed."]
        parts.append("A database migration ran." if schema else "No migration ran.")
    else:
        parts = ["Dependencies change, so `uv sync` installs them." if dependencies else "No dependency changes."]
        parts.append("The database schema changes, so a migration runs." if schema else "The database schema does not change.")
    return " ".join(parts)


class Status(enum.Enum):
    """How an update stands when a message about it is sent. The message shows it as a colour."""

    OK = "ok"
    IN_PROGRESS = "in progress"
    FAILED = "failed"


def status_of(outcome: Outcome) -> Status:
    """How an outcome went. One that is not named here is a refusal or a failure."""
    match outcome:
        case AlreadyCurrent() | Restarting():
            return Status.OK
        case Change():
            return Status.IN_PROGRESS
    return Status.FAILED


# What the plan says happens after the steps, by whether a service manager starts the bot again.
_AFTER_THE_STEPS = {
    True: "The bot restarts when every step passes.",
    False: "The bot stops when every step passes. No service manager runs it here, so you start it again yourself.",
}


def describe(outcome: Outcome) -> str:
    """The text of the reply for an outcome."""
    match outcome:
        case NoCheckout():
            return (
                "Not updated. The bot is not running from a git checkout, so it cannot update itself. "
                "A bot in a container is updated by pulling or building a new image and starting the container again."
            )
        case MissingTools(names):
            listed = " and ".join(f"`{name}`" for name in names)
            return f"Not updated. {listed} {'is' if len(names) == 1 else 'are'} not on the bot's `PATH`. An update needs `git` and `uv`."
        case DetachedHead():
            return "Not updated. The checkout is on a detached HEAD, so there is no branch to follow. Check out a branch on the host first."
        case DirtyCheckout(files):
            shown = "\n".join(files[:SHOWN_COMMITS])
            return f"Not updated. The checkout has changes that are not committed, and an update could overwrite them.{_block(shown)}"
        case AlreadyCurrent(branch, sha):
            return f"Already up to date. `{branch}` is at `{_short(sha)}`."
        case Diverged(branch, local, remote):
            return (
                f"Not updated. History diverged. `{branch}` is at `{_short(local)}`, which `origin/{branch}` at `{_short(remote)}` "
                "does not contain, so it cannot be fast-forwarded. Fix the checkout on the host."
            )
        case PythonVersionChanged(branch, new):
            return (
                f"Not updated. `origin/{branch}` at `{_short(new)}` changes `.python-version`, and `uv sync` would rebuild the "
                "virtual environment the bot is running from. Update on the host instead. Stop the bot, run `git pull` and "
                "`uv sync --locked`, then start the bot."
            )
        case Change(branch=branch, old=old, new=new, subjects=subjects):
            hidden = len(subjects) - SHOWN_COMMITS
            listing = "\n".join(subject[:100] for subject in subjects[:SHOWN_COMMITS]) + (f"\nand {hidden} more" if hidden > 0 else "")
            link = f"\n<{outcome.compare_url}>" if outcome.compare_url else ""
            return (
                f"Updating `{branch}` from `{_short(old)}` to `{_short(new)}`, {_count(len(subjects), 'commit')}.{_block(listing)}{link}\n"
                f"{_effects(outcome.dependencies_changed, outcome.schema_changed, done=False)}\n"
                f"Installing, checking and migrating now. {_AFTER_THE_STEPS[outcome.supervised]}"
            )
        case StepFailed(step, output, None, _):
            return f"Not updated. `{step.value}` failed and nothing was changed.{_block(output)}"
        case StepFailed(step, output, str(restored), None):
            return (
                f"The update failed at `{step.value}` and was rolled back to `{_short(restored)}`. "
                f"The bot is still running the code it had.{_block(output)}"
            )
        case StepFailed(step, output, str(restored), str(problem)):
            return (
                f"The update failed at `{step.value}`, and the rollback to `{_short(restored)}` did not finish.{_block(output)}\n"
                "The bot is still running the code it had. Its next start tries the rollback again before anything else, "
                f"and does not run the bot until that works.{_block(problem)}"
            )
        case Restarting(change) if change.supervised:
            return f"Every step passed. Restarting on `{_short(change.new)}` now. The report follows in this channel."
        case Restarting(change):
            return (
                f"Every step passed. `{_short(change.new)}` is installed and the bot is stopping now. No service manager runs "
                "it here, so start it again yourself. The report follows in this channel when it starts."
            )
    raise AssertionError(outcome)


class SyncRecord(enum.Enum):
    """How the loaded command list compares with the one last sent to Discord."""

    CURRENT = "current"
    STALE = "stale"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Report:
    """The message for the channel once the bot is back."""

    channel_id: int
    # The user `text` mentions, who is the one user the message should notify.
    requested_by: int
    text: str
    # FAILED when the update was rolled back.
    status: Status


def report(pending: PendingUpdate, *, now: float, sync: SyncRecord) -> Report | None:
    """The message for the channel once the bot is back. None while the update is still in progress."""
    mention = f"<@{pending.requested_by}>"
    old, new = _short(pending.old_sha), _short(pending.new_sha)
    if pending.state is UpdateState.ROLLED_BACK:
        verdict = "failed to start" if pending.boot_attempts else "did not finish"
        lines = [f"{mention} The update to `{new}` {verdict} and was rolled back to `{old}`."]
        if pending.reason:
            lines.append(f"Reason: {pending.reason}")
        if pending.last_error:
            lines.append(f"Last error: `{pending.last_error.replace('`', ' ')}`")
        return Report(pending.channel_id, pending.requested_by, "\n".join(lines), Status.FAILED)
    if pending.state is not UpdateState.RESTARTING:
        return None
    seconds = max(0, round(now - pending.started_at))
    lines = [f"{mention} Updated `{old}..{new}`, {_count(pending.commits, 'commit')}. The restart took {seconds} s."]
    if pending.compare_url:
        lines.append(f"<{pending.compare_url}>")
    lines.append(_effects(pending.dependencies_changed, pending.schema_changed, done=True))
    if sync is SyncRecord.STALE:
        lines.append("The command list differs from the last sync. Run `/dev sync`.")
    elif sync is SyncRecord.UNKNOWN:
        lines.append("There is no record of a command sync. Run `/dev sync` if a command changed.")
    else:
        lines.append("The command list matches the last sync.")
    return Report(pending.channel_id, pending.requested_by, "\n".join(lines), Status.OK)


async def report_pending_update(state_dir: Path, send: Callable[[Report], Awaitable[object]], sync: SyncRecord) -> None:
    """Drop the record of the update this start finished, and post its result with `send(report)`.

    The record goes first. A report is then never posted twice, and a bot that is stopped while it
    posts does not have its next start counted against an update that already came up.
    """
    try:
        pending = bootguard.read_pending(state_dir)
    except bootguard.CorruptStateError as exc:
        log.warning(f"The pending-update file cannot be read ({exc}). It is deleted and no report is posted.")
        bootguard.delete_pending(state_dir)
        return
    if pending is None:
        return
    found = report(pending, now=time.time(), sync=sync)
    if found is None:
        return
    bootguard.delete_pending(state_dir)
    try:
        await send(found)
        log.info(f"Posted the update report to channel {found.channel_id}.")
    except Exception:
        log.exception(f"The update report could not be posted to channel {found.channel_id}. It said:\n{found.text}")
