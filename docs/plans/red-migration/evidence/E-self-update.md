# E. One-command self-update from Discord after leaving Red

**Goal.** After the move off Red (RSC-NA/rsc#10), the owner can still run one Discord command and have the bot update itself from git, then see the result in Discord: the commit range and whether it worked. This mirrors today's `[p]cog update`.

**Answer.** Yes. The smallest version needs no Docker and no extra host services. It's an owner-only `/dev update` that fast-forwards the host checkout, runs `uv sync --locked`, checks that the new code imports and that migrations apply, and only then exits so systemd restarts the bot. The bot posts the result after the restart. If the new code fails to start, a boot counter rolls it back. With Docker, the same workflow needs a host-side trigger (a systemd path unit). That costs more and buys less, so this finding argues for keeping the bot on venv + systemd in Phase 3.

Evidence base: Red 3.5.24 and discord.py 2.7.1 as installed in `/home/xentrick/dev/rsc-migrate-off-red/.venv/lib/python3.11/site-packages/`, the repo at `967c01b`, and the production memory note. All paths below are relative to that site-packages directory or to the repo root. "Inference" marks claims I did not observe directly.

---

## 1. What `[p]cog update` does today

### The code path

1. **Git.** `Repo.update()` runs `git reset --hard origin/<branch>`, then `git pull --recurse-submodules -q --ff-only` on Downloader's own clone (`redbot/cogs/downloader/repo_manager.py:107-111`, `:824-850`). That clone lives under Red's data dir at `<data>/cogs/RepoManager/repos/<name>` (`repo_manager.py:1042-1044`). If a pull fails, the repo is logged and listed as failed. Its cogs are skipped and the others still update (`repo_manager.py:1179-1215`, `downloader.py:1572-1611`, `:1336-1337`).
2. **What changed.** `_available_updates` diffs the installed commit against the new HEAD with `git diff-tree` and selects only the cogs whose folder changed (`downloader.py:266-353`). The update is cog-granular. A change outside `rsc/` (for example `uv.lock` or `pyproject.toml`) does not mark the cog for update.
3. **Requirements.** `_install_requirements` collects each cog's `info.json` `requirements` and runs `{sys.executable} -m pip install -U -t <data>/cogs/Downloader/lib <reqs>` (`downloader.py:61`, `:434-466`; `repo_manager.py:130`, `:958-993`). The target is Downloader's private `lib` folder, not the uv venv. If any requirement fails, the update stops before any code is copied and reports the failure (`downloader.py:1621-1630`).
4. **Copy.** `_install_cogs` checks out the target commit, then copies the cog folder into the CogManager install path with `shutil.copytree(..., dirs_exist_ok=True)` (`downloader.py:355-392`; `installable.py:115-136`; the install path defaults to `<data>/cogs/CogManager/cogs`, `redbot/core/_cog_manager.py:49-51`). Inference: `dirs_exist_ok` overwrites files but never deletes them, so a module removed from the repo stays in the install path.
5. **Reload prompt.** Without `True`, it asks yes or no with reactions and a 30 s timeout, and only for cogs that are currently loaded (`downloader.py:1159-1177`, `:1700-1743`). The success message is "Cog update completed successfully. Updated: `rsc`" plus a reminder to run `slash sync` (`downloader.py:1631-1667`). It reports no commit range.
6. **Reload.** `Core.reload` is `_unload` followed by `_load` (`redbot/core/core_commands.py:1860-1880`, `:301-318`). `_load` re-executes every already-imported `rsc.*` module in place (`core_commands.py:244-267`), then calls Red's own `load_extension`. That function bypasses discord.py's loader (`redbot/core/bot.py:1725-1744`). **No rollback.** The old cog is unloaded first, so if the new one fails to load the bot runs with no `rsc` cog until someone fixes it (inference from the unload-then-load order in `core_commands.py:316-318` and the failure branches in `:186-216`).

### What this means in production

- Production installs the cog through Downloader (`docs/deployment.md:11`, `:38-45`). The code that runs is Downloader's copy in Red's data dir. It is not `~/repos/rsc`. `pyproject.toml` has no `[build-system]` and the venv contains no `rsc` package (checked `site-packages`), so inference: `uv sync` never installs the project, and `import rsc` can only resolve through CogManager.
- That means two checkouts can drift. `[p]cog update` moves Downloader's clone. `uv sync --locked --no-dev` in `~/repos/rsc` builds the venv. The docs already require a manual `git pull && uv sync` before `cog update` whenever `uv.lock` changes, and a `systemctl restart` when Red's pin changes (`docs/deployment.md:80-94`; memory `production-deployment.md:16`).
- **Red's pip path doesn't matter for us.** `rsc/info.json:1-13` declares no `requirements`, so step 3 installs nothing. If it did, it would install into `Downloader/lib` and bypass `uv.lock`. Our dependencies come only from `uv sync --locked`.
- So in practice today's `!cog update` means: pull the code, copy `rsc/`, and hot-reload one cog with no rollback. Dependency changes, the Red pin, and command sync are separate manual steps.

## 2. discord.py 2.7.1 `reload_extension`, applied to our cog

- **Submodules.** When the extension is unloaded, `_call_module_finalizers` deletes every `sys.modules` entry that `_is_submodule(lib.__name__, ...)` matches (`discord/ext/commands/bot.py:939-955`; `_is_submodule` is `parent == child or child.startswith(parent + '.')`, `discord/utils.py:656-657`). Reloading `rsc` therefore re-imports every `rsc.*` module fresh. Cogs, prefix commands, listeners and app commands whose module is under `rsc` are removed first (`bot.py:912-937`).
- **Rollback.** If the new load raises, it calls the old module's `setup(bot)` again and restores the `sys.modules` snapshot (`bot.py:1132-1154`). That is weaker than "atomic" sounds:
  - The old cog's `cog_unload` has already run by then. Loops are cancelled, the DM queue is dropped, API clients are closed and the web runner is torn down (`rsc/core.py:186-214`). The rollback builds a new `RSC` instance from the old code, and it runs `setup()` again.
  - Rollback only fires on exceptions that escape `setup`. Our `cog_load` swallows `ExceptionGroup` (`rsc/core.py:177-184`), and per-guild setup errors are collected with `return_exceptions=True` (`rsc/core.py:250-260`). A reload that breaks every guild's caches still counts as a success. An import error, or an error in `RSC.__init__`, does trigger rollback.
  - Inference: old `setup` runs before `sys.modules` is restored (`bot.py:1146-1153`). A function-level import during that window, such as `rsc/admin/views.py:618`, would import the new file from disk.
- **Dynamic items.** These are stored on the bot, keyed by compiled regex (`discord/ui/view.py:930-938`). We remove them in `cog_unload` (`rsc/core.py:202`) and re-add them in `setup` (`rsc/core.py:230`), so a reload swaps in the new classes and buttons keep working.
- **Persistent views.** The activity check uses `add_view(view, message_id=...)` (`rsc/admin/inactivity.py:72`, `:173`). The store is keyed by message id and `(type, custom_id)`, so re-adding replaces the old entry (`discord/ui/view.py:940-955`). Inference: it is not removed on unload. If the check is turned off in between, a stale view bound to the old cog stays registered until restart.
- **`tasks.loop`s.** We have five: `admin/sync.py:55`, `transactions/transactions.py:147`, `freeagents/freeagents.py:52`, `admin/retire.py:79` and `events/events.py:94`. `cog_unload` cancels all five (`rsc/core.py:189-196`), and the comment there explains why that is required.
- **Web app on 8008.** `cog_unload` cleans up the runner (`rsc/core.py:211-214`), and `setup` → `start_webapp` binds it again (`rsc/core.py:404-443`). Webhooks get connection refused during the gap. In-memory `LobbyRunner` state (`rsc/core.py:169-170`) is lost, which `docs/operations.md:75-77` already documents for the DM queue.
- **What a reload saves compared with a restart.** Only the gateway session and discord.py's own guild and member cache. Every cog-level cache is rebuilt by `setup()` for every guild either way (`docs/deployment.md:92`), and the DM queue and lobbies are lost either way. Inference: the user-visible difference is the reconnect time, plus the bot briefly showing offline.
- **Two gotchas for the new design.** Both are inference.
  - If `RSCBot` lives inside the `rsc` package, a reload re-imports it. The running bot is then an instance of the *old* class, and `isinstance(client, RSCBot)` fails in the new code. Keep the entry point and bot class outside the reloaded package, or never hot-reload.
  - Any command that updates or rolls back the bot must not live in the extension it reloads or replaces. If the new cog fails to load, the fix-it command has to still be there.

## 3. Options

| | A. venv + systemd, bot restarts itself | B. Docker, bot asks the host to deploy | C. Docker, bind-mounted source, git pull inside | D. Watchtower-style auto-pull |
|---|---|---|---|---|
| Trigger | `/dev update` in Discord | `/dev update` → GitHub `workflow_dispatch`, a flag file, or a sidecar | `/dev update` | Every new image (no command) or Watchtower's HTTP API |
| Host needs | The checkout, uv, a systemd unit with `Restart=always` and `RestartSec=5`, a `StateDirectory` | Docker and compose, plus one of: GH Actions with an SSH deploy key, a `.path` unit and deploy script, or a sidecar with the socket | Docker, git in the image, a uid-matched writable bind mount | Docker and the Watchtower container with the socket |
| Bot's privileges | Writes its own checkout and venv. It already has this power today (Downloader writes code, `[p]cog install` takes any URL) | None beyond writing a request (flag file) or holding a token with `actions:write` (dispatch) | Writes its own source inside the container | Holds a Watchtower token |
| Deps change | `uv sync --locked` before restart. Handled. | New image. Handled. | Image rebuild needed, so it falls back to B | New image |
| Alembic | Preflight `alembic upgrade head` before exit, plus an idempotent run at startup | `migrate` one-shot service or a run at startup | Same as B | At startup, unsupervised |
| Rollback | Automatic. Preflight failure resets git and re-syncs before exit. A crash loop after the restart triggers the boot-counter reset. Manual `/dev rollback` too. | Redeploy the previous SHA tag (another dispatch or flag) | Messy. The image and the code are out of step. | Pin the tag by hand |
| Downtime / state loss | One restart. Gateway reconnects and `setup()` rebuilds caches. DMs and lobbies are lost (they are on reload too). | The same restart, plus build or pull time before it (not downtime) | Reload or restart | Restart at an unplanned moment |
| Report back | State file read on first `on_ready` | State on a volume or in the DB. The bot has to poll for failures that happen before the restart (CI or pull fails). | State file | None by default |

### A. Plain venv + systemd (recommended)

How it works:
1. `/dev update` is owner-only (`bot_owner_required`, `rsc/checks.py:17-35`) and registered only in the admin guild. It defers publicly and takes a process-wide lock.
2. Preconditions: `git status --porcelain` is clean, then `git fetch origin <branch>`. If `HEAD == origin/<branch>`, it replies "already up to date". If `merge-base --is-ancestor HEAD origin/<branch>` fails, it refuses, because history diverged.
3. Collect the range with `git log --oneline --no-merges old..new` (capped at about 15 lines) and a GitHub compare link. Classify `git diff --name-only old new`: `uv.lock`, `pyproject.toml` and `.python-version` mean dependencies changed, and the Alembic versions directory means schema changed. Edit the reply to show this.
4. `git merge --ff-only`, then `uv sync --locked --no-dev`. Inference: this is close to a no-op when the lock didn't change, so always run it rather than branching.
5. Preflight in a subprocess on the new venv. First `python -c "import rsc.core"` (or `compileall`). Then, if schema changed, `alembic upgrade head`. Migrations must be expand-only (additive), so the old process and a rolled-back build both still work against the new schema. Destructive changes go in a later release.
6. Any failure in steps 4-5 runs `git reset --hard old && uv sync --locked --no-dev` and reports the stderr tail. The running process keeps going on the code it already loaded. Inference: lazy imports during that window could see the half-updated venv, but the window lasts seconds.
7. Success writes `pending_update.json` with an atomic tmp + rename into `$STATE_DIRECTORY`. Fields: `channel_id`, `requested_by`, `old_sha`, `new_sha`, `started_at` and `boot_attempts: 0`. It then edits the reply to "restarting" and calls `await bot.close()`. systemd `Restart=always` brings the bot back, as it already does for `[p]restart` (`docs/deployment.md:65`; Red exits with code 26 for a restart, `redbot/core/_cli.py:24`, `redbot/core/bot.py:2309-2324`).

Hot reload is an optional mode. When the diff touches only `rsc/` and nothing in step 3 matches, `await bot.reload_extension("rsc")` avoids the reconnect. Section 2 lists the caveats: a rollback that re-runs setup, swallowed per-guild errors, and the bot class placement. I'd leave it out of v1. Measure prod's startup-to-ready time first. If it's under about 15 s, restart-only is the simpler single path.

Security: the bot can already rewrite its own code today. The new design narrows that. The remote and branch are fixed, merges are fast-forward only, and the command takes no URL or ref argument, so a stolen owner account can only deploy what's already on `master`. Today the same account can `[p]repo add` any URL. No sudo is needed, because the bot exits and systemd restarts it.

### B. Docker, with the bot triggering a host-side deploy

- **B1. GitHub `workflow_dispatch`.** The bot holds a fine-grained token with `actions:write`. The workflow builds and pushes to GHCR, then SSHes in with a key restricted to a forced command (`deploy.sh <sha>`) that runs `docker compose pull && up -d`. GitHub now holds an SSH key that can reach the VPS. If the build fails, the bot never restarts, so it has to poll the Actions API for the run's conclusion. Inference: cached builds take minutes, so feedback comes slower than in A.
- **B2. systemd `.path` unit on the host.** The bot writes `request.json` to a bind-mounted directory. `rsc-deploy.path` with `PathExists=` starts `rsc-deploy.service`, which runs a fixed script (`docker compose pull` or build, `run --rm migrate`, `up -d`) and writes `result.json`. The script ignores everything in the request except an allowlisted field or two. The bot holds no secrets and needs no socket. This is the smallest Docker option. The cost is a deploy script, two unit files, and a bot that watches `result.json` for failures that happen before the restart.
- **B3. Docker socket.** Access to `/var/run/docker.sock` is root on the host. Mounting it into the bot turns any code execution in the bot into host root. The bot runs an OpenAI tool-calling assistant over member messages (`rsc/llm/`), so it handles untrusted input. Reject. A sidecar with the socket behind a filtering proxy limits the damage but adds a privileged container to run and audit. B2 gets the same result without it.

### C. Bind-mounted source with git pull and reload inside the container

The image would carry only the venv, and the code would come from a host checkout the bot pulls. Any dependency change still needs an image rebuild, so it falls back to B. The image no longer describes what's running, which removes the reproducibility reason for Docker in the first place. It also needs git and a writable, uid-mapped mount in the runtime image. This keeps the downsides of both A and B. Reject.

### D. Other options

- **Watchtower** polls a registry and recreates containers when a new image appears. Its HTTP API mode (`/v1/update` with a token) can be called by the bot. It needs the Docker socket, and it reports nothing back to Discord. It also deploys on its own schedule, not on command, unless the API mode is used. Unverified: I recall the upstream `containrrr/watchtower` project being archived, so check before relying on it.
- **Release directories with a symlink switch** harden A. `git worktree add ~/releases/<sha>` and `UV_PROJECT_ENVIRONMENT=~/releases/<sha>/.venv uv sync --locked` give each release its own directory, then `ln -sfn` points `~/rsc-current` at it. `ExecStart` uses `~/rsc-current/.venv/bin/python`. The running process's files are never touched, and rollback is a symlink flip plus a restart. It adds pruning of old releases. It's worth it if the half-updated-venv window in A step 6 ever causes trouble. Not needed for v1.

## 4. Reporting the result after a restart

- The state lives in a file under systemd `StateDirectory=rsc-bot` (`/var/lib/rsc-bot/pending_update.json`), written atomically. A file rather than the DB keeps reporting independent of the migration being applied. It also works for a failed migration and for builds that predate the DB.
- At process start, before connecting, increment `boot_attempts` and rewrite the file. If `boot_attempts >= 3` and `HEAD == new_sha`, run `git reset --hard old_sha && uv sync --locked --no-dev`, set `rolled_back: true`, and exit. systemd starts the old build. Use `RestartSec=5` so a crash loop never hits systemd's default limit of 5 starts in 10 s, which would leave the unit failed (systemd default; inference that it applies with this unit's settings).
- On the first `on_ready` (guard with a flag, because `on_ready` fires on every reconnect, `rsc/core.py:390-402`), read the file and post to `channel_id`. On success, post something like "Updated `old..new` (N commits), up in Xs", with the commit list and a compare link. Also say whether dependencies or migrations changed, and whether the command tree hash changed, which ties into the Phase 4 hash-gated sync. On rollback, post "Update to `new` failed to start 3 times; rolled back to `old`" with the last traceback line. Then delete the file, even if posting failed, so the same report is never posted twice.
- Inference: the interaction token stays valid for 15 minutes, so the bot could also edit the original deferred reply after a fast restart. Posting a new message in the channel is simpler and has no time limit.
- `/dev update` and `/dev rollback` live in a small extension or on `RSCBot` itself, outside the `rsc` cog. A cog that loads but is broken can then still be updated or rolled back from Discord.

