# Resume here: Red migration (issue #10)

Phase 2b finished on 2026-11-10. Its last commit deletes Red `Config`, and `git log --oneline -1 -- scripts/red_schema.py` names it. Phases 2c and 3a finished the same day. The bot no longer runs on Red. It starts with `python -m rsc`. Phase 3b (the API service) finished the same day too, and so did Phase 4 (`/dev update`) and Phase 5 (the deployment files). Phase 6, the cutover guide, is written ([docs/migration-from-red.md](../../migration-from-red.md)) and has not run on a host. This page is the cold-start note for whoever picks the work up. Read it first, then [handoff-phase-2b.md](handoff-phase-2b.md) for how Phase 2b ended.

## The goal

Move the bot off Red-DiscordBot. After the migration the bot runs on plain discord.py, keeps all settings and state in PostgreSQL, updates itself from Discord with `/dev update` (git pull, `uv sync`, migrate, restart, and a report in the channel), and writes rotating log files on disk as well as stdout. Production keeps running from the uv venv under systemd at cutover. A Dockerfile and a compose service for the bot ship on the branch for a later move. The deliverable ends with an in-depth cutover guide that the operator runs on the host.

All work is on the branch `migrate-off-red` in the worktree `/home/xentrick/dev/rsc-migrate-off-red`, cut from `origin/master` at `967c01b`. Nothing is pushed. Nothing has touched production.

## Decisions already made

The operator decided these. Don't reopen them.

| Decision | Choice |
|---|---|
| Database | PostgreSQL 17 through SQLAlchemy 2.1 async (`asyncpg`) and Alembic |
| Where Postgres runs | A `postgres:17` compose service bound to `127.0.0.1:5432` (`compose.yaml`) |
| Where the bot runs at cutover | uv venv under systemd, as today. Also ship a bot Dockerfile and compose service for later |
| Self-update | Owner-only `/dev update`, restart-based under systemd. The design is in [evidence/E-self-update.md](evidence/E-self-update.md) |
| Logs | Rotating files on disk are required, plus stdout |

These were decided during the run. The reasons are in [decisions.tsv](decisions.tsv).

- Port the database first while Red still runs the bot, then replace the runner. That avoids a shim.
- The data layer is "settings documents plus relational state" ([data-layer.md](data-layer.md)), chosen in a two-candidate bakeoff.
- Command sync uses an explicit allowlist seeded from production's 62 enabled commands. Production hides `devtest`, `mod`, `staff`, `leagueinfo`, `clearavailability` and `clearallavailability`, and syncing the whole tree would publish them.
- `OWNER_IDS` comes from the environment and is required at startup. It defaults to the one owner that production passes with `--owner`.
- `LLMBlacklist` keeps the order channels were added. A repeat add is ignored. Removing an unlisted channel replies that it isn't listed, where today it crashes.

## Where it stands

