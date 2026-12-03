# Release test checklist

Everything to test on the final build before the bot is cut over from Red. This is a running list. Items are added as the migration finds things worth checking, and nothing is ticked until it has passed on the final build, even if it was seen working earlier.

Run sections 1 to 11 and section 14 on the dev bot or a staging bot. Section 11 also needs a machine with systemd and `sudo`. Sections 12 and 13 need the production host. Where an item was already seen working during development, the note says when and on what.

## 1. Automated gates, on a clean checkout of the release commit

- [ ] `uv sync --locked --all-groups` succeeds.
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass.
- [ ] `uvx pre-commit run --all-files` passes. Its `ty` hook is the type check gate, at the version `.pre-commit-config.yaml` pins. `uv run ty check` runs whatever `ty` is on `PATH`.
- [ ] `uv run pytest -n auto` passes. Record the test count.
- [ ] `uv run python -m rsc --check` prints "Preflight passed".
- [ ] `uv run python scripts/red_remaining.py --gate` exits 0.
- [ ] `uvx pre-commit run --all-files` passes, `uv-audit` included.
- [ ] CI is green on the pull request.

## 2. Startup and shutdown

- [ ] With no `.env` and an empty environment, the bot prints one line naming `DISCORD_TOKEN`, `DATABASE_URL` and `OWNER_IDS`, and exits with code 2.
- [ ] With a wrong token, the bot prints one line saying Discord rejected the token, and exits with code 2. No traceback.
- [ ] With a privileged intent switched off in the developer portal, the bot prints one line naming the three intents, and exits with code 2. Seen as a traceback on 2026-11-10, before the fix.
- [ ] A normal start connects and logs "Finished preparing caches." within a few seconds. Seen on the dev bot on 2026-11-10.
- [ ] A start with `--sync` connects just as fast, and the sync result is logged when Discord answers. Before the fix, a second `--sync` inside a minute held the bot offline for up to 60 seconds.
- [ ] `--debug` turns on DEBUG logging whatever `LOG_LEVEL` says.
- [ ] No PyNaCl or davey warning is printed at start.
- [ ] Ctrl+C closes the bot cleanly. The log shows the task loops cancelled and the process exits by itself.
- [ ] `systemctl stop` (SIGTERM) closes the bot the same way.
- [ ] A second copy started while the first is running logs that it cannot bind the web port. Stop it at once, because two copies on one token answer every command twice.
- [ ] F5 in VS Code starts the bot with the "RSC bot" launch entry.

## 3. Logging

- [ ] In a terminal, the console shows the rich layout (aligned time, coloured level, boxed tracebacks).
- [ ] Piped or under systemd, the console lines are plain text.
- [ ] `logs/rsc.log` exists and is readable only by the bot's user (mode 0600).
- [ ] Started without `--debug` and without `LOG_LEVEL=DEBUG`, the bot creates no `logs/llm-debug.log`. Delete any part an earlier start left before checking.
- [ ] Still without debug mode, run `/rsc loglevel DEBUG`, then `/roster` for a team, then ask the LLM a question. `/roster` writes a DEBUG line from `rsc.teams` ("Total Rostered Players") to `rsc.log`, which shows the level changed. The LLM question adds only INFO lines (`httpx` and `rsc.llm.usage`), and no DEBUG line from `rsc.llm` or `openai`. The question's text appears in no file and not in the console, and there is still no `llm-debug.log`. If an earlier debug start left one, check that no line in it carries this run's time.
- [ ] Started with `--debug`, a question to the LLM writes the full payload to `llm-debug.log` (mode 0600), and no payload appears in the console or in `rsc.log`.
- [ ] Started with `LOG_LEVEL=DEBUG` and no flag, the same happens.
- [ ] In debug mode, `/rsc loglevel INFO` does not stop the payloads. Only a restart without debug mode does.
- [ ] `/rsc loglevel` changes the level at runtime, and `rsc.log` gets one line for it: `rsc.core: Log level changed from <old> to <new> by user <id>.` The line is there whichever way the level moves, also from INFO to WARNING.
- [ ] In debug mode, an LLM question adds no `httpcore` line to `rsc.log`. Before 2026-12-03 each request added about 14, one of them with every response header.
- [ ] `/logs tail` shows the end of `rsc.log`.
- [ ] `/logs traceback` shows the last error after a command is made to fail. To make one fail, stop the database (`docker compose stop db`, with `-p <project>` on a test setup), run a command that saves a setting, such as `/rsc timezone America/New_York`, and start the database again (`docker compose start db`). The command fails before it changes anything, because every settings write opens a database transaction first. `/logs traceback` then shows `Exception in command 'rsc timezone'` with a connection error, and the next command works without a restart.
- [ ] With `SENTRY_DSN` set, a failed command arrives in Sentry as an event.
- [ ] `rsc.log` rolls over at 5 MB and keeps its backups. Check by size on the host after a few days, or force it with a small test.

