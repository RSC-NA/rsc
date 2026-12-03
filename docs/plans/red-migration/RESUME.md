# Resume here: Red migration (issue #10)

## Handoff state

Updated 2026-12-03 by the orchestrator, after the checklist run and with two background agents still working. Branch `migrate-off-red` is at the commit that last changed this page, and `origin/migrate-off-red` matches it. `git log --oneline -1` names it. The working tree is clean.

This section is the short state, written by `/handoff`. Everything below it is the long cold-start note, which the catch-up agent brought up to date in `9bac657`. Where the two disagree about the review or step 7, this section is newer. Steps 7 and 8 in [The catch-up with master](#the-catch-up-with-master-2026-12-01) below are done.

### Goal

Move the RSC Discord bot off Red-DiscordBot (GitHub issue RSC-NA/rsc#10). After the migration the bot runs on plain discord.py as `RSCBot` (`python -m rsc`), keeps settings and state in PostgreSQL, updates itself from Discord with owner-only `/dev update`, writes rotating log files, and ships with deployment files and an in-depth cutover guide the operator follows on the production host. On 2026-12-01 the operator added: "merge all the updates from master into your new code and update them off red", analysed and fitted to the migration's style.

### Status

| Item | State | Evidence |
|---|---|---|
| Phases 0 to 6 (validation, data layer, storage port, runner, API service, `/dev update`, deployment files, cutover guide) | Done 2026-11-11 | Tip then `7112608`, 2953 tests. Trail audit and an Opus review of the trail were done that day (`decisions.tsv`) |
| Catch-up step 1, merge `origin/master` (`fa87610`) and port off Red | Done, reviewed by the orchestrator | Merge `23665ad`. Fresh clone at `d86deeb`: ruff and format clean, ty hook exit 0, `pytest -n 32` 3992 passed, red gate 0, `--check` passes. 37 of 43 master-only files byte-identical to master |
| Catch-up step 2, Dev League grant only when the status gives the role | Done, reviewed | `2e1c81f`, `claim_devleague_role` in `rsc/transactions/roles.py` |
| Catch-up step 3, command reference and limits check | Done, reviewed | `ba2a8bc` |
| Catch-up step 4, `scripts/sync_lab.py` and `scripts/sync_season_probe.py` | Done, reviewed | `d86deeb` |
| `pre-commit autoupdate` (operator request) | Done, reviewed by the orchestrator | `06af5d3`: ruff 0.17.6, ty 1.0.0, uv 0.13.10. The diff is three pins and the renamed ignore rule on three lines of `rsc/checks.py`. Every hook passes on a fresh clone at `9bac657` |
| Catch-up step 5, LLM payloads only in debug mode, capped at 60 MB | Done, reviewed | `12e4fdb`. The orchestrator read `rsc/logsetup.py` in full and reran `mutate_llm_logging.py` on a fresh clone at `9bac657`: 14 of 14 caught |
| Catch-up step 6, docs, release checklist, cutover guide facts, `RESUME.md` | Done, reviewed | `4c7b4b4`, `d147875`, `9bac657`. The orchestrator read the code and comment diff, read checklist section 14 and checked nine of its claims against the code by grep (all held), and checked the docs key rename: `SETTINGS_MAP` has 57 keys and no key maps to two fields, and `codemod_doc_keys.py --check` reports 0 left. The other docs pages were not read line by line |
| Catch-up step 7, full proof run | Done 2026-12-01, by the orchestrator at `9bac657` | Gates, role matrix against master, update end-to-end run and four mutation scripts all pass. Numbers under Verify |
| Catch-up step 8, importer on a fresh production backup | Done 2026-12-01, by the orchestrator at `3b6e0c3` | Backup `redv3_rscbot2_2026-12-01T22-58-34.tar.gz`. Dry run: 567 keys, 560 imported, 5 default, 2 stale, 0 anomalies, 0 unaccounted. On a throwaway database: `--apply` 505 rows, second `--apply` refused, `--apply --force` 0 rows |

Fresh clone at `9bac657`, run by the orchestrator on 2026-12-01: ruff and format clean, `uvx pre-commit run --all-files` all nine hooks passed, `pytest -n 32` 4014 passed, `--check` "Preflight passed", red gate exit 0.

The port's 30 mutations are the merge agent's evidence. The orchestrator did not rerun them.

**The live test of `/dev update`, 2026-12-03, by the operator on the dev bot.** The clone `/home/xentrick/dev/rsc-live-test` updated from `3f2fd81` to `f1b66e3` from Discord. The plan card listed 119 commits and said dependencies change. The second card said every step passed. After the operator started the bot again by hand, the report card arrived in the channel with the mention, "Dependencies changed and were installed. No migration ran." and "The command list differs from the last sync. Run `/dev sync`." `/dev sync` then answered "Commands synced" with 62 commands. The test found one defect: the bot logged `Exception closing connection` with a `CancelledError` as it stopped. discord.py's `async with bot` waits only for its own part of a close that someone else started, so the process ended while the command's task was still closing the pool. `RSCBot.close()` now runs once for every caller, and leaving `async with bot` waits for all of it. A test in `tests/test_bot.py` reproduced the traceback before the fix. The fix is `28606a9`. The operator then ran three more updates the same day. `f1b66e3` to `28606a9` still logged the traceback once, because the old build did the stop. `28606a9` to `23e671a` was stopped by the fixed build, and `logs/rsc.log` in the clone has no `ERROR` and no traceback after it (checked by the orchestrator). A fourth `/dev update` answered "Already up to date. `migrate-off-red` is at `23e671a`." Both reports said "The command list matches the last sync." `23e671a` drops the line `aiohttp_retry` logs for the first attempt of every API request, which the operator saw as noise at startup. The clone's log has 32 such lines before that build started and none after.

**Pushed, 2026-12-03.** The operator said "Push and open the PR" after the live test. The branch is on GitHub and the pull request is https://github.com/RSC-NA/rsc/pull/66, against `master`. Before the push a fresh clone at `9c70379` passed every gate (4027 tests, nine hooks, preflight, red gate) and `e2e_dev_update.py`, and the branch's diff against `master` was scanned for tokens and IDs: none but the two IDs `master` already holds. CI's first run passed `image`, `runtime` and `typing` and failed two jobs for reasons the dev box hides. `lint`: `scripts/red_remaining.py` had a shebang and was not executable, and ruff does not check that under WSL. `test`: two tests in `tests/test_bot.py` assumed one listener socket, and `localhost` is also `::1` on the CI runner, so there were two. Both are fixed in `d648222`, and the rerun on that commit passed all five jobs (`image`, `lint`, `runtime`, `test`, `typing`).

**After the push, 2026-12-03.** `/rsc loglevel` now logs every change with the old level, the new level and the user's ID, and `httpcore` is held at INFO under a DEBUG root, because it logged every response header of each OpenAI request (`9d97c4d`). The release checklist was rewritten so each of its 199 items has what is checked, `Do`, `Expect` and, where needed, `Needs` (`f0b2735`). The operator has no second Discord account, so no item needs one. Issue https://github.com/RSC-NA/rsc/issues/67 records that the PermFA poll gives no clear sign that an answer was recorded. It is the same on `master` and is not fixed here.

**The operator's checklist copy.** The operator ticks `/home/xentrick/dev/rsc-live-test/docs/plans/red-migration/release-test-checklist.md`, which is uncommitted and holds their ticks, their notes in parentheses, replies to those notes and lines that start "Run by Claude". Never overwrite it. Carry a change of the branch checklist into it by matching items by position or by the start of their first line. The modified file and an untracked `.env.bak` in that clone block `git pull` and `/dev update` there, so set the checklist aside and put it back around an update. The branch checklist carries no ticks.

**The orchestrator's checklist run, 2026-12-03, on `f0b2735`.** The operator had ticked 58 items and asked for whatever a shell could settle. 17 more were ticked and 5 annotated as partly run, each with a note of what was run. Passed: `e2e_dev_update.py` (26 checks), `systemd-analyze verify`, the image build with `check_image.sh`, CI's five jobs, `/healthz` and the loopback bind on the dev bot, the command reference, the lowered-limit refusal of `--check` (`/admin` is 7517 of 8000 characters), log rollover and the `httpcore` check in a scratch process, and the four import items of section 12 on a throwaway compose project with the 2026-12-01 export (567 keys, 505 rows, second apply refused, reset and apply again). On the same throwaway database `db_backup.sh` wrote its dump and stopped at the missing `gcloud`, the dump restored, and a stopped database left the old dump unchanged. The dev box runs systemd under WSL, which the checklist used to deny. Nobody has started the unit there.

### In progress

**Production runs the new bot since 2026-12-03, about 14:24 local time.** Pull request #66 was merged to `master` as `1a2243c` at the operator's request, and the operator followed `docs/migration-from-red.md` on the host with the orchestrator checking each output. The guide was changed during the cutover on the branch `cutover-record`: Docker was not installed and is now pre-flight step 6, and the operator asked for a full backup first and for the bot to live in `~/repos/rsc`, so Red's checkout was moved to `~/repos/rsc-red` and the new bot was cloned in its place. The section "What has been run and what has not" in the guide records every step's result. Red's unit is stopped and disabled. Its data and checkout are unchanged, so [Roll back to Red](../../migration-from-red.md#roll-back-to-red) stays open until the first match night has passed.

On the host: the crontab runs `db_backup.sh` daily at 09:30 and the Red backup weekly. An edit with `crontab -e` had replaced the Red line, and it was put back. The Red backup is still needed, because `RSCBot` and `RSC6Mans` run on Red and have no other backup. The cutover's copies are in `~/rsc-cutover` and in the bucket as `rsc_bot_backup-before-cutover.tar.gz`.

### Next steps

1. The morning after the cutover, check that the 09:30 database backup ran from cron (`ls -l ~/backup/rsc_bot_db.dump`, `tail -5 ~/backup/db_backup.log`).
2. Watch the first match night. Then follow [After the rollback window](../../migration-from-red.md#after-the-rollback-window).
3. `/dev refreshcache` and the transaction channel sort and mark were built by agents on 2026-12-03 and pass every gate on top of `master`. They reach production only through `/dev update` and `/dev sync`. Preview them on the dev bot first.
4. Done on 2026-12-03. The live-test clone, the worktree and the test Postgres on port 5433 are removed. `~/dev/rsc` is the dev bot now, with its own `rsc-bot` compose database on port 5433 and settings imported from the dev Red instance `rsc`.

### Decisions

Operator rulings, 2026-12-01:

- Which workstream: "Red migration".
- Ordering against the sync rework: "I already deployed that, you just need to merge all the updates from master into your new code and update them off red".
- LLM logging: "Only have the full LLM payload written to logs when debug mode is enabled. Make sure those logs are rotated and can only reach a certain total number and size."
- "Do a pre-commit autoupdate while you're at it". This replaced the orchestrator's default of leaving the ty pin alone.
- "Yes, start the analysis" (analysis before the merge, not merge first).

Orchestrator defaults, open to the operator (reasons in `master-catchup.md`):

- A sync records a Dev League grant only when the member's status gives the role. The Phase 2b port recorded every playing member the nightly sync visited. It never ran in production.
- The command reference reads the `RSC` and `Dev` cogs through `SYNCED_COMMANDS`, shows `/dev` as bot owner only, and names the six unpublished commands in one closing line that points at issue #30.
- `python -m rsc --check` refuses a command list over Discord's size limits.
- The sync lab refuses to run beside `redbot` or `python -m rsc`.
- A role sync running when `/dev update` restarts is left to stop. A rerun converges.
- `rscapi>=2.6.0`.
- Debug mode for LLM payloads is decided at startup only (`--debug` or `LOG_LEVEL=DEBUG`). `/rsc loglevel` does not turn it on. The agent checked who can run that command: it is bot owner only (`bot_owner_required()` in `rsc/core.py`), so no staff role reaches it.
- The limits tests cover the 62 published commands, not the six unpublished ones (the merge agent's choice, reported to the operator).

More operator rulings, 2026-12-01:

- The handoff goes in this page, not in a separate file: "There is an existing document we have already, use that please". A `.handoff/migrate-off-red.md` file was written first and deleted.
- "We are about to run out of session limit, document everything please" (the reason this section was rewritten mid-step).

Operator ruling during the live test, 2026-12-03:

- A dry run posts no list of changes. "I don't think I need the second card \"What a live run would change\" that should just happen in the debug logs on the terminal/shell/file log if debug is enabled." The card keeps its "Would change" count, and each change is one DEBUG line from `rsc.admin.sync_job`. This is the one place where the new bot shows staff less than production on Red, by the operator's choice.
- The players who are not in the server are listed for staff. "I do however, want to see a list of players not in the server, make sure discord ID is included in that list." Asked where, the operator chose "Text file under the card" over a paged card, 20 names on the card, and the log alone. A second message carries `not-in-server.txt`, for dry and live runs. Production on Red shows only the count.
- The update cards on a bot with no service manager: "Honest message". The plan card and the second card say the bot stops and has to be started by hand. Under systemd the wording is unchanged. Chosen over the bot starting itself again, which loses the VS Code debugger, and over leaving the cards as they were.
- Push and open the pull request: "Push and open the PR", given on 2026-12-03 after the live test. Nothing is merged or deployed.

Operator rulings at the second pickup, late on 2026-12-01:

- The production backup for step 8: "I'll take one now". The operator copied it to `/mnt/d/rsc/bot_backups` the same evening, and step 8 ran on it.
- What comes next: "Wait for my live test". Nothing is pushed and no pull request is opened until the operator has tried `/dev update` on the dev bot.
- Hook versions: "Leave pinned". No autoupdate workflow, and ruff and ty stay as pinned hooks. The operator runs `pre-commit autoupdate` by hand.

The catch-up agent's choices in `06af5d3..9bac657`, accepted by the orchestrator in review and open to the operator:

- Debug mode lasts until the restart. In debug mode `/rsc loglevel INFO` does not stop the payload file.
- A start without debug mode leaves older `llm-debug.log` parts on disk. The docs tell the operator to delete them by hand.
- `tools/codemod_doc_keys.py` renamed 78 Red key names to stored field names in `docs/configuration.md` and five module pages, and five more were changed by hand. That is wider than the brief asked. Mapping tables with a "Red key" column are kept. Reverting the `docs/configuration.md` part of `4c7b4b4` restores the Red names if the operator prefers them.
- Section 14 sits at the end of the release checklist, so sections 1 to 13 keep their numbers. Section 1 names the pre-commit hook as the type check.
- The `Dockerfile` still copies uv from the `0.13.7` image. It is not a hook, so the hook update left it.

Dropped: rebasing the branch onto master (a merge commit was used, no history rewrite). Merging first and analysing afterwards. A role matrix run with `--random 5535`, which did not finish one of four runs in ten minutes. The merge agent's "5535 random cases" was `--random 205` (27 columns times 205 members), and that takes about two minutes a run.

Older decisions are in `RESUME.md` and `decisions.tsv`.

### Things to know

- The shell aliases `rm`, `cp`, `mv` to interactive forms. Use `\rm -f`, `\cp -f`, `\mv -f`.
- `unset VIRTUAL_ENV` before `uv` in the worktree. Sync only with `uv sync --locked --all-groups`. A plain `uv sync` removes the scripts group.
- Guard every `cd` with `|| exit 1`. On 2026-12-01 a verification run fell through a failed `cd` into the main checkout `/home/xentrick/dev/rsc`. It was read-only and changed nothing, but its test count was master's.
- `/tmp` scratch folders do not survive weeks. Make a fresh verification clone each time.
- Never touch `/home/xentrick/dev/rsc` (main checkout, `master`, 13 commits behind `origin/master`) or the worktrees under `/home/xentrick/dev/rsc/.claude/worktrees` (the sync rework's).
- Never start the bot against Discord, never bind port 8008, never use the database on `127.0.0.1:5433` from tests or agents. The operator's dev bot holds the token.
- Never run `redbot-setup`. Never print a secret. The repo is public: commit no real IDs or values.
- Type checking is `ty` only, never mypy, never `typing.cast`. After `06af5d3` the hook pins ty 1.0.0, and the gate is `uvx pre-commit run --all-files`. The `ty` on `PATH` on the dev box is 0.0.115, which is what `uv run ty check` runs. Both pass on the branch.
- No attribution lines in commit messages or PR descriptions.
- Docs and replies use no long dashes and no colon as a mid-sentence connector.
- The branch is pushed since 2026-12-03 and tracks `origin/migrate-off-red`. Push each new commit, and CI runs on the pull request. `master` is still at `fa87610`.
- Ruff's rule for a shebang on a file that is not executable (EXE001) does not run under WSL, so the dev box passes what CI fails. A new script with a shebang needs `git update-index --chmod=+x`.
- `localhost` resolves to `127.0.0.1` alone on the dev box and to `127.0.0.1` and `::1` on the CI runner. A test that binds a listener must name an address.
- A bot started without debug mode no longer writes `llm-debug.log`. Parts that an earlier start left in a log folder stay until someone deletes them.
- The role matrix needs master's own environment, because master imports Red. Clone the repo to a scratch folder, `git checkout --detach fa87610`, `uv sync --locked --all-groups` there, and run `uv run python scripts/role_matrix.py --random 205 --json <out>` in it (and again with `--agm`). Run the same two in a fresh clone of the branch, then `--compare <master json> <branch json>`. Send the table output to `/dev/null`. It is large.
- Never `pkill -f` on a pattern that is also in your own command line. It killed the orchestrator's shell on 2026-12-01 (exit 144).
- `mutate_deploy.py` checks every text it replaces before it runs anything. When a file it mutates changes, it stops with "the text to replace appears 0 times". Fix the entry in the tool. That happened on 2026-12-01 for `scripts/db_backup.sh`.
- A foreground command stops at 10 minutes. Run the mutation scripts as one background command that writes each script's output to a file.
- The dev box has 15 GB of memory. Run one `pytest -n 32` at a time.
- No `redbot` or `python -m rsc` process was running on the dev box at the start of this session on 2026-12-01 (checked with `pgrep`). Check again before any live test.
- `git stash list` in the repo shows one stash, "On master: superseded: concurrent lobby creation". It is not this work. Leave it.
- The dev bot runs in a terminal or under the VS Code debugger, with no service manager. After `/dev update` closes the bot, the operator starts it again by hand, and the report arrives then. Since 2026-12-03 both cards say so there. The bot decides by systemd's `INVOCATION_ID` in its environment.
- The update's commit count leaves out merge commits. `3f2fd81..f1b66e3` is 119 on the card and 154 with `git log --oneline | wc -l`.
- The dev box's Docker is Docker Desktop. When it is not running, `docker` is not found inside WSL, and the test database on port 5433 is down. `docker compose -p rsc-migrate-off-red up -d db` from the live-test clone starts it.
- Live-test leftovers to remove at the end: the clone `/home/xentrick/dev/rsc-live-test` (at `79eb211`, follows the local branch, holds the operator's uncommitted checklist) and the Docker database `rsc-migrate-off-red-db-1` on port 5433 (`docker compose -p rsc-migrate-off-red down -v`).

### Files

Committed since the pickup (`7112608..HEAD`):

- `docs/plans/red-migration/master-catchup.md`: the catch-up plan (`4815f67`).
- Merge `23665ad`: master's 119 changed files, with `rsc/events/events.py`, `rsc/admin/sync.py`, `rsc/core.py`, `rsc/members/members.py`, `rsc/admin/members.py`, `rsc/admin/intents.py`, `rsc/numbers/numbers.py` hand-resolved, tests ported onto `api_bot`, `MemoryStore` and the Postgres `store`, `scripts/sync_season_probe.py` ported to `bot.api`, `pyproject.toml` floor `rscapi>=2.6.0`, one widened rule in `tools/codemod_api_service.py`.
- `2e1c81f`: `rsc/transactions/roles.py` (`claim_devleague_role`), its three callers, tests, module docs.
- `ba2a8bc`: `rsc/command_reference.py`, `rsc/command_limits.py`, `rsc/launch.py` (preflight), `rsc/dev.py` (owner marker), `docs/commands.md` regenerated, tests.
- `d86deeb`: `scripts/sync_lab.py`, `tests/test_sync_lab.py`, `tests/test_sync_season_probe.py`, `docs/scripts.md`.
- `06af5d3`: `.pre-commit-config.yaml`, three ignore comments in `rsc/checks.py`, and the `ty` notes in `master-catchup.md`.
- `12e4fdb`: LLM payload logging in debug mode only. `rsc/logsetup.py`, wording in `rsc/launch.py`, `rsc/__main__.py` and `rsc/developer/developer.py`, tests in `tests/test_logsetup.py`, `tests/test_bot.py` and `tests/test_entrypoint.py`, `tools/mutate_llm_logging.py`, ten docs pages, `.env.example` and a comment in `deploy/rsc-bot.service`.
- `4c7b4b4`: docs and comments that still described Red. `tools/codemod_doc_keys.py`, `docs/configuration.md`, the architecture, development, operations and staff-guide pages, nine module pages, `docs/plans/README.md`, `docs/plans/sync-rework-test-checklist.md`, comments in five files under `rsc/` and three test docstrings.
- `d147875`: section 14 of `release-test-checklist.md` and the facts in `docs/migration-from-red.md`.
- `9bac657`: this page, `plan.md` and `master-catchup.md`.

- The commit after `9bac657`: this section, `decisions.tsv` (the rows of 2026-12-01, with the review and step 7), step 7 marked done in `master-catchup.md` and `plan.md`, and `tools/mutate_deploy.py` (one stale backup mutation repaired, two added for the dated copies).

Uncommitted: nothing. The branch is pushed.

### Verify

Run from a fresh clone of the branch, after `unset VIRTUAL_ENV` and `uv sync --locked --all-groups`.

| Command | Last result |
|---|---|
| `uv run ruff check . && uv run ruff format --check .` | Clean at `9bac657` (orchestrator, fresh clone, 2026-12-01) |
| `uvx pre-commit run --all-files` | All nine hooks passed at `9bac657` with ty 1.0.0, `uv-lock` and `uv-audit` included (orchestrator, fresh clone) |
| `uv run pytest -n 32 -q` | 4015 passed with the close fix (orchestrator, in the worktree, 2026-12-03). 4014 at `9bac657` on a fresh clone |
| `uv run python scripts/red_remaining.py --gate` | Exit 0 at `9bac657` (orchestrator, fresh clone) |
| `uv run python -m rsc --check` | "Preflight passed. Every command loaded and the command lists match." at `9bac657` (orchestrator, fresh clone) |
| `python3 -I docs/plans/red-migration/tools/e2e_dev_update.py --work <empty folder>` | "Every check passed.", exit 0, at `9bac657` (orchestrator, fresh clone) |
| `scripts/role_matrix.py --random 205 --json`, plain and `--agm`, then `--compare` master against the branch | "Final state differences: none, across 5670 cases" for both, exit 0, master `fa87610` against `9bac657` (orchestrator) |
| `python3 -I docs/plans/red-migration/tools/mutate_llm_logging.py` | 14 of 14 caught at `9bac657` (orchestrator, fresh clone) |
| `python3 -I docs/plans/red-migration/tools/mutate_dev_update.py` | 65 of 65 caught, exit 0, at `9bac657` (orchestrator, fresh clone). It takes about 20 minutes |
| `python3 -I docs/plans/red-migration/tools/mutate_deploy.py` | 59 of 59 caught, exit 0, with the repaired tool on the code of `9bac657` (orchestrator). Without `--image`, so the Dockerfile mutations were not run |
| `python3 -I docs/plans/red-migration/tools/mutate_api_service.py` | 18 of 18 caught, exit 0, at `9bac657` (orchestrator, fresh clone) |
| `uv run python scripts/import_red_settings.py <settings.json>` on the 2026-12-01 export, then `--apply` on a throwaway database | 567 keys, 0 anomalies, 0 unaccounted. 505 rows applied, second apply refused, forced apply 0 rows (orchestrator, fresh clone at `3b6e0c3`) |
| `uv run python docs/plans/red-migration/tools/codemod_doc_keys.py --check` | "0 Red keys left" at `9bac657` (orchestrator) |

Verified live on the dev bot on 2026-12-03: `/dev update` and `/dev sync` from Discord, with a manual start in place of a service manager. Verified on GitHub on 2026-12-03: CI, all five jobs, on pull request #66. Never verified by anyone: `/dev update` restarted by systemd, the systemd unit under a real systemd, the `gcloud` upload, and every cutover guide command that needs the production host.

### Open questions

- Whether `/rsc loglevel` should be able to turn LLM payload logging on without a restart. The default is no. The same goes for turning it off: in debug mode it stays on until the restart.
- Whether `docs/configuration.md` should name settings by their stored field names (as it does since `4c7b4b4`) or keep the Red key names staff knew. A no means reverting that page's part of the commit.
- Whether the six unpublished commands should keep limit tests.
- Whether to open an issue for moving the API wrapper methods off the mixins after cutover. The orchestrator offered on 2026-11-11 and got no answer.

### Pointers

- Catch-up plan: `/home/xentrick/dev/rsc-migrate-off-red/docs/plans/red-migration/master-catchup.md`
- Decision trail: `/home/xentrick/dev/rsc-migrate-off-red/docs/plans/red-migration/decisions.tsv`
- Release checklist: `/home/xentrick/dev/rsc-migrate-off-red/docs/plans/red-migration/release-test-checklist.md`
- Cutover guide: `/home/xentrick/dev/rsc-migrate-off-red/docs/migration-from-red.md`
- Master's sync records: `docs/plans/sync-rework.md`, `docs/plans/sync-rework-test-checklist.md` in the same worktree
- Pull request: https://github.com/RSC-NA/rsc/pull/66 (open, against `master`). Issues: https://github.com/RSC-NA/rsc/issues/10 (open), https://github.com/RSC-NA/rsc/issues/30 (open).
- Production backups used: `/mnt/d/rsc/bot_backups/redv3_rscbot2_2026-11-04T20-54-01.tar.gz` and `redv3_rscbot2_2026-12-01T22-58-34.tar.gz` in the same folder (both hold the token and API keys)
- Memory: `/home/xentrick/.claude/projects/-home-xentrick-dev-rsc/memory/red-migration-resume.md`

Phase 2b finished on 2026-11-10. Its last commit deletes Red `Config`, and `git log --oneline -1 -- scripts/red_schema.py` names it. Phases 2c and 3a finished the same day. The bot no longer runs on Red. It starts with `python -m rsc`. Phase 3b (the API service) finished the same day too, and so did Phase 4 (`/dev update`) and Phase 5 (the deployment files). Phase 6, the cutover guide, is written ([docs/migration-from-red.md](../../migration-from-red.md)) and has not run on a host. On 2026-12-01 the branch was caught up with `master`, which had gained 20 pull requests that production already runs. [master-catchup.md](master-catchup.md) is the plan and the record of that work, and [The catch-up with master](#the-catch-up-with-master-2026-12-01) below says where it stands. This page is the cold-start note for whoever picks the work up. Read it first, then [handoff-phase-2b.md](handoff-phase-2b.md) for how Phase 2b ended.

## The goal

Move the bot off Red-DiscordBot. After the migration the bot runs on plain discord.py, keeps all settings and state in PostgreSQL, updates itself from Discord with `/dev update` (git pull, `uv sync`, migrate, restart, and a report in the channel), and writes rotating log files on disk as well as stdout. Production keeps running from the uv venv under systemd at cutover. A Dockerfile and a compose service for the bot ship on the branch for a later move. The deliverable ends with an in-depth cutover guide that the operator runs on the host.

All work is on the branch `migrate-off-red` in the worktree `/home/xentrick/dev/rsc-migrate-off-red`. Its merge base with `origin/master` is `fa87610` since the merge on 2026-12-01 (`23665ad`). Before that merge it was `92ecf48`, the last time the branch took `master` during the migration. `967c01b` is the commit production ran when the work started on 2026-11-04, and production has moved on since. The branch was pushed on 2026-12-03 as pull request #66. Nothing has touched production.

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
| Catch-up with `master`, 2026-12-01 | Steps 1 to 6 of [master-catchup.md](master-catchup.md) are done. Steps 7 and 8 are open. See [The catch-up with master](#the-catch-up-with-master-2026-12-01) |

The decision trail is [decisions.tsv](decisions.tsv). Render it with `column -s$'\t' -t docs/plans/red-migration/decisions.tsv | less -S`.

## Check the state in six commands

Run these from the worktree root.

```
unset VIRTUAL_ENV
uv sync --locked --all-groups
uv run python scripts/red_remaining.py --gate   # exits 0 since Phase 3a. Nothing of Red is left in the code
uv run python -m rsc --check                    # loads every command with no Discord login and no database
uv run ruff check . && uv run ruff format --check .
uvx pre-commit run --all-files                  # every hook. Its ty hook is the type check gate, pinned at ty 1.0.0
uv run pytest -n auto                           # starts its own throwaway Postgres per worker
```

At the end of Phase 2b, all gates pass, 2541 tests pass, and `red_remaining.py` reports 0 "Red Config calls". Phase 2a ended at 38. At the end of Phase 2c, 2560 tests pass. At the end of Phase 3a, 2664 tests pass, `red_remaining.py --gate` exits 0, and `uv audit` runs as a pre-commit hook. At the end of Phase 3b, 2690 tests pass. At the end of Phase 4, 2862 tests pass. At the end of Phase 5, 2948 tests pass. At the end of Phase 6 and the trail review on 2026-11-11, 2953 tests pass. After the merge of `master` and its port on 2026-12-01 (`d86deeb`), 3992 tests pass. At the end of the catch-up's step 6, 4014 tests pass.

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
7. **The catch-up with `master`.** Steps 1 to 6 are done. Steps 7 and 8 and the operator's part are listed under [The catch-up with master](#the-catch-up-with-master-2026-12-01).

## The catch-up with master, 2026-12-01

By 2026-12-01 `origin/master` had gained 122 commits from 20 pull requests since the branch last took it, and the operator had deployed them to production on Red. [master-catchup.md](master-catchup.md) says what they added, the traps in the merge, the decisions, and the order of work. What was done, each as one commit or a short run of commits:

| Step | Commits | What |
|---|---|---|
| 1. Merge `origin/master` (`fa87610`) and port it off Red | `23665ad` | The sync rework, sign-up bans, the command reference and the smaller fixes now run on the store and `bot.api` |
| 2. The Dev League grant | `2e1c81f` | A sync records a grant only when the member's status gives the role |
| 3. The command reference and the limits check | `ba2a8bc` | `docs/commands.md` is built from the commands Discord gets, and `python -m rsc --check` refuses a command list Discord would reject |
| 4. The sync scripts | `d86deeb` | `scripts/sync_lab.py` and `scripts/sync_season_probe.py` |
| The hook update the operator asked for | `06af5d3` | Ruff `v0.17.6`, `ty` `v1.0.0`, the uv hooks `0.13.10`. `ty` 1.0.0 renamed one ignore rule, on three lines of `rsc/checks.py` |
| 5. LLM payloads in debug mode only | `12e4fdb` | `llm-debug.log` is written only after a start with `--debug` or `LOG_LEVEL=DEBUG`, and holds 60 MB at most. `/rsc loglevel` cannot turn it on |
| 6. Docs, the release checklist, the cutover guide, this page | `4c7b4b4`, `d147875` and the commit after it | Pages that still described Red, section 14 of the checklist, and a guide that reads production's commit and counts on the day |

**Step 7, the proof run.** Done on 2026-12-01 at `9bac657`. Every gate on a fresh clone, the role matrix against `master` (plain and with `--agm`), `tools/e2e_dev_update.py` and the four mutation scripts all pass. The numbers are in the Verify table of [Handoff state](#handoff-state) and in [master-catchup.md](master-catchup.md).

**Step 8, the importer on a fresh production backup.** Done on 2026-12-01 on the export of 22:58 UTC that day: 567 keys, 560 imported, 5 default, 2 stale, 0 anomalies and 0 unaccounted. On a throwaway database `--apply` changed 505 rows, a second `--apply` was refused and `--apply --force` changed 0 rows.

Still open:

- **The operator's part, unchanged.** The live `/dev update` test on the dev bot, the push and the pull request, sections 1 to 11 and 14 of the [release test checklist](release-test-checklist.md), the rehearsal in section 12, and the cutover with [docs/migration-from-red.md](../../migration-from-red.md).
- **A `/dev sync` is due after the cutover build first starts.** The merge changed command descriptions and one option type, so the command list differs from any list synced before it.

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

- Production data comes from the operator's backup `/mnt/d/rsc/bot_backups/redv3_rscbot2_2026-11-04T20-54-01.tar.gz` (instance `rscbot2`, which ran commit `967c01b` that day). It contains the bot token and every guild's API keys. Extract it outside the repo with `chmod 700`, and never print values. Production has been updated since, so the backup is an example and not the data the cutover imports. The cutover guide copies Red's live settings on the day.
- The session scratchpad that held the extraction, the import dry-run reports and the bakeoff candidates is temporary and may be gone. To regenerate the inventory, run `python3 -I docs/plans/red-migration/evidence/inspect_config.py --repo . --data <instance dir> --red-site .venv/lib/python3.11/site-packages`. Regenerate the import report with `uv run python scripts/import_red_settings.py <settings.json>` (dry run by default).
- The import results to reproduce from that 2026-11-04 backup are 552 keys: 546 imported, 4 defaulted, 2 stale (`LLM.SimilarityCount`, `LLM.SimilarityThreshold`), and 0 anomalies. A second run, which now needs `--apply --force`, changes 0 rows. A fresh backup gives other counts. What must hold on it is 0 unaccounted and 0 anomalies.
- The repo is public. Commit no IDs, values or staff-written text from the real instances. The stored-data report is kept out of git on purpose.

## Gotchas

- **Shell aliases.** The shell profile aliases `rm`, `cp` and `mv` to their `-i` forms. A plain `rm` in an agent command waits forever on a prompt, and one did for 69 minutes. Write `\rm -f`, `\cp -f` and `\mv -f`, and say so in every agent brief.
- **`unset VIRTUAL_ENV`** before `uv` in the worktree. The main checkout's venv is exported in the shell.
- **Tests and Postgres.** The apt Postgres on the dev box needs a password, so tests don't use it. `tests/postgres.py` starts a throwaway cluster per worker with `/usr/lib/postgresql/17/bin/pg_ctl`, listening only on a Unix socket in a short `/tmp/rsc-pg-*` folder, or uses `TEST_DATABASE_URL` when set, as CI does. TCP ports were dropped because two workers could pick the same one.
- **Lint scope.** Ruff (`force-exclude`) and ty skip `docs/`, where the evidence and codemod scripts live.
- **Commits.** The `uv-audit` pre-commit hook runs whenever `uv.lock` or `pyproject.toml` is staged, and needs network access.
- **Gates.** Don't pipe a gate into `tail` inside an `&&` chain. The pipe hides its exit code, and a failed check then looks like a pass.
- **Type checking.** The gate is the `ty` hook, `uvx pre-commit run ty --all-files`, at the version `.pre-commit-config.yaml` pins. `uv run ty check` runs whatever `ty` is on `PATH`, because `ty` is not a project dependency. Never mypy. Never use `typing.cast`.
- **Writing.** No long dashes and no mid-sentence colons in docs and replies.

## Before handing back at the end

The run keeps a decision trail under the show-me-your-work skill. The trail was audited against the transcripts on 2026-11-11, and an Opus reviewer read the trail and the transcript the same day and raised ten flags. Both are rows in [decisions.tsv](decisions.tsv), dated 2026-11-11. The catch-up of 2026-12-01 added rows after that audit. Audit those rows and get them reviewed before the final report.

## How the work was run

The run used the pstack `poteto-mode` skill with the `figure-it-out` playbook. Model roles are in `~/.claude/rules/pstack-models.md`. Code delegates ran on the parent model. The hardest pieces (the data layer) and prose ran on Opus at high effort. Each phase was delegated to a fresh `pstack:poteto-agent` with a self-contained brief. The orchestrator reran every gate and spot-checked the diff before accepting a phase, and logged each decision to [decisions.tsv](decisions.tsv). Keep doing both.
