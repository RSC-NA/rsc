# Operations

Running the bot day to day: where to look when something breaks, and how to fix the common cases.

## Logs

The bot writes every record to stdout and to rotating files in `LOG_DIR`. The default is `logs/` in the folder the bot starts in. Under the production unit the folder is `/var/log/rsc-bot`, and stdout goes to the journal (`journalctl -u rsc-bot.service`). The folder holds these files:

```
logs/
    rsc.log            current log
    rsc.log.1 … .10    older parts, newest first. Each part is up to 5 MB
    llm-debug.log      in debug mode only. Everything the rules assistant logs, DEBUG included
    llm-debug.log.1 … .5   older parts. Each part is up to 10 MB
```

When stdout is a terminal, [rich](https://rich.readthedocs.io/) draws the console lines. The time, a coloured level and the message sit in columns, the message starts with the logger name, and a traceback is boxed and leaves out local variables. When stdout is a pipe, a file or the journal of a service, the console lines are the same plain text as the lines in `rsc.log`. The files are always plain.

`rsc.log` keeps up to 55 MB, several times what the Red deployment kept (1 MB in each of 9 parts, about a month). Both files are created readable only by the user the bot runs as, because they can hold member messages. A restart does not start a new file.

Every line from the bot comes from a logger named `rsc.<module>` and starts with `[Guild Name]` when a guild is involved, so `grep '\[RSC 3v3\]'` or `grep rsc.transactions` narrows things quickly. Under Red these loggers were named `red.rsc.<module>`, so saved searches need the prefix dropped.

`LOG_LEVEL` sets the level at startup (default `INFO`). `python -m rsc --debug` starts the bot at DEBUG whatever `LOG_LEVEL` says, and can be combined with `--sync`. Change the level at runtime with `/rsc loglevel <level>` (bot owner only). It sets both `rsc` and `ballchasing`, and resets on restart. `/logs tail` shows the end of `rsc.log` in Discord, and `/logs traceback` shows recent errors. Each change writes one line to the log, `Log level changed from <old> to <new> by user <id>.`, whichever way the level moves. At DEBUG the `discord` and `httpcore` libraries stay at INFO, because their DEBUG lines are raw gateway traffic and the steps and response headers of each HTTPS request.

### Debug mode and the LLM payloads

The bot is in debug mode when it starts at DEBUG, with `--debug` or with `LOG_LEVEL=DEBUG`. The mode is decided once, at startup, and lasts until the process ends.

Only in debug mode does the [LLM assistant](modules/llm.md) write its DEBUG records, and it writes them to `llm-debug.log` and nowhere else. That file has each full OpenAI request, including the member's question, tool call arguments and tool results. It is the fastest way to see why an answer went wrong (grep `Original Question`, `'arguments':`, or `rsc.llm.usage`). Treat it as sensitive and keep it on the host.

Without debug mode the bot creates no `llm-debug.log`, and the assistant's DEBUG records are written nowhere. `/rsc loglevel DEBUG` does not change that. It turns on the DEBUG lines of the rest of the bot, and the assistant's DEBUG records still reach no file, no console, no `/logs traceback` reply and no Sentry event. In debug mode, `/rsc loglevel` cannot stop the payload file either. The assistant's INFO lines and above, such as `rsc.llm.usage`, go to `rsc.log` in both modes like any other logger's.

To capture the payloads on the production host:

1. Add `LOG_LEVEL=DEBUG` to `.env` and restart the service.
2. Reproduce the problem and read `llm-debug.log`.
3. Remove the line from `.env` and restart the service again.

`llm-debug.log` holds at most 60 MB on disk, which is the current part and five older parts of up to 10 MB each. When the current part is full, the bot deletes the oldest part. The limits are `LLM_MAX_BYTES` and `LLM_BACKUPS` in [rsc/logsetup.py](../rsc/logsetup.py). A start without debug mode does not delete the parts an earlier debug start left, so delete them by hand when you are done with them.

## Health checks

| Check | How |
|---|---|
| Is the cog loaded? | Run `/whatami`. If the cog failed to load, the log has `The RSC cog failed to load` and only `/dev` answers |
| Is a guild configured? | `/rsc settings` in that guild: API key, URL, league, ModMail bot, time zone |
| Did startup finish? | Log line `Finished preparing caches.` after each load or reconnect |
| Did a guild fail setup? | Log lines `Setup Error`, `Unhandled error preparing guild`, or `has no league configured`, prefixed with the guild name. `/dev refreshcache` runs the same setup again and shows the result for each server |
| Did a role sync run, and what did it do? | Log line `Sync summary.` from `rsc.transactions.writer`, one for each nightly run and each `/admin sync` member command. The [admin](modules/admin.md) page explains its fields |
| Is the bot connected, and can it reach its database? | `curl -s -w ' %{http_code}\n' localhost:8008/healthz` on the host prints `{"status": "ok", "failed": []} 200`. A `503` names the failed check, `gateway` or `database`. Use `WEB_HOST` and `WEB_PORT` if they are set |
| Is the webhook server up? | An answer of any kind from `/healthz` means the listener is up. No answer means the port could not be bound or the cog did not load |
| Is the events feed flowing? | See the [events](modules/events.md) page for its status command |

## Common problems

### The bot stops and says to run `alembic upgrade head`

The line begins `Cannot start the bot. The database schema is at`. The code has a migration that the database does not. This happens after a `git pull` by hand with no `alembic upgrade head`, or when `DATABASE_URL` points at a new, empty database. The bot checks at every start, prints that one line, and exits with code 2, so the service does not restart it. Run the migration from the checkout, then start the bot.

```sh
cd ~/repos/rsc
env "$(grep '^DATABASE_URL=' .env)" .venv/bin/alembic upgrade head
sudo systemctl start rsc-bot.service
```

`/dev update` runs the migration itself, so an update from Discord never ends here. If the first start after a `/dev update` does find the schema behind, the migration did not reach the database the bot uses, and the bot rolls the update back.

The opposite case is not an error. After a rollback the database is newer than the code, and the bot starts and logs one line that begins `The database schema is at`. [Migrations must only expand](#migrations-must-only-expand), so the older code runs on the newer schema.

### Slash commands are missing or out of date

The commands weren't synced after a change. Run `/dev sync` (bot owner only). It replies with a card that says how many commands Discord now lists and names the ones added and removed. Discord takes one sync a minute, so a sync sent sooner shows a "Waiting for Discord" card that counts down and then becomes the result. If `/dev` itself is missing, start the bot once with `python -m rsc --sync`. A command that still doesn't appear may be one the bot keeps out of Discord on purpose, listed in `UNPUBLISHED_COMMANDS` in [rsc/tree.py](../rsc/tree.py). Members only see commands their permissions allow; server admins can also hide commands per role in Discord's Server Settings > Integrations.

A member who runs a command Discord still lists but the bot no longer has is told "Command not found." Sync to clear it.

### Every command in one server says the API isn't configured

That guild has no API URL, key or league. Run `/rsc settings` there, then set whatever is missing with `/rsc url`, `/rsc key`, `/rsc league` (bot owner only). Setting the key or URL rebuilds the API client immediately. Then run `/dev refreshcache` to fill the league caches. A restart or a reconnect fills them too.

### Startup logs `401` / `403` from the RSC API

The guild's API key is wrong, expired or lacks permission for that league. Get a new key from the website admins and set it with `/rsc key`.

### Startup logs `502` / `504` / timeouts

The RSC API was down or slow while the bot started, so that guild's caches are empty and autocomplete returns nothing. Once the API is back, run `/dev refreshcache` to rebuild them. See [Refreshing the caches](#refreshing-the-caches-with-dev-refreshcache). API calls themselves retry server errors a few times before failing.

### A transaction says "Missing Roles"

The move needs a role that doesn't exist in this server, such as `Subbed Out` or `IR`. Nothing was changed in the API. Create the roles it names (`/admin sync requiredroles` creates most of the standard ones), then run the command again.

### `Unable to bind web app to localhost:8008`

Something else holds the port, most often a previous bot process that didn't exit. The bot keeps running without the Combines and Dev League webhooks. Find the process with `ss -ltnp 'sport = :8008'`, stop it, then restart the bot.

### Combines or Dev League lobby channels didn't appear

- Check the feature is started in that guild (`/combinemanager settings` or the Dev League equivalent). The bot answers `503` while it's stopped.
- Check the website reached the bot: at DEBUG level the log shows `Received request to create ... games`. Nothing at all means the request never arrived (proxy or host problem).
- A lobby that finished on the website but is still up in Discord can be cleared with the manager's `teardown` command.

See [combines](modules/combines.md), [devleague](modules/devleague.md) and [lobbies](modules/lobbies.md).

### DMs are slow to arrive

All DMs go through one queue at about one every 1.5 seconds, so a large mass DM (activity checks, Intent to Play) takes a while, and Discord rate limits add retries. Time-sensitive DMs such as lobby details jump the queue. Members with DMs closed are recorded as failed rather than retried.

### Buttons on old messages stopped working

Persistent buttons (Intent to Play, activity check, PermFA poll, player card) keep working across restarts. Ordinary buttons time out with their view; ask the member to run the command again.

### A restart lost a DM batch

Expected. Shutdown discards the queue rather than draining it, so stopping the bot doesn't stall for minutes. Avoid restarting during a large DM batch, or re-run the command that sent it.

## Refreshing the caches with `/dev refreshcache`

`/dev refreshcache` reads again what the bot keeps in memory, for every server, while the bot keeps running. Only a bot owner can run it. It takes no options. It does what a restart did for the caches and leaves everything else as it is.

### When to use it

- A server's API URL, key or league was just set, and its commands offer no tiers, franchises or teams.
- The RSC API was down or slow while the bot started, so a server's caches are empty.
- Autocomplete still offers a tier, franchise or team that was renamed or removed on the website.
- A staff position was changed on the website, and a permission check still gives the old answer.
- A Ballchasing group was deleted on ballchasing.com, and match reports still go to it.
- The `/match` card shows `/reportmatch` as plain text after a `/dev sync` added the command.
- A rule file was edited on the host by hand.

### What it reads again

| What | What a refresh does |
|---|---|
| Settings | Reads every server's settings from PostgreSQL at once. The bot notices a change on its own within 5 seconds, so this only saves the wait |
| Tier, franchise and team names, which autocomplete offers | Reads each list from the RSC API for every server that has a league. A list is replaced whole, once its read has succeeded |
| Season numbers and their IDs | Reads them from the RSC API |
| Rulebooks | Parses the files in `rsc/resources/rules/` again |
| Ballchasing client | Opens one for a server that has a token and no client, as when Ballchasing was down at startup. A client whose token has not changed is kept |
| Activity check buttons and PermFA poll timers | Attaches the buttons to the stored message again, and arms a timer for a poll that has none. A timer that is running is left alone |
| LIVE emoji | Looks it up only when startup could not find it |
| Staff positions for permission checks, LLM tool answers, Ballchasing group IDs, and the `/reportmatch` link on the `/match` card | Empties them for each server that refreshed. The next use reads them again |

### What it leaves alone

- **Live state.** The DM queue, open and queued lobbies, a role sync that is running, the events feed's position, LLM cooldowns, the record of replays already uploaded and the errors `/logs traceback` shows. None of these is a copy of something else, so a refresh never touches them.
- **RSC API clients.** They read the URL and key from the settings on every call. Building them again would cut off requests in flight.
- **Persistent buttons.** They are part of the code and change only with an update.
- **Playoff graphics.** Each is kept with a digest of the standings it was drawn from, so it is drawn again when the standings change.
- **Discord's own data.** Servers, members and roles arrive over the gateway and stay current without help.
- **The command list on Discord.** Use `/dev sync`.
- **The code.** Use `/dev update`.

### Reading the reply

The reply is one card, visible to the channel. It has a block for each server with what was loaded, such as `6 tiers · 28 franchises · 112 teams · 14 seasons`. A server with no API URL and key, or no league, says so and loads nothing.

- **Green, "Caches refreshed".** Every read succeeded.
- **Red, "Cache refresh failed".** At least one read failed. The servers that failed come first. Each names what was not refreshed and gives the error, with API keys, tokens and the database password removed. Whatever was not refreshed keeps the value it had, and the other caches of that server still load. A server that failed also keeps its staff positions, LLM tool answers, Ballchasing group IDs and `/reportmatch` link. Fix the cause and run the command again.
- **Red, "Already refreshing".** A refresh is running. Only you see this card. Wait for the first one's card.
- **Red, "Nothing to refresh".** The RSC cog is not loaded, so the bot holds no caches. Fix the cog and restart the bot.

Commands keep answering during a refresh. Each one sees the old names until the new list is in, and never a list that is part filled. A reconnect that arrives during a refresh waits for it to end.

The log has two lines for each refresh, from `rsc.dev`. `Cache refresh started by user <id>.` marks the start. `Cache refresh for user <id> finished.` or `finished with failures.` marks the end and names what each server loaded or which reads failed. The error itself is in a `Setup Error` line above it, with the server's name.

## Updating with `/dev update`

`/dev update` moves the bot to the newest commit on its branch and restarts it. Only a bot owner can run it. It takes no options. It follows `origin` on the branch that is checked out on the host, so it can only deploy a commit that is already on that branch.

### Update the bot

1. Merge the change to the branch the host follows, and wait for CI.
2. Run `/dev update` in a staff channel. The replies and the report are posted there as cards titled "Bot update", visible to the channel. A green stripe is good news, a blurple one means the update is in progress, and a red one means nothing was changed or the update was undone.
3. Read the first reply. It lists the commits, links the comparison on GitHub, and says whether dependencies or the database schema change.
4. Wait for the second reply. `Every step passed. Restarting on <commit> now.` means the bot is about to stop. The service manager starts it again.
5. Wait for the report in the same channel. It mentions you, names the range, and says how long the restart took.
6. If the report says the command list differs from the last sync, run `/dev sync`.

A long DM batch is lost by the restart, as it is by any restart. Wait for it to finish first.

The restart also stops a role sync that is running, whether staff started it with `/admin sync` or it is the nightly sync at 07:00 UTC. The sync's job, its progress message and its hold on the server live only in memory, so the progress message stops changing and no summary card is posted. Each member is written in one Discord request, so no member is left half changed. Run the sync again after the update. It writes only the members the first run had not reached. Do not run `/dev update` while a sync is running.

### What the command does

| Step | What runs | If it fails |
|---|---|---|
| Look | `git status --porcelain`, then `git fetch origin <branch>` | Nothing has changed. The reply says why |
| Record | The update is written to `pending_update.json` in the [state directory](configuration.md#state-directory) | Nothing has changed |
| Merge | `git merge --ff-only` to the fetched commit | Rolled back |
| Install | `uv sync --locked`. Set uv's own variables, such as `UV_NO_DEV`, in the bot's environment to choose the dependency groups | Rolled back |
| Check | `python -m rsc --check` on the new code, in a separate process. It loads every command with no Discord login and no database, and checks the command list against Discord's size limits | Rolled back |
| Migrate | `alembic upgrade head`, with the bot's `DATABASE_URL` | Rolled back |
| Restart | The bot closes and the process exits with code 0 | See [When the new build does not start](#when-the-new-build-does-not-start) |

Rolled back means `git reset --hard` to the commit the bot was on, then `uv sync --locked` again. The running bot keeps serving the whole time, on the code it loaded at its last start. The reply names the step and shows the end of its output. The bot token is never given to any of these programs, and the database URL only to the migration. Secrets are removed from the output before it is shown.

Each step has a time limit. `uv sync --locked` gets 10 minutes and the others 5 minutes or less. Only one update runs at a time. A second `/dev update` is told `An update is already running.`

### Replies that mean nothing was changed

| Reply starts with | Cause | Fix |
|---|---|---|
| `Already up to date.` | The checkout is at the newest commit on `origin` | Nothing to do |
| `Not updated. The checkout has changes that are not committed` | A tracked file was edited on the host, or an untracked file is in the checkout | Commit, remove or git-ignore the listed files on the host |
| `Not updated. The checkout is on a detached HEAD` | A commit is checked out, not a branch | `git checkout <branch>` on the host |
| `Not updated. History diverged.` | The checkout has a commit that `origin` does not, or the branch was force-pushed | Fix the checkout on the host |
| ``Not updated. `origin/<branch>` at `<commit>` changes `.python-version` `` | A new commit changes the Python version, and `uv sync` would rebuild the virtual environment the bot is running from | Update on the host. Stop the bot, run `git pull` and `uv sync --locked`, and start the bot |
| ``Not updated. `git fetch` failed`` | The host cannot reach `origin` | Read the output in the reply |
| `Not updated. The bot is not running from a git checkout` | The bot runs from a container image, which holds the code and no checkout | Pull or build a new image and start the container again. See [Deployment](deployment.md#run-the-bot-in-a-container) |
| ``Not updated. `uv` is not on the bot's `PATH` `` | The service's `PATH` lacks `git` or `uv` | Add the folder to `PATH` in the service unit |

### When the new build does not start

The check before the restart loads every command, so a build that cannot be imported never gets as far as a restart. Some failures only show with the real database and Discord. For those, a small guard runs at the top of every start, before the bot or any of its dependencies is imported ([rsc/bootguard.py](../rsc/bootguard.py)).

- The guard counts each start of an updated build. The first two starts run the new build. If neither reaches Discord, the third start resets the checkout to the old commit, runs `uv sync --locked`, and exits. The service manager then starts the old build.
- If the `RSC` cog fails to load on the first start after an update, the bot rolls back at once and exits. The same goes for a start that stops with exit code 2, such as a setting the new code requires and the host does not have, or a database that lacks a migration the new code has.
- If the bot dies while an update is being applied, its next start puts the old commit back before it does anything else.

The old build then posts the report, for example ``The update to `<new>` failed to start and was rolled back to `<old>`.`` with the reason and the last error. No operator is needed for any of this. The guard writes to stderr, so its lines are in the journal and not in `rsc.log`.

A rollback that cannot finish, because `git` or `uv` fails, leaves the bot stopped and tries again on every start. The bot is never started on old code with the new build's dependencies. Read the journal, fix the cause, and the next start completes the rollback.

A migration is not undone by a rollback. See the rule below.

### Roll back a build that starts but misbehaves

There is no `/dev rollback`. Revert the commit on GitHub, merge the revert, and run `/dev update` again. The revert goes through the same check and the same report as any other change, and the branch stays the record of what ran.

### Migrations must only expand

A rollback returns the code to the old commit and leaves the database migrated. `/dev update` also migrates while the old process is still serving. Both are safe only if the old code can still read everything it read and write everything it wrote. So a migration may add a table, add a nullable column or a column with a default, and add an index. It may not drop or rename anything, change a column's type, or add a constraint to an existing table that an older write could break. A change of that kind ships in two releases. The first stops using the object. The second removes it, and declares so with a `CONTRACT` constant in the revision. `tests/test_migrations.py` enforces the rule on every revision after the baseline.

### What the host must provide

The unit in [deploy/rsc-bot.service](../deploy/rsc-bot.service) provides all of these. [Deployment](deployment.md#the-systemd-unit) says which setting does what.

- `git` and `uv` on the `PATH` of the bot's process.
- The bot started with `python -m rsc` from the checkout's own `.venv`, which is what `uv sync` maintains.
- A service manager that restarts the bot whenever it exits, with a few seconds between starts. Exit code 0 is the normal end of an update. Exit code 2 should not be retried.
- A writable [state directory](configuration.md#state-directory).
- An `origin` the host can fetch without a password prompt.

On a development machine with no service manager, a successful `/dev update` stops the bot and nothing starts it again. The replies say so there: the plan ends "The bot stops when every step passes. No service manager runs it here, so you start it again yourself.", and the second reply says "`<commit>` is installed and the bot is stopping now." Start it by hand. The report is posted when it connects. The bot takes itself to be under a service manager when systemd's `INVOCATION_ID` is in its environment, which systemd sets for every unit it runs.

Do one kind of update by hand. `/dev update` refuses commits that change `.python-version`, because `uv sync` would rebuild the virtual environment the bot is running from. Stop the bot, run `git pull` and `uv sync --locked`, and start the bot.

## Commands with `make`

The [Makefile](../Makefile) at the root of the checkout has a target for each command on this page and in [Deployment](deployment.md) that an operator runs often. `make` with no target lists them. Run them from the checkout, or from anywhere with `make -C ~/repos/rsc <target>`. `make <Tab>` completes the target names when the `bash-completion` package is installed, which Debian installs by default (`sudo apt install bash-completion` if it is missing, then open a new shell).

Every recipe prints the command it runs. A target that needs `DATABASE_URL` reads it from `.env` in the shell, so the URL and its password never appear in what `make` prints. No target removes the database, its volume, a log file or a backup.

| Target | What it does |
|---|---|
| **The bot on the production host** | |
| `status` | `systemctl status rsc-bot.service` |
| `start`, `stop`, `restart` | `sudo systemctl start rsc-bot.service`, and the same with `stop` or `restart`. A stopped bot stays stopped until `make start` or the next boot |
| `logs` | Follows the journal of the unit. Your user needs the `systemd-journal` group, or run `sudo journalctl -u rsc-bot.service -f` |
| `logfile` | Follows `rsc.log`, in `/var/log/rsc-bot` on the host and in `logs/` elsewhere. `LOG_DIR=<folder>` picks another folder |
| `health` | Asks `/healthz` whether the bot is connected and reaches its database. `WEB_HOST` and `WEB_PORT` change the address |
| `match-night` | Runs every check in [Check before a match night](deployment.md#check-before-a-match-night) and prints each result |
| `update` | Fetches and lists what `/dev update` would bring, with the refusals `/dev update` would give. Changes nothing |
| `update-by-hand` | The [update by hand](deployment.md#update), for when `/dev update` cannot run it. See below |
| `preflight` | `python -m rsc --check` |
| **The database** | |
| `db-up` | `docker compose up -d --wait db`, which returns once PostgreSQL accepts connections |
| `db-down` | `docker compose stop db`. The data stays in the volume. The bot keeps running without its database until `make db-up`, as [Start, stop and read the logs](deployment.md#start-stop-and-read-the-logs) describes |
| `db-status`, `db-logs` | `docker compose ps db`, and the last 50 lines of `docker compose logs db` |
| `psql` | Opens `psql` as `rsc` on the bot's database, inside the container |
| `migrate`, `db-current` | `alembic upgrade head` and `alembic current`, with `DATABASE_URL` from `.env` |
| `backup` | Runs [scripts/db_backup.sh](../scripts/db_backup.sh) now, as the daily cron job does. It replaces the latest dump and today's dated copy with a new dump, and uploads it to the bucket |
| **Development** | |
| `dev-sync` | `uv sync --locked --all-groups`. It refuses while `rsc-bot.service` runs, because the host's environment has no dev group |
| `run` | Starts PostgreSQL with `docker compose up -d --wait db`, runs the bot in the foreground, and stops PostgreSQL with `docker compose stop db` when the bot exits, after Ctrl+C or a crash too. The data stays in the volume. `ARGS=--debug` or `ARGS=--sync` adds the flag. It refuses while another `python -m rsc` runs on the machine, because two bots on one token answer every command twice, and then leaves the database alone. On the host that refusal keeps it from stopping production's database |
| `test` | `uv run pytest -n auto`. `TEST_ARGS` replaces `-n auto` |
| `lint`, `typecheck` | `uvx pre-commit run --all-files`, and the `ty` hook alone |

### `make update` and `make update-by-hand`

`/dev update` stays the way to update the bot. It keeps the bot serving until every step has passed, and it rolls back a build that fails or does not start. A shell cannot do either, so `make update` only shows what `/dev update` would do. It refuses as `/dev update` does on a checkout with changes, on a detached HEAD and on a branch that diverged from `origin`. It says when a commit changes `.python-version`, which `/dev update` refuses.

`make update-by-hand` runs the steps in [Update](deployment.md#update) with the same refusals. It also refuses while `pending_update.json` is in the state directory, because then an update from Discord is running or its boot guard has work left. It stops the bot, fast-forwards the branch, runs `uv sync --locked` with `UV_NO_DEV=1`, `python -m rsc --check` and `alembic upgrade head`, and starts the bot. Use it when `/dev update` refuses a new `.python-version` or when the bot cannot start at all.

It has no rollback. A step that fails leaves the bot stopped on the new commit and names the step and the commit it came from. Fix the cause and run `make update-by-hand` again. It finishes the steps that are left and starts the bot. On the newest commit with the bot running, it does nothing.

## Routine tasks

| Task | How |
|---|---|
| Deploy a change | Run `/dev update`. See [Updating with `/dev update`](#updating-with-dev-update). The steps for an update by hand are in [Deployment](deployment.md#update) |
| Read the caches again without a restart | Run `/dev refreshcache`. See [Refreshing the caches](#refreshing-the-caches-with-dev-refreshcache) |
| Start, stop or restart the bot | `make start`, `make stop` or `make restart`, which run `sudo systemctl` on `rsc-bot.service`. See [Deployment](deployment.md#start-stop-and-read-the-logs) |
| Back up and restore | [scripts/db_backup.sh](../scripts/db_backup.sh) runs from cron. See [Deployment](deployment.md#back-up-and-restore) |
| Check before a match night | The table in [Deployment](deployment.md#check-before-a-match-night) |
| Update the rulebook the assistant uses | [llm: rulebooks](modules/llm.md) |
| Add a new RSC server | Invite the bot, then configure it as in [Configuration](configuration.md) |
| Start of season | See the [staff guide](staff-guide.md#season-calendar) |
| Check data consistency | The validation scripts in [Scripts](scripts.md) |

## Getting the bot's attention in an emergency

- Stop the service with `sudo systemctl stop rsc-bot.service`. SIGTERM closes the bot cleanly. The task loops, the webhook listener and the DM queue stop, and then the database pool closes. There is no command that unloads the features and leaves the bot online.