## 4. Command list and `/dev sync`

- [ ] Discord lists 62 commands for the bot. Seen on the dev bot on 2026-11-10.
- [ ] `clearallavailability`, `clearavailability`, `devtest`, `leagueinfo`, `mod` and `staff` are not in Discord, and `intenttoplay` is gone.
- [ ] `/dev sync` replies with the "Commands synced" card. The operator approved the card on 2026-11-10.
- [ ] `/dev sync` inside a minute of another sync shows the "Waiting for Discord" card with a countdown, and the same message then becomes the result.
- [ ] A second `/dev sync` while one is waiting replies "Already syncing".
- [ ] `/dev` is not visible to a member without Administrator.
- [ ] An administrator who is not a bot owner can see `/dev` but is refused when they run it.

## 5. Behaviour Red used to provide

- [ ] A command that raises an error replies "Error in command '<name>'." to a member, and adds "Check your console or logs for details." for an owner.
- [ ] A member without the needed permission gets "You are not permitted to use this command."
- [ ] A command the bot lacks a permission for replies that the bot requires that permission.
- [ ] A staff-written message that contains `@everyone`, such as the welcome message or an AGM message, is sent without pinging everyone.
- [ ] A command that should ping a user or a role still pings them.
- [ ] `/userinfo` shows the member's real status and activity, for yourself and for another member. It showed everyone as offline before the fix on 2026-11-10, and the same bug is expected on the Red bot.
- [ ] `/serverinfo` works and shows the online count.
- [ ] Mentioning the bot with a question gets an LLM answer.
- [ ] Optional experiment on staging only. Switch the Message Content intent off in the portal and in the code, and see whether mentions still get answers. This decides whether the intent can be dropped later.
- [ ] `!help` and other prefix commands get no reply. This is expected and should be announced to staff.

## 6. Buttons on messages posted before the switch

- [ ] An Intent to Play DM button.
- [ ] An activity check DM button.
- [ ] A PermFA poll DM button.
- [ ] The buttons on a `/playerinfo` card.
- [ ] Refresh on a `/match` pending card.
- [ ] A click in the first seconds after a restart is handled. It no longer replies that the bot is still starting up.

## 7. Settings and state in PostgreSQL

- [ ] `/rsc settings` and two or three other settings commands show the imported values.
- [ ] A setting changed by command is still there after a restart.
- [ ] A setting changed directly in the database reaches the running bot within about 5 seconds.
- [ ] `/rsc key` with a new API key takes effect on the next command, with no restart.
- [ ] Free agent check-in and check-out.
- [ ] `/devleague optin` grants the role once.
- [ ] A substitute is recorded and expires.
- [ ] A trade is announced once, not twice after a restart.
- [ ] The league events poller resumes after a restart without replaying old events.
- [ ] An Intent to Play DM run and an activity check DM run each start once when two admins confirm at the same time.
- [ ] A PermFA poll through its whole life (start, DM, answers, reminder, close).
- [ ] The LLM daily caps. The cap message appears at the cap, `/llm usage` counts questions in flight, and a failed answer gives the question back.

## 8. Webhooks on port 8008

- [ ] The website's combines webhook creates a lobby, DMs the players and ends it.
- [ ] The same for a Dev League lobby.
- [ ] `GET /combines_open?guild_id=<id>` lists the open lobbies.
- [ ] The listener is bound to loopback only (`ss -ltn` shows `127.0.0.1:8008`). The endpoints do not authenticate their caller, so this bind is their only protection.

