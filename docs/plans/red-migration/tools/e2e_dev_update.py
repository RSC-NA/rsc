"""Phase 4 end-to-end check: run the real `/dev update` path on a throwaway copy of this repository, with no Discord.

    python3 -I docs/plans/red-migration/tools/e2e_dev_update.py --work <an empty or earlier work folder>

Everything real except Discord: git, `uv sync --locked`, `python -m rsc --check`, and
`alembic upgrade head` against a PostgreSQL cluster the script starts for itself on a Unix socket.

It builds, inside the work folder, a bare repository as `origin` and a clone of it as the bot's
checkout, both at this repository's HEAD commit. It then pushes three commits to `origin`, one at
a time, and runs the update after each:

    1. A good commit that adds a migration. The update applies it, and the next start reports it.
    2. A commit with a syntax error in a feature module. The preflight fails and the update rolls back.
    3. A commit that passes the preflight and cannot connect its store. The script restarts the bot
       as a service manager would, and the update guard rolls the build back on the third start.

The bot is tests/offline_bot.py, which runs the real startup path and prints what it would post.
The script never runs a command in this repository other than `git rev-parse` and `git clone`,
which only read it. Uncommitted changes here are not part of the copy.
"""

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
MARKER = ".rsc-e2e-work-folder"
TIMINGS: list[tuple[str, float]] = []

# Runs inside the checkout, on the checkout's own interpreter. It is `/dev update` without the Discord command around it.
DRIVER = """
import asyncio, dataclasses, sys, time
from pathlib import Path
from pydantic import SecretStr
from rsc import bootguard
from rsc.config import BotSettings
from rsc.update import Change, Updater, describe

work, dsn, state = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
repo = Path.cwd()
assert work in repo.parents, f"{repo} is not inside the work folder"

def timed(argv, *, cwd, timeout, env=None):
    began = time.monotonic()
    result = bootguard.run_command(argv, cwd=cwd, timeout=timeout, env=env)
    name = Path(argv[0]).name + " " + " ".join(argv[1:4])
    print(f"    ran {name:<44} exit {result.returncode}  {time.monotonic() - began:6.2f} s", flush=True)
    return result

async def main():
    settings = BotSettings(discord_token=SecretStr("not-a-real-token"), database_url=SecretStr(dsn),
                           owner_ids=frozenset({1}), state_directory=state, _env_file=None)
    updater = dataclasses.replace(Updater.for_settings(repo, settings), run=timed)
    plan = await updater.plan()
    print("REPLY 1:\\n" + describe(plan), flush=True)
    if isinstance(plan, Change):
        outcome = await updater.apply(plan, channel_id=11, requested_by=1)
        print("REPLY 2:\\n" + describe(outcome), flush=True)

asyncio.run(main())
"""

GOOD_MIGRATION = '''"""End-to-end demo: one new table. Expand-only.

Revision ID: 0002
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    op.create_table("e2e_demo", sa.Column("id", sa.Integer(), primary_key=True))


def downgrade() -> None:
    op.drop_table("e2e_demo")
'''


def say(text: str = "") -> None:
    print(text, flush=True)


def clean_env(**extra: str) -> dict[str, str]:
    dropped = {"VIRTUAL_ENV", "PYTHONPATH", "DISCORD_TOKEN", "DATABASE_URL", "STATE_DIRECTORY"}
    env = {name: value for name, value in os.environ.items() if name not in dropped}
    identity = {"GIT_AUTHOR_NAME": "e2e", "GIT_AUTHOR_EMAIL": "e2e@example.invalid", "GIT_COMMITTER_NAME": "e2e", "GIT_COMMITTER_EMAIL": "e2e@example.invalid"}
    # systemd sets INVOCATION_ID for a unit it runs. This script plays the service manager, so the bot must see one.
    return env | identity | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "INVOCATION_ID": "e2e"} | extra


def run(label: str, argv: list[str], *, cwd: Path, check: bool = True, **env: str) -> subprocess.CompletedProcess[str]:
    began = time.monotonic()
    result = subprocess.run(argv, cwd=cwd, env=clean_env(**env), capture_output=True, text=True, check=False)
    if label:
        TIMINGS.append((label, time.monotonic() - began))
    if check and result.returncode != 0:
        sys.exit(f"{' '.join(argv)} failed in {cwd}:\n{result.stdout}{result.stderr}")
    return result


def git(folder: Path, *args: str) -> str:
    assert folder != ROOT and ROOT not in folder.parents, f"refusing to run git in {folder}"
    return run("", ["git", *args], cwd=folder).stdout.strip()


def find_pg_bin() -> Path:
    if found := shutil.which("pg_ctl"):
        return Path(found).parent
    candidates = sorted(Path("/usr/lib/postgresql").glob("*/bin/pg_ctl"), key=lambda path: int(path.parts[-3]))
    if not candidates:
        sys.exit("PostgreSQL not found. The check needs initdb and pg_ctl.")
    return candidates[-1].parent