| Phase | State |
|---|---|
| 0. Validate the issue against code, Red's source and production data | Done. [validation.md](validation.md) |
| 1. Database scaffold and data layer | Done. `rsc/db/`, baseline migration, `scripts/import_red_settings.py` |
| 2a. Wire `Store` into the cog, port the 58 settings keys | Done, 13 commits from `4f17fee` to `360be79` |
| 2b. Port the 31 state keys, delete Red Config | Done. Free agent check-ins, Dev League role users (plus the AUDIT H-7 grant fix), LLM usage and the blacklist, trades and substitutes, the events cursor, DM runs, PermFA, lobbies, then the frozen Red schema (`scripts/red_schema.py`) and the deletion of Config. See [handoff-phase-2b.md](handoff-phase-2b.md) |
| 2c. LLM cap reservation, importer guard, usage pruning | Done, 3 commits. `check_budget` reserves the question and an `AgentError` releases it. `import_red_settings.py --apply` refuses a database that holds data unless `--force` is passed. The retire-audit loop prunes `llm_usage` rows older than 90 days |
| 3a. Replace the Red runner | Done. `RSCBot` (`rsc/bot.py`), the entry point (`rsc/__main__.py`), `BotSettings` (`rsc/config.py`), `RSCTree` (`rsc/tree.py`), logging (`rsc/logsetup.py`), `/dev sync` (`rsc/dev.py`), the codemod (`tools/codemod_red_runner.py`). Red, `pip`, `trio`, the `info.json` files and the requirements exports are gone |
| 3b. The bot-owned API service | Done, 5 commits. `ApiService` (`rsc/api.py`) is `bot.api`. It reads each guild's url, key and league from the settings cache on every call and holds the one long-lived client per guild. `_api_conf`, `_api_clients`, `_league`, `api_client`, `close_api_clients`, `prepare_api`, `prepare_league` and the `apicall` decorator are gone. The codemod is `tools/codemod_api_service.py` |
| 4. Self-update from Discord | Done. Owner-only `/dev update` (`rsc/dev.py`, `rsc/update.py`), the update guard that runs before the bot is imported (`rsc/bootguard.py`, `rsc/__main__.py`, `rsc/launch.py`), the report after the restart, the `STATE_DIRECTORY` setting, and a wider expand-only migration lint. Three startup fixes from the operator's live test went in beside it. See "What Phase 4 left" below |
| 5. Deployment files | Done. The systemd unit (`deploy/rsc-bot.service`), the named compose project with a `bot` service behind a profile (`compose.yaml`), the `Dockerfile`, `scripts/db_backup.sh`, `GET /healthz` (`rsc/health.py`), the schema check at startup (`rsc/db/schema.py`), and the rewritten [docs/deployment.md](../../deployment.md). See "What Phase 5 left" below |
| 6. Cutover guide | Done. [docs/migration-from-red.md](../../migration-from-red.md) and [docs/member-data.md](../../member-data.md). See "What Phase 6 left" below |

The decision trail is [decisions.tsv](decisions.tsv). Render it with `column -s$'\t' -t docs/plans/red-migration/decisions.tsv | less -S`.

## Check the state in five commands

Run these from the worktree root.

```
unset VIRTUAL_ENV
uv sync --locked --all-groups
uv run python scripts/red_remaining.py --gate   # exits 0 since Phase 3a. Nothing of Red is left in the code
uv run python -m rsc --check                    # loads every command with no Discord login and no database
uv run ruff check . && uv run ruff format --check . && uv run ty check
uv run pytest -n auto                           # starts its own throwaway Postgres per worker
```

At the end of Phase 2b, all gates pass, 2541 tests pass, and `red_remaining.py` reports 0 "Red Config calls". Phase 2a ended at 38. At the end of Phase 2c, 2560 tests pass. At the end of Phase 3a, 2664 tests pass, `red_remaining.py --gate` exits 0, and `uv audit` runs as a pre-commit hook. At the end of Phase 3b, 2690 tests pass. At the end of Phase 4, 2862 tests pass. At the end of Phase 5, 2948 tests pass.

## What comes next, in order

1. **Phase 2b.** Done. The importer and `tests/test_settings_map_coverage.py` read the Red schema from `scripts/red_schema.py`. **Phase 2c** is done too.
2. **Run a live check on the staging token.** This is the one Phase 3a check that is still open, because it needs a token. Put `DISCORD_TOKEN`, `DATABASE_URL` and `OWNER_IDS` in `.env` (see `.env.example`), load a database from the dev instance with `scripts/import_red_settings.py --apply`, start `uv run python -m rsc --sync`, and check that commands answer, that `/userinfo` shows presence, that a mention gets an LLM answer, and that `/dev sync` replies. **Ask the operator first.** They often run the dev bot under the VS Code debugger, and two processes on one token answer every command twice. Check `pgrep -af 'redbot|python -m rsc'` and `ss -ltnp | grep 8008`. The branch can no longer run on Red, so the dev bot's old `redbot rsc` launch config only works from `master`.
3. **Phase 3a and Phase 3b are done.** Phase 3b was the API service (plan.md step 7). The list below is what Phase 3a replaced, kept as a record. plan.md Phase 3 ends with what both settled for the later phases. The evidence is in [validation.md](validation.md) under "Red behaviours the issue misses".
   - `allowed_mentions=AllowedMentions(everyone=False, roles=False)` on the bot. 13 send sites pass partial `AllowedMentions` objects that would otherwise allow `@everyone`, for example `rsc/admin/agm.py:173`. Test the merged payload of both a `users=True` and a `roles=True` send.
   - `commands.AutoShardedBot`, not `Bot`, because `shard_count` is `None` on `Bot` and `/serverinfo` crashes (`rsc/utils/utils.py:983`).
   - Intents: `members`, `message_content`, `presences` and `voice_states`. `/userinfo` and `/serverinfo` read presence and voice.
   - A SIGTERM handler that awaits `bot.close()`, so `cog_unload` runs. Also `help_command=None` and uvloop.
   - Root logging configured in the entry point, with rotating files in `LOG_DIR`, a separate DEBUG file for the LLM payloads, and stdout. Red keeps 1 MB x 9 parts, about a month of production history. Rename `red.rsc.*` loggers to `rsc.*`. `/rsc loglevel` hardcodes `red.rsc` (`rsc/core.py`), and `/logs tail` finds Red's handler by class.
   - A `CommandTree.on_error` that logs with `exc_info`, so Sentry and `/logs traceback` keep working, and an `interaction_check` that ignores bots. Write the reply texts from the corrected list in validation.md.
   - `OWNER_IDS` required, `BotSettings` from pydantic-settings, owner-only `/dev sync` with the allowlist.
   - Remove `red-discordbot`, `pip`, `trio`, the three `info.json` files, the requirements exports and their hooks. Re-enable `uv audit` and update the CI runtime job, which imports `redbot`.
   - `rsc/__init__.py` imports the whole cog and Red. So every `alembic` run loads Red and takes about 2.3 s until Phase 3 replaces that file.