## 9. Import from Red

- [ ] A dry run of `scripts/import_red_settings.py` on a fresh production export reports every key as imported, default or stale, with 0 anomalies. The 2026-11-04 export gave 552 keys, 546 imported, 4 default and 2 stale. The 2026-12-01 export gave 567 keys, 560 imported, 5 default and 2 stale.
- [ ] `--apply` into an empty database writes the rows.
- [ ] A second `--apply` is refused and names the tables.
- [ ] Spot check one guild's settings in Discord against what Red shows for the same guild.

## 10. `/dev update`

Run these on a bot started with `python -m rsc` under a service manager, from a checkout that follows a test branch you can push to. Every reply and the report are cards titled "Bot update", visible to the channel. Check the stripe on each one. Green is good news, blurple is the plan while the steps run, and red means nothing was changed or the update was undone. The automated tests and `tools/e2e_dev_update.py` cover the same paths with no Discord connection, so these checks are the first with a real one.

The command and its replies:

- [ ] `python3 -I docs/plans/red-migration/tools/e2e_dev_update.py --work <an empty folder outside the repo>` passes every check on the release commit.
- [ ] An administrator who is not a bot owner is told "You are not permitted to use this command.", and the checkout is not fetched.
- [ ] With nothing new on the branch, the reply is a green card that starts "Already up to date." and names the branch and the commit.
- [ ] With new commits, the first reply is a blurple card. It lists the commits, links the comparison on GitHub, and says whether dependencies or the database schema change.
- [ ] The second reply is a green card that says "Every step passed. Restarting on `<commit>` now." The bot then stops and the service manager starts it.
- [ ] On a bot started in a terminal, with no service manager, the plan card ends "The bot stops when every step passes. No service manager runs it here, so you start it again yourself." and the second card says "`<commit>` is installed and the bot is stopping now." Under systemd both keep the "restarts" and "Restarting" wording.
- [ ] The bot's last log lines before it stops hold no `ERROR` and no traceback. Before 2026-12-03 the stop logged `Exception closing connection` with a `CancelledError`, because the process ended while the database pool was still closing.
- [ ] After the restart, a green card in the same channel mentions the owner who ran the command, names the commit range and says how long the restart took. That owner gets a notification for the mention.
- [ ] A second start of the bot posts no second report.
- [ ] A second `/dev update` while one is running is told privately "An update is already running."
- [ ] A commit that changes a dependency in `pyproject.toml` and `uv.lock` makes the plan say dependencies change, and the report say they were installed.
- [ ] A commit that adds a migration makes the plan say the schema changes, and the report say a migration ran. The new table or column is in the database.
- [ ] A commit that changes a command's description makes the report say the command list differs from the last sync and to run `/dev sync`. After `/dev sync`, the next report says the list matches.
- [ ] On a machine with no service manager, a successful update stops the bot. Started by hand, it posts the report.

Refusals. Each is a red card, the checkout stays on its commit, and the bot keeps running:

- [ ] A tracked file edited on the host, or an untracked file that git does not ignore, gives "Not updated. The checkout has changes that are not committed" with the files listed.
- [ ] After `git checkout --detach` on the host, the reply is "Not updated. The checkout is on a detached HEAD".
- [ ] With a commit on the host that `origin` does not have, the reply is "Not updated. History diverged."
- [ ] With `origin` set to an address that cannot be reached, the reply is "Not updated. `git fetch` failed" with the end of git's output.
- [ ] With `uv` taken off the bot's `PATH`, the reply names `uv` and says an update needs `git` and `uv`.
- [ ] A commit that changes `.python-version` is refused. The reply says `uv sync` would rebuild the virtual environment the bot is running from, and to stop the bot, run `git pull` and `uv sync --locked`, and start the bot. `uv` was not run and `.venv` is untouched.

Failed steps. Each is a red card that names the step and shows the end of its output. `git log -1` on the host shows the old commit, `git status` is clean, and the bot still answers commands:

