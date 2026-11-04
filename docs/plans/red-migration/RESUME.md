# Resume here: Red migration (issue #10)

Development paused on 2026-11-04 during Phase 2b, at commit `197b5eb`. This page is the cold-start note for whoever picks the work up. Read it first, then [handoff-phase-2b.md](handoff-phase-2b.md) for the exact state of the phase that was running.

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
| 2b. Port the 31 state keys, delete Red Config | In progress. Done: free agent check-ins, Dev League role users (plus the AUDIT H-7 grant fix), LLM usage and the blacklist, trades and substitutes, the events cursor. Left: DM runs, PermFA, lobbies, then the schema snapshot and the deletion of Config. See [handoff-phase-2b.md](handoff-phase-2b.md) |
| 3. Replace the Red runner | Not started |
| 4. Self-update from Discord | Not started |
| 5. Deployment files | Not started |
| 6. Cutover guide | Not started |

The decision trail is [decisions.tsv](decisions.tsv). Render it with `column -s$'\t' -t docs/plans/red-migration/decisions.tsv | less -S`.

## Check the state in five commands

Run these from the worktree root.

```
unset VIRTUAL_ENV
uv sync --locked --all-groups
uv run python scripts/red_remaining.py          # what is left of Red; --gate exits 1 until it is all gone
uv run ruff check . && uv run ruff format --check . && uv run ty check
uv run pytest -n auto                           # starts its own throwaway Postgres per worker
```

At the pause (`197b5eb`), all gates pass, 2499 tests pass, and `red_remaining.py` reports 14 "Red Config calls" in 5 files. Phase 2a ended at 38.

## What comes next, in order

1. **Finish Phase 2b.** The handoff lists what is left. At the end, `scripts/red_remaining.py` reports 0 "Red Config calls". Before the `register_*` calls are deleted, a frozen snapshot of the Red schema has to exist next to the importer (`scripts/import_red_settings.py`, which owns `SETTINGS_MAP` and `STATE_KEYS`). That keeps the importer and `tests/test_settings_map_coverage.py` working. The handoff says whether the snapshot exists yet and where.
2. **Run a live check on Red before Phase 3.** Start the dev bot on Red with `DATABASE_URL` pointing at a database loaded from the dev instance with `scripts/import_red_settings.py --apply`. Then check that the settings commands read and write the database. **Ask the operator first.** They often run the dev bot under the VS Code debugger (`redbot rsc --dev --debug`), and two processes on one token answer every command twice. Check `pgrep -af redbot` and `ss -ltnp | grep 8008`.
3. **Phase 3: replace the runner.** The plan is in [plan.md](plan.md). Each item below is a behaviour Red gives today that changes silently without a replacement. The evidence is in [validation.md](validation.md) under "Red behaviours the issue misses".
   - `allowed_mentions=AllowedMentions(everyone=False, roles=False)` on the bot. 13 send sites pass partial `AllowedMentions` objects that would otherwise allow `@everyone`, for example `rsc/admin/agm.py:173`. Test the merged payload of both a `users=True` and a `roles=True` send.
   - `commands.AutoShardedBot`, not `Bot`, because `shard_count` is `None` on `Bot` and `/serverinfo` crashes (`rsc/utils/utils.py:983`).
   - Intents: `members`, `message_content`, `presences` and `voice_states`. `/userinfo` and `/serverinfo` read presence and voice.
   - A SIGTERM handler that awaits `bot.close()`, so `cog_unload` runs. Also `help_command=None` and uvloop.
   - Root logging configured in the entry point, with rotating files in `LOG_DIR`, a separate DEBUG file for the LLM payloads, and stdout. Red keeps 1 MB x 9 parts, about a month of production history. Rename `red.rsc.*` loggers to `rsc.*`. `/rsc loglevel` hardcodes `red.rsc` (`rsc/core.py`), and `/logs tail` finds Red's handler by class.
   - A `CommandTree.on_error` that logs with `exc_info`, so Sentry and `/logs traceback` keep working, and an `interaction_check` that ignores bots. Write the reply texts from the corrected list in validation.md.
   - `OWNER_IDS` required, `BotSettings` from pydantic-settings, owner-only `/dev sync` with the allowlist.
   - Remove `red-discordbot`, `pip`, `trio`, the three `info.json` files, the requirements exports and their hooks. Re-enable `uv audit` and update the CI runtime job, which imports `redbot`.
   - `rsc/__init__.py` imports the whole cog and Red. So every `alembic` run loads Red and takes about 2.3 s until Phase 3 replaces that file.