4. **Phase 4: `/dev update`.** Done. [plan.md](plan.md) has "What Phase 4 settled" and "What Phase 5 must provide for `/dev update`". The operator's steps are in [docs/operations.md](../../operations.md#updating-with-dev-update). Run `/dev update` from Discord on the staging token as part of the live check in item 2. It needs a service manager or a manual start after the bot stops.
5. **Phase 5: deployment files.** Done. [plan.md](plan.md) has "What Phase 5 settled", and [docs/deployment.md](../../deployment.md) is the operator's guide.
6. **Phase 6: the cutover guide.** Done. [docs/migration-from-red.md](../../migration-from-red.md). Next is the rehearsal in section 12 of the [release test checklist](release-test-checklist.md), then the cutover itself.

## What Phase 4 left

- **Rerun the proof.** `python3 -I docs/plans/red-migration/tools/e2e_dev_update.py --work <empty folder outside the repo>` runs the real update path on a throwaway copy of the repository with no Discord, in about 40 seconds. `python3 -I docs/plans/red-migration/tools/mutate_dev_update.py` breaks the update path one behaviour at a time, and takes about half an hour.
- **Never point the updater at this worktree.** Its last resort is `git reset --hard`. `RSCBot` gets an `Updater` only from `python -m rsc`. Tests build throwaway repositories with the `checkout` fixture, and `tests/conftest.py` fails any test that starts `git` or `uv` in the project folder.
- **One decision for the operator.** When a rollback cannot finish, because `uv sync --locked` or `git reset` fails, the bot stays down and retries on every start. It is never run on old code with the new build's dependencies. The other choice is to start anyway and say so in the report.
- **A Python version change is refused.** `/dev update` refuses commits that change `.python-version`, because `uv sync` would rebuild the virtual environment under the running bot. The reply and [docs/operations.md](../../operations.md#what-the-host-must-provide) tell the operator to do that one by hand.
- **Three startup fixes from the live test.** A `--sync` start now syncs in the background, so a slow answer from Discord no longer holds the bot offline. A rejected token or a missing privileged intent prints one line and exits with code 2. discord.py no longer warns about PyNaCl and davey.

## What Phase 5 left

- **Nothing ran on a host.** The unit passes `systemd-analyze verify` under systemd 249, 252 and 255, and every setting `/dev update` needs is tested as text. It has not been started by a real systemd. That `${HOME}` in `ExecStart=` resolves to the home of `User=` comes from systemd's documentation. Section 11 of the [release test checklist](release-test-checklist.md) checks it with `/dev update`.
- **The upload was not run.** The dev box has no `gcloud`. The dump and the restore were proved against a throwaway database, with the upload replaced by a local copy.
- **The dev box's databases keep their old volumes.** `compose.yaml` now names the project `rsc-bot`. The live-test database is the project `rsc-migrate-off-red`, and `docker compose` in the worktree no longer finds it by default. Add `COMPOSE_PROJECT_NAME=rsc-migrate-off-red` to that checkout's `.env`, or pass `-p rsc-migrate-off-red`.
- **Rerun the proof.** `python3 -I docs/plans/red-migration/tools/mutate_deploy.py` breaks the deployment files and the new checks one behaviour at a time, in about six minutes. `--image` adds the Dockerfile's mutations and a minute more. `docker build -t rsc-bot . && scripts/check_image.sh rsc-bot` checks the image.
- **Three things for the cutover guide.** Copy the unit before editing it, because an edited `deploy/rsc-bot.service` makes the checkout dirty and `/dev update` refuses it. Move `SENTRY_DSN` from the old unit's drop-in into `.env`. Replace the weekly `bot_backup.sh` cron line only after the rollback window, and add the `db_backup.sh` line at cutover.

## What Phase 6 left

- **Nothing ran on the production host.** The `.env` one-liner, the importer, `alembic`, the compose commands and the edited unit ran on the dev box against a throwaway compose project and a copy of the 2026-11-04 export. Every command that needs the host, `sudo`, the token or Discord is unrun until the rehearsal.
- **Red's `!slash sync` after a rollback is inferred.** Red syncs the commands its tree holds, which leaves out the stale `intenttoplay` and the new `/dev`. Section 12 of the checklist checks it.
- **A rollback loses what the new bot wrote.** No tool copies data from PostgreSQL back to Red's JSON. The guide says to decide early.
- **`bot_backup.sh` is the backup of the other two Red instances.** It cannot leave the repo without the operator moving it, which the guide does with a copy into `~/bin`.

## Decided on 2026-11-10

- The `www.rscna.com` API URL example in `docs/configuration.md` is the operator's edit and is committed (`2e84968`).
- The AUDIT H-7 tradeoff is accepted. A Dev League role grant is recorded before the role is added, and a failed add is not retried. `/devleague optin` still works.
- The 6 commands production hides stay hidden at cutover. Issue #30 tracks finishing or deleting each one.
- The LLM cap fix (reserve a question before the agent runs, release it if the agent fails) is in scope, as Phase 2c. Done.
- `scripts/import_red_settings.py --apply` refuses a database that already holds data unless `--force` is passed (Phase 2c, done).
- The daily retire-audit loop prunes LLM usage rows older than 90 days (Phase 2c, done).
- The API wrapper methods stay on the cog's mixins until after cutover. Phase 3 adds one API service owned by the bot (per-guild client, league id, error translation), so nothing ties the wrappers to the cog afterwards. Credentials come from the in-memory settings cache, so no API call queries the database.
- Production cold start is 16 to 17 s, measured from the backup's logs over three starts. `/dev update` ships restart-only first.

## Answered by the operator on 2026-11-10

- Docker is installed on the VPS and on the dev box. Postgres runs as the compose service on both.
- The service that calls the webhooks on port 8008 runs on the same host as the bot, for now. The listener stays on `localhost` at cutover. `WEB_HOST` and `WEB_PORT` stay configurable, and a bot container must publish the port to the host's loopback only. Phase 5 checks whether the webhook endpoints authenticate their caller.

## Found during Phase 3b and left as they were

Phase 3b was a refactor, so these keep the behaviour they had. Each is a small fix for a later change.

- Ten handlers catch `LeagueNotConfigured` and reply "League ID has not been configured for this guild." None of them can run. The only place that raises it is `next_season()` (`rsc/seasons/seasons.py`), after a league lookup that raises `KeyError` first. A member in a guild with no league gets the generic error reply instead.
- `/rsc settings` fails with the generic error in a guild that has no league, because it looks the league up before it checks for one.
- `/admin inactivecheck start` had a reply for a guild with no API or league that could never be sent, for the same reason. Phase 3b deleted the unreachable reply and kept the error (`rsc/admin/inactivity.py`).
- About 200 tests still patch `rsc.api.ApiClient` and set `__aenter__` and `__aexit__` on it. The service builds a real client that opens no connection until a request, so those patches can go.

## Open questions for the operator

- Does the LLM listener need the privileged `message_content` intent? It only reads messages that mention the bot. Keep the intent, and test on the staging bot.

## Operations notes for the cutover guide

- PostgreSQL becomes a hard dependency. With the database down, settings reads keep working from memory, but lobbies cannot be posted, polls cannot record answers, and check-ins fail. The systemd unit has to start after the database, and the guide has to say how to check it before a match night.
- The LLM loggers write DEBUG records, full questions and API payloads included, only in debug mode, which is a start with `--debug` or `LOG_LEVEL=DEBUG`. They go to `llm-debug.log` (10 MB x 6 files, 60 MB at most, mode 0600) and nowhere else. `/rsc loglevel` cannot turn them on. The operator ruled this on 2026-12-01. Before that the branch always wrote them. Under Red, production wrote them only when started with `--debug`.
- Red's `info.json` held the end-user data statement, and it was inaccurate. It is deleted. Phase 6 writes a correct one into the docs (validation.md, "Per-user data").
- `/dev` is hidden from members without Administrator. The owner needs Administrator in a server, or a command permission override there, to see it.
- Production logs show Ballchasing rejecting the saved API key for one guild at every startup. That is a production config issue, not a migration one.

## Data and evidence

- Production data comes from the operator's backup `/mnt/d/rsc/bot_backups/redv3_rscbot2_2026-11-04T20-54-01.tar.gz` (instance `rscbot2`, deployed commit `967c01b`). It contains the bot token and every guild's API keys. Extract it outside the repo with `chmod 700`, and never print values.
- The session scratchpad that held the extraction, the import dry-run reports and the bakeoff candidates is temporary and may be gone. To regenerate the inventory, run `python3 -I docs/plans/red-migration/evidence/inspect_config.py --repo . --data <instance dir> --red-site .venv/lib/python3.11/site-packages`. Regenerate the import report with `uv run python scripts/import_red_settings.py <settings.json>` (dry run by default).
- The production import results to reproduce are 552 keys: 546 imported, 4 defaulted, 2 stale (`LLM.SimilarityCount`, `LLM.SimilarityThreshold`), and 0 anomalies. A second run, which now needs `--apply --force`, changes 0 rows.
- The repo is public. Commit no IDs, values or staff-written text from the real instances. The stored-data report is kept out of git on purpose.

## Gotchas

- **Shell aliases.** The shell profile aliases `rm`, `cp` and `mv` to their `-i` forms. A plain `rm` in an agent command waits forever on a prompt, and one did for 69 minutes. Write `\rm -f`, `\cp -f` and `\mv -f`, and say so in every agent brief.
- **`unset VIRTUAL_ENV`** before `uv` in the worktree. The main checkout's venv is exported in the shell.
- **Tests and Postgres.** The apt Postgres on the dev box needs a password, so tests don't use it. `tests/postgres.py` starts a throwaway cluster per worker with `/usr/lib/postgresql/17/bin/pg_ctl`, listening only on a Unix socket in a short `/tmp/rsc-pg-*` folder, or uses `TEST_DATABASE_URL` when set, as CI does. TCP ports were dropped because two workers could pick the same one.
- **Lint scope.** Ruff (`force-exclude`) and ty skip `docs/`, where the evidence and codemod scripts live.
- **Commits.** The `uv-audit` pre-commit hook runs whenever `uv.lock` or `pyproject.toml` is staged, and needs network access.
- **Gates.** Don't pipe `uv run ty check` into `tail` inside an `&&` chain. The pipe hides its exit code, and a failed check then looks like a pass.
- **Type checking.** Use `uv run ty check`, never mypy. Never use `typing.cast`.
- **Writing.** No long dashes and no mid-sentence colons in docs and replies.

## Before handing back at the end

The run keeps a decision trail under the show-me-your-work skill. When the whole migration is done, audit the trail against the transcripts and get a review of it from a different model family. Both were skipped at this pause, which is not a final report.

## How the work was run

The run used the pstack `poteto-mode` skill with the `figure-it-out` playbook. Model roles are in `~/.claude/rules/pstack-models.md`. Code delegates ran on the parent model. The hardest pieces (the data layer) and prose ran on Opus at high effort. Each phase was delegated to a fresh `pstack:poteto-agent` with a self-contained brief. The orchestrator reran every gate and spot-checked the diff before accepting a phase, and logged each decision to [decisions.tsv](decisions.tsv). Keep doing both.
