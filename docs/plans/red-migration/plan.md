# Red migration plan

Moves the bot off Red-DiscordBot (issue #10). After the migration the bot runs on plain discord.py, keeps its settings and state in PostgreSQL, and updates itself from Discord with `/dev update`. Production keeps running from a uv venv under systemd at cutover. The branch also ships a Dockerfile and a compose service for the bot, for a later move into a container.

All work lands on the `migrate-off-red` branch. Nothing touches production until the operator runs the cutover guide.

## Status

| Phase | State |
|---|---|
| 0. Validate the issue against real data | Done. See [validation.md](validation.md) |
| 1. Database scaffold | Done. `rsc/db/`, baseline migration, importer. Design in [data-layer.md](data-layer.md) |
| 2. Port Config to the database | Done. 2a ported the 58 settings keys, 2b the 31 state keys and deleted Red `Config`. See [handoff-phase-2b.md](handoff-phase-2b.md) |
| 2c. LLM cap reservation, importer guard, usage pruning | Done. `LlmUsage.reserve`, `--apply --force`, and `prune_llm_usage` in the retire-audit loop |
| 3a. Replace the Red runner | Done. `RSCBot`, `python -m rsc`, `BotSettings`, `RSCTree`, logging, the codemod, the command allowlist and `/dev sync`. Red is removed and `scripts/red_remaining.py --gate` exits 0 |
| 3b. The bot-owned API service | Done. `ApiService` in `rsc/api.py` |
| 4. Self-update from Discord | Done. `/dev update`, the update guard, the report after the restart. See [What Phase 4 settled](#what-phase-4-settled) |
| 5. Deployment files | Done. `deploy/rsc-bot.service`, `compose.yaml`, `Dockerfile`, `scripts/db_backup.sh`, `GET /healthz`, the schema check at startup. See [What Phase 5 settled](#what-phase-5-settled) |
| 6. Cutover guide | Done. [docs/migration-from-red.md](../../migration-from-red.md) and [docs/member-data.md](../../member-data.md). Not yet run on a host |
| Catch-up with `master`, 2026-12-01 | Steps 1 to 6 done, steps 7 and 8 open. See [Catch-up with master](#catch-up-with-master-december-2026) |

The decision trail is [decisions.tsv](decisions.tsv). `uv run python scripts/red_remaining.py` prints what is left of Red in the code, and `--gate` has exited 0 since Phase 3a. The migration is done when production has been cut over with the guide from Phase 6.

## Decisions

| Decision | Choice | Why |
|---|---|---|
| Database | PostgreSQL 17 through SQLAlchemy 2 async (`asyncpg`) and Alembic | `/dev update` runs migrations in a subprocess while the bot holds connections, and scripts can read live data. Chosen by the operator. |
| Where Postgres runs | A `postgres:17` compose service bound to `127.0.0.1:5432` | Pins the version and stays out of the host's apt packages. The same compose file serves local development and CI. |
| Where the bot runs at cutover | uv venv under systemd, as today | The cutover already changes the framework, the storage and the logging. Keeping the process model the same leaves one less thing to suspect on match night. A bot Dockerfile and compose service ship on the branch for later. |
| Phase order | Database first while Red still runs the bot, then the runner | Red's `Config` needs Red's runner. Porting storage first means no temporary shim to bootstrap `Config` without Red, and each phase stays runnable on the dev bot with real data. The issue proposed the reverse order. |
| Command sync | An explicit allowlist, seeded from production's 62 enabled commands | Production hides `devtest`, `mod`, `staff`, `leagueinfo`, `clearavailability` and `clearallavailability`. Syncing the whole tree would publish them. |
| Logs | Rotating files on disk plus stdout | The operator requires on-disk files. Red keeps 1 MB x 9 parts today, about a month of production history. |
| Owners | `OWNER_IDS` from the environment, required at startup | Production passes `--owner` with one ID. discord.py would otherwise treat every team admin as an owner. |

## Phase 1. Database scaffold

1. Add `sqlalchemy[asyncio]`, `asyncpg` and `alembic` to the runtime dependencies.
2. Add `compose.yaml` with a `db` service (`postgres:17`, named volume, `pg_isready` healthcheck, `127.0.0.1:5432`).
3. Design the schema and the data-access layer with the architect skill. The design has to cover every group and key in validation.md, the per-tier `PermFAPoll` key, the `LLMUsage` user 0 bucket, list state as child tables, and transactions for the read-modify-write sites in AUDIT H-7 and H-17.
4. Add the models, the Alembic baseline, the engine and session factory, and a pytest fixture that runs each test against a fresh Postgres database.
5. Run Postgres in CI as a service container.

Check: `alembic upgrade head` on an empty database, then `alembic downgrade base`, both succeed. The test suite passes.

## Phase 2. Port Config to the database

1. `scripts/import_red_settings.py` (landed in Phase 1) reads `cogs/RSC/settings.json` without Red, accounts for every stored key, and loads it in one transaction. Against the production backup it imported 546 keys, defaulted 4, listed the 2 stale keys, and a second `--apply` changed 0 rows.
2. Port the call sites one settings group at a time. Each group is one commit, and the bot still runs on Red after each one.
3. Delete `self.config`, the `Config.get_conf` call and the `Group` imports.

Check: `scripts/red_remaining.py` reports 0 Config calls. The dev bot runs on Red against the imported dev data, and every settings command reads and writes the database.

## Phase 2c. Close the gaps the storage port left

1. Reserve an LLM question before the agent runs and release it when the agent fails, so concurrent questions cannot overshoot the guild or user daily cap. A question whose answer crashes mid-flight still costs that member one question.
2. `scripts/import_red_settings.py --apply` refuses a database that already holds data unless `--force` is passed.
3. The daily retire-audit loop prunes `llm_usage` rows older than 90 days.

Check: a test admits exactly the cap under concurrent questions. A second `--apply` without `--force` exits non-zero and writes nothing.

## Phase 3. Replace the Red runner

1. Add `RSCBot(commands.AutoShardedBot)` and `python -m rsc`. It sets `allowed_mentions=AllowedMentions(everyone=False, roles=False)`, the `members`, `message_content`, `presences` and `voice_states` intents, `help_command=None`, uvloop, a SIGTERM handler that awaits `bot.close()`, and `owner_ids` from `OWNER_IDS`.
2. Add `BotSettings` (pydantic-settings) for `DISCORD_TOKEN`, `DATABASE_URL`, `OWNER_IDS`, `LOG_DIR`, `LOG_LEVEL`, `WEB_HOST`, `WEB_PORT` and the Sentry variables. Startup fails with a clear message when a required value is missing.
3. Add a `CommandTree` subclass. Its `on_error` gives the replies listed in validation.md and logs with `exc_info`, so Sentry and `/logs traceback` keep working. Its `interaction_check` ignores bots.
4. Configure logging in the entry point. Rotating files go in `LOG_DIR`, a separate file holds DEBUG LLM payloads, and stdout gets the same records. `/logs tail` reads the new files. `/rsc loglevel` and every logger use `rsc.*`.
5. Run a codemod for the `redbot.core` imports, the `Cog` base and the `red.rsc` logger names.
6. Add owner-only `/dev sync`, which syncs the allowlist.
7. Give the bot one API service that owns the per-guild client, the league id and the error translation, built from the in-memory settings. `_api_conf`, `_api_clients` and `_league` leave the cog. The wrapper methods stay on the mixins until after cutover.
8. Remove `red-discordbot`, `pip`, `trio`, the `info.json` files, the requirements exports and their hooks. Turn `uv audit` back on. Update the CI runtime job.

Check: `scripts/red_remaining.py --gate` exits 0. A test sends with `AllowedMentions(users=True)` and asserts the merged payload has no `everyone` or `roles`. The dev bot starts under `python -m rsc` on the staging token and answers commands.

Phase 3a did steps 1 to 6 and 8, and the first two checks pass. The staging run is still to do, because it needs a token and the operator. Phase 3b did step 7.

What Phase 3a settled, for the phases after it:

- The cog loads through the small extension `rsc/cog.py`. discord.py runs an extension's module again when it loads it, and running `rsc/core.py` twice registers every subcommand twice and fails. So `reload_extension` on the cog is not an option, and `/dev update` stays restart-based.
- If the cog fails to load, the bot logs the error and stays up with only `/dev`, as Red did. Phase 4's boot counter must treat a start without the `RSC` cog as a failed start. `python -m rsc --check` is the preflight for it. It needs no network and no environment, and exits 1 with the reason.
- A missing or invalid process setting exits with code 2. The systemd unit can list it in `RestartPreventExitStatus`, because a restart cannot fix it.
- `alembic` reads `DATABASE_URL` from the environment only, not from `.env`. `/dev update` has to pass the bot's value to the subprocess.
- `orjson`, `zstandard` and `brotli` came with Red and are gone. discord.py now uses the standard `json` module and zlib gateway compression, and aiohttp no longer accepts Brotli. Nothing a member sees changes. Adding `discord.py[speed]` would bring the faster paths back.

What Phase 3b settled:

- `ApiService` ([rsc/api.py](../../../rsc/api.py)) is `bot.api`. It keeps no copy of the url, key or league. Every call reads `GuildSettings` from the settings cache, so nothing subscribes to settings changes for the API and no API call queries the database.
- The one piece of state is each guild's open `ApiClient`. A call replaces it when the url or key in the settings differs from the one it was built with, and closes the old one then. `RSCBot.close()` closes the rest after the cog unloads and before the database pool closes.
- A guild with no API or no league raises `NotConfiguredError`, a `KeyError`, where the cog's dictionaries raised `KeyError`. So every reply a member gets is the one they got before.
- A change to the league, url or key now applies at once in both directions. Before, a cleared value stayed in the cog's dictionaries until a restart. The checks that used to mean "setup has reached this guild" now mean "this guild is configured", so a persistent button or a leave event in the seconds after a restart is handled instead of turned away.
- `tools/codemod_api_service.py` made the mechanical edits and lists what it leaves. `tools/mutate_api_service.py` breaks the service one behaviour at a time and checks that a test fails each time.

## Phase 4. Self-update from Discord

1. Add owner-only `/dev update` outside the `rsc` cog. It runs `git fetch`, `git pull --ff-only`, `uv sync --locked`, an import check in a subprocess, and `alembic upgrade head`. If a step fails, it resets to the old commit and posts the error. The running bot keeps serving.
2. On success it writes a pending-update file and closes the bot, and systemd restarts it. The first `on_ready` posts the commit range, a compare link, and whether dependencies, migrations or the command tree changed.
3. A boot counter in the pending-update file gives an updated build two start attempts, and rolls back to the previous commit on the third start.
4. Migrations follow an expand-only rule, so the previous commit still runs against the new schema.

Check: on the dev box, `/dev update` from an older commit to a newer one restarts the bot and posts the report. A deliberately broken commit rolls back.

Phase 4 did all four steps. The check passes with no Discord connection. `tools/e2e_dev_update.py` runs the real update path on a throwaway copy of the repository. It uses real git, a real `uv sync --locked`, the real preflight, and a real `alembic upgrade head` on a PostgreSQL cluster it starts for itself. It covers a good commit, a commit with a syntax error, and a commit that passes the preflight and cannot start. The run from Discord on the staging token is still to do, with the Phase 3a live check.

### What Phase 4 settled

- `/dev update` takes no arguments. It follows `origin` on the branch the host has checked out and refuses a detached HEAD, a dirty tree and diverged history. The code is `Updater` in [rsc/update.py](../../../rsc/update.py), and [rsc/dev.py](../../../rsc/dev.py) only sends the replies.
- [rsc/bootguard.py](../../../rsc/bootguard.py) uses the standard library alone. `python -m rsc` runs its guard before it imports the bot, so [rsc/\_\_main\_\_.py](../../../rsc/__main__.py) is now a few lines and the rest moved to [rsc/launch.py](../../../rsc/launch.py).
- The record of an update is `pending_update.json` in the state directory. It is written before the checkout changes and moves through `applying`, `restarting`, `rolling_back` and `rolled_back`. A process that dies at any point leaves a state its next start acts on.
- The counter gives the new build two starts. The third start resets to the old commit, runs `uv sync --locked`, and exits. A start where the `RSC` cog fails to load, or that ends with exit code 2, rolls back at once.
- A rollback that cannot finish keeps the bot down and is retried on every start. The bot is never run on old code with the new build's dependencies. The operator can ask for the other choice, which is to start anyway.
- The process settings gained `STATE_DIRECTORY`. The guard reads it without pydantic, and `BotSettings.load()` takes the value from the same function.
- Each successful sync writes a hash of the command list to the state directory. The report after an update compares it with the loaded commands.
- There is no `/dev rollback`. A bad build that starts is fixed by a revert on GitHub and another `/dev update`.
- The expand-only lint in `tests/test_migrations.py` now also refuses new constraints on existing tables, `SET NOT NULL`, dropped defaults, and dropped types and sequences. It reads the schema operations of a revision. It cannot judge a data change, such as an `UPDATE` that rewrites rows the old code reads, so that stays a review question.
- `tools/mutate_dev_update.py` breaks the update path one behaviour at a time and checks that a test fails each time.
- `/dev update` refuses commits that change `.python-version`, with the outcome `PythonVersionChanged`. `uv sync` would rebuild the virtual environment under the running bot, and an interrupted rebuild can remove the interpreter the guard runs on. The reply tells the operator to stop the bot, run `git pull` and `uv sync --locked`, and start the bot.

Left open by Phase 4:

- Two failed starts in a row roll an update back whatever the cause, so a Discord outage at the moment of the restart can roll back a good build. The rollback is safe, and the operator runs `/dev update` again.
- A pending-update file that cannot be parsed is ignored at start and deleted once the bot is ready. An update whose record is lost that way is not rolled back if it fails to start.

### What Phase 5 must provide for `/dev update`

The systemd unit decides whether the update and the rollback work. It needs:

- `Restart=always`. The bot exits with code 0 after an update, and `Restart=on-failure` would leave it stopped.
- `RestartSec=5`. A build that crashes at once then restarts twice in 10 seconds, which stays under systemd's default limit of 5 starts in 10 seconds. A unit that hits the limit stops being restarted, and the guard never gets its third start.
- `RestartPreventExitStatus=2`. Exit code 2 means the environment is wrong and a retry cannot help. The bot itself turns a code 2 into a rollback and code 1 when an update is waiting.
- `StateDirectory=rsc-bot`, which creates `/var/lib/rsc-bot` and exports `STATE_DIRECTORY`. Add `StateDirectoryMode=0700`.
- `git` and `uv` on the unit's `PATH`. uv installs to `~/.local/bin`, which systemd's default `PATH` does not include.
- `WorkingDirectory=` set to the checkout, and `ExecStart=` running `.venv/bin/python -m rsc` from it. The preflight and the migration run on `sys.executable`, so it must be the environment `uv sync` maintains.
- `UV_NO_DEV=1` in the unit's environment if production installs without the dev group, as it does today. `/dev update` runs a plain `uv sync --locked` and leaves the choice of groups to uv's variables.
- A user that owns the checkout, `.venv` and uv's cache, and can fetch `origin` with no password prompt. Any `ProtectSystem=` or `ReadOnlyPaths=` hardening has to leave those writable.
- The default `KillMode=control-group`, so a stop during an update also ends the step that is running. The next start then restores the old commit.

The bot container gets none of this. An image holds no git checkout, so `/dev update` there replies that the bot is not running from a git checkout and is updated with a new image.

## Phase 5. Deployment files

1. `deploy/rsc-bot.service`, a systemd unit with `Restart=always` and the environment file.
2. The production `compose.yaml` for Postgres, and a `pg_dump` backup job that replaces `scripts/bot_backup.sh`.
3. A multi-stage `Dockerfile` and a `bot` compose service, for the later container move.
4. `GET /healthz` on the web app.

Check: the image builds in CI. The unit file passes `systemd-analyze verify`.

Phase 5 did all four steps and both checks pass. It also added a schema check at startup. The operator's guide is [docs/deployment.md](../../deployment.md). Nothing was installed on a host, so the unit has not run under a real systemd yet. Section 11 of the [release test checklist](release-test-checklist.md) lists what to check there.

### What Phase 5 settled

- **The unit is edited in two places.** `User=` and `WorkingDirectory=` are the only lines that name the host. `ExecStart=` runs `/usr/bin/env PATH=${HOME}/.local/bin:... .venv/bin/python -m rsc`, so the interpreter is named relative to the checkout and `PATH` takes the home directory from the `HOME` that systemd sets for `User=`. `systemd-analyze verify` passes on the file as shipped, with no placeholder to replace.
- **`systemd-analyze verify` exits 0 on an unknown key.** It only prints a warning. `tests/test_deploy_unit.py` fails on any output line that names the unit, and also checks each setting that `/dev update` needs.
- **No start limit.** The unit sets `StartLimitIntervalSec=0`. With `RestartSec=5` the default limit is never reached by the bot alone, but a few `systemctl restart` runs by hand during a rollback would reach it.
- **Hardening stops short of the home directory.** `ProtectSystem=full`, `PrivateTmp=`, `PrivateDevices=`, `NoNewPrivileges=` and four kernel protections. `ProtectSystem=strict` and `ProtectHome=` would stop `/dev update` from writing the checkout, `.venv` and uv's cache.
- **The compose project is named `rsc-bot`.** The database volume is `rsc-bot_pgdata` whatever the checkout folder is called. A database that was started under a folder name stays in its old volume. `COMPOSE_PROJECT_NAME` in `.env` selects it again.
- **The bot container migrates before it starts.** Its command is `alembic upgrade head && exec python -m rsc`, because nothing else runs migrations for a container. `/dev update` there replies with the new outcome `NoCheckout`, which says to get a new image.
- **The listener binds `0.0.0.0` only in the compose service.** The image keeps the default of `localhost`, so a container run with host networking does not open the port. The compose file publishes it on `127.0.0.1` only.
- **`/healthz` answers within its timeout.** A probe that the database does not answer in 2 seconds is cancelled and not awaited, because the driver took 2 more seconds to drop the connection when the database was paused. Passing probes are left out of the access log.
- **A schema that is behind stops the start with exit code 2.** `Store.start()` compares `alembic_version` with the revisions in the code. With an update waiting, exit code 2 becomes a rollback, as it does for a missing setting. A revision the code does not know counts as ahead, and the bot starts and logs one line.
- **One case where that rollback is not needed.** `/dev update` migrates the database of the running process, which read `DATABASE_URL` at its own start. If `.env` was pointed at another database since then, the new build finds that database behind and the update is rolled back. The old build then starts on the new database, and a second `/dev update` migrates it and succeeds.
- **The backup replaces the local dump only when the new one is complete.** `scripts/db_backup.sh` writes to a temporary file beside the dump and renames it. A failed upload leaves the new dump on disk and exits non-zero. `scripts/bot_backup.sh` stays until the rollback window after the cutover has passed.
- **A dump restores only into an empty database.** `pg_restore` fails on a database that `alembic upgrade head` has already created tables in. The restore steps create the database and do not migrate it.
- `tools/mutate_deploy.py` breaks the deployment files and the two new checks one behaviour at a time, and checks that a test fails each time.

## Phase 6. Cutover guide

Write `docs/migration-from-red.md`, a how-to the operator follows on the host. It covers the pre-flight checks, the staging run, the export and import, the cutover, the checks after cutover, and the rollback to Red.

Phase 6 wrote the guide and [docs/member-data.md](../../member-data.md), the data statement that replaces Red's `info.json`. Section 12 of the [release test checklist](release-test-checklist.md) maps each rehearsal step to a step of the guide. The guide's import, schema, `.env` and unit commands ran on the dev box against a throwaway database and a copy of the 2026-11-04 export. Nothing in it has run on the production host.

### What Phase 6 settled

- **The cutover clones into `~/repos/rsc-new`.** `~/repos/rsc` and its `.venv` stay as Red needs them until the rollback window has passed. Then the guide brings `~/repos/rsc` to the new code, points the unit at it, and deletes `~/repos/rsc-new`, so the steady state matches [docs/deployment.md](../../deployment.md).
- **The first start is by hand with `--sync`.** `/dev` is not in Discord until the first sync, and the unit has no `--sync`. A `/dev sync` under the unit afterwards records the command list in `/var/lib/rsc-bot`.
- **Red is disabled, not only stopped.** A reboot would otherwise start both bots on one token.
- **The token and the Sentry DSN move without being printed.** A Python one-liner reads Red's `core/settings.json` and the old unit's `Environment=` and writes `.env` with mode 0600.
- **There is no export from PostgreSQL back to Red.** A rollback loses what the new bot wrote. The guide lists what that means, and moves Red's events cursor so old events are not posted twice.
- **`bot_backup.sh` stays after the window.** It is also the backup of `RSCBot` and `RSC6Mans`. The guide replaces the `~/bin` symlink with a copy.
- **`!cog pin rsc` before the merge.** It stops a stray `!cog update` from loading the new code into Red.

## Catch-up with master, December 2026

The phases above were finished on 2026-11-11. `master` kept moving on Red, and by 2026-12-01 it held 20 more pull requests that production runs. [master-catchup.md](master-catchup.md) is the plan for bringing them onto the branch, with the traps, the decisions and the order of work. Its steps 1 to 6 are done. The branch holds the merge (`23665ad`), the three port commits after it, the hook update, the LLM logging change and the docs.

Two things in the phases above changed with it:

- Phase 3 step 4 gave the LLM payloads a file of their own that was always written. Since `12e4fdb` the bot writes that file only in debug mode, which is a start with `--debug` or `LOG_LEVEL=DEBUG`, and caps it at 60 MB. The operator ruled this on 2026-12-01.
- The type check gate is the `ty` hook at the version `.pre-commit-config.yaml` pins, which is `v1.0.0` since `06af5d3`.

Step 7, the proof run at the branch tip, passed on 2026-12-01 at `9bac657` ([master-catchup.md](master-catchup.md) has the numbers). Step 8, the importer on a fresh production backup, passed the same day on the 22:58 UTC export: 567 keys, 0 anomalies, 0 unaccounted, 505 rows applied. The catch-up is complete. Next come the operator's live test, the release checklist, the rehearsal and the cutover, as before.

## Out of scope

- Splitting the `RSC` mega-cog into separate cogs, and moving the API wrapper methods out of the mixins into plain functions. Both follow cutover, one feature at a time.
- Webhook authentication (AUDIT H-0). The web app stays on localhost under systemd. It becomes required before the container move publishes the port.
- Enabling the 6 commands production hides today. That is a separate product decision.
