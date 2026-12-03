# Catch-up with master, December 2026

The migration branch was finished on 2026-11-11. By 2026-12-01 `origin/master` had gained 122 commits from 20 pull requests that still run on Red, and the operator has deployed them to production. This page says what those commits added, how each part fits the migration, and the order in which they are brought onto `migrate-off-red`. Three read-only surveys of master against the branch produced it on 2026-12-01.

## What master added

The split point is `92ecf48`. Master's tip was `fa87610`.

| Area | Pull requests | What it is |
|---|---|---|
| Sync rework | 34, 36, 37, 41, 42, 44, 49, 52, 53, 59, 61 | Season-aware reads, one role writer, a role table (`planner.py`), every sync as one job with a progress message and a summary card (`sync_job.py`), and a nightly strip of non-playing members |
| Sign-up bans | 60 | `/admin members ban`, `unban` and `bans`, a ban check in `/signup`, `/permfa` and `/intent declare`, and the `MBN` event. Private league events are now always fetched, and the setting only decides whether they are posted |
| Command reference | 43, 47 | `docs/commands.md`, generated from the command tree by `rsc/command_reference.py`, and a role gate on the Numbers commands (`configured_role_required`) |
| Smaller fixes | 32, 40, 56, 58 | `/addrole` and `/removerole` answer first, the website's "no sign-up season" 404, `/admin` back under Discord's 8000 character limit (`rsc/command_limits.py`), `/admin intents ping` within one message |
| Scripts | with the sync rework | `scripts/role_matrix.py`, `scripts/sync_lab.py`, `scripts/sync_season_probe.py` |

Measured against the migration:

- No top-level command was added, removed or renamed. `SYNCED_COMMANDS` and `UNPUBLISHED_COMMANDS` stand as they are. Descriptions and one option type changed, so the command list hash changes and a `/dev sync` is due after the port.
- No Red Config key was added. The importer, `scripts/red_schema.py` and the settings tables are unaffected.
- No new table or settings key is needed. Bans live in the website's API. The sync job's one-per-server hold and its progress message stay in memory, and a restart clears them, as master's own docs say.
- No new dependency, hook, CI job, task loop or migration. `rscapi` moves from 2.4.0 to 2.6.0 in the lock, which the ban models need.
- A trial merge conflicts in 21 files with 35 hunks: 7 files under `rsc/`, 8 tests and 6 docs. `requirements.txt` and `requirements-dev.txt` are changed on master and deleted on the branch.

## Traps

- **Lines that merge with no conflict and are wrong on the branch.** Four `self.api_client(guild)` calls in `rsc/members/members.py`, one `self._league.get(guild.id)` in `rsc/admin/members.py`, and `settings.get("IncludePrivate")` in `_passes_filter` in `rsc/events/events.py`, where the branch passes an `EventSettings` object. The last one runs only for a non-public event.
- **The Dev League grant.** Master's nightly sync reads `should_get_devleague_role`, which the branch replaced with `store.devleague_roles.mark`. That line sits outside every conflict hunk, and the branch's test for it sits inside one.
- **The environment.** The worktree's environment holds `rscapi` 2.4.0. Run `uv sync --locked --all-groups` after the merge, or every ban test fails at import.
- **`ty`.** It is not a project dependency, so `uv run ty check` runs whatever is on `PATH`. The pre-commit hook pins its own version, which was `v0.0.97` during the merge and is `v1.0.0` since the hook update on 2026-12-01. Use the hook as the gate.
- **`rsc/events/events.py`.** Do not resolve its five hunks to the branch's side. Master's signatures lost `include_private`, and the branch's calls still pass it.

## Decisions

Made by the operator on 2026-12-01:

- The sync rework is already deployed to production. Nothing waits for it.
- Full LLM payloads are written to the log only in debug mode. Those logs stay rotated, with a cap on their number and total size.
- Run `pre-commit autoupdate` on the branch as its own change after the merge. Ruff moves from `v0.17.3` to `v0.17.6`, `ty` from `v0.0.97` to `v1.0.0` and the uv hooks from `0.13.7` to `0.13.10`. `ty` 1.0.0 renamed the ignore rule `unresolved-attribute` to `missing-attribute`, so the three ignore comments in `rsc/checks.py` change with the pin.

Made during the catch-up, and open to the operator:

| Question | Choice | Why |
|---|---|---|
| When does a sync record a Dev League grant? | Only when the member's status gives the role (`planner.RULES[status].dev_league`) | The branch's port recorded a grant for every playing member the nightly sync visited. Under Red the sync only read the list. A rostered member would be recorded without getting the role, and would not get it later as a free agent |
| What does the command reference read? | The `RSC` and `Dev` cogs, filtered by `SYNCED_COMMANDS` | Master's page documents the six unpublished commands as if members could run them, and leaves `/dev` out |
| How does the page treat the six unpublished commands? | One closing line that names them and points at issue #30 | They exist in the code and are not in Discord |
| Does the preflight check Discord's size limits? | Yes. `python -m rsc --check` runs `command_limits.problems()` | CI and `/dev update` then refuse a command list Discord would reject. `/admin` is at about 7500 of 8000 characters |
| What does the sync lab refuse to run beside? | A `redbot` process or a `python -m rsc` process | Both hold the token. The `redbot` half goes after the cutover |
| What happens to a sync that is running when `/dev update` restarts the bot? | Nothing new. It stops, and a rerun converges | `rsc/dev.py` must not import the cog. The operations page says not to update during a sync |
| `rscapi` floor | `>=2.6.0` | The ban code needs it |