def push(upstream: Path, branch: str, files: dict[str, str], message: str, *, append: bool = False) -> str:
    for name, text in files.items():
        path = upstream / name
        path.write_text(path.read_text() + text if append else text)
    git(upstream, "add", "-A")
    git(upstream, "commit", "-m", message)
    git(upstream, "push", "origin", f"HEAD:refs/heads/{branch}")
    return git(upstream, "rev-parse", "HEAD")


def update(checkout: Path, work: Path, dsn: str, state: Path, label: str) -> str:
    python = checkout / ".venv" / "bin" / "python"
    began = time.monotonic()
    result = subprocess.run(
        [str(python), "-c", DRIVER, str(work), dsn, str(state)], cwd=checkout, env=clean_env(), capture_output=True, text=True, check=False
    )
    TIMINGS.append((label, time.monotonic() - began))
    say(result.stdout.rstrip())
    if result.returncode != 0:
        sys.exit(f"The update driver failed:\n{result.stderr}")
    return result.stdout


def start_bot(checkout: Path, work: Path, dsn: str, state: Path, label: str) -> tuple[int, str]:
    """Start the offline bot the way a service manager would, stop it once it has reported, and return its exit code and output."""
    python = checkout / ".venv" / "bin" / "python"
    began = time.monotonic()
    process = subprocess.Popen(
        [str(python), str(checkout / "tests" / "offline_bot.py"), dsn, str(work / "logs"), str(checkout)],
        cwd=work,
        env=clean_env(PYTHONPATH=str(checkout), STATE_DIRECTORY=str(state)),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert process.stdout is not None
    lines = []
    for line in process.stdout:
        lines.append(line)
        if line.startswith("REPORTED"):
            TIMINGS.append((label, time.monotonic() - began))
            process.send_signal(signal.SIGTERM)
    code = process.wait(timeout=60)
    if not any(line.startswith("REPORTED") for line in lines):
        TIMINGS.append((label, time.monotonic() - began))
    return code, "".join(lines)


def shown(output: str) -> str:
    """The lines of a bot run that matter here: the guard, the report, and the last line of a crash."""
    keep = ("rsc update guard:", "READY", "POSTED", "<@", "Reason:", "Last error:", "Dependencies", "No dependency", "The command list", "There is no record", "STOPPED")
    lines = [line.rstrip() for line in output.splitlines() if line.startswith(keep) or line.startswith("<https")]
    crash = [line.rstrip() for line in output.splitlines() if line and not line.startswith((" ", "[", "Traceback")) and "Error" in line.split(":")[0]]
    return "\n".join("    " + line for line in lines + crash[-1:])


def expect(condition: bool, what: str) -> None:
    say(f"  {'ok  ' if condition else 'FAIL'} {what}")
    if not condition:
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--work", type=Path, required=True, help="a folder to build everything in. It is emptied first if an earlier run made it")
    work: Path = parser.parse_args().work.resolve()
    if work == ROOT or ROOT in work.parents or work in ROOT.parents:
        sys.exit("The work folder must be outside this repository.")
    if work.exists() and any(work.iterdir()) and not (work / MARKER).exists():
        sys.exit(f"{work} is not empty and was not made by this script.")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    (work / MARKER).touch()

    base = run("", ["git", "rev-parse", "HEAD"], cwd=ROOT).stdout.strip()
    branch = "main"
    origin, upstream, checkout, state = work / "origin.git", work / "upstream", work / "checkout", work / "state"
    say(f"== Setup. Base commit {base[:7]} of {ROOT}")
    run("clone the repository", ["git", "clone", "--quiet", "--no-hardlinks", str(ROOT), str(upstream)], cwd=work)
    git(upstream, "checkout", "--quiet", "-B", branch, base)
    origin.mkdir()
    git(origin, "init", "--quiet", "--bare", f"--initial-branch={branch}")
    git(upstream, "remote", "set-url", "origin", str(origin))
    git(upstream, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}")
    git(work, "clone", "--quiet", str(origin), str(checkout))
    run("uv sync --locked in the new checkout (first install)", ["uv", "sync", "--locked"], cwd=checkout)

    pg_bin = find_pg_bin()
    # A Unix socket path is limited to about 107 bytes, so the cluster lives in a short folder under /tmp, as the test suite's does.
    cluster = Path(tempfile.mkdtemp(prefix="rsc-e2e-", dir="/tmp"))  # noqa: S108
    try:
        run("", [str(pg_bin / "initdb"), "-D", str(cluster / "data"), "-U", "postgres", "--auth=trust", "-E", "UTF8", "--no-sync"], cwd=work)
        options = f"-k {cluster} -c listen_addresses=''"
        run("", [str(pg_bin / "pg_ctl"), "-D", str(cluster / "data"), "-l", str(cluster / "log"), "-o", options, "-w", "start"], cwd=work)
        run("", [str(pg_bin / "createdb"), "-h", str(cluster), "-U", "postgres", "rsc"], cwd=work)
        dsn = f"postgresql://postgres@/rsc?host={cluster}"
        python = str(checkout / ".venv" / "bin" / "python")
        run("alembic upgrade head on the empty database", [python, "-m", "alembic", "upgrade", "head"], cwd=checkout, DATABASE_URL=dsn)
        scenarios(work, upstream, checkout, state, branch, base, dsn, python)
    finally:
        subprocess.run([str(pg_bin / "pg_ctl"), "-D", str(cluster / "data"), "-m", "immediate", "stop"], capture_output=True, check=False)
        shutil.rmtree(cluster, ignore_errors=True)

    say("\n== Timings")
    for label, seconds in TIMINGS:
        say(f"  {seconds:7.2f} s  {label}")
    say("\nEvery check passed.")


def revision(python: str, checkout: Path, dsn: str) -> str:
    return run("", [python, "-m", "alembic", "current"], cwd=checkout, DATABASE_URL=dsn).stdout.strip()


def scenarios(work: Path, upstream: Path, checkout: Path, state: Path, branch: str, base: str, dsn: str, python: str) -> None:
    pending = state / "pending_update.json"

    say("\n== 0. Nothing new on origin")
    output = update(checkout, work, dsn, state, "update with nothing new")
    expect(f"Already up to date. `{branch}` is at `{base[:7]}`." in output, "the reply says already up to date")

    say("\n== 1. A good commit with a migration")
    good = push(upstream, branch, {"rsc/db/migrations/versions/0002_e2e_demo.py": GOOD_MIGRATION}, "Add a demo table")
    output = update(checkout, work, dsn, state, "update to the good commit (all steps)")
    expect("The database schema changes, so a migration runs." in output, "the plan says the schema changes")
    expect(f"Every step passed. Restarting on `{good[:7]}` now." in output, "the reply says it is restarting")
    expect(git(checkout, "rev-parse", "HEAD") == good, "the checkout is at the new commit")
    expect("0002" in revision(python, checkout, dsn), "the database is at revision 0002")
    record = json.loads(pending.read_text())
    expect((record["state"], record["boot_attempts"], record["schema_changed"]) == ("restarting", 0, True), "the pending-update file says restarting")
    expect(oct(pending.stat().st_mode & 0o777) == "0o600", "the pending-update file is readable by its owner only")
    say("  The bot starts again:")
    code, output = start_bot(checkout, work, dsn, state, "restart after the good update, to the posted report")
    say(shown(output))
    expect(f"Updated `{base[:7]}..{good[:7]}`, 1 commit." in output, "the report names the range and the commit count")
    expect("A database migration ran." in output, "the report says a migration ran")
    expect("READY cog_loaded=True" in output and code == 0, "the bot started with its cog and stopped cleanly")
    expect(not pending.exists(), "the pending-update file is gone")
    code, output = start_bot(checkout, work, dsn, state, "a later restart")
    expect("POSTED" not in output and code == 0, "a later start posts nothing")

    say("\n== 2. A commit with a syntax error in a feature module")
    push(upstream, branch, {"rsc/welcome/welcome.py": "\ndef broken(:\n"}, "Break the welcome module", append=True)
    output = update(checkout, work, dsn, state, "update to the broken commit, with the rollback")
    expect(f"The update failed at `python -m rsc --check` and was rolled back to `{good[:7]}`." in output, "the reply names the failed step and the rollback")
    expect("SyntaxError" in output, "the reply shows the error")
    expect(git(checkout, "rev-parse", "HEAD") == good, "the checkout is back at the good commit")
    expect(git(checkout, "status", "--porcelain") == "", "the tree is clean")
    expect(not pending.exists(), "no pending-update file is left")
    code, output = start_bot(checkout, work, dsn, state, "restart on the rolled-back checkout")
    say(shown(output))
    expect("READY cog_loaded=True" in output and "POSTED" not in output and code == 0, "the bot still starts, and has nothing to report")

    say("\n== 3. A commit that passes the preflight and cannot start")
    git(upstream, "revert", "--no-edit", "HEAD")
    crash = "\n\nasync def _refuse_to_start(self):\n    raise RuntimeError('this build cannot start')\n\n\nStore.start = _refuse_to_start\n"
    bad = push(upstream, branch, {"rsc/db/store.py": crash}, "Make the store refuse to start", append=True)
    output = update(checkout, work, dsn, state, "update to the build that cannot start")
    expect(f"Every step passed. Restarting on `{bad[:7]}` now." in output, "the preflight cannot see it, so the update restarts")
    for attempt in (1, 2, 3, 4):
        code, output = start_bot(checkout, work, dsn, state, f"start {attempt} after the bad update")
        say(f"  Start {attempt}: exit code {code}")
        say(shown(output))
        if "READY" in output:
            break
    expect(attempt == 4, "starts 1 and 2 crashed, start 3 rolled back, start 4 ran")
    expect(f"The update to `{bad[:7]}` failed to start and was rolled back to `{good[:7]}`." in output, "the report says it was rolled back")
    expect("Reason: It did not come up in 2 starts." in output, "the report gives the reason")
    expect(git(checkout, "rev-parse", "HEAD") == good, "the checkout is back at the good commit")
    expect(git(checkout, "status", "--porcelain") == "", "the tree is clean")
    expect(not pending.exists(), "the pending-update file is gone")
    expect("0002" in revision(python, checkout, dsn), "the database stays at revision 0002, and the old code runs on it")


if __name__ == "__main__":
    main()
