# Deployment

How the production bot is installed, started, updated, backed up and restored. The bot runs from a uv virtual environment under systemd, and PostgreSQL runs in a Docker container beside it. A Dockerfile and a compose service for the bot also ship in the repo, for a later move into a container. [Operations](operations.md) covers the day-to-day work once the bot is running.

Moving a host from the Red-DiscordBot deployment to this one is a one-time job. [Move the production bot off Red-DiscordBot](migration-from-red.md) is its guide, with the rollback to Red.

## What production consists of

- A Debian VPS. One normal user owns everything the bot uses and runs every command on this page. `sudo` is needed only for `systemctl` and for the unit file.
- A checkout of this repo at `~/repos/rsc`, and the virtual environment that `uv sync --locked --no-dev` builds from it at `~/repos/rsc/.venv`. The environment holds Python 3.11.15 and every runtime dependency, as [uv.lock](../uv.lock) pins them.
- The file `~/repos/rsc/.env`, mode 0600, with the bot token and the other [process settings](configuration.md#process-settings). Git ignores it.
- The systemd unit `rsc-bot.service`, installed from [deploy/rsc-bot.service](../deploy/rsc-bot.service). It runs `.venv/bin/python -m rsc` from the checkout.
- PostgreSQL 17, from the `db` service in [compose.yaml](../compose.yaml). The container is `rsc-bot-db-1`, its data is in the Docker volume `rsc-bot_pgdata`, and its port is published on `127.0.0.1:5432` only. Every server's settings and API keys are in this database.
- `/var/lib/rsc-bot`, the [state directory](configuration.md#state-directory), and `/var/log/rsc-bot`, the [log files](operations.md#logs). systemd creates both for the unit, owned by the bot's user and closed to everyone else.
- The bot's web listener on `localhost:8008`. The RSC website runs on the same host and posts the Combines and Dev League webhooks to it.
- A cron job that runs [scripts/db_backup.sh](../scripts/db_backup.sh).

Two Red-DiscordBot instances share the host. Nothing on this page touches them. The bot has its own unit, its own database container and its own folders, and it reads nothing from Red's data directory.

## Install from nothing

You need Docker with the compose plugin (on Debian, from [Docker's own package source](https://docs.docker.com/engine/install/debian/#install-using-the-repository), because Debian 12 does not package the plugin), `git`, and a user that is in the `docker` group. The bot account needs the Presence, Server Members and Message Content intents turned on in the Discord developer portal.

1. Install uv, clone the repo and build the environment. uv downloads Python 3.11.15, which [.python-version](../.python-version) pins, if the host does not have it.

   ```sh
   curl -LsSf https://astral.sh/uv/install.sh | sh
   git clone https://github.com/RSC-NA/rsc.git ~/repos/rsc
   cd ~/repos/rsc
   uv sync --locked --no-dev
   ```

2. Write the settings file. Create it private before you put a secret in it.

   ```sh
   install -m 600 .env.example .env
   ```

   Fill in `DISCORD_TOKEN`, `OWNER_IDS`, `POSTGRES_PASSWORD` and `DATABASE_URL`, and `SENTRY_DSN` if errors should be reported. Use a password made of letters and digits, for example from `openssl rand -hex 24`. The password is also written inside `DATABASE_URL`, where characters such as `@`, `:` and `/` would have to be percent-encoded.

3. Start PostgreSQL and wait until it accepts connections.

   ```sh
   docker compose up -d db
   docker compose exec -T db pg_isready -U rsc -d rsc
   ```

4. Create the schema. `alembic` reads `DATABASE_URL` from the environment and not from `.env`, so the command passes the line from the file.

   ```sh
   env "$(grep '^DATABASE_URL=' .env)" .venv/bin/alembic upgrade head
   ```

5. Check the code and register the slash commands. The first command loads every command with no Discord login. The second logs in, sends the command list to Discord and keeps running. Stop it with Ctrl+C once the log has a line that starts `Synced` and gives the number of commands.

   ```sh
   .venv/bin/python -m rsc --check
   .venv/bin/python -m rsc --sync
   ```

   This start writes its logs to `logs/` and its state to `state/` in the checkout. Git ignores both folders, and the unit does not use them.

6. Install the unit. Copy it first and edit the copy. `/dev update` refuses a checkout with uncommitted changes, so the file in the checkout must stay as it is.

   ```sh
   sudo cp deploy/rsc-bot.service /etc/systemd/system/rsc-bot.service
   sudoedit /etc/systemd/system/rsc-bot.service
   ```

   Change the two lines marked `EDIT`. `User=` is the user that owns the checkout, and `WorkingDirectory=` is the checkout.

7. Start the bot, now and at every boot.

   ```sh
   sudo systemctl daemon-reload
   sudo systemctl enable --now rsc-bot.service
   ```

8. Check that it is running. The first command prints `active`. The second prints `{"status": "ok", "failed": []} 200` once the bot is connected to Discord. Until then it prints a `503` that names `gateway`.

   ```sh
   systemctl is-active rsc-bot.service
   curl -s -w ' %{http_code}\n' localhost:8008/healthz
   ```

9. Configure each server. See [Configuration](configuration.md). At minimum, run `/rsc url`, `/rsc key` and `/rsc league` in every guild.

10. Schedule the backup. See [Back up and restore](#back-up-and-restore).

## The systemd unit

[deploy/rsc-bot.service](../deploy/rsc-bot.service) is a system unit. The table says what each group of settings is for. `/dev update` and its rollback depend on the first six rows, so do not change those.

| Setting | Why |
|---|---|
| `Restart=always`, `RestartSec=5` | The bot exits with code 0 at the end of `/dev update`, and systemd starts the new code. `Restart=on-failure` would leave it stopped |
| `RestartPreventExitStatus=2` | Exit code 2 means a setting, the token or the database schema is wrong. A restart cannot fix that, so the unit stays stopped and the journal has one line that says what to fix |
| `StartLimitIntervalSec=0` | No limit on starts. A rollback needs three starts in a row, and a unit that reaches a start limit stays failed with the new build on disk |
| `StateDirectory=rsc-bot`, mode 0700 | systemd creates `/var/lib/rsc-bot` and sets `STATE_DIRECTORY`. The record of an update in progress lives there |
| `ExecStart=`, `WorkingDirectory=` | The interpreter is `.venv/bin/python` in the checkout, which is the environment `uv sync` maintains. `/usr/bin/env` starts it so that `PATH` can include `~/.local/bin`, where uv installs itself. `/dev update` needs `git` and `uv` on `PATH` |
| `Environment=UV_NO_DEV=1` | `/dev update` runs a plain `uv sync --locked`. This keeps the dev dependency group out, as `--no-dev` did at install |
| `LogsDirectory=rsc-bot`, mode 0700, `LOG_DIR=/var/log/rsc-bot` | The log files hold member messages, so only the bot's user can read them. The same records go to the journal |
| `After=network-online.target docker.service` | Orders the start after the network and Docker. It does not wait for PostgreSQL to accept connections. If the bot starts first, it exits and systemd starts it again 5 seconds later |
| `KillMode` left at its default | A stop during `/dev update` also ends the `git` or `uv` step that is running. The next start then puts the old commit back |
| `NoNewPrivileges=`, `PrivateTmp=`, `PrivateDevices=`, `ProtectSystem=full` and the other `Protect` lines | Hardening that leaves the home directory writable. `/dev update` writes to the checkout, to `.venv` and to uv's cache in `~/.cache/uv`. Do not add `ProtectHome=`, `ProtectSystem=strict` or `ReadOnlyPaths=` |

The unit holds no secret. The bot reads the token, the database URL and the owner IDs from `.env` in the checkout. A value in the unit's `Environment=` wins over the same variable in `.env`, which is why `LOG_DIR` in `.env` has no effect under the unit.

The unit does not pass `-O` to Python, which the Red unit did. The flag only removes `assert` statements, and the bot has none.

## Start, stop and read the logs

| Task | Command |
|---|---|
| Start, stop or restart | `sudo systemctl start rsc-bot.service`, and the same with `stop` or `restart` |
| See the state and the last lines | `systemctl status rsc-bot.service` |
| Follow the journal | `journalctl -u rsc-bot.service -f`. Add your user to the `systemd-journal` group, or use `sudo` |
| Read the log files | `less /var/log/rsc-bot/rsc.log`, as the bot's user |
| Start or stop PostgreSQL | `docker compose up -d db` and `docker compose stop db`, from the checkout |

The [Makefile](../Makefile) has a target for each row, such as `make start`, `make logs` and `make db-down`. [Commands with `make`](operations.md#commands-with-make) lists them.

A stop sends SIGTERM. The bot closes its task loops, the web listener and the database pool, and exits with code 0.

With PostgreSQL stopped, the bot keeps running and settings still read from memory. Lobbies, polls and check-ins fail until the database is back. The bot reconnects by itself.

## Update

Update from Discord with `/dev update`. The [updating section of Operations](operations.md#updating-with-dev-update) describes the command, its replies and the rollback.

Update by hand when `/dev update` says to, which it does for a commit that changes `.python-version`, or when the bot cannot start at all.

```sh
sudo systemctl stop rsc-bot.service
cd ~/repos/rsc
git pull --ff-only
uv sync --locked --no-dev
.venv/bin/python -m rsc --check
env "$(grep '^DATABASE_URL=' .env)" .venv/bin/alembic upgrade head
sudo systemctl start rsc-bot.service
```

`make update-by-hand` runs these lines with the refusals of `/dev update`. Run it again to finish after a step fails. See [`make update` and `make update-by-hand`](operations.md#make-update-and-make-update-by-hand).

If you skip the `alembic` line and the new code has a migration, the bot refuses to start. It prints one line that says to run `alembic upgrade head` and exits with code 2, so the unit stays stopped until you run it.

After an update by hand, run `/dev sync` if a command's name, options or description changed.

Compare [deploy/rsc-bot.service](../deploy/rsc-bot.service) with the installed unit when a release says the unit changed. No update copies it for you.

## Back up and restore

The database is the only state that cannot be rebuilt. It holds every server's settings and API keys, so a dump is as sensitive as the database.

### Back up

[scripts/db_backup.sh](../scripts/db_backup.sh) runs `pg_dump` in the `db` container and writes a custom-format dump to `~/backup/rsc_bot_db.dump`, mode 0600. It also keeps one copy for each of the last 7 days beside it, named `rsc_bot_db.<date>.dump`, so a database that was emptied or imported over by mistake does not replace the only good dump at the next run. It then copies the latest dump to `gs://rsc-storage-bucket/rsc_bot_db.dump` with `gcloud storage cp`. The bucket keeps one copy, and each run replaces it. Turn on object versioning for the bucket if you want older copies off the host too.

The script writes the new dump beside the old one and renames it into place only when `pg_dump` has finished and `pg_restore --list` can read the file. If any step fails, the script exits non-zero. A failed dump leaves the previous dump untouched. A failed upload leaves the new dump on disk and the previous copy in the bucket.

Schedule it in the crontab of the bot's user, with `crontab -e`. The user must be in the `docker` group and have `gcloud` signed in. This line runs it every day at 09:30, host time.

```
30 9 * * * $HOME/repos/rsc/scripts/db_backup.sh >> $HOME/backup/db_backup.log 2>&1
```

Create the folder once, so the first run can write its log.

```sh
mkdir -p -m 700 ~/backup
```

`RSC_BACKUP_DIR` and `RSC_BACKUP_OBJECT` change the folder and the bucket object. `RSC_BACKUP_KEEP` changes how many dated copies stay on the host.

[scripts/bot_backup.sh](../scripts/bot_backup.sh) is the Red backup. Keep its cron line until the rollback window after the cutover from Red has passed, because a rollback to Red needs Red's data.

### Check that a dump restores

Restore the dump into a scratch database in the same container, look at it, and drop it. The bot keeps running.

```sh
cd ~/repos/rsc
docker compose exec -T db createdb -U rsc rsc_restore
docker compose exec -T db pg_restore -U rsc -d rsc_restore --exit-on-error < ~/backup/rsc_bot_db.dump
docker compose exec -T db psql -U rsc -d rsc_restore -c 'SELECT guild_id, kind, updated_at FROM guild_settings ORDER BY 1, 2'
docker compose exec -T db dropdb -U rsc rsc_restore
```

### Restore

A restore replaces the whole database with the dump. Everything written since the dump is lost.

1. Fetch the dump if the local copy is gone.

   ```sh
   gcloud storage cp gs://rsc-storage-bucket/rsc_bot_db.dump ~/backup/rsc_bot_db.dump
   ```

2. Stop the bot, then replace the database. `pg_restore` needs an empty database. Do not run `alembic` on it first, because the dump creates the tables itself.

   ```sh
   sudo systemctl stop rsc-bot.service
   cd ~/repos/rsc
   docker compose exec -T db dropdb -U rsc --if-exists rsc
   docker compose exec -T db createdb -U rsc rsc
   docker compose exec -T db pg_restore -U rsc -d rsc --exit-on-error < ~/backup/rsc_bot_db.dump
   ```

3. Start the bot.

   ```sh
   sudo systemctl start rsc-bot.service
   ```

   If the dump is older than the newest migration, the bot refuses to start and says to run `alembic upgrade head`. Run the `alembic` line from [Update](#update), then start the bot again.

To restore on a new host, follow [Install from nothing](#install-from-nothing) through step 3, skip step 4, restore as above, and go on from step 5. A new database container starts with an empty `rsc` database, so only the `pg_restore` line is needed.

## Run the bot in a container

Production does not run this way today. The image and the `bot` compose service are for a later move, and CI builds the image on every change so that it keeps working.

Never run the container and the systemd unit at the same time. Two processes on one token answer every command twice. Stop and disable the unit first.

```sh
sudo systemctl disable --now rsc-bot.service
cd ~/repos/rsc
docker compose --profile bot up -d --build
```

The `bot` service is behind a compose profile. `docker compose up -d` and `docker compose up -d db` start only the database, as before.

What differs from the unit:

- **Settings.** The container reads `.env` too. Compose replaces five values, because they differ inside a container. `DATABASE_URL` points at the `db` service and is built from `POSTGRES_PASSWORD`. `WEB_HOST`, `WEB_PORT`, `STATE_DIRECTORY` and `LOG_DIR` are fixed. `WEB_PORT` in `.env` still sets the port on the host.
- **Migrations.** The container runs `alembic upgrade head` before every start. Nothing else has to run it.
- **Updates.** An image holds the code and no git checkout, so `/dev update` replies that the bot is not running from a git checkout. Update with `git pull --ff-only` and `docker compose --profile bot up -d --build bot`.
- **Logs and state.** They are in the Docker volumes `rsc-bot_botlogs` and `rsc-bot_botstate`. Read the console with `docker compose --profile bot logs -f bot`. `/logs tail` works as before.
- **Restarts.** Docker restarts the container after any exit, including exit code 2. A wrong setting shows as a restart loop, and the logs repeat the one line that says what to fix.
- **Health.** The image has a health check on `/healthz`. `docker compose --profile bot ps` shows `healthy` once the bot is connected and the database answers. Docker reports the state and does not act on it.
- **The user.** The bot runs as the unprivileged user `rsc` (uid 10001) and cannot write to its own code.

[scripts/check_image.sh](../scripts/check_image.sh) checks a built image with no Discord login. CI runs it on every change.

```sh
docker build -t rsc-bot . && scripts/check_image.sh rsc-bot
```

## Network

The host listens on two ports for the bot, and both are bound to loopback.

| Listener | Bound to | Set by |
|---|---|---|
| The bot's web listener, with the webhooks and `/healthz` | `localhost:8008` | `WEB_HOST` and `WEB_PORT`, see [Configuration](configuration.md#process-settings) |
| PostgreSQL | `127.0.0.1:5432` | `ports` in [compose.yaml](../compose.yaml), with `POSTGRES_PORT` for the port |

Neither needs a firewall rule, and no inbound port is open for the bot. Everything else the bot does is outbound HTTPS to Discord, the RSC API, ballchasing.com, OpenAI and Sentry. `/dev update` also fetches from GitHub and PyPI.

**The webhook routes do not authenticate their caller.** Any process that can connect to port 8008 can create and tear down lobbies in any server. The loopback bind is the only protection. So:

- Leave `WEB_HOST` at `localhost` on the host. Never set it to `0.0.0.0` or to a public address there.
- Leave the `127.0.0.1:` prefix on both `ports` lines in `compose.yaml`. Docker publishes ports with its own firewall rules, which bypass ufw. A port published without the prefix is open to the internet whatever ufw says.
- In the container the listener binds `0.0.0.0`, because Docker forwards the published port to the container's own address and not to its loopback. That address is on Docker's private network. What the host exposes is still the `127.0.0.1:` line in `compose.yaml`.

Check the binds on the host. Every line must start with `127.0.0.1:` or `[::1]:`.

```sh
ss -ltn | grep -E ':(8008|5432)\b'
```

### If the website moves off this host

The website then cannot reach `localhost:8008`. Do not solve that by binding the listener to a public address.

1. First add authentication to the webhook routes in the bot, for example a shared secret that the website signs each request with and the bot verifies. This is a code change, recorded as H-0 in [plans/AUDIT.md](plans/AUDIT.md), and it is not done.
2. Then put a reverse proxy with TLS on this host. Forward only the webhook routes to `localhost:8008`, and allow only the website's address.

Until step 1 is done, the only safe way to reach the listener from another host is a private tunnel that ends on this host's loopback, such as an SSH tunnel or WireGuard between the two hosts.

The routes and payloads are in the [web server section of Architecture](architecture.md#web-server) and on the [lobbies](modules/lobbies.md) page.

## Secrets

| Secret | Where it is |
|---|---|
| Discord bot token | `DISCORD_TOKEN` in `~/repos/rsc/.env` |
| PostgreSQL password | `POSTGRES_PASSWORD` in `.env`, and inside `DATABASE_URL` in the same file |
| Sentry DSN | `SENTRY_DSN` in `.env`. It only allows sending events, but keep it out of the repo |
| RSC API key and URL | The database. Set with `/rsc key` and `/rsc url`, per guild |
| ballchasing.com API key | The database. Set with `/ballchasing key`, per guild |
| OpenAI key and organization | The database. Set with `/llm apikey` and `/llm organization`, per guild |

`.env` must be mode 0600 and owned by the bot's user. Check it with `stat -c '%a %U' ~/repos/rsc/.env`, which prints `600` and the user.

The database, its dumps in `~/backup` and in the bucket, and `llm-debug.log` are all sensitive. The log file holds members' questions to the rules assistant. It exists only after a start in debug mode. See [Operations: debug mode](operations.md#debug-mode-and-the-llm-payloads).

## Check before a match night

Run these on the host an hour before the first match. Each takes a few seconds.

| Check | Command | Good result |
|---|---|---|
| The bot is connected and reaches its database | `curl -s -w ' %{http_code}\n' localhost:8008/healthz` | `{"status": "ok", "failed": []} 200`. A `503` names what failed, `gateway` or `database` |
| The unit is running and has not been restarting | `systemctl status rsc-bot.service` | `active (running)`, with a start time that is not a few seconds ago |
| The database container is healthy | `docker compose ps db`, from the checkout | `Up` and `(healthy)` |
| Nothing has been failing | `journalctl -u rsc-bot.service -p warning --since -6h` | No errors you do not recognise |
| The last backup is recent | `ls -l ~/backup/rsc_bot_db.dump` | A date within the last day |
| The disk has room | `df -h / /var/lib/docker` | Not close to full. PostgreSQL stops accepting writes on a full disk |

Do not run `/dev update` in the hour before matches. A restart takes the bot offline while it starts, the website cannot deliver a lobby during that time, and a build that fails to start takes longer still to roll back.

If `/healthz` says `database`, start with `docker compose ps db` and `docker compose logs --tail 50 db`. If it says `gateway`, the bot is starting or Discord is unreachable, and the journal says which. If nothing answers on port 8008, run `systemctl is-active rsc-bot.service`. If the unit is active, the `RSC` cog failed to load or the port was taken, and the journal has `The RSC cog failed to load` or `Unable to bind web app`.
