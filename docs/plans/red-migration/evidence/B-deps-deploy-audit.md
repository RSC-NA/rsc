# B: dependencies, deployment, CI and AUDIT claims in issue #10

Checked against worktree `/home/xentrick/dev/rsc-migrate-off-red` at `967c01b` (= origin/master), on 2026-11-04. Read-only. Issue #10 was created 2026-10-28 23:59Z and last edited 2026-10-29 17:51Z (`gh issue view 10 --json createdAt,updatedAt`). A claim that was already false at that time is WRONG. A claim that was true then and has changed since is DRIFTED.

Helper scripts and raw output are in the same folder: `pins.py` (Red pins vs lock), `wheels.py` and `wheels.out` (PyPI wheel check), `runtime-deps.txt`, `py314/` (3.14 resolution test).

## 1. "Why" section

| claim | verdict | evidence |
|---|---|---|
| Red 3.5.24 declares `Requires-Python >=3.8.1,<3.12` | VERIFIED | `.venv/lib/python3.11/site-packages/red_discordbot-3.5.24.dist-info/METADATA`: `Requires-Python: >=3.8.1,<3.12` |
| "we run 3.12.12", "Red is already behind us" | DRIFTED | `.python-version` is `3.11.15`. `pyproject.toml` has `requires-python = ">=3.11,<3.12"`, and `uv.lock` has `requires-python = "==3.11.*"`. Commits d4f8bbf (11-04, "Pin Python 3.11, the newest Red supports") and 5129072 (exact 3.11.15). Dev, CI and prod are now inside Red's supported range. |
| Red pins discord.py 2.7.1, aiohttp 3.9.5, orjson, click, idna, markdown, pygments "and more" | VERIFIED as Red's metadata. DRIFTED for what we install. | Red has 32 unconditional `==` pins (full list below). aiohttp, idna, markdown, orjson, pygments, brotli, aiosignal, propcache and yarl are now raised past Red's pins by `[tool.uv] override-dependencies` (feb1369, 11-04, closes #19). discord.py 2.7.1 is pinned and is also the latest on PyPI, so that pin holds nothing back today. |
| `uv audit` can't pass because of Red's `==` pins, so it is switched off in `.pre-commit-config.yaml` | DRIFTED | It is still not a hook. The comment now reads: "uv-audit is not run here. Red-DiscordBot pins ... the [tool.uv] overrides in pyproject.toml lift those pins so `uv audit` passes. Run it by hand." `uv audit --frozen` today: `Found no known vulnerabilities and no adverse project statuses in 105 packages`. CI doesn't run it either. |
| The pins have no 3.14 wheels and block #8 | DRIFTED / partly WRONG | Pins that still lack a cp314 wheel at the pinned version: `apsw==3.46.1.0`, `rapidfuzz==3.9.7`, `uvloop==0.21.0` and `zstandard==0.23.0`. `frozenlist==1.5.0` and `multidict==6.1.0` have only the pure-Python fallback wheel. Red's `typing-extensions==4.13.2` pin also caps `pydantic` at 2.11.10, because pydantic 2.12 needs `typing-extensions>=4.14.1` and 2.14.2 needs `>=4.16.0`. `uv lock --dry-run --upgrade` leaves pydantic and openai where they are. That holds `pydantic-core` at 2.33.2, which has no cp314 wheel. **Test:** `uv pip compile` of `red-discordbot==3.5.24` with today's overrides plus `apsw>=3.54.1.0, rapidfuzz>=3.14.6, uvloop>=0.23.0, zstandard>=0.25.0, multidict>=7.2.1, frozenlist>=1.8.0`, for `--python-version 3.14 --only-binary :all:`, **resolves** with every package a wheel. Without those extra overrides it fails on `apsw`. uv ignores Red's `<3.12` upper bound (it also installed Red on 3.12.12 before). So the pins block 3.14 only until a few more overrides are added. Whether Red 3.5.24 runs on 3.14 is UNVERIFIABLE here, because it was not executed. pip honours `Requires-Python`, so the README's pip fallback would refuse Red on 3.14 (inference, not run). |
| Issue #8 says the bot runs 3.12.12 with aiohttp 3.9.5 locked | DRIFTED | Its body is from 2026-10-28. Locked aiohttp is now 3.14.5 and Python is 3.11.15. Its second comment asks for #8 to go in tandem with #10. |

**Every unconditional `==` pin in Red 3.5.24 vs `uv.lock` today** (`python3 -I pins.py uv.lock METADATA`):

| package | Red pin | uv.lock | |
|---|---|---|---|
| aiohttp | 3.9.5 | 3.14.5 | overridden |
| aiohttp-json-rpc | 0.13.3 | 0.13.3 | same |
| aiosignal | 1.3.1 | 1.4.0 | overridden |
| apsw | 3.46.1.0 | 3.46.1.0 | same (latest 3.54.1.0) |
| attrs | 25.3.0 | 25.3.0 | same (latest 26.1.0) |
| babel | 2.18.0 | 2.18.0 | same |
| brotli | 1.2.0 | 1.2.1 | overridden |
| click | 8.1.8 | 8.1.8 | same (latest 8.5.0) |
| discord-py | 2.7.1 | 2.7.1 | same (= latest) |
| frozenlist | 1.5.0 | 1.5.0 | same (latest 1.8.0) |
| idna | 3.11 | 3.20 | overridden |
| markdown | 3.7 | 3.11.2 | overridden |
| markdown-it-py | 3.0.0 | 3.0.0 | same (latest 4.2.0) |
| mdurl | 0.1.2 | 0.1.2 | same |
| multidict | 6.1.0 | 6.1.0 | same (latest 7.2.1) |
| orjson | 3.10.15 | 3.13.0 | overridden |
| packaging | 26.0 | 26.0 | same (latest 26.3) |
| platformdirs | 4.3.6 | 4.3.6 | same (latest 4.14.5) |
| propcache | 0.2.0 | 0.5.4 | overridden |
| psutil | 7.2.2 | 7.2.2 | same |
| pygments | 2.19.2 | 2.21.0 | overridden |
| python-dateutil | 2.9.0.post0 | 2.9.0.post0 | same (latest 4.0.0) |
| pyyaml | 6.0.3 | 6.0.3 | same |
| rapidfuzz | 3.9.7 | 3.9.7 | same (latest 3.14.6) |
| red-commons | 1.0.0 | 1.0.0 | same |
| red-lavalink | 0.11.1 | 0.11.1 | same |
| rich | 14.3.3 | 14.3.3 | same (latest 15.0.0) |
| schema | 0.7.8 | 0.7.8 | same |
| six | 1.17.0 | 1.17.0 | same |
| typing-extensions | 4.13.2 | 4.13.2 | same (latest 4.16.0). Holds back pydantic and openai. |
| yarl | 1.15.2 | 1.25.1 | overridden |
| zstandard | 0.23.0 | 0.23.0 | same (latest 0.25.0) |
| uvloop (non-win32 CPython) | 0.21.0 | 0.21.0 | same (latest 0.23.0) |
| distro (linux) | 1.9.0 | 1.9.0 | same |
| importlib-metadata, zipp (py != 3.10/3.11), async-timeout (py != 3.11), colorama (win32), pytz (py 3.8) | various | not in lock, except pytz 2026.1.post1 (our own direct dep) | marker excludes them on Linux CPython 3.11 |

## 2. Deployment today

| claim | verdict | evidence |
|---|---|---|
| uv with `uv.lock`, `.python-version` 3.12.12 | DRIFTED | uv and `uv.lock` are present. `.python-version` is `3.11.15`. `[tool.uv] environments = ["sys_platform == 'linux' and platform_python_implementation == 'CPython'"]` limits the lock to Linux CPython. |
| Three git deps: rscapi (RSC-NA/rsc-api-client), replay-parser and python-ballchasing (xentrick forks) | VERIFIED | `[tool.uv.sources]` has the three `git =` URLs with no `rev`. |
| (Phase 3) git deps "are already locked in `uv.lock`" | VERIFIED | `uv.lock`: python-ballchasing `#7625706a…`, replay-parser `#213feea2…`, rscapi `#d2712e71…`. The same SHAs are in `requirements.txt` as `git+…@<sha>`. pyproject itself is unpinned, so `uv lock --upgrade` moves to HEAD (AUDIT M-11 supply-chain note). |
| `requirements.txt` and `requirements-dev.txt` are exported by pre-commit for the Downloader install | DRIFTED | Two `uv-export` hooks (`--frozen --no-dev --no-hashes` and `--frozen --no-hashes`). The hook comment now says "Mirror uv.lock into requirements.txt as a backup install source". Production builds its venv with `uv sync --locked --no-dev` (docs/deployment.md). The export is for hosts without uv: `pip install --no-deps -r requirements.txt`. No hashes since 6fb5538, so `grep -c -- --hash requirements.txt` gives 0. |
| README install is `[p]repo add`, `[p]cog install`, then a separate `uv pip install -r requirements.txt` into Red's venv | DRIFTED | README now: "Production builds Red's virtual environment from this repo with `uv sync --locked --no-dev`". Without uv: `<bot venv>/bin/python -m pip install --no-deps -r requirements.txt`, and `--no-deps` is required. Then `load downloader`, `repo add`, `cog install`, `load rsc`. |
| "Red's Downloader doesn't install our dependencies" | VERIFIED, with nuance | Neither `info.json` nor `rsc/info.json` has a `requirements` key, so Downloader has nothing to install. Downloader can pip-install declared requirements (`redbot/cogs/downloader/repo_manager.py:130`). |
| Red instance `rsc`, JSON storage, data under `~/.local/share/Red-DiscordBot/data/rsc` | WRONG for production, right for dev | docs/deployment.md: the production instance is **`rscbot2`**, running as user `nickm` on a Debian VPS. `rsc` is the dev instance (docs/development.md, `.vscode/launch.json`). Two other Red instances, `RSCBot` and `RSC6Mans`, share the same data root and `~/.config/Red-DiscordBot/config.json`. The storage backend in production isn't recorded: UNVERIFIABLE from the repo. |
| Deploys are a code update plus `[p]reload rsc`; app command changes need a manual sync | VERIFIED | docs/deployment.md "Updating": `[p]cog update rsc` (which pulls and reloads), `uv sync --locked --no-dev` first if `uv.lock` changed, `[p]slash sync` if the commands changed, and a systemd restart if the Red pin changed. |
| aiohttp app on `localhost:8008` from `start_webapp` in `rsc/core.py` | VERIFIED | `rsc/core.py:404-444`: `web.TCPSite(runner, "localhost", 8008)`. The host and port are hard-coded. It is idempotent (returns if `_web_runner` is set), it is started from `setup()` on every `on_ready`, a bind failure is logged and non-fatal, and the runner is cleaned up in `cog_unload` (`:211-214`). |
| Routes: `/combines_match`, `/combines_event`, `/devleague_match`, `/devleague_event`, `/league_player_update` | VERIFIED | All are POST (`core.py:418-425`). `*_match` → `LobbyRunner.start_game` (`rsc/lobbies/runner.py:116`): parses a JSON object of lobbies into `CombinesLobby`, returns 400 on bad input, 503 if the bot isn't in the guild or the feature is inactive, otherwise spawns `_create_all` in the background and returns 200 at once. `*_event` → `LobbyRunner.handle_event` (`:159`): parses `CombineEvent`, returns 400/503, 501 for any type other than `Finished`, otherwise spawns `teardown` and returns 200. |
| No authentication (AUDIT H-0); localhost is the only protection | VERIFIED | `grep -rn 'hmac\|compare_digest\|Authorization' rsc/lobbies rsc/core.py rsc/combines rsc/devleague` returns nothing. docs/deployment.md: "The routes have no authentication of their own". |
| `/league_player_update` is an empty stub (AUDIT H-8); "currently returns `None`" (Other improvements 8) | WRONG (already when written) | `rsc/leagues/leagues.py:34-39` returns `web.Response(status=501)`, with a comment saying it is a placeholder that nothing is known to post to. Changed in f186ad9 (2026-10-28 16:42 UTC-4), before the issue was created. docs/operations.md uses it as a health probe that "should print `501`". It is still an unimplemented placeholder, but it no longer returns 500. |
| `scripts/bot_backup.sh` tars the whole Red data directory and copies it to `gs://rsc-storage-bucket` | DRIFTED | It now tars `$HOME/.local/share/Red-DiscordBot` **and** `$HOME/.config/Red-DiscordBot` (the instance registry) to `~/backup/rsc_bot_backup.tar.gz`, aborts if tar exits above 1, then `gcloud storage cp` to `gs://rsc-storage-bucket/rsc_bot_backup.tar.gz` (it overwrites; the old delete-first was removed in ccd7820, fixing AUDIT H-9). The archive covers all three Red instances on the host, not just `rscbot2`. |
| No Dockerfile, compose file or systemd unit in the repo | VERIFIED | `git ls-files \| grep -iE 'docker\|compose\|systemd\|\.service'` returns nothing. docs/deployment.md does document the host's systemd unit (see below). |
| No CI; `.github/` doesn't exist (AUDIT L-1) | DRIFTED | `.github/workflows/ci.yml` (f8db8bd, 11-04) runs on push to master, on PRs and on `workflow_dispatch`, with `contents: read` and concurrency cancel. Jobs: **lint** runs `uvx pre-commit run --all-files` with `SKIP: ty,uv-lock,uv-export` (ruff check and format, whitespace, EOF, debug-statements, codespell, uv-sync). **typing** runs `uv sync --locked --all-groups`, then the pre-commit `ty` hook. **runtime** runs `uv sync --locked --no-dev`, then `python -c "import redbot.__main__, redbot.core.bot, rsc"`. **test** runs `uv run --locked pytest -n auto`. There is no `uv audit` and no image build. The commit message says none of them is a required check. |
| How the production process is supervised isn't recorded in the repo | DRIFTED | docs/deployment.md (ac31ba6, 11-04): systemd unit `red2@rscbot2.service` from the template `/etc/systemd/system/red2@.service` with `Restart=always`. Drop-in `override.conf`: `Environment=SENTRY_DSN=<dsn>`, `ExecStart=/home/nickm/repos/rsc/.venv/bin/python -O -m redbot --no-prompt --owner 138778232802508801 %I`. The venv is `~/repos/rsc/.venv` (built with `uv sync --locked --no-dev`). Logs go to journald and to Red's log files. |
| `.vscode/launch.json` runs `-m redbot rsc --dev --debug` | VERIFIED, but the file is not in the repo | `.vscode/` is in `.gitignore` (line 7) and absent from the worktree. The local copy at `/home/xentrick/dev/rsc/.vscode/launch.json` has `"module": "redbot", "args": ["rsc", "--dev", "--debug"]`. Removing it is a local change, not a repo change. docs/development.md links to it, and that link is broken for anyone who clones the repo. |

**What the recently updated docs say about production:**
- `docs/deployment.md`: a Debian VPS, user `nickm`, a checkout at `~/repos/rsc`, venv from `uv sync --locked --no-dev` (Python 3.11.15, Red 3.5.24). Instance `rscbot2` under `red2@rscbot2.service`, with the drop-in shown above. The cog is installed through Downloader from GitHub, so the cog code Red loads is Downloader's copy, while the dependencies come from `~/repos/rsc`. Rollback means pinning both to the same commit. Webhook callers: "Optionally, the RSC website on the same host or reachable through a local proxy". Secrets: the token and per-guild keys are in Red's data directory, and the Sentry DSN is an env var. A "Future: Docker" section lists what an image needs (persistent Red data volume, token at runtime, configurable bind address, restart policy, backup).
- `docs/operations.md`: logs are in `~/.local/share/Red-DiscordBot/data/<instance>/core/logs/` (`latest.log`, `previous.log`, `red-part*.log`), loggers are `red.rsc.<module>`, the level is set with `/rsc loglevel`, and the health checks are `Finished preparing caches.` and `curl -X POST localhost:8008/league_player_update` → 501. Emergency stop: `[p]unload rsc` or `[p]shutdown`.
- `docs/development.md`: dev runs `uv run redbot rsc --dev --debug`, `[p]addpath`, `[p]slash enablecog RSC`, `[p]slash sync`. It is **stale in two places**. It still says `[tool.ty.environment] extra-paths` points at local checkouts, but that table was removed in f8db8bd. It also says "Production installs with plain pip instead", which contradicts deployment.md and the README (uv sync).

## 3. Other improvements: dependencies and config sections

| claim | verdict | evidence |
|---|---|---|
| `pandas` is a runtime dep | DRIFTED | It moved to the `scripts` group in 44c99e8 (2026-10-29, after the issue's last edit). It is not in `[project] dependencies` or `requirements.txt`. |
| `trio` is a runtime dep and `rsc/` doesn't import it | VERIFIED | `"trio>=0.33.0"` is in `[project] dependencies`. No file under `rsc/`, `tests/` or `scripts/` mentions `trio`. In `uv.lock` only `rsc-discord-bot` depends on it. It can be dropped now, without waiting for the migration. |
| `rich` is a runtime dep and `rsc/` doesn't import it | VERIFIED, with a catch | It is in `[project] dependencies`, and `rsc/` has 0 imports. `scripts/calculate_round_mmr.py`, `scripts/test_draft.py` and `scripts/test_valid_franchise_draft_picks.py` import it. Red also pins `rich==14.3.3`, so dropping our direct dep removes nothing while Red stays. When moving it, add it to the `scripts` group; the issue says to, and today that group lacks it. |
| `pip` is a runtime dep and `rsc/` doesn't import it; drop it | VERIFIED, but only after Red is gone | `"pip>=26.2.2"` is in `[project] dependencies` with a comment. `rsc/` has 0 imports. 5129072 ("Make pip a runtime dependency again") explains why: Red imports pip at startup (`redbot/__main__.py:12`, `redbot/core/core_commands.py:17`) and Downloader runs it, but Red doesn't declare it. 80520c3 had moved pip to dev, and a `uv sync --no-dev` venv then failed on the host with `ModuleNotFoundError: No module named 'pip'`. The CI `runtime` job was added to catch exactly that. |
| `pytz`: one import, in `rsc/core.py`; `zoneinfo` already used | VERIFIED | `rsc/core.py:11` `import pytz`. It is used as `pytz.common_timezones` at `:473`, `:475` (autocomplete) and `:621` (validating `/rsc timezone`). `zoneinfo` is imported in 5 `rsc/` files. Note that `zoneinfo.available_timezones()` is a larger set than `common_timezones`, so the autocomplete list and the validation would change unless they filter. |
| Absolute `/home/xentrick/dev/...` paths in `[tool.ty.environment] extra-paths` | DRIFTED | The table was removed in f8db8bd ("ty refuses to start when one is missing"). There is no `ty.toml`. |
| Absolute paths in `[tool.mypy]` | VERIFIED | `mypy_path` lists `/home/xentrick/dev/python-replay-parser`, `/home/xentrick/dev/rsc-api-client` and `/home/xentrick/dev/python-ballchasing`. |
| `[tool.mypy]` and `[tool.isort]` sections still exist and are deprecated | VERIFIED | Both are in `pyproject.toml`. docs/development.md: "mypy config in pyproject is legacy, don't use it". isort is unused (ruff's `I` rule is commented out). |
| (Phase 4) "Today `rsc/` reads no environment at all" | DRIFTED | `rsc/__init__.py:23,38` reads `SENTRY_DSN` and `SENTRY_ENVIRONMENT`, and sentry-sdk reads `SENTRY_RELEASE`. Added in 4fdff56 (2026-10-29 15:17 UTC-4, after the last edit). `BotSettings` should absorb these. |

## 4. AUDIT references

The file is `docs/plans/AUDIT.md`, not `docs/AUDIT.md`. It moved in f91cd85 (2026-10-29). The AUDIT's remediation table marks only C-2 and C-4 Resolved and C-5 Mitigated, with "all others Open". It has not been updated since.

| claim | verdict | evidence |
|---|---|---|
| `docs/AUDIT.md` | DRIFTED | Now `docs/plans/AUDIT.md`. |
| H-0: webhooks unauthenticated, localhost the only protection | VERIFIED (exists, says that) | `### H-0 — Three webhook endpoints accept unauthenticated state-changing requests`. Not marked fixed, and the code still has no auth. Its code references are stale: `rsc/combines/runner.py` is now `rsc/lobbies/runner.py`, and there are 5 routes, not 3. |
| H-7: Dev League role users, unsynchronised read-modify-write over a Config list | VERIFIED | The H-7 title is about the "once per career" invariant. Its last paragraph names the RMW: "`add_devleague_role`/`remove_devleague_role` do an unsynchronised read-modify-write on the Config list". The code is unchanged (`rsc/devleague/devleague.py:201-204`). Open. |
| H-8: `/league_player_update` empty stub | DRIFTED in the AUDIT text; code already fixed | H-8 says the handler "returns `None`... serves a 500". The code has returned 501 since f186ad9 (10-28). The AUDIT doesn't mark it fixed. Remove or document the route. |
| H-17: FA check-ins RMW | VERIFIED | It names `add_checkin` as "an unsynchronised read-modify-write over Red `Config`" and `remove_checkin`'s `list.remove`. The code is unchanged (`rsc/freeagents/freeagents.py:376-388`). Open, and noted as "no longer permanent" because of C-5. |
| C-5: loop bodies lack per-guild containment | VERIFIED | Marked **Mitigated**: `.error` handlers on all 5 loops, and the "per-guild `try/except` still outstanding". There are 5 `@tasks.loop` in `rsc/` (retire, sync, events, freeagents, transactions). |
| L-1: no CI | DRIFTED | L-1 says "No `.github/` directory exists". CI now exists (f8db8bd), but the AUDIT still lists L-1 as open. Its other parts still hold: `uv-audit` isn't automated, and the coverage gaps remain. |
| "ranked item 8" = CI | VERIFIED (exists), stale status | Ranked table row 8: "**Add CI** — ruff, ty, pytest on push / small / ... / open". CI shipped, but the status still says open. |
| (related) M-11: aiohttp 3.9.5 and audit disabled | not cited by the issue, now stale | aiohttp is 3.14.5 through the overrides, and `uv audit` is clean. AUDIT not updated. |
| (related) H-9: backup deletes before upload | not cited, now fixed | Fixed in ccd7820. AUDIT not updated. |

## 5. `docs/plans/discord-ui-refresh.md`

| claim | verdict | evidence |
|---|---|---|
| The quote "Lobbies open during the deploy won't turn Final (no stored record)" is in the UI refresh notes | DRIFTED | It is not in the current file (`grep -rn 'stored record' docs/` finds nothing). It was added in 1742ecb and removed in fa82f3a, both 2026-10-28, as "...(no stored record); harmless." It referred to lobbies opened before the first deploy of the new lobby card. |
| Persisting lobby records is still needed (Other improvements 4) | DRIFTED (mostly done) | Lobby records **are** stored. `rsc/combines/lobby.py` docstring: "Each lobby's card and message ids are kept in Config under `LobbyMessages`, keyed by lobby id, so teardown can redraw ... as Final, even after a restart". `LobbyMessages={}` is registered in combines and devleague, and `LobbyRunner.open_lobbies` reads it back. What stays in memory only: `LobbyRunner.active_lobbies` (the duplicate-webhook guard), `background_tasks`, the DM queue (discarded on unload by design) and `_exception_recorder` (`/logs traceback`). The migration has to port the `LobbyMessages` JSON (`LobbyCard` is a frozen pydantic model stored as JSON). |

**Possible collisions with the migration:**
- Phase status: 1–3 are done. "Nothing is in progress. **Phases 4–6 are deferred**", tracked on issue #11. No in-flight branch. Item 10, the `/match` card, says "BUILT, awaiting live preview" (2026-11-04), but its code is already on master (9f6877a).
- Phase 6 moves 12 legacy confirm views to `ConfirmLayoutView`, and the section 5 "Code that would break" table (`transactions.py`, `admin/permfa_poll.py`, `admin/inactivity.py`, `utils/dm.py` `DMTask`, `admin/sync.py`, and tests such as `test_permfa_poll.py`) overlaps files the migration's Config port touches (`transactions.py` 24 refs, `admin/*`, `test_permfa_poll.py` with `MagicMock(spec=Config)`). Don't run Phase 6 and the Config port on these files at the same time.
- `DYNAMIC_ITEMS` in `rsc/core.py` now includes `MatchRefreshButton`, `ReplayLocationButton` (`combines:replays`) and the player card buttons. The new `setup_hook` must register them all, and their `custom_id` templates must not change ("Changing a template string kills every old button").
- The plan records an implicit Red behaviour the migration must keep: "Red's bot-wide `AllowedMentions(everyone=False, roles=False)` still applies to V2 mentions". Confirmed at `redbot/core/bot.py:226-227`. A plain `commands.Bot` defaults to allowing everything, so `@everyone` and role pings would start working in any message that doesn't set `allowed_mentions`. The plan also says "one Red menu use".
- "Watch once deployed: **Command sync** for the new `/playoffs` `text` option", plus lobby DMs and the Final edit at teardown. This means master may be ahead of what production has synced. The migration's sync redesign should account for this.
- The plan's line references `rsc/combines/runner.py:302` and `rsc/devleague/runner.py:314` are stale; the shared runner is now `rsc/lobbies/runner.py`.

## 6. Python 3.14 wheel readiness of runtime deps

Source: the PyPI JSON API for every package in `uv export --frozen --no-dev` (64 lines; `wheels.py`, raw output in `wheels.out`). "cp314" means a `cp314-cp314` manylinux x86_64 wheel. "pure" means `py3-none-any`.

| package | locked | at locked version | latest | at latest | pinned by |
|---|---|---|---|---|---|
| aiofiles | 25.1.0 | pure | 25.1.0 | pure | |
| aiohappyeyeballs | 2.7.1 | pure | 2.7.1 | pure | |
| aiohttp | 3.14.5 | cp314 | 3.14.5 | cp314 | Red (overridden) |
| aiohttp-json-rpc | 0.13.3 | pure | 0.13.3 | pure | Red |
| aiohttp-retry | 2.9.1 | pure | 2.9.1 | pure | |
| aiolimiter | 1.2.1 | pure | 1.3.0 | pure | |
| aiosignal | 1.4.0 | pure | 1.4.0 | pure | Red (overridden) |
| annotated-types | 0.7.0 | pure | 0.8.0 | pure | |
| anyio | 4.14.2 | pure | 4.16.0 | pure | |
| **apsw** | 3.46.1.0 | **no 3.14 wheel** | 3.54.1.0 | cp314 | Red |
| attrs | 25.3.0 | pure | 26.1.0 | pure | Red |
| babel | 2.18.0 | pure | 2.18.0 | pure | Red |
| brotli | 1.2.1 | cp314 | 1.2.1 | cp314 | Red (overridden) |
| certifi | 2026.10.23 | pure | same | pure | |
| click | 8.1.8 | pure | 8.5.0 | pure | Red |
| discord-py | 2.7.1 | pure | 2.7.1 | pure | Red. Issue #8 comment: calls the deprecated `asyncio.iscoroutinefunction`; needs `audioop-lts` on 3.13+ (resolves automatically). |
| distro | 1.9.0 | pure | 1.9.0 | pure | Red |
| frozenlist | 1.5.0 | pure fallback only (no compiled cp314) | 1.8.0 | cp314 | Red |
| h11, httpcore, httpx | 0.16.0, 1.0.9, 0.28.1 | pure | same | pure | |
| idna | 3.20 | pure | 3.20 | pure | Red (overridden) |
| jiter | 0.14.0 | cp314 | 0.18.0 | cp314 | |
| markdown | 3.11.2 | pure | 3.11.2 | pure | Red (overridden) |
| markdown-it-py, mdurl | 3.0.0, 0.1.2 | pure | 4.2.0, 0.1.2 | pure | Red |
| multidict | 6.1.0 | pure fallback only | 7.2.1 | cp314 | Red |
| openai | 2.28.0 | pure | 3.45.0 | pure | held by Red's typing-extensions pin (3.x needs >=4.14) |
| orjson | 3.13.0 | cp314 | 3.13.0 | cp314 | Red (overridden) |
| outcome, sniffio, sortedcontainers | — | pure | — | pure | trio's deps (trio itself is unused) |
| packaging | 26.0 | pure | 26.3 | pure | Red |
| pillow | 13.0.0 | cp314 | 13.0.0 | cp314 | |
| pip | 26.2.2 | pure | 26.3 | pure | |
| platformdirs | 4.3.6 | pure | 4.14.5 | pure | Red |
| propcache | 0.5.4 | cp314 | 0.5.4 | cp314 | Red (overridden) |
| psutil | 7.2.2 | abi3 (cp36) | 7.2.2 | abi3 | Red |
| pydantic | 2.11.10 | pure | 2.14.2 | pure | held at 2.11 by Red's `typing-extensions==4.13.2` |
| **pydantic-core** | 2.33.2 | **no 3.14 wheel** | 2.50.2 | cp314 | via pydantic 2.11.10 (Rust sdist build on 3.14: UNVERIFIABLE) |
| pygments | 2.21.0 | pure | 2.21.0 | pure | Red (overridden) |
| python-dateutil | 2.9.0.post0 | pure | 4.0.0 | pure | Red |
| pytz | 2026.1.post1 | pure | 2026.6 | pure | |
| pyyaml | 6.0.3 | cp314 | 6.0.3 | cp314 | Red |
| **rapidfuzz** | 3.9.7 | **no 3.14 wheel** | 3.14.6 | cp314 | Red |
| red-commons, red-lavalink | 1.0.0, 0.11.1 | pure | same | pure | Red |
| red-discordbot | 3.5.24 | pure, `Requires-Python <3.12` | 3.5.24 | same | us. uv ignores the upper bound (resolved for 3.14 in the test); pip doesn't. |
| rich | 14.3.3 | pure | 15.0.0 | pure | Red |
| schema, six | 0.7.8, 1.17.0 | pure | same | pure | Red |
| sentry-sdk | 2.73.0 | pure | 2.73.0 | pure | |
| tqdm | 4.67.3 | pure | 4.70.1 | pure | |
| trio | 0.33.0 | pure | 0.35.0 | pure | unused |
| typing-extensions | 4.13.2 | pure | 4.16.0 | pure | Red |
| typing-inspection | 0.4.2 | pure | 0.4.5 | pure | |
| urllib3 | 2.8.0 | pure | 2.8.0 | pure | |
| **uvloop** | 0.21.0 | **no 3.14 wheel** | 0.23.0 | cp314 | Red |
| validators | 0.35.0 | pure | 0.36.0 | pure | |
| yarl | 1.25.1 | cp314 | 1.25.1 | cp314 | Red (overridden) |
| **zstandard** | 0.23.0 | **no 3.14 wheel** | 0.25.0 | cp314 | Red |
| rscapi (git d2712e7) | 2.4.0 | pure (`py3-none-any`, `Requires-Python >=3.9`) | n/a | | git |
| replay-parser (git 213feea) | 1.0.0 | pure, no `Requires-Python`, no deps | n/a | | git. 3.14 import untested: UNVERIFIABLE |
| python-ballchasing (git 7625706) | 0.3.0 | pure, `Requires-Python >=3.11` | n/a | | git |

Every non-Red runtime dep has a cp314 or pure wheel at its locked version except `pydantic-core` 2.33.2, and that one is held back by Red's `typing-extensions` pin. Once Red is gone, a normal `uv lock --upgrade` reaches cp314 wheels for everything.

## New findings not in the issue

1. **Production is instance `rscbot2`, not `rsc`**, under `red2@rscbot2.service` on a Debian VPS, alongside two other Red instances (`RSCBot`, `RSC6Mans`) that share `~/.local/share/Red-DiscordBot` and `~/.config/Red-DiscordBot/config.json`. The export script must read `rscbot2`'s data path. The Docker cutover and backup changes must not disturb the other two bots, and today's backup tarball includes their data.
2. **Production passes `--owner 138778232802508801`** in `ExecStart`, so prod's owner is not resolved only from the application, as the issue's Phase 2 step 4 assumes. `OWNER_IDS` must carry it.
3. **Production runs `python -O`**, which strips `assert` statements. The Docker entry point should make the same choice deliberately.
4. **`rsc/` already reads env vars** (`SENTRY_DSN`, `SENTRY_ENVIRONMENT`; `SENTRY_RELEASE` through the SDK). `BotSettings` and compose need them.
5. **Red sets `AllowedMentions(everyone=False, roles=False)` bot-wide** (`redbot/core/bot.py:226-227`). Plain discord.py doesn't, so the migration must pass the same default or `@everyone` and role mentions start pinging.
6. **`[tool.uv] override-dependencies`** (9 entries) exists only because of Red. Delete it with Red, which pyproject's own comment says. To unblock 3.14 *before* #10, six more overrides would do it (apsw, rapidfuzz, uvloop, zstandard, multidict, frozenlist, plus typing-extensions for pydantic). That resolves binary-only on 3.14, though Red's runtime behaviour on 3.14 is unverified.
7. **Red's `typing-extensions==4.13.2` pin silently holds `pydantic` at 2.11.10 and `openai` at 2.x**. `uv lock --dry-run --upgrade` doesn't move either one.
8. **`trio` is unused anywhere** (rsc, tests, scripts), so it can be dropped now, independently of the migration. `rich` must be added to the `scripts` group when it leaves runtime.
9. **Stale docs:** docs/development.md still describes `[tool.ty.environment] extra-paths` (removed in f8db8bd) and says production installs with plain pip (it uses `uv sync`). It also links to the git-ignored `.vscode/launch.json`. The AUDIT doesn't reflect fixes for H-8, H-9, L-1, ranked item 8 or M-11, and its H-0 file references are stale.
10. **The CI `runtime` job imports `redbot.__main__` and `redbot.core.bot`.** It has to change in Phase 1, for example to import the new entry point. The pytest `addopts` (`-p no:aiohttp-json-rpc -p no:anyio`) and `filterwarnings` exist because of Red's plugins and pins, and can go with Red.
11. **The log commands are `/logs tail` and `/logs traceback`** (`rsc/developer/developer.py`), and the level is `/rsc loglevel`, not `/log tail` and `/log level`. `/logs traceback` depends on an in-memory `_exception_recorder` on the root logger, which the stdout-logging redesign must keep.
12. **Two copies of the code in production**: Downloader's installed cog and the `~/repos/rsc` checkout that builds the venv. Docker removes this drift risk, which counts in its favour in the trade-offs table.