## 5. Recommendation

1. **Build option A.** `/dev update` does fetch, fast-forward, `uv sync --locked`, the import and migration preflight, then writes the state file and exits. The new process reports on first ready, and a boot counter rolls back a build that won't start. One owner command shows the commit range and the outcome in the channel. Each failure before the restart rolls back with the old process still running, and a failure after it rolls back automatically. Rough size, as a guess: about 150 lines in the ops extension, plus `StateDirectory=`, `Restart=always` and `RestartSec=5` in the unit.
2. **Restart-only in v1.** Add a `reload` mode for diffs confined to `rsc/` only if measured startup time makes restarts painful. Cog state is lost on a reload too, so a reload buys only the gateway reconnect.
3. **Phase 3 and Docker.** With Red gone, uv already pins the exact CPython (`.python-version` is 3.11.15, and uv downloads it) and every dependency (`uv sync --locked`), so the reproducibility and Python-upgrade arguments for Docker mostly go away. Self-update in Docker needs a host-side trigger (B2), a deploy script, and a build step in the loop. The VPS also hosts two other Red instances (memory `production-deployment.md:13`), so it isn't a dedicated container host. My judgment: keep the bot on venv + systemd for the cutover. Run Postgres from Debian packages (or one compose service for the DB only), or use SQLite. Make "containerize the bot" a separate, later decision. If the user still wants Docker for the bot, use B2 (a path unit and a fixed deploy script). Never give the bot the Docker socket.

## Open items

- Measure prod startup-to-ready time; it decides whether the hot-reload mode is worth adding.
- Decide where the update command lives once `RSCBot` exists. It must be outside the reloaded or replaced cog.
- Agree on the expand-only migration rule for Phase 2. It is what makes rollback safe without Alembic downgrades.