## Order of work

Steps 1 to 6 are done. Steps 7 and 8 are open.

1. **Done, `23665ad`.** Merge `origin/master` into the branch with a merge commit. Resolve the 21 files, keep the requirements files deleted, sync the environment, and run the two codemods (`tools/codemod_red_runner.py` and `tools/codemod_api_service.py`). Port by hand what they leave: the `defaultdict` fixture in `tests/conftest.py`, one line in `tests/test_admin_members.py`, the events filter, the private-event tests, the intent ping tests and the nightly Dev League test. The merge commit passes every gate.
2. **Done, `2e1c81f`.** Fix the Dev League grant so it is recorded only when the status gives the role.
3. **Done, `ba2a8bc`.** Refit the command reference and the limits check, then regenerate `docs/commands.md`.
4. **Done, `d86deeb`.** Port `scripts/sync_lab.py` and `scripts/sync_season_probe.py`.
5. **Done, `12e4fdb`.** Write LLM payloads only in debug mode. A start with `--debug` or `LOG_LEVEL=DEBUG` is debug mode. `/rsc loglevel` cannot turn the payloads on, and `llm-debug.log` holds 60 MB at most. `tools/mutate_llm_logging.py` breaks 14 behaviours of it, and a test fails for each.
6. **Done, `4c7b4b4`, `d147875` and the commit after it.** Correct the docs that master's changes made wrong, add the sync features to the release checklist as section 14, and bring `RESUME.md` up to date. The docs commit also renamed the Red key names that current pages used for settings to the stored field names, with `tools/codemod_doc_keys.py`.
7. **Done 2026-12-01, by the orchestrator at `9bac657`.** Prove it. Every gate passed on a fresh clone (4014 tests, all nine hooks). `scripts/role_matrix.py --random 205`, run on `master` (`fa87610`) in its own environment and on the branch, then `--compare`: no final state difference across 5670 cases, plain and with `--agm`, and equal request counts. `tools/e2e_dev_update.py` printed "Every check passed." The mutation scripts caught everything: `mutate_llm_logging.py` 14 of 14, `mutate_dev_update.py` 65 of 65, `mutate_api_service.py` 18 of 18 and `mutate_deploy.py` 59 of 59. `mutate_deploy.py` first stopped on a stale entry, because the dated backup copies of 2026-11-11 had moved the text one mutation replaces. The entry is repaired and the dated copies have two mutations of their own.
8. **Done 2026-12-01, by the orchestrator at `3b6e0c3`.** Rerun the importer on a fresh production backup, because production now runs newer code than the 2026-11-04 export. The operator took a backup at 22:58 UTC on 2026-12-01. Only `cogs/RSC/settings.json` was extracted, into a mode 700 folder outside the repo, and deleted afterwards. The dry run reported 567 keys: 560 imported, 5 default, 2 stale (the same two LLM keys as before), `anomaly 0` and `unaccounted 0`. On a throwaway database (compose project `rsc-rehearsal` on port 15432, removed afterwards), `alembic upgrade head` and `--apply` changed 505 rows, a second `--apply` was refused with exit 1, and `--apply --force` changed 0 rows. No value was printed.

The hook update the operator asked for on 2026-12-01 is `06af5d3`, between steps 4 and 5.

## Behaviour the port must keep

Members and staff must see what production shows today. The full lists are in master's own pages, which come over with the merge: `docs/plans/sync-rework.md` (Appendix F holds the staff rulings), `docs/plans/sync-rework-test-checklist.md`, and the module pages for admin, members and events. The points most at risk in a port:

- The nightly sync runs at 07:00 UTC for one server, is skipped with a warning while a staff sync holds the server, and runs the non-playing pass only when the read found playing members.
- Every sync logs one `Sync summary.` line. After the port the logger is `rsc.transactions.writer`.
- One Discord request per changed member, and none when nothing changes.
- A banned member is refused by `/signup`, `/permfa` and `/intent declare` with the date or "permanently", and never sees the staff note. The check lets the member through when the API fails.
- Private league events are always read. `/rsc events private` only decides whether they are posted.
- `/numbers` replies "You do not have permission to run this command." to a member outside the committee.

One departure, by the operator's ruling on 2026-12-03: a dry run no longer posts the paged list "What a live run would change" under its card. Each change is a DEBUG log line instead.

One addition, by the operator's ruling the same day: when a sync's card counts players who are not in the server, a second message lists them in `not-in-server.txt` with their Discord IDs.
