# Release test checklist

Everything to test on the final build before the bot is cut over from Red. This is a running list. Items are added as the migration finds things worth checking, and nothing is ticked until it has passed on the final build, even if it was seen working earlier.

Run sections 1 to 11 on the dev bot or a staging bot. Sections 12 and 13 need the production host. Where an item was already seen working during development, the note says when and on what.

## 1. Automated gates, on a clean checkout of the release commit

- [ ] `uv sync --locked --all-groups` succeeds.
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass.
- [ ] `uv run ty check` passes.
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
- [ ] `logs/rsc.log` and `logs/llm-debug.log` exist and are readable only by the bot's user (mode 0600).
- [ ] A question to the LLM writes the full payload to `llm-debug.log`, and no payload appears in the console or in `rsc.log`.
- [ ] `/rsc loglevel` changes the level at runtime.
- [ ] `/logs tail` shows the end of `rsc.log`.
- [ ] `/logs traceback` shows the last error after a command is made to fail.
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

- [ ] A dry run of `scripts/import_red_settings.py` on a fresh production export reports every key as imported, default or stale, with 0 anomalies. The 2026-11-04 export gave 552 keys, 546 imported, 4 default and 2 stale.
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

To be filled in when Phase 5 is reviewed. At least the following.

- [ ] The systemd unit starts the bot after PostgreSQL and restarts it after a crash.
- [ ] A missing setting (exit code 2) does not put the unit into a restart loop.
- [ ] The unit sets `UV_NO_DEV=1`, so `/dev update` keeps the virtual environment free of the dev group, as production's is today.
- [ ] After a host reboot, PostgreSQL and the bot both come back by themselves.
- [ ] With PostgreSQL stopped, settings still read, and the bot recovers by itself when the database returns.
- [ ] The backup job produces a dump, and the dump restores into a scratch database.
- [ ] The Docker image builds and the bot container starts with `--check`.

## 12. Cutover rehearsal

To be filled in when Phase 6 is reviewed. At least the following.

- [ ] The whole cutover guide has been run once from top to bottom on staging or the dev box.
- [ ] The rollback to Red in the guide has been run once and the Red bot answered again.
- [ ] On a dev bot that was synced by the new code, `!slash sync` on Red brings the Red command list back.

## 13. On production, after the cutover

- [ ] Both servers log "Finished preparing caches." with no setup error. The Ballchasing key warning for one server is known and was there under Red.
- [ ] One command per feature area answers in each server.
- [ ] The website's webhook reaches the bot.
- [ ] Sentry receives events from the new process.
- [ ] Watch the first match night, and keep the Red data folder and the old unit until it has passed.
