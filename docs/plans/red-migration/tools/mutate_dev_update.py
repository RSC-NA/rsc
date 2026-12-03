"""Phase 4 mutation check: break one behaviour of the owner commands or the entry point at a time and show which tests notice.

    python3 -I docs/plans/red-migration/tools/mutate_dev_update.py [text]

It covers `/dev update`, `/dev sync`, the console log, `--debug` and `/userinfo`. With `text`, only
the mutations whose name contains it are run.

Each mutation edits one source file, runs the tests that cover that code, and puts the file
back. It prints the tests that failed. A mutation no test notices is printed as SURVIVED, and the
exit code is then 1. Run it on a clean tree, because it rewrites files under rsc/ while it runs.
The tests it runs use throwaway git repositories, so a broken updater never touches this one.
"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
TESTS = [
    "tests/test_bootguard.py", "tests/test_update.py", "tests/test_dev_update.py", "tests/test_entrypoint.py", "tests/test_bot.py",
    "tests/test_logsetup.py", "tests/test_utils_userinfo.py",
]

MUTATIONS = [
    ("a start of the new build is not counted", "rsc/bootguard.py",
     "boot_attempts=pending.boot_attempts + 1)", "boot_attempts=pending.boot_attempts)"),
    ("the guard gives up one start later", "rsc/bootguard.py",
     "MAX_BOOT_ATTEMPTS = 3\n", "MAX_BOOT_ATTEMPTS = 4\n"),
    ("the guard resets a checkout that someone moved by hand", "rsc/bootguard.py",
     "    if head.output.strip() not in (old, new):\n", "    if False:\n"),
    ("a rollback leaves the new build's dependencies installed", "rsc/bootguard.py",
     "    sync = run_command([tools.uv, \"sync\", \"--locked\"], cwd=repo, timeout=SYNC_TIMEOUT)\n",
     "    sync = CommandResult(0, \"\")\n"),
    ("a rollback that failed is recorded as done", "rsc/bootguard.py",
     "    if problem is not None:\n        _say(f\"The update to {new[:7]} is not rolled back yet.",
     "    if False:\n        _say(f\"The update to {new[:7]} is not rolled back yet."),
    ("an unreadable record stops the bot from starting", "rsc/bootguard.py",
     "        _say(f\"{state_dir / PENDING_UPDATE_FILE} cannot be read ({exc}). Starting without it.\")\n        return False\n",
     "        raise\n"),
    ("a bot that died while applying an update is left on the new commit", "rsc/bootguard.py",
     "    if pending.state is UpdateState.APPLYING:\n", "    if False:\n"),
    ("an interrupted rollback is not finished on the next start", "rsc/bootguard.py",
     "    if pending.state is UpdateState.ROLLING_BACK:\n", "    if False:\n"),
    ("the token is handed to subprocesses", "rsc/bootguard.py",
     "WITHHELD_VARIABLES = frozenset({\"DISCORD_TOKEN\", \"DATABASE_URL\"})", "WITHHELD_VARIABLES = frozenset({\"DATABASE_URL\"})"),
    ("a timeout stops the program but not what it started", "rsc/bootguard.py",
     "            os.killpg(process.pid, signal.SIGKILL)\n", "            process.kill()\n"),
    ("the state files are readable by everyone", "rsc/bootguard.py",
     "        Path(temporary).replace(path)\n", "        Path(temporary).replace(path)\n        path.chmod(0o644)\n"),
    ("a state file is written in place, not renamed into place", "rsc/bootguard.py",
     "    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f\".{path.name}.\")\n",
     "    path.touch()\n    descriptor, temporary = os.open(path, os.O_WRONLY | os.O_TRUNC), str(path)\n"),
    ("a commit that is not a full hash is accepted from the record", "rsc/bootguard.py",
     "not _SHA.fullmatch(getattr(pending, name))]", "False]"),
    ("the settings and the guard resolve the state directory separately", "rsc/config.py",
     "            return cls(_env_file=env_file, state_directory=state_directory)\n", "            return cls(_env_file=env_file)\n"),
    ("secrets are left in the output shown in Discord", "rsc/update.py",
     "        text = text.replace(secret, REDACTED)\n", "        pass\n"),
    ("the whole output is shown, not its tail", "rsc/update.py",
     "    return \"\\n\".join(lines).replace(\"```\", \"`\\u200b``\")[-TAIL_CHARACTERS:]", "    return scrub(text, secrets)"),
    ("a dirty checkout is updated anyway", "rsc/update.py",
     "        if status := await self._git(tools, Step.CHECKOUT, \"status\", \"--porcelain\"):\n", "        if status := \"\":\n"),
    ("a detached HEAD is not refused", "rsc/update.py",
     "        if head.returncode == 1:\n            return DetachedHead()\n", ""),
    ("diverged history is not refused", "rsc/update.py",
     "        if ancestor.returncode == 1:\n", "        if False:\n"),
    ("the update follows master whatever branch is checked out", "rsc/update.py",
     "f\"+refs/heads/{branch}:{remote_ref}\"", "f\"+refs/heads/master:{remote_ref}\""),
    ("a failed step leaves the new commit checked out", "rsc/update.py",
     "                return await self._undo(step, result.output, pending, tools)\n",
     "                return StepFailed(step, tail(result.output, self.secrets))\n"),
    ("the migration is not given the bot's database URL", "rsc/update.py",
     "{\"DATABASE_URL\": self.database_url}", "{}"),
    ("the preflight is skipped", "rsc/update.py",
     "            (Step.PREFLIGHT, [tools.python, \"-m\", \"rsc\", \"--check\"], {}),\n", ""),
    ("the update is not recorded before the checkout changes", "rsc/update.py",
     "        if problem := await self._record(pending):\n            return StepFailed(Step.RECORD, problem)\n", ""),
    ("the record is never moved to restarting", "rsc/update.py",
     "        if problem := await self._record(restarting):\n            return await self._undo(Step.RECORD, problem, pending, tools)\n", ""),
    ("the record of a rolled-back update is kept after the reply", "rsc/update.py",
     "            await asyncio.to_thread(bootguard.delete_pending, self.state_dir)\n", "            pass\n"),
    ("the record is dropped only after the report is posted", "rsc/update.py",
     "    bootguard.delete_pending(state_dir)\n    try:\n        await send(found)\n",
     "    try:\n        await send(found)\n        bootguard.delete_pending(state_dir)\n"),
    ("a rolled-back update is reported as a success", "rsc/update.py",
     "    if pending.state is UpdateState.ROLLED_BACK:\n", "    if False:\n"),
    ("the report never asks for a sync", "rsc/update.py",
     "    if sync is SyncRecord.STALE:\n", "    if False:\n"),
    ("a compare link keeps the credentials in the remote URL", "rsc/update.py",
     "(?:https://(?:[^@/]+@)?github\\.com/|", "(?:https://((?:[^@/]+@)?github\\.com)/|"),
    ("the report is posted on every READY", "rsc/dev.py",
     "        self._reported = True\n", ""),
    ("a second update runs beside the first", "rsc/dev.py",
     "        if self._updating.locked():\n", "        if False:\n"),
    ("anyone may run /dev update", "rsc/dev.py",
     "    @app_commands.check(_is_owner)\n    async def update(", "    async def update("),
    ("the bot keeps running after a successful update", "rsc/dev.py",
     "                await self.bot.close()\n", ""),
    ("a result is lost when the interaction has expired", "rsc/dev.py",
     "                await self.bot.get_partial_messageable(channel_id).send(view=card)\n", "                pass\n"),
    ("a cog that fails on the updated code waits for more starts", "rsc/bot.py",
     "            if await self._roll_back_update(exc):\n", "            if False:\n"),
    ("a sync is not recorded", "rsc/bot.py",
     "            bootguard.write_private(self.settings.state_directory / SYNCED_HASH_FILE, command_list_hash(self.tree))\n", "            pass\n"),
    ("settings the new build cannot use leave the bot down", "rsc/launch.py",
     "        return EXIT_ERROR if bootguard.roll_back_failed_start(state_dir, checkout, problem) else EXIT_CONFIG\n",
     "        return EXIT_CONFIG\n"),
    ("a crash of the new build is not kept for the report", "rsc/launch.py",
     "        bootguard.record_failed_start(settings.state_directory, stopped.problem)\n", "        pass\n"),
    ("the bot is imported before the guard runs", "rsc/__main__.py",
     "from rsc import bootguard\n", "from rsc import bootguard, launch  # noqa: F401\n"),
    ("the preflight counts as a start", "rsc/__main__.py",
     "    if args.check:\n", "    if args.check and not bootguard.guard_start(bootguard.state_directory(), checkout):\n"),
    ("the guard does not run at start", "rsc/__main__.py",
     "    if bootguard.guard_start(state_dir, checkout):\n", "    if False:\n"),
    ("a sync does not read Discord's list first", "rsc/bot.py",
     "        before = {command.name for command in await self.tree.fetch_commands()}\n", "        before: set[str] = set()\n"),
    ("a refused sync is a green card", "rsc/dev.py",
     "            return _card(\"Not synced\", str(exc), colour=discord.Colour.red())\n",
     "            return _card(\"Not synced\", str(exc), colour=discord.Colour.green())\n"),
    ("a sync Discord rejects is an error in the command", "rsc/dev.py",
     "        except discord.HTTPException as exc:\n            log.exception(\"Discord rejected the command sync.\")\n",
     "        except discord.LoginFailure as exc:\n            log.exception(\"Discord rejected the command sync.\")\n"),
    ("the waiting card is never turned into the result", "rsc/dev.py",
     "                await waiting.edit(view=await sync)\n", "                await sync\n"),
    ("a second sync runs beside the first", "rsc/dev.py",
     "        if self._syncing.locked():\n", "        if False:\n"),
    ("a slow sync shows nothing until Discord answers", "rsc/dev.py",
     "                await asyncio.wait({sync}, timeout=SLOW_SYNC_SECONDS)\n", "                await asyncio.wait({sync})\n"),
    ("a sync is never counted as a recent one", "rsc/bot.py",
     "        self._last_sync = datetime.now(UTC)\n", "        pass\n"),
    ("a sync counts as recent for ever", "rsc/bot.py",
     "        return ready if ready > datetime.now(UTC) else None\n", "        return ready\n"),
    ("--debug is ignored", "rsc/launch.py",
     "\"DEBUG\" if debug else settings.log_level", "settings.log_level"),
    ("a pipe gets the rich console", "rsc/logsetup.py",
     "    if not sys.stdout.isatty():\n", "    if False:\n"),
    ("a terminal gets the plain console", "rsc/logsetup.py",
     "    if not sys.stdout.isatty():\n", "    if True:\n"),
    ("a terminal traceback shows local variables", "rsc/logsetup.py",
     "        tracebacks_show_locals=False,\n", "        tracebacks_show_locals=True,\n"),
    ("square brackets in a message are read as style tags", "rsc/logsetup.py",
     "        markup=False,\n", "        markup=True,\n"),
    ("a terminal leaves out a repeated time", "rsc/logsetup.py",
     "        omit_repeated_times=False,\n", "        omit_repeated_times=True,\n"),
    ("a change of Python version is updated anyway", "rsc/update.py",
     "        if PYTHON_VERSION_FILE in changed:\n", "        if False:\n"),
    ("a rolled-back update is reported on a green card", "rsc/update.py",
     "        return Report(pending.channel_id, pending.requested_by, \"\\n\".join(lines), Status.FAILED)\n",
     "        return Report(pending.channel_id, pending.requested_by, \"\\n\".join(lines), Status.OK)\n"),
    ("a refusal and a failed step are shown on a green card", "rsc/update.py",
     "    return Status.FAILED\n", "    return Status.OK\n"),
    ("the plan is shown as finished", "rsc/update.py",
     "        case Change():\n            return Status.IN_PROGRESS\n", "        case Change():\n            return Status.OK\n"),
    ("the report cannot notify the owner it mentions", "rsc/dev.py",
     "allowed_mentions=discord.AllowedMentions(users=[discord.Object(report.requested_by)]),",
     "allowed_mentions=discord.AllowedMentions.none(),"),
    ("the report may notify anyone it names", "rsc/dev.py",
     "allowed_mentions=discord.AllowedMentions(users=[discord.Object(report.requested_by)]),",
     "allowed_mentions=discord.AllowedMentions(users=True),"),
    ("an update reply is private", "rsc/dev.py",
     "            await interaction.followup.send(view=card)\n", "            await interaction.followup.send(view=card, ephemeral=True)\n"),
    ("/userinfo reads the status from the member the interaction carries", "rsc/utils/utils.py",
     "        member = guild.get_member(member.id) or member\n", ""),
    ("LLM payloads reach the console", "rsc/logsetup.py",
     "    for handler in (_console_handler(formatter), main):\n        handler.addFilter(shared_filter)\n",
     "    for handler in (_console_handler(formatter), main):\n        main.addFilter(shared_filter)\n"),
]

for name, rel, old, _ in MUTATIONS:
    found = (ROOT / rel).read_text().count(old)
    assert found == 1, f"{name}: the text to replace appears {found} times in {rel}"

chosen = [mutation for mutation in MUTATIONS if all(text in mutation[0] for text in sys.argv[1:])]
survived = 0
for name, rel, old, new in chosen:
    path = ROOT / rel
    original = path.read_text()
    assert original.count(old) == 1, (name, original.count(old))
    path.write_text(original.replace(old, new))
    try:
        run = subprocess.run(
            ["uv", "run", "pytest", "-q", "-n", "8", "-p", "no:cacheprovider", *TESTS],
            cwd=ROOT,
            capture_output=True,
            text=True,
            # The shell may export another checkout's venv, which uv would then complain about.
            env={k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"},
        )
    finally:
        path.write_text(original)
    failed = [line.split(" - ")[0].removeprefix("FAILED ").removeprefix("ERROR ") for line in run.stdout.splitlines() if line.startswith(("FAILED", "ERROR"))]
    verdict = "CAUGHT" if failed else "SURVIVED"
    survived += not failed
    print(f"{verdict}: {name} ({len(failed)} failing)", flush=True)
    for test in failed[:3]:
        print(f"    {test}", flush=True)
    if not failed:
        print(run.stdout[-400:], flush=True)
print(f"{len(chosen) - survived}/{len(chosen)} caught")
sys.exit(1 if survived else 0)