- [ ] A commit whose `uv.lock` does not match `pyproject.toml` fails at `uv sync --locked` and is rolled back.
- [ ] A commit with a syntax error in a feature module fails at `python -m rsc --check` and is rolled back.
- [ ] A commit with a migration that raises fails at `alembic upgrade head` and is rolled back.
- [ ] No reply or log line shows the bot token or the database password.

Builds that do not start. The old build posts a red card that mentions the owner who ran the command:

- [ ] A build that passes the check and crashes on every start gets two start attempts. The third start puts the old commit back, and the report says "failed to start and was rolled back", with the reason "It did not come up in 2 starts." and the last error.
- [ ] A build that needs a process setting the host does not have is rolled back on its first start, and the service manager then starts the old build.
- [ ] A build whose `RSC` cog fails to load at a real start is rolled back on that first start.
- [ ] The bot killed with `kill -9` while `uv sync` runs is put back on the old commit by its next start, and the report says the update "did not finish and was rolled back".
- [ ] With the bot's permission to post in the channel removed before the restart, the report is written to `rsc.log` and the bot runs normally.

## 11. Deployment files

The automated tests cover the unit file as text, the compose file as Docker resolves it, the backup script with stand-ins for `docker` and `gcloud`, `/healthz` and the schema check. None of them starts a real systemd unit, uploads to the bucket or logs in to Discord. The checks below are the first that do. Run the unit checks on a machine with systemd where you have `sudo`. A staging host or a virtual machine is enough. [docs/deployment.md](../../deployment.md) has every command.

Automated, on the release commit:

- [ ] `python3 -I docs/plans/red-migration/tools/mutate_deploy.py --image` reports every mutation as caught.
- [ ] `systemd-analyze verify deploy/rsc-bot.service` exits 0 and prints no line that names `rsc-bot.service`.
- [ ] `docker build -t rsc-bot . && scripts/check_image.sh rsc-bot` ends with `check_image: rsc-bot passed`.
- [ ] The `image` job is green in CI.

The systemd unit:

- [ ] Following "Install from nothing" in the deployment guide from step 1 on a clean user account ends with a running bot.
- [ ] After `sudo cp` and the two edits, `git status` in the checkout is clean.
- [ ] `systemctl is-active rsc-bot.service` prints `active`, and `systemctl show rsc-bot.service -p MainPID` names a `python -m rsc` process that runs as the bot's user.
- [ ] `/var/lib/rsc-bot` and `/var/log/rsc-bot` exist, belong to the bot's user and have mode 0700. `rsc.log` is in the log folder, with mode 0600. No `llm-debug.log` is there, because the unit does not start the bot in debug mode.
- [ ] `journalctl -u rsc-bot.service` shows the same lines as `rsc.log`, as plain text.
- [ ] `sudo systemctl stop rsc-bot.service` logs "Stop signal received. Closing the bot." and the unit ends as inactive, not failed.
- [ ] `sudo kill -9` on the bot's process is followed by a new start about 5 seconds later.
- [ ] With `DISCORD_TOKEN` removed from `.env`, a start prints the one line that names it and the unit stays stopped, with no restart loop. `systemctl status` shows exit code 2.
- [ ] `/dev update` with nothing new replies "Already up to date." This proves the unit's `PATH` reaches `git` and `uv`. A reply that names `uv` means `${HOME}` in `ExecStart=` did not resolve to the user's home.
- [ ] A `/dev update` with new commits restarts the bot under systemd and posts the report, and `.venv/bin/python -c "import pytest"` still fails afterwards, which shows `UV_NO_DEV=1` reached `uv sync`.
- [ ] A `/dev update` to a build that crashes on every start is rolled back on the third start, and the unit is active on the old commit afterwards, not failed. This is the check that no start limit stops the rollback.
- [ ] `sudo systemctl restart rsc-bot.service` five times in ten seconds leaves the unit active.
- [ ] After a host reboot, the database container and the bot both come back by themselves. The journal may show one or two failed starts before PostgreSQL accepts connections.

The schema check:

- [ ] With the bot stopped, pointing `DATABASE_URL` at an empty database and starting the unit prints one line that says to run `alembic upgrade head`, and the unit stays stopped with exit code 2.
- [ ] After `alembic upgrade head`, the unit starts.
- [ ] After a `/dev update` that adds a migration is rolled back, the old build starts and logs one line that begins "The database schema is at".

