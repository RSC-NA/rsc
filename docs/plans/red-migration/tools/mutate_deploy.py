"""Phase 5 mutation check: break one behaviour of the deployment files or the two startup checks at a time and show what notices.

    python3 -I docs/plans/red-migration/tools/mutate_deploy.py [--image] [text]

It covers `/healthz`, the schema check at startup, `/dev update` with no checkout, the systemd
unit, compose.yaml, the build context and scripts/db_backup.sh. With `text`, only the mutations
whose name contains it are run.

Each mutation edits one file, runs the tests that cover it, and puts the file back. It prints
the tests that failed. A mutation nothing notices is printed as SURVIVED, and the exit code is
then 1. Run it on a clean tree, because it rewrites files while it runs.

`--image` adds the mutations of the Dockerfile. Each one builds the image under a throwaway tag
and runs scripts/check_image.sh on it, so it needs Docker and takes about a minute more. The
tag is removed at the end. Nothing else here starts a container. The compose tests only run
`docker compose config`, with a project name of their own.
"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
IMAGE_TAG = "rsc-bot-mutation-check"

HEALTH = ["tests/test_health.py", "tests/test_startup.py"]
SCHEMA = ["tests/test_schema_check.py"]
UNIT = ["tests/test_deploy_unit.py"]
COMPOSE = ["tests/test_deploy_compose.py"]
BACKUP = ["tests/test_db_backup.py"]
UPDATE = ["tests/test_update.py"]

MUTATIONS = [
    ("healthz answers 200 with the database down", "rsc/health.py", HEALTH,
     "        if not await _answers(ping_database, database_timeout):\n", "        if False:\n"),
    ("healthz answers 200 before the gateway is ready", "rsc/health.py", HEALTH,
     "        failed = [] if gateway_ready() else [\"gateway\"]\n", "        failed = []\n"),
    ("healthz waits for a probe that is slow to give up", "rsc/health.py", HEALTH,
     "        probe.cancel()\n", "        probe.cancel()\n        await asyncio.wait({probe})\n"),
    ("healthz has no time limit on the database", "rsc/health.py", HEALTH,
     "    done, _ = await asyncio.wait({probe}, timeout=within)\n", "    done, _ = await asyncio.wait({probe})\n"),
    ("healthz answers 200 for a probe that raised", "rsc/health.py", HEALTH,
     "    if (error := probe.exception()) is not None:\n", "    if (error := probe.exception()) is not None and False:\n"),
    ("the listener has no healthz route", "rsc/core.py", HEALTH,
     "        self._web_app.router.add_get(HEALTH_PATH, healthz(self.bot.is_ready, self.bot.store.ping))\n", ""),
    ("healthz is not told about the bot's gateway", "rsc/core.py", HEALTH,
     "healthz(self.bot.is_ready, self.bot.store.ping)", "healthz(lambda: True, self.bot.store.ping)"),
    ("every passing probe is written to the access log", "rsc/core.py", HEALTH,
     "web.AppRunner(self._web_app, access_log_class=QuietHealthAccessLogger)", "web.AppRunner(self._web_app)"),
    ("a failing probe is left out of the access log too", "rsc/health.py", HEALTH,
     "        if request.path == HEALTH_PATH and response.status == 200:\n", "        if request.path == HEALTH_PATH:\n"),
    ("the probe keeps its pooled connection", "rsc/db/engine.py", HEALTH,
     "        async with self._engine.connect() as conn:\n            await conn.execute(text(\"SELECT 1\"))\n",
     "        conn = await self._engine.connect()\n        await conn.execute(text(\"SELECT 1\"))\n"),

    ("the bot starts on a schema that is behind", "rsc/db/schema.py", SCHEMA,
     "    if state is Schema.BEHIND:\n", "    if False:\n"),
    ("a database ahead of the code is refused", "rsc/db/schema.py", SCHEMA,
     "    return Schema.BEHIND if database <= known else Schema.AHEAD\n", "    return Schema.BEHIND\n"),
    ("a database ahead of the code starts with no log line", "rsc/db/schema.py", SCHEMA,
     "    if state is Schema.AHEAD:\n", "    if False:\n"),
    ("a database at the newest revision is refused", "rsc/db/schema.py", SCHEMA,
     "    if database == heads:\n        return Schema.CURRENT\n", ""),
    ("the store starts without checking the schema", "rsc/db/store.py", SCHEMA,
     "            await check_schema(self._db)\n", ""),
    ("a schema that is behind is retried by the service manager", "rsc/launch.py", SCHEMA,
     "        return Stopped(EXIT_CONFIG, str(exc))\n", "        return Stopped(EXIT_ERROR, str(exc))\n"),
    ("a schema that is behind is logged with a traceback", "rsc/launch.py", SCHEMA,
     "        log.critical(str(exc))\n", "        log.critical(str(exc), exc_info=True)\n"),

    ("a bot with no checkout is told that git and uv are missing", "rsc/update.py", UPDATE,
     "        if not (self.repo / \".git\").exists():\n", "        if False:\n"),

    ("the unit restarts the bot on exit code 2", "deploy/rsc-bot.service", UNIT,
     "RestartPreventExitStatus=2\n", ""),
    ("the unit does not restart the bot after an update", "deploy/rsc-bot.service", UNIT,
     "Restart=always\n", "Restart=on-failure\n"),
    ("the unit has a start limit", "deploy/rsc-bot.service", UNIT,
     "StartLimitIntervalSec=0\n", ""),
    ("the unit lets an update install the dev group", "deploy/rsc-bot.service", UNIT,
     "Environment=UV_NO_DEV=1\n", ""),
    ("the unit leaves uv off the PATH", "deploy/rsc-bot.service", UNIT,
     "PATH=${HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin", "PATH=/usr/local/bin:/usr/bin:/bin"),
    ("the unit runs the system python", "deploy/rsc-bot.service", UNIT,
     " .venv/bin/python -m rsc\n", " /usr/bin/python3 -m rsc\n"),
    ("the unit passes -O", "deploy/rsc-bot.service", UNIT,
     " .venv/bin/python -m rsc\n", " .venv/bin/python -O -m rsc\n"),
    ("the unit's state directory is open to other users", "deploy/rsc-bot.service", UNIT,
     "StateDirectoryMode=0700\n", "StateDirectoryMode=0755\n"),
    ("the unit's logs are open to other users", "deploy/rsc-bot.service", UNIT,
     "LogsDirectoryMode=0700\n", "LogsDirectoryMode=0755\n"),
    ("the unit's logs go to the checkout", "deploy/rsc-bot.service", UNIT,
     "Environment=LOG_DIR=/var/log/rsc-bot\n", ""),
    ("the unit makes the home directory read-only", "deploy/rsc-bot.service", UNIT,
     "ProtectSystem=full\n", "ProtectSystem=full\nProtectHome=read-only\n"),
    ("the unit makes the whole file system read-only", "deploy/rsc-bot.service", UNIT,
     "ProtectSystem=full\n", "ProtectSystem=strict\n"),
    ("the unit kills only the main process on stop", "deploy/rsc-bot.service", UNIT,
     "Restart=always\n", "Restart=always\nKillMode=process\n"),
    ("the unit holds the token", "deploy/rsc-bot.service", UNIT,
     "Environment=UV_NO_DEV=1\n", "Environment=UV_NO_DEV=1\nEnvironment=DISCORD_TOKEN=abc\n"),
    ("the unit has a misspelt setting that systemd ignores", "deploy/rsc-bot.service", UNIT,
     "PrivateTmp=true\n", "PrivatTmp=true\n"),
    ("the unit starts before docker", "deploy/rsc-bot.service", UNIT,
     "After=network-online.target docker.service\n", "After=network-online.target\n"),

    ("the bot's port is published on all interfaces", "compose.yaml", COMPOSE,
     "      - \"127.0.0.1:${WEB_PORT:-8008}:8008\"\n", "      - \"${WEB_PORT:-8008}:8008\"\n"),
    ("the database port is published on all interfaces", "compose.yaml", COMPOSE,
     "      - \"127.0.0.1:${POSTGRES_PORT:-5432}:5432\"\n", "      - \"${POSTGRES_PORT:-5432}:5432\"\n"),
    ("the bot's port is published on 0.0.0.0 by name", "compose.yaml", COMPOSE,
     "      - \"127.0.0.1:${WEB_PORT:-8008}:8008\"\n", "      - \"0.0.0.0:${WEB_PORT:-8008}:8008\"\n"),
    ("the bot container starts with the database", "compose.yaml", COMPOSE,
     "    profiles: [bot]\n", ""),
    ("the project name follows the folder", "compose.yaml", COMPOSE,
     "name: rsc-bot\n", ""),
    ("the bot container uses the host's database URL", "compose.yaml", COMPOSE,
     "      DATABASE_URL: postgresql://rsc:${POSTGRES_PASSWORD:?set POSTGRES_PASSWORD in .env}@db:5432/rsc\n", ""),
    ("the bot container starts before the database is healthy", "compose.yaml", COMPOSE,
     "        condition: service_healthy\n", "        condition: service_started\n"),
    ("the bot container does not migrate", "compose.yaml", COMPOSE,
     "    command: [\"sh\", \"-c\", \"alembic upgrade head && exec python -m rsc\"]\n", ""),
    ("the bot container keeps its state in the container", "compose.yaml", COMPOSE,
     "      - botstate:/var/lib/rsc-bot\n", ""),
    ("the bot container takes its state folder from the host's .env", "compose.yaml", COMPOSE,
     "      STATE_DIRECTORY: /var/lib/rsc-bot\n", ""),
    ("the bot container listens on its own loopback", "compose.yaml", COMPOSE,
     "      WEB_HOST: 0.0.0.0\n", ""),
    ("the build context takes every file", ".dockerignore", COMPOSE,
     "*\n!.python-version\n", "!.python-version\n"),
    ("the build context takes .env", ".dockerignore", COMPOSE,
     "!uv.lock\n", "!uv.lock\n!.env\n"),

    ("the backup overwrites the old dump before the new one is complete", "scripts/db_backup.sh", BACKUP,
     "partial=\"$(mktemp \"$dump.XXXXXX\")\"\n", "partial=\"$dump\"\n"),
    ("the backup carries on after a failed dump", "scripts/db_backup.sh", BACKUP,
     "set -euo pipefail\n", "set -uo pipefail\n"),
    ("the backup does not check that the file is a dump", "scripts/db_backup.sh", BACKUP,
     "docker compose exec -T db pg_restore --list <\"$partial\" >/dev/null\n", ""),
    ("the dump is readable by other users", "scripts/db_backup.sh", BACKUP,
     "chmod 600 \"$partial\"\n", "chmod 644 \"$partial\"\n"),
    ("the backup folder is readable by other users", "scripts/db_backup.sh", BACKUP,
     "umask 077\n", "umask 022\n"),
    ("the backup leaves its temporary file behind", "scripts/db_backup.sh", BACKUP,
     "trap 'rm -f \"$partial\"' EXIT\n", ""),
    ("the backup overwrites Red's object in the bucket", "scripts/db_backup.sh", BACKUP,
     "gs://rsc-storage-bucket/rsc_bot_db.dump}", "gs://rsc-storage-bucket/rsc_bot_backup.tar.gz}"),
    ("the backup is a plain SQL dump", "scripts/db_backup.sh", BACKUP,
     " --format=custom ", " "),
    ("the backup does not upload", "scripts/db_backup.sh", BACKUP,
     "gcloud storage cp \"$dump\" \"$object\"\n", ""),
    ("the backup uploads before the dump is in place", "scripts/db_backup.sh", BACKUP,
     "chmod 600 \"$partial\"\nmv -f \"$partial\" \"$dump\"\n",
     "chmod 600 \"$partial\"\ngcloud storage cp \"$dump\" \"$object\"\nmv -f \"$partial\" \"$dump\"\n"),
    ("the backup keeps no dated copy", "scripts/db_backup.sh", BACKUP,
     "ln -f \"$dump\" \"$backup_dir/rsc_bot_db.$(date +%F).dump\"\n", ""),
    ("the backup never removes an old dated copy", "scripts/db_backup.sh", BACKUP,
     " | sort -r | tail -n \"+$((keep + 1))\" | xargs -r rm -f\n", " >/dev/null\n"),
]

IMAGE_MUTATIONS = [
    ("the image runs as root", "Dockerfile", "USER rsc\n", ""),
    ("the image has the dev dependency group", "Dockerfile", "    UV_NO_DEV=1 \\\n", ""),
    ("the image has no health check", "Dockerfile",
     "HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \\\n"
     "    CMD [\"python\", \"-c\", \"import urllib.request; urllib.request.urlopen('http://127.0.0.1:8008/healthz', timeout=4)\"]\n", ""),
    ("the bot's user owns the code in the image", "Dockerfile",
     "COPY rsc ./rsc\n", "COPY --chown=rsc:rsc rsc ./rsc\nRUN chown rsc /app\n"),
    ("the image cannot write its state folder", "Dockerfile",
     "    && install -d -o rsc -g rsc -m 0700 /var/lib/rsc-bot /var/log/rsc-bot\n", "    && install -d -m 0755 /var/lib/rsc-bot /var/log/rsc-bot\n"),
    ("the image is missing the migrations' settings file", "Dockerfile", "COPY alembic.ini ./\n", ""),
    ("the image holds a file that is not the code", "Dockerfile", "COPY alembic.ini ./\n", "COPY alembic.ini uv.lock ./\n"),
    ("the image does not hold the bot's code", "Dockerfile", "COPY rsc ./rsc\n", "RUN mkdir rsc\n"),
]

ENV = {name: value for name, value in os.environ.items() if name != "VIRTUAL_ENV"}


def tests_notice(tests: list[str]) -> tuple[list[str], str]:
    run = subprocess.run(
        ["uv", "run", "pytest", "-q", "-n", "4", "-p", "no:cacheprovider", *tests],
        cwd=ROOT,
        capture_output=True,
        text=True,
        # The shell may export another checkout's venv, which uv would then complain about.
        env=ENV,
    )
    failed = [line.split(" - ")[0].removeprefix("FAILED ").removeprefix("ERROR ") for line in run.stdout.splitlines() if line.startswith(("FAILED", "ERROR"))]
    return failed, run.stdout[-400:]


def image_check_notices(_: list[str]) -> tuple[list[str], str]:
    build = subprocess.run(["docker", "build", "-q", "-t", IMAGE_TAG, "."], cwd=ROOT, capture_output=True, text=True)
    if build.returncode != 0:
        return ["docker build"], build.stderr[-400:]
    check = subprocess.run(["scripts/check_image.sh", IMAGE_TAG], cwd=ROOT, capture_output=True, text=True)
    lines = (check.stdout + check.stderr).strip().splitlines()
    return ([f"scripts/check_image.sh: {lines[-1] if lines else 'failed'}"], "") if check.returncode != 0 else ([], check.stdout[-400:])


arguments = sys.argv[1:]
with_image = "--image" in arguments
wanted = [text for text in arguments if text != "--image"]
runs = [(name, rel, old, new, tests, tests_notice) for name, rel, tests, old, new in MUTATIONS]
if with_image:
    runs += [(name, rel, old, new, [], image_check_notices) for name, rel, old, new in IMAGE_MUTATIONS]

for name, rel, old, _, _, _ in runs:
    found = (ROOT / rel).read_text().count(old)
    assert found == 1, f"{name}: the text to replace appears {found} times in {rel}"

chosen = [run for run in runs if all(text in run[0] for text in wanted)]
survived = 0
try:
    for name, rel, old, new, tests, notices in chosen:
        path = ROOT / rel
        original = path.read_text()
        path.write_text(original.replace(old, new))
        try:
            failed, tail = notices(tests)
        finally:
            path.write_text(original)
        verdict = "CAUGHT" if failed else "SURVIVED"
        survived += not failed
        print(f"{verdict}: {name} ({len(failed)} failing)", flush=True)
        for test in failed[:3]:
            print(f"    {test}", flush=True)
        if not failed:
            print(tail, flush=True)
finally:
    if with_image:
        subprocess.run(["docker", "rmi", "-f", IMAGE_TAG], capture_output=True)
print(f"{len(chosen) - survived}/{len(chosen)} caught")
sys.exit(1 if survived else 0)
