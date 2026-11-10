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
| 3b. The bot-owned API service | Not started. Step 7 below |
| 4. Self-update from Discord | Not started |
| 5. Deployment files | Not started |
| 6. Cutover guide | Not started |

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
3. A boot counter in the pending-update file rolls back to the previous commit after 3 failed starts.
4. Migrations follow an expand-only rule, so the previous commit still runs against the new schema.

Check: on the dev box, `/dev update` from an older commit to a newer one restarts the bot and posts the report. A deliberately broken commit rolls back.

## Phase 5. Deployment files

1. `deploy/rsc-bot.service`, a systemd unit with `Restart=always` and the environment file.
2. The production `compose.yaml` for Postgres, and a `pg_dump` backup job that replaces `scripts/bot_backup.sh`.
3. A multi-stage `Dockerfile` and a `bot` compose service, for the later container move.
4. `GET /healthz` on the web app.

Check: the image builds in CI. The unit file passes `systemd-analyze verify`.

## Phase 6. Cutover guide

Write `docs/migration-from-red.md`, a how-to the operator follows on the host. It covers the pre-flight checks, the staging run, the export and import, the cutover, the checks after cutover, and the rollback to Red.

## Out of scope

- Splitting the `RSC` mega-cog into separate cogs, and moving the API wrapper methods out of the mixins into plain functions. Both follow cutover, one feature at a time.
- Webhook authentication (AUDIT H-0). The web app stays on localhost under systemd. It becomes required before the container move publishes the port.
- Enabling the 6 commands production hides today. That is a separate product decision.