`/healthz`:

- [ ] `curl -s -w ' %{http_code}\n' localhost:8008/healthz` prints `{"status": "ok", "failed": []} 200` once the bot is connected.
- [ ] In the first seconds after a start it prints a `503` that names `gateway`.
- [ ] With `docker compose stop db`, it prints a `503` that names `database` within about 2 seconds. Settings commands still answer. After `docker compose start db` it prints `200` again with no restart of the bot.
- [ ] The reply holds no guild name, ID or count.

The database container and the network:

- [ ] `docker compose up -d db` starts only `rsc-bot-db-1`. `docker compose config --services` lists only `db`.
- [ ] `docker volume ls` shows `rsc-bot_pgdata`. In a copy of the checkout under another folder name, `docker compose config` still begins with `name: rsc-bot`.
- [ ] `ss -ltn | grep -E ':(8008|5432)\b'` shows only `127.0.0.1:` and `[::1]:` addresses.
- [ ] From another machine, `curl http://<host address>:8008/healthz` and a connection to port 5432 are both refused.
- [ ] `stat -c '%a %U' ~/repos/rsc/.env` prints `600` and the bot's user.

Backups:

- [ ] `scripts/db_backup.sh` exits 0, writes `~/backup/rsc_bot_db.dump` with mode 0600, and uploads it. `gcloud storage ls -l gs://rsc-storage-bucket/rsc_bot_db.dump` shows the new object. The upload was never run during development, because the dev box has no `gcloud`.
- [ ] The cron line runs it, and `~/backup/db_backup.log` shows the run.
- [ ] With the database container stopped, the script exits non-zero and the previous dump is unchanged (compare `sha256sum` before and after).
- [ ] "Check that a dump restores" in the deployment guide loads the dump into `rsc_restore`, and the settings rows are there.
- [ ] The full restore in the guide, run on staging, brings back a setting that was changed after the dump to its dumped value.
- [ ] The Red backup, `scripts/bot_backup.sh`, still runs from its own cron line.

The bot in a container. Run these on staging with the unit stopped, never beside a running bot on the same token:

- [ ] `docker compose --profile bot up -d --build` starts `rsc-bot-bot-1`, and `docker compose --profile bot ps` shows it `healthy` once the bot is connected.
- [ ] Against an empty database, the container migrates it and then starts.
- [ ] `docker compose --profile bot exec bot id` shows uid 10001, not root.
- [ ] `ss -ltn` on the host shows the bot's port on `127.0.0.1` only, and the website's webhook still reaches it.
- [ ] `/dev update` in Discord replies that the bot is not running from a git checkout and is updated with a new image.
- [ ] `docker compose --profile bot stop bot` logs "Stop signal received. Closing the bot." and the container exits with code 0.
- [ ] After `docker compose --profile bot up -d --force-recreate bot`, `/logs tail` still shows lines from before, which shows that the log volume persists.

## 12. Cutover rehearsal

Run [Move the production bot off Red-DiscordBot](../../migration-from-red.md) once from top to bottom, then its rollback, on the dev box or a staging host. Never on the production host, because the rehearsal's database would make the real import refuse to write. Use the staging or dev token and a Red instance that runs `master` from before the merge. Replace `rscbot2`, its data path, its unit and the `!` prefix with the rehearsal instance's own. The dev instance is `rsc` and its prefix is `?`. Each item names the part of the guide it rehearses.

The import, with production's data. The guild IDs in production's export are not the staging bot's servers, so these run against a throwaway database and no bot:

- [ ] Extract `cogs/RSC/settings.json` from a fresh production backup into a folder with mode 0700. Run "Prepare without downtime" step 6 on it. The dry run reports `unaccounted 0`, `anomaly 0`, and only the two `LLM` keys as stale.
- [ ] "Prepare without downtime" steps 4 and 5 on a throwaway compose project (`docker compose -p <name>` with its own `POSTGRES_PORT`). The database is healthy, and `alembic current` prints the head revision.
- [ ] "The cutover" step 5. `--apply` prints `applied. rows changed:` with the sum of the rows to write. A second `--apply` is refused and names the tables.
- [ ] "The importer refuses to write". The `dropdb`, `createdb`, `alembic` and `--apply` lines leave a database that imports cleanly.