4. **Phase 4: `/dev update`.** Follow [evidence/E-self-update.md](evidence/E-self-update.md). The command lives outside the `rsc` cog, so a broken cog can still be fixed from Discord.
5. **Phase 5: deployment files** (systemd unit, production compose for Postgres, `pg_dump` backup job, bot Dockerfile and compose service, `/healthz`).
6. **Phase 6: the cutover guide**, `docs/migration-from-red.md`. It covers pre-flight, a staging run, export and import, cutover, checks after cutover, and rollback to Red.

## Open questions for the operator

- AUDIT H-7 fix (`6732269`). Sign-up and the nightly sync now record a Dev League role grant with one `mark()` before adding the role. If adding the role then fails, or the Dev League Interest role doesn't exist yet, the bot won't retry for that member. `/devleague optin` still works. Accept, or record the grant only after the role is added?
- DM runs, still to port. The race fix means that when two admins confirm the intent or activity DMs at once, the second one gets an error naming who just queued them. Today both runs DM everyone. This is the intended fix, but staff will see the new message.

- The worktree has an uncommitted edit to `docs/configuration.md` that changes the example API URL from `https://api.rscna.com/api/v1` to `https://www.rscna.com/api/v1`. No agent reported making it, and the live API host is `api.rscna.com`. Keep or drop it. It has deliberately not been committed.
- Enable any of the 6 commands that production hides today?
- Reserve an LLM question before the agent runs, so concurrent questions can't overshoot the daily cap? That changes what members see when the agent fails, so it was left out of the storage migration.
- Which daily loop should call `llm_usage.prune`?
- Should `scripts/import_red_settings.py --apply` refuse a database that already holds live data?
- Does the LLM listener need the privileged `message_content` intent? It only reads messages that mention the bot. Test on the staging bot.
- Is Docker installed on the VPS (for the Postgres service)? How long does production take from start to ready? Who calls the webhooks on port 8008?

## Data and evidence

- Production data comes from the operator's backup `/mnt/d/rsc/bot_backups/redv3_rscbot2_2026-11-04T20-54-01.tar.gz` (instance `rscbot2`, deployed commit `967c01b`). It contains the bot token and every guild's API keys. Extract it outside the repo with `chmod 700`, and never print values.
- The session scratchpad that held the extraction, the import dry-run reports and the bakeoff candidates is temporary and may be gone. To regenerate the inventory, run `python3 -I docs/plans/red-migration/evidence/inspect_config.py --repo . --data <instance dir> --red-site .venv/lib/python3.11/site-packages`. Regenerate the import report with `uv run python scripts/import_red_settings.py <settings.json>` (dry run by default).
- The production import results to reproduce are 552 keys: 546 imported, 4 defaulted, 2 stale (`LLM.SimilarityCount`, `LLM.SimilarityThreshold`), and 0 anomalies. A second `--apply` changes 0 rows.
- The repo is public. Commit no IDs, values or staff-written text from the real instances. The stored-data report is kept out of git on purpose.

## Gotchas

- **Shell aliases.** The shell profile aliases `rm`, `cp` and `mv` to their `-i` forms. A plain `rm` in an agent command waits forever on a prompt, and one did for 69 minutes. Write `\rm -f`, `\cp -f` and `\mv -f`, and say so in every agent brief.
- **`unset VIRTUAL_ENV`** before `uv` in the worktree. The main checkout's venv is exported in the shell.
- **Tests and Postgres.** The apt Postgres on the dev box needs a password, so tests don't use it. `tests/postgres.py` starts a throwaway cluster with `/usr/lib/postgresql/17/bin/pg_ctl` over `127.0.0.1` (the Unix socket path would be too long), or uses `TEST_DATABASE_URL` when set, as CI does.
- **Lint scope.** Ruff (`force-exclude`) and ty skip `docs/`, where the evidence and codemod scripts live.
- **Commits.** The `uv-export` pre-commit hook rewrites `requirements*.txt` whenever the lock changes. Re-stage and commit again.
- **Type checking.** Use `uv run ty check`, never mypy. Never use `typing.cast`.
- **Writing.** No long dashes and no mid-sentence colons in docs and replies.

## Before handing back at the end

The run keeps a decision trail under the show-me-your-work skill. When the whole migration is done, audit the trail against the transcripts and get a review of it from a different model family. Both were skipped at this pause, which is not a final report.

## How the work was run

The run used the pstack `poteto-mode` skill with the `figure-it-out` playbook. Model roles are in `~/.claude/rules/pstack-models.md`. Code delegates ran on the parent model. The hardest pieces (the data layer) and prose ran on Opus at high effort. Each phase was delegated to a fresh `pstack:poteto-agent` with a self-contained brief. The orchestrator reran every gate and spot-checked the diff before accepting a phase, and logged each decision to [decisions.tsv](decisions.tsv). Keep doing both.