The whole procedure, with the rehearsal instance's data:

- [ ] "Before the day" step 1. `?cog pin rsc` pins the cog, and `?cog update` then leaves it at its commit.
- [ ] "Pre-flight on the host". Every step prints what the guide says it prints. Note each place where it does not.
- [ ] "Prepare without downtime" step 3. The `.env` one-liner prints the five names and no value, `.env` has mode 600, and `grep -c '<the first characters of the token>' .env` prints 1.
- [ ] "Prepare without downtime" step 7. The edited unit passes `systemd-analyze verify`, `is-enabled` prints `disabled`, and `git status` is empty.
- [ ] "The cutover" step 2. Red is `inactive` and disabled, nothing listens on 8008, and any other Red instance on the machine is still active.
- [ ] "The cutover" step 6. The `--sync` start logs `Synced <n> commands with Discord.` with `dev` added, and `/healthz` prints `200`. Ctrl+C logs "Stop signal received. Closing the bot."
- [ ] "The cutover" steps 7 and 8. The unit is `active`, `/healthz` prints `200`, and `db_backup.sh` exits 0. Time the outage from step 2 to step 7.
- [ ] "Checks after the switch". Every step passes. `/dev sync` says no commands were added or removed, and `/dev update` says "Already up to date."
- [ ] "Roll back to Red". The new bot is stopped and disabled, Red starts and answers a prefix command, and `?slash sync` replies `Synced <n> commands.` Discord then lists Red's commands again, without `/dev`. Record `<n>`.
- [ ] "Roll back to Red" step 6. `/rsc events cursor` on Red takes the ID that `/rsc events status` showed on the new bot.
- [ ] Start the cutover again after the rollback. "The importer refuses to write" empties the database, and the second cutover ends like the first.
- [ ] "After the rollback window". The unit runs from the original checkout, `/dev update` says "Already up to date.", the temporary checkout is gone, and the `~/bin` backup script is a file and not a symlink.
- [ ] "A rollback after `/dev update` did not finish". Run a `/dev update` to a build that crashes on every start, and rename `uv` as soon as the bot says it is restarting. The journal repeats the guard's line. Follow the steps, with renaming `uv` back as the fix. The bot ends on the old commit and posts the rollback report.

## 13. On production, after the cutover

- [ ] The start logs "Finished preparing caches." with no setup error for either server. The Ballchasing key warning for one server is known and was there under Red.
- [ ] One command per feature area answers in each server.
- [ ] The website's webhook reaches the bot.
- [ ] Sentry receives events from the new process.
- [ ] `RSCBot` and `RSC6Mans` are still active, as they were in pre-flight.
- [ ] Before the day, the new bot's command list matches Red's `!slash list` except for `dev` and `intenttoplay` (guide, "Prepare without downtime" step 2).
- [ ] After a week, `~/backup` holds seven dated dumps beside the latest one, and no more.
- [ ] The morning after, the scheduled `db_backup.sh` run left a new dump and a clean log. Cron's `PATH` is shorter than the shell's, so the run by hand does not prove it.
- [ ] Watch the first match night, and keep the Red data folder and the old unit until it has passed.
- [ ] Before the bot is moved back to `~/repos/rsc`, neither other Red instance is started from that folder. If one is, the bot stays in `~/repos/rsc-new`.

## 14. What `master` brought in December 2026

The branch was caught up with `master` on 2026-12-01 ([master-catchup.md](master-catchup.md)). Production already runs these features on Red, so each check here is that the new bot does what production does today. Run them on the dev bot or a staging bot, on the test server. The sync checks in detail are in the [sync rework test checklist](../sync-rework-test-checklist.md). Run its **Test server** checks too, and do not copy them here.

Role sync as a job:

- [ ] `/admin sync players` replies that the sync started, then posts one progress message with a Cancel button in the same channel. The message changes at most once every 15 seconds.
- [ ] Cancel on the progress message stops the run before the next member. The summary card that replaces the message has a red stripe.
- [ ] A run left to finish replaces the progress message with a summary card. It shows the members checked, changed and failed, the Discord requests and the time taken. The stripe is green when no member failed.
- [ ] `rsc.log` has one line `Sync summary. kind=players` for that run, from the logger `rsc.transactions.writer`, not `red.rsc.transactions.writer`.
- [ ] Run `/admin sync players` twice in a row. The second run's line has `changed=0` and `requests={}`.
- [ ] Start a second `/admin sync` command while one runs. It is refused with a reply that names who started the first one and when.
- [ ] `/admin sync players dryrun:True` changes no member. Its card has a blue stripe and a "Would change" count, and no second message follows it. With the bot at DEBUG, `rsc.log` has one `Dry run. Member <id>.` line for each member it would change. Production on Red posts a paged list instead, which the operator dropped on 2026-12-03.
- [ ] When the card's "Not in this server" count is above zero, a second message follows it with `not-in-server.txt` attached. The file opens in Discord and has one line for each player with the Discord ID, the status and the name, and its first line gives the same count as the card. Production on Red shows only the count.
- [ ] Restart the bot while a sync runs. After the restart a new sync starts at once and is not refused, and it finishes what the first left.

The nightly sync:

- [ ] After 07:00 UTC, `rsc.log` has `Syncing discord roles`, then one `Sync summary. kind=nightly` line, then one `Sync summary. kind=nonplaying` line for the non-playing pass. The nightly sync runs for one server only (`NIGHTLY_GUILD_ID` in `rsc/admin/sync.py`), so check this on the bot that is in that server, which is production in section 13.
- [ ] A staff sync that is running at 07:00 UTC makes the nightly sync log `Skipping the nightly sync.` as a warning and run nothing.

Sign-up bans:

- [ ] `/admin members ban` on a test member, after the confirm, turns their rows to Banned. Each release in this league posts a plain RELEASED card in the transactions channel, and the card does not mention the ban.
- [ ] The banned member runs `/signup`, `/permfa` and `/intent declare`. Each shows the ban notice with the end date, or "permanently" for a ban with no end date. None shows the staff note.
- [ ] `/admin members bans` shows the ban with who made it and the note, visible only to the staff member.
- [ ] `/admin members unban` lifts the ban. The member can then open `/signup`.
- [ ] The ban's `MBN` event re-syncs the member's roles. With `/rsc events private` off, nothing is posted in the events channel for it.

League events:

- [ ] With `/rsc events private` off, a private event is still read. `/rsc events status` shows the cursor moving past it, and it is not posted. With the setting on, the next private event is posted.

Smaller fixes:

- [ ] A member with neither Manage Server nor the Numbers role runs `/numbers peaks`. The reply is "You do not have permission to run this command." A member with the role gets the result.
- [ ] `/addrole` and `/removerole` answer within Discord's 3 seconds and then show the result, on a member in a large server.
- [ ] `/admin intents ping` posts the role mention and the saved message as one message. With a saved message too long for one message, it replies with an error and posts nothing.
- [ ] `/admin members signup` on a member who has never had the Dev League Interest role adds it, because a new sign-up is Draft Eligible. Remove the role by hand and run `/admin sync member` on them. The role does not come back, because `/admin sync` never adds it.
- [ ] The Dev League grant in the nightly sync runs only on the bot in the nightly server, so check it on production in section 13. A rostered player who has never had the role does not get it from the nightly sync. After they are cut to free agent, the next nightly sync gives it once.

The command list:

- [ ] `uv run python -m rsc.command_reference` leaves `docs/commands.md` unchanged (`git status` prints nothing). The page lists `/dev` and none of the six unpublished commands as commands.
- [ ] `python -m rsc --check` refuses a command list Discord would reject. In a scratch copy of the checkout, set `MAX_COMMAND_SIZE` in `rsc/command_limits.py` to 5000 and run it. It prints `Discord would refuse the command list. /admin is <n> characters, over Discord's 5000` and exits 1.
- [ ] On a bot whose last sync was from a build before the catch-up, the `/dev update` report says "The command list differs from the last sync." and tells you to run `/dev sync`. The catch-up changed descriptions and one option type. After `/dev sync`, the next report says the list matches.
