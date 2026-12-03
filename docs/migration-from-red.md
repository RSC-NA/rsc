# Move the production bot off Red-DiscordBot

This page moves the production bot from the Red instance `rscbot2` to the bot that runs with `python -m rsc`, and back to Red if the new bot fails. Follow it top to bottom on the production host. Every command runs as the user that runs the bot today, in an SSH session on the host, unless the step says to run it in Discord. If `journalctl` prints no lines, put `sudo` in front of it, or add your user to the `systemd-journal` group.

The steady state after the move is described in [Deployment](deployment.md) and [Operations](operations.md). This page links to them and does not repeat them.

## What has been run and what has not

Checked on 2026-12-03 against the branch at `0be8b18`. `master` was at `fa87610`, and the branch contains it.

Run for real, off the production host:

- The importer steps, on production's export of 2026-12-01 and a throwaway database. That is the dry run, `--apply`, the refusal of a second `--apply`, and the reset in [The importer refuses to write](#the-importer-refuses-to-write).
- The database steps. `docker compose up -d db`, `pg_isready`, `alembic upgrade head` and `alembic current`.
- The `.env` command of [The cutover](#the-cutover) step 7, with stand-in files. It wrote the five names with mode 600 and refused to overwrite the file.
- The two JSON paths that pre-flight step 4 and the `.env` command read, against production's backup of 2026-12-01. Both exist. That backup showed the cog at `fa87610` and not pinned.
- The unit file. The `sed` of [The cutover](#the-cutover) step 12 leaves no `EDIT-ME`, and `systemd-analyze verify` passes on systemd 249.
- `scripts/db_backup.sh` as far as the upload, a restore of its dump, and its refusal to replace the dump when the database is stopped.
- `python -m rsc --check`, the list of 62 commands, and every message this page quotes from the bot.
- A start by hand with `--sync`, `/dev sync` and `/dev update`, on the development bot.

Run on the production host during the cutover that began on 2026-12-03:

- Pre-flight steps 1 to 5. Every command printed what its step says. Red's unit was active and enabled. It was started with the one owner and no co-owner flag, so `OWNER_IDS` needs no edit. Its drop-in sets a Sentry DSN. The data path was the default one with JSON storage. The checkout and the cog were both at `fa87610`, the cog was pinned, and `git status` was clean. `RSCBot` and `RSC6Mans` were active, and neither had loaded a file from `~/repos/rsc`.
- Pre-flight step 6. The host had no Docker, which this page had assumed. Step 6 now holds the install. `git` 2.39.5 was in `/usr/bin` and `uv` 0.13.7 in `~/.local/bin`, both on the unit's `PATH`. `uv` knew `UV_NO_DEV`. systemd was 252, one of the versions the unit was verified under.
- The Docker install of step 6. It gave Docker 29.10.1 with Compose v5.8.1, active and enabled at boot. After a new login the user was in the `docker` group, and `docker ps` worked without `sudo`.
- Pre-flight step 7. Nothing listened on 5432. Red listened on `127.0.0.1:8008` and `[::1]:8008`, and the probe printed `501`.
- Pre-flight step 8. `git ls-remote` printed `1a2243c` for `master` with no prompt, and `gcloud` listed the bucket with `rsc_bot_backup.tar.gz`. A listing proves read access only. The upload in [Back up everything](#back-up-everything) step 3 is the first proof of write access.
- Pre-flight step 9. The home folder and `/var/lib/docker` are on one disk, with 29 GB free.
- [Back up everything](#back-up-everything), all five steps. The Red backup exited 0 and is 1.3 GB. Its copy holds the three files the check counts, and its upload to the bucket under its own name worked, which proved write access. The unit copy holds `red2@.service` and the drop-in. The crontab names no file under `~/repos/rsc`. Only the `~/bin/bot_backup.sh` link and Red's drop-in do.
- Pre-flight step 12. Red's `!slash list` had 62 commands switched on. They are the new bot's 62 with `intenttoplay` in place of `dev`. The six that Red had switched off are the six the new bot does not publish. The output is kept in [production-slash-list-2026-12-03.txt](plans/red-migration/production-slash-list-2026-12-03.txt).
- [The cutover](#the-cutover) steps 1 to 14, on 2026-12-03 from 14:05 to about 14:25 local time. Every step printed what it says, apart from the `Removed: none.` above. The dry run and the import matched the export of 2026-12-01: 567 keys, 505 rows, one open lobby. The first start by hand answered `/roster` and `/healthz`. Under systemd, `/healthz` went from no listener to a `503` that named `gateway` to `200` within about 20 seconds.
- [The cutover](#the-cutover) steps 15 and 16, and [Checks after the switch](#checks-after-the-switch) steps 1 to 5. The first database backup uploaded to the bucket. The unit ran as one process with its folders at mode 0700, `rsc.log` at 0600 and no `llm-debug.log`. Every listener was on loopback. The start log had no setup error, only the known Ballchasing warning. `/dev sync`, `/dev update` and one command per feature area answered in Discord. The import's one open lobby was Dev League match 2760, which had been open in Red's data since at least 2026-12-01.

Not run by anyone yet. The cutover is the first time for each:

- A `/dev update` restarted by `rsc-bot.service`. If `/dev update` replies that `uv` is not on the bot's `PATH`, the bot still runs. [`/dev update` refuses](#dev-update-refuses) has the fix.
- The upload to the bucket in `scripts/db_backup.sh`, and its run from cron.
- Pre-flight step 11, and the stop and start of Red's unit.
- The move of Red's checkout to `~/repos/rsc-red` and back. The operator asked on 2026-12-03 for the new bot to live in `~/repos/rsc` and for a full backup before anything is stopped, so the order of this page changed that day. Its commands are the ones that were run. Their order was not rehearsed.
- [Roll back to Red](#roll-back-to-red) and [After the rollback window](#after-the-rollback-window).

Each of these has a check right after it. Red's checkout is renamed and its data is only read, so the way back stays open until [After the rollback window](#after-the-rollback-window).

## What changes and what does not

What changes on the host:

- The bot runs from a new checkout in `~/repos/rsc`, with its own virtual environment, under the new systemd unit `rsc-bot.service`. Red's checkout is moved to `~/repos/rsc-red` with its `.venv`, unchanged. Red's unit `red2@rscbot2.service` is stopped and disabled.
- Settings and state move from Red's JSON file into PostgreSQL 17, which runs in the Docker container `rsc-bot-db-1`. The data is copied once by `scripts/import_red_settings.py`.
- The bot token, the owner ID and the Sentry DSN move into `~/repos/rsc/.env`.
- Logs go to `/var/log/rsc-bot` and the journal of `rsc-bot.service`, not to Red's log folder. Logger names lose the `red.` prefix.
- The database gets its own backup, `scripts/db_backup.sh`, from cron.

What does not change on the host:

- Red's checkout and its `.venv` are renamed and not modified. Red's data folder and Red's instance registry are only read. That is what makes the rollback to Red possible.
- The other two Red instances, `RSCBot` and `RSC6Mans`, keep running. Nothing on this page starts, stops or edits them.
- The bot keeps the same Discord application and token. It stays in the same servers.
- The webhook listener stays on `localhost:8008`, and the website keeps posting to it.

What members and staff notice:

- The bot is offline for up to an hour during the switch, because the new bot is built after Red is stopped. Combines and Dev League webhooks sent in that time fail.
- Prefix commands such as `!help` and `!cog update` stop answering. The bot has slash commands only.
- `/intenttoplay`, a stale entry that no code answers, leaves the command list. A new `/dev` group appears for members with Administrator in the server. Only the bot owner can run it, and anyone else is refused.
- Every other slash command, button and setting works as before. Buttons on messages posted before the switch keep working.
- Scheduled DMs from `/admin directmessage send_at:` and any bulk DM batch still in its queue are lost, as they are at any restart.

What the bot stores about members is listed in [Member data](member-data.md). That page replaces the data statement that Red showed with `!mydata`.

A text you can post to staff a few days before:

> On <date> at <time> the bot moves to a new framework. It will be offline for up to an hour. Afterwards every slash command works as before. Commands that start with `!` will no longer answer. Please don't start Combines or Dev League lobbies, or a mass DM, during that window.

## Before the day

1. Pin the cog in Red first, before anything is merged. Once the new code is on `master`, a `!cog update` would load it into Red, and Red cannot run it. Run this in a staff channel:

   ```
   !cog pin rsc
   ```

   Red replies that it pinned `rsc`.

2. Open the `migrate-off-red` pull request and wait for CI to pass on it. Do not merge yet.

3. Run sections 1 to 11 and section 14 of the [release test checklist](plans/red-migration/release-test-checklist.md) on the tip of the branch, on the dev bot or a staging bot.

4. Run the rehearsal in section 12 of the checklist. It is this page, run on the dev box or a staging host against a copy of production's settings. Do not run the rehearsal on the production host. Its database would make the real import refuse to write.

5. Merge the pull request to `master` as close to the cutover as you can. Production follows `master`, and `/dev update` follows the branch the host has checked out. From the merge until the cutover, the Red bot cannot take a fix, because `master` no longer holds code Red can run. Do not run `!cog update` on the Red bot, and do not run `git pull` or `uv sync` in `~/repos/rsc`.

6. Post the staff announcement above.

7. Pick a quiet time. It must not be a match night, a Combines night or a Dev League night, and it must leave a few hours to watch the bot before the next one. Keep the next match night as the end of the rollback window.

8. Have these at hand:

   - SSH to the host as the bot's user, and `sudo` there.
   - The Discord developer portal page of the production application. You need it to check the intents. Do not reset the token there. Red's copy of the token is the one the new bot uses, and a reset breaks the rollback.
   - A staff channel in each server where you can run owner commands. To see `/dev`, you need Administrator in that server.
   - The owner ID that production uses, `138778232802508801`.

The token and the Sentry DSN do not need to be copied by hand. Step 7 of [The cutover](#the-cutover) moves both into `.env` without printing them.

## Pre-flight on the host

These steps change nothing. Run them on the day, or the day before. Keep the output, because some of it is compared later.

1. Check that Red's unit runs and starts at boot.

   ```sh
   systemctl status red2@rscbot2.service --no-pager
   systemctl is-enabled red2@rscbot2.service
   ```

   The first shows `active (running)`. The second prints `enabled`.

2. Check how Red is started.

   ```sh
   systemctl show red2@rscbot2.service -p ExecStart --value
   systemctl show red2@rscbot2.service -p Environment --value | grep -c 'SENTRY_DSN='
   ```

   The first line lists `--owner 138778232802508801`. If it also lists `--co-owner <ID>`, add each of those IDs to `OWNER_IDS` in step 7 of [The cutover](#the-cutover). If it lists `--team-members-are-owners`, list each team member who should be an owner, because the new bot treats only `OWNER_IDS` as owners. The second command prints `1` when the drop-in sets the Sentry DSN, without printing the DSN.

3. Check where Red keeps this instance's data.

   ```sh
   ~/repos/rsc/.venv/bin/python -I -c 'import json, pathlib; print(json.loads((pathlib.Path.home() / ".config/Red-DiscordBot/config.json").read_text())["rscbot2"])'
   ls -l ~/.local/share/Red-DiscordBot/data/rscbot2/cogs/RSC/settings.json ~/.local/share/Red-DiscordBot/data/rscbot2/core/settings.json
   ```

   `DATA_PATH` ends in `Red-DiscordBot/data/rscbot2`, and `STORAGE_TYPE` is `JSON`. Both files exist. If the data path is different, use it wherever this page writes `~/.local/share/Red-DiscordBot/data/rscbot2`. If the storage type is not `JSON`, stop. The importer reads only Red's JSON files.

4. Check which commit Red runs. Red loads the cog from Downloader's copy and its dependencies from `~/repos/rsc`, so check both.

   ```sh
   git -C ~/repos/rsc log -1 --format='%h %s'
   ~/repos/rsc/.venv/bin/python -I -c 'import json, pathlib; d = json.loads((pathlib.Path.home() / ".local/share/Red-DiscordBot/data/rscbot2/cogs/Downloader/settings.json").read_text()); print(d["998240343"]["GLOBAL"]["installed_cogs"]["rscbot"]["rsc"])'
   git -C ~/repos/rsc status --short
   ```

   The `commit` in the second line starts with the hash in the first, and `pinned` is `True` after step 1 of [Before the day](#before-the-day). `git status` prints nothing. Note the commit. A rollback returns to it. Read it here and do not take it from a plan or an older note. Production was at `967c01b` when the migration started on 2026-11-04, and at `fa87610`, pinned, when pre-flight ran on 2026-12-03.

5. Check the other two Red instances, so you can confirm later that they were not touched.

   ```sh
   systemctl is-active red@RSCBot.service red@RSC6Mans.service
   systemctl show red@RSCBot.service red@RSC6Mans.service -p ExecStart --value | grep -c "$HOME/repos/rsc/"
   for unit in red@RSCBot.service red@RSC6Mans.service; do echo "$unit $(grep -c "$HOME/repos/rsc/" "/proc/$(systemctl show -p MainPID --value "$unit")/maps")"; done
   ```

   Note what the first command prints. The second prints `0` when neither unit names `~/repos/rsc`. The loop prints each unit with `0` when its running process has loaded no file from under `~/repos/rsc`. That catches what the unit text can hide, such as a wrapper script, a symlink or a drop-in. Put `sudo` in front of `grep` if it is refused. Any other number means that instance takes its Python packages from `~/repos/rsc/.venv`. Stop here in that case. The cutover moves that folder aside, and the instance would not start again.

6. Check the tools.

   ```sh
   docker --version
   docker compose version
   docker ps
   git --version
   command -v uv git
   uv --version
   uv sync --help | grep -c 'UV_NO_DEV'
   systemctl --version | head -1
   ```

   `docker ps` works without `sudo`. If it is refused, add the user to the `docker` group and log in again. If `docker` is not found, install it as the block below this step says, then run this step again. Each path that `command -v` prints must be in `~/.local/bin`, `/usr/local/bin`, `/usr/bin` or `/bin`. The unit gives the bot only those folders, and `/dev update` needs `git` and `uv`. The `grep` prints `1`. The unit keeps the dev packages out of the environment with `UV_NO_DEV=1`, and a uv too old to know that variable would install them at the first `/dev update`. If it prints `0`, run `uv self update` first. The unit was checked with `systemd-analyze verify` under systemd 249, 252 and 255.

   Docker was not installed on the production host on 2026-12-03. These are the commands of [Docker's guide for Debian](https://docs.docker.com/engine/install/debian/#install-using-the-repository), which supports Debian 12 and 13. The Debian package `docker.io` will not do, because Debian 12 has no package for the `docker compose` plugin that this page and `scripts/db_backup.sh` use. Installing Docker stops and restarts nothing else on the host.

   First check that no older Docker package is in the way. This prints nothing on a host that never had Docker. If it lists a package, remove it with `sudo apt remove <package>` first.

   ```sh
   dpkg --get-selections docker.io docker-compose docker-doc docker-buildx podman-docker containerd runc 2>/dev/null
   ```

   Add Docker's package source and install.

   ```sh
   sudo apt update
   sudo apt install ca-certificates curl
   sudo install -m 0755 -d /etc/apt/keyrings
   sudo curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
   sudo chmod a+r /etc/apt/keyrings/docker.asc
   sudo tee /etc/apt/sources.list.d/docker.sources <<EOF
   Types: deb
   URIs: https://download.docker.com/linux/debian
   Suites: $(. /etc/os-release && echo "$VERSION_CODENAME")
   Components: stable
   Architectures: $(dpkg --print-architecture)
   Signed-By: /etc/apt/keyrings/docker.asc
   EOF
   sudo apt update
   sudo apt install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
   ```

   Check that Docker runs and starts at boot, and let your user run it.

   ```sh
   systemctl is-active docker.service
   systemctl is-enabled docker.service containerd.service
   sudo usermod -aG docker "$USER"
   ```

   The first prints `active` and the second prints `enabled` twice. Then log out and open a new SSH session, because a session keeps the groups it started with. In the new session, `id -nG` lists `docker`, and `docker ps` prints an empty table without `sudo`.

   Two things to know. A member of the `docker` group can become root on the host, so add only the bot's user. Docker adds its own firewall rules, and a port that a container publishes is reachable past `ufw` and `firewalld`. `compose.yaml` publishes the database on `127.0.0.1` only, so nothing new is reachable from outside.

7. Check the ports.

   ```sh
   ss -ltnp 'sport = :5432'
   ss -ltnp 'sport = :8008'
   curl -s -o /dev/null -w '%{http_code}\n' -X POST localhost:8008/league_player_update
   ```

   Nothing listens on 5432. If something does, choose a free port and use it for `POSTGRES_PORT` and in `DATABASE_URL` in step 7 of [The cutover](#the-cutover). On 8008 the Red process listens on `127.0.0.1:8008`, and on `[::1]:8008` where `localhost` also names the IPv6 loopback, as on the production host. The process ID is Red's main PID from step 1. `curl` prints `501`. That route is a placeholder in both versions of the bot, so the probe changes nothing.

8. Check that the host can fetch the repository with no password prompt, and that `gcloud` can write to the backup bucket.

   ```sh
   GIT_TERMINAL_PROMPT=0 git ls-remote https://github.com/RSC-NA/rsc.git refs/heads/master
   gcloud storage ls gs://rsc-storage-bucket/
   ```

   The first prints the commit of `master`, which is the merge from step 5 of [Before the day](#before-the-day). The second lists the bucket, including `rsc_bot_backup.tar.gz`.

9. Check the disk.

   ```sh
   df -h ~ /var/lib/docker
   ```

   Leave a few GB free on each. The PostgreSQL image, the new environment and the database need about 1 GB together.

10. The Red backup is taken in [Back up everything](#back-up-everything), after these checks.

11. In the developer portal, open the application's **Bot** page. Check that the Presence Intent, the Server Members Intent and the Message Content Intent are on. Red asked for every intent, so they are most likely on already. The new bot refuses to start without all three.

12. In a staff channel, run `!slash list`. It lists the commands Red sends to Discord when you sync from Red. Keep the output for the rollback, and for step 6 of [The cutover](#the-cutover), which compares it with the new bot's list. Run it before Red is stopped.

## Back up everything

Red keeps running through this section. It copies everything a way back needs to places that the cutover does not touch. Do it right before the cutover.

1. Make a private folder for the cutover's copies.

   ```sh
   install -d -m 700 ~/rsc-cutover
   ```

2. Take a fresh Red backup. It archives the data of all three Red instances and Red's instance registry, and uploads the archive to the bucket.

   ```sh
   ~/bin/bot_backup.sh > ~/backup/bot_backup-before-cutover.log 2>&1; echo "exit $?"
   ls -l ~/backup/rsc_bot_backup.tar.gz
   ```

   It prints `exit 0`, and the archive has this minute's time.

3. Keep a copy that the nightly backup does not overwrite, and check what is in it.

   ```sh
   install -m 600 ~/backup/rsc_bot_backup.tar.gz ~/rsc-cutover/red-all-instances.tar.gz
   tar -tzf ~/rsc-cutover/red-all-instances.tar.gz | grep -c -E 'data/rscbot2/(cogs/RSC|core)/settings.json$|Red-DiscordBot/config.json$'
   gcloud storage cp ~/rsc-cutover/red-all-instances.tar.gz gs://rsc-storage-bucket/rsc_bot_backup-before-cutover.tar.gz
   gcloud storage ls -l gs://rsc-storage-bucket/rsc_bot_backup-before-cutover.tar.gz
   ```

   `grep` prints `3`: the cog's settings, Red's core settings and the registry. The last command lists the object with this minute's time. Copy `~/rsc-cutover/red-all-instances.tar.gz` to your own machine too, with `scp` run from there. The archive holds the bot token and every server's API keys.

4. Save Red's unit files and the crontab. The drop-in holds the Sentry DSN, so the copy is private.

   ```sh
   sudo tar -C /etc/systemd/system -czf - red2@.service red2@rscbot2.service.d | (umask 077 && cat > ~/rsc-cutover/red-units.tar.gz)
   tar -tzf ~/rsc-cutover/red-units.tar.gz
   crontab -l > ~/rsc-cutover/crontab.txt
   ```

   `tar -tzf` lists `red2@.service` and the drop-in's `override.conf`.

5. Find what else on the host names `~/repos/rsc`. The cutover moves that folder aside and puts the new bot there.

   ```sh
   crontab -l | grep -n 'repos/rsc'
   find ~/bin -maxdepth 1 -type l -lname '*repos/rsc*' -printf '%p -> %l\n'
   grep -rl "$HOME/repos/rsc" /etc/systemd/system 2>/dev/null
   ```

   Expect `~/bin/bot_backup.sh` as a link to `scripts/bot_backup.sh`, and Red's drop-in `red2@rscbot2.service.d/override.conf`, which holds the `ExecStart=` line. Both are fine. The new checkout has the same script at the same path, and Red's unit stays stopped. Anything else that is listed runs from the old checkout. Stop here and decide what it should run from before you move the folder.

## The cutover

The bot is offline from step 2 to step 14. Plan for an hour. The steps build the new bot in place, so the downtime is longer than a switch between two prepared bots, and nothing runs on the token meanwhile. Red took 16 to 17 seconds from start to ready, and the new bot is expected to take about as long.

Red's checkout is renamed, never changed, and Red's data folder is only read. If something in this section goes wrong, stop the new bot if it runs and follow [Roll back to Red](#roll-back-to-red). It moves the two folders back and starts Red as it was.

Never start the new bot while Red runs. Both use one token, and two processes on one token answer every command twice.

1. In each server, check that no lobby is being created, no Intent to Play or activity check DM run is still sending, and no `/admin directmessage send_at:` DM is waiting. Post in staff channels that the bot is going offline.

2. Stop Red and keep it from starting at boot. Red must be stopped before the final copy, so that nothing writes to its JSON after the copy is read.

   ```sh
   sudo systemctl disable --now red2@rscbot2.service
   systemctl is-active red2@rscbot2.service
   ss -ltn 'sport = :8008'
   systemctl is-active red@RSCBot.service red@RSC6Mans.service
   ```

   The first `is-active` prints `inactive`. `ss` shows no listener on 8008. The other two instances print what they printed in pre-flight.

   `disable` matters. With Red only stopped, a reboot of the host would start Red and the new bot together on one token.

3. Copy Red's final settings, and keep a snapshot of the whole instance folder. With Red stopped, both are complete.

   ```sh
   install -m 600 ~/.local/share/Red-DiscordBot/data/rscbot2/cogs/RSC/settings.json ~/rsc-cutover/settings.json
   (umask 077 && tar -C ~/.local/share/Red-DiscordBot/data -czf ~/rsc-cutover/rscbot2-data.tar.gz rscbot2); echo "exit $?"
   sha256sum ~/.local/share/Red-DiscordBot/data/rscbot2/cogs/RSC/settings.json ~/rsc-cutover/settings.json | cut -c1-16
   ls -l ~/rsc-cutover
   ```

   It prints `exit 0`, then the same 16 characters twice. The folder holds `red-all-instances.tar.gz`, `red-units.tar.gz`, `crontab.txt`, `settings.json` and `rscbot2-data.tar.gz`.

4. Move Red's checkout aside. Its `.venv` goes with it, unchanged.

   ```sh
   ls -d ~/repos/rsc-red 2>/dev/null
   mv ~/repos/rsc ~/repos/rsc-red
   ls -d ~/repos/rsc ~/repos/rsc-red
   ```

   The first command prints nothing. If it prints the folder, an earlier attempt left it there. Find out what it holds before you go on. After the move, `ls` reports that `~/repos/rsc` does not exist and prints `~/repos/rsc-red`.

   Never start Red from `~/repos/rsc-red`. A virtual environment does not survive a move in every part, and Red's unit names `~/repos/rsc`. The rollback moves the folder back first.

5. Clone the repository into the usual folder and build its environment.

   ```sh
   git clone https://github.com/RSC-NA/rsc.git ~/repos/rsc
   cd ~/repos/rsc
   git log -1 --oneline
   uv sync --locked --no-dev
   ```

   `git log` shows the merge commit on `master`. `uv sync` ends with a list of installed packages.

6. Check the code. This loads every command with no Discord login and no database.

   ```sh
   .venv/bin/python -m rsc --check
   ```

   It prints `Preflight passed. Every command loaded and the command lists match.` Anything else is a code problem. Roll back, and fix it on `master` first.

   Then print the commands the new bot will register, and compare them with the `!slash list` output from pre-flight step 12.

   ```sh
   .venv/bin/python -c 'from rsc.tree import SYNCED_COMMANDS; print(*sorted(SYNCED_COMMANDS))'
   ```

   The only differences should be `dev`, which is new, and `intenttoplay`, which no code answers. A command that is in Red's list and missing here would leave Discord at the first sync. If members use it, add it to `SYNCED_COMMANDS` in `rsc/tree.py` on `master`, then `git pull --ff-only` here, before step 13. A command that is here and not in Red's list would become visible to members. Decide whether you want that, and move it to `UNPUBLISHED_COMMANDS` if not.

7. Write `.env`. This command reads the token from Red's settings and the Sentry DSN from Red's unit, generates a database password, and writes the file with mode 0600. It prints the names of the values it wrote and no value. It refuses to overwrite an existing `.env`. Red's unit is stopped, and `systemctl show` still reads its settings.

   ```sh
   systemctl show red2@rscbot2.service -p Environment --value | .venv/bin/python -I -c '
   import json, os, pathlib, secrets, shlex, sys
   core = pathlib.Path.home() / ".local/share/Red-DiscordBot/data/rscbot2/core/settings.json"
   unit = dict(item.split("=", 1) for item in shlex.split(sys.stdin.read()))
   password = secrets.token_hex(24)
   values = {
       "DISCORD_TOKEN": json.loads(core.read_text())["0"]["GLOBAL"]["token"],
       "OWNER_IDS": "138778232802508801",
       "POSTGRES_PASSWORD": password,
       "DATABASE_URL": f"postgresql://rsc:{password}@127.0.0.1:5432/rsc",
       "SENTRY_DSN": unit.get("SENTRY_DSN", ""),
   }
   with os.fdopen(os.open(".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as env:
       env.writelines(f"{name}={value}\n" for name, value in values.items())
   print("Wrote .env with", ", ".join(name for name, value in values.items() if value))
   '
   stat -c '%a %U' .env
   ```

   It prints `Wrote .env with DISCORD_TOKEN, OWNER_IDS, POSTGRES_PASSWORD, DATABASE_URL, SENTRY_DSN`, then `600` and your user. If `SENTRY_DSN` is missing from the list, Red's unit has no DSN, and the bot reports no errors to Sentry.

   Two changes may be needed. Both commands keep the file's mode and print nothing. If pre-flight step 2 found co-owners, list them after the owner.

   ```sh
   sed -i 's/^OWNER_IDS=.*/OWNER_IDS=138778232802508801,<co-owner ID>/' .env
   ```

   If pre-flight step 7 found port 5432 taken, move the database to a free port.

   ```sh
   sed -i 's|@127.0.0.1:5432/|@127.0.0.1:<port>/|' .env
   echo 'POSTGRES_PORT=<port>' >> .env
   ```

   Do not open `.env` in an editor while someone can see your screen. It holds the token. [Configuration](configuration.md#process-settings) lists every variable.

8. Start PostgreSQL. Check first that no database volume exists yet.

   ```sh
   docker volume ls | grep rsc-bot_pgdata
   docker compose config | head -1
   docker compose up -d db
   docker compose ps db
   docker compose exec -T db pg_isready -U rsc -d rsc
   ```

   The first command prints nothing. The second prints `name: rsc-bot`. The project name is fixed in `compose.yaml`, so the volume is `rsc-bot_pgdata` whatever the folder is called. The first `up` downloads the PostgreSQL image, which takes a minute. `docker compose ps` shows `rsc-bot-db-1` as `Up` and, after about 10 seconds, `(healthy)`. `pg_isready` ends with `accepting connections`. If it says `no response`, wait a few seconds and run it again.

   If the volume already exists, a database was started on this host before, for example by a rehearsal. Find out what is in it before you go on. The import refuses a database that holds data.

9. Create the schema. `alembic` reads `DATABASE_URL` from the environment and not from `.env`, so the command passes the line from the file without printing it.

   ```sh
   env "$(grep '^DATABASE_URL=' .env)" .venv/bin/alembic upgrade head
   env "$(grep '^DATABASE_URL=' .env)" .venv/bin/alembic current
   ```

   `upgrade head` prints nothing and exits 0. `current` prints a revision followed by `(head)`.

10. Run the importer on the final copy, as a dry run. A dry run reads only the file and prints key names and counts, never values.

    ```sh
    .venv/bin/python scripts/import_red_settings.py ~/rsc-cutover/settings.json
    ```

    The report starts with these lines. The numbers change as Red stores more, so read them from this run. As examples, the export of 2026-11-04 gave 552 keys, 546 imported, 4 default and 2 stale, and the export of 2026-12-01 gave 567 keys, 560 imported, 5 default and 2 stale.

    ```
    leaf keys stored: <n>
      imported  <n>
      default   <n>
      stale     2
      anomaly   0
      unaccounted 0
    ```

    Then come the rows each table would get, then the stale keys, and last `anomalies (0):`. The two stale keys are `LLM[<guild ID>].SimilarityCount` and `LLM[<guild ID>].SimilarityThreshold`, which no code reads. Note the number of rows for `lobbies`. Each one is a lobby open in Red right now, and the new bot takes it over.

    If `unaccounted` is above 0, the command ends with `Some stored keys are unaccounted for. Nothing was written.` and exits 1. Red stores a key the importer does not know. See [The importer reports keys it cannot account for](#the-importer-reports-keys-it-cannot-account-for). If `anomaly` is above 0, read each line under `anomalies`. It names the key and says what the importer drops or repairs. Decide whether that loss is acceptable before you import.

11. Import.

    ```sh
    env "$(grep '^DATABASE_URL=' .env)" .venv/bin/python scripts/import_red_settings.py ~/rsc-cutover/settings.json --apply
    ```

    The report from step 10 prints again, followed by `applied. rows changed: <n>` and the rows per table. `<n>` equals the sum of the rows under `rows to write`. As examples, it was 499 on the export of 2026-11-04 and 505 on the export of 2026-12-01.

    If the command ends with `The database already holds rows in ...`, see [The importer refuses to write](#the-importer-refuses-to-write).

12. Install the unit, edited for this host, and leave it disabled. The command writes the copy with the two lines that name the host already changed. The file in the checkout stays as it is, because `/dev update` refuses a checkout with uncommitted changes.

    ```sh
    sed -e "s|^User=EDIT-ME|User=$USER|" -e "s|^WorkingDirectory=.*|WorkingDirectory=$HOME/repos/rsc|" deploy/rsc-bot.service | sudo tee /etc/systemd/system/rsc-bot.service > /dev/null
    grep -E '^(User|WorkingDirectory)=' /etc/systemd/system/rsc-bot.service
    sudo systemd-analyze verify /etc/systemd/system/rsc-bot.service
    sudo systemctl daemon-reload
    systemctl is-enabled rsc-bot.service
    git status --short
    ```

    `grep` shows your user and `/home/<user>/repos/rsc`. `systemd-analyze verify` exits 0 and prints no line that names `rsc-bot.service`. Lines about other units are not about this one. `is-enabled` prints `disabled`. `git status` prints nothing, because git ignores `.env`.

    [Deployment](deployment.md#the-systemd-unit) says what each setting in the unit is for.

13. Start the new bot once by hand, with `--sync`. Discord has no `/dev` command until the new bot sends its command list. `--sync` is a command-line flag, and the unit starts the bot without it. So the first start is by hand, in the foreground, where you see every line.

    ```sh
    .venv/bin/python -m rsc --sync
    ```

    Within about 20 seconds the console shows these lines, among others.

    - `Syncing the commands with Discord in the background.`
    - `Synced 62 commands with Discord. Added: dev. Removed: intenttoplay.` On production it was `Removed: none.`, because `!slash list` showed `intenttoplay` under `(unknown)`, and Red's sync leaves out a command that no loaded cog provides. Either is right.
    - `Finished preparing caches.`

    If the `Synced` line names other added or removed commands, Discord's list was not what step 6 compared. Note the names. A removed command that members use is a reason to add it to `SYNCED_COMMANDS` on `master` and run `/dev update` and `/dev sync` today. A warning that Discord has not answered the sync after 10 seconds is not an error. The bot is running, and the sync finishes when Discord takes it.

    In a second SSH session, check the bot.

    ```sh
    curl -s -w ' %{http_code}\n' localhost:8008/healthz
    ```

    It prints `{"status": "ok", "failed": []} 200`. A `503` that names `gateway` means the bot is still connecting. Try again a few seconds later.

    If instead the bot prints one line that starts `Cannot start the bot.` and exits, see [Troubleshooting](#troubleshooting). It names what to fix.

    Stop the bot with Ctrl+C. It logs `Stop signal received. Closing the bot.` and exits.

    This start wrote its logs to `logs/` and its state to `state/` in the checkout. Git ignores both, and the unit does not use them.

14. Start the bot under systemd, now and at every boot.

    ```sh
    sudo systemctl enable --now rsc-bot.service
    systemctl is-active rsc-bot.service
    curl -s -w ' %{http_code}\n' localhost:8008/healthz
    ```

    `is-active` prints `active`. About 20 seconds after the start, `curl` prints `{"status": "ok", "failed": []} 200`.

15. Schedule the database backup, and take the first one now. This adds the line to the crontab without an editor, so no other line can be lost.

    ```sh
    (crontab -l; echo '30 9 * * * $HOME/repos/rsc/scripts/db_backup.sh >> $HOME/backup/db_backup.log 2>&1') | crontab -
    diff ~/rsc-cutover/crontab.txt <(crontab -l)
    ```

    `diff` shows only the new line, marked `>`. A line marked `<` was lost, such as the `bot_backup.sh` line that backs up the other two Red instances. Put it back the same way. On production on 2026-12-03 an edit with `crontab -e` replaced that line.

    Then run the backup once by hand.

    ```sh
    ~/repos/rsc/scripts/db_backup.sh; echo "exit $?"
    ls -l ~/backup/rsc_bot_db.dump
    ```

    It prints `exit 0`, and the dump has mode `-rw-------`. [Deployment](deployment.md#back-up-and-restore) explains the backup and the restore.

16. Post in staff channels that the bot is back.

## Checks after the switch

Run these in the first hour. They follow section 13 of the [release test checklist](plans/red-migration/release-test-checklist.md#13-on-production-after-the-cutover). Tick it as you go.

1. The unit, the files and the listeners.

   ```sh
   cd ~/repos/rsc
   systemctl status rsc-bot.service --no-pager
   ls -ld /var/lib/rsc-bot /var/log/rsc-bot
   ls -l /var/log/rsc-bot
   ss -ltn | grep -E ':(8008|5432)\b'
   docker compose ps db
   ```

   The unit is `active (running)` with a start time that does not move. Both folders belong to your user with mode `drwx------`. `rsc.log` has mode `-rw-------`. There is no `llm-debug.log`, because the bot writes that file only in debug mode. Every local address in the listener lines starts with `127.0.0.1:` or `[::1]:`. The database is `Up` and `(healthy)`.

2. The log of the start.

   ```sh
   journalctl -u rsc-bot.service -b --no-pager | grep -E 'Finished preparing caches|Setup Error|Unhandled error preparing guild|has no league configured|Unable to bind|failed to load'
   ```

   It shows `Finished preparing caches.` and none of the errors. One server logs that Ballchasing rejected its saved API key. That warning was there under Red too, and the migration does not change it.

3. `/dev`. In a staff channel, run `/dev sync`. More than a minute has passed since the sync in step 13 of [The cutover](#the-cutover), so the reply is a green "Commands synced" card that says no commands were added or removed. This sync also records the command list in `/var/lib/rsc-bot`, so the reports of later updates can say whether a sync is needed. Then run `/dev update`. It replies `Already up to date.`, which shows that the unit's `PATH` reaches `git` and `uv`.

4. One command per feature area, in each server. Each must answer without an error.

   | Area | Command |
   |---|---|
   | API settings and the imported values | `/rsc settings` |
   | Members and presence | `/userinfo` on yourself, `/serverinfo` |
   | League data from the API | `/playerinfo` on a player |
   | Admin settings | `/admin settings` |
   | Transactions settings | `/transactions settings` |
   | Welcome settings | `/welcome settings` |
   | Ballchasing settings | `/ballchasing settings` |
   | Combines and Dev League settings | `/combinemanager settings`, `/devleaguemanager settings` |
   | Events feed | `/rsc events status`. The cursor continues from Red's, and old events are not posted again |
   | Rules assistant | Mention the bot with a question. Then `/llm usage` counts it |
   | Logs | `/logs tail` shows the end of `rsc.log` |

   Compare two or three of the settings with what Red showed for the same server. A command that should ping a member still pings them. A staff-written message that contains `@everyone` does not ping everyone.

5. The webhook listener. For each server, ask for the open lobbies. Use the server's ID.

   ```sh
   curl -s 'localhost:8008/combines_open?guild_id=<guild ID>'
   curl -s 'localhost:8008/devleague_open?guild_id=<guild ID>'
   ```

   Each prints `{"lobbies": [...]}`. Together they list the lobbies the import wrote to `lobbies`, less any that have ended since. These routes are new, so the website does not call them. The first real Combines or Dev League lobby after the switch is the check that the website reaches the bot.

6. Sentry. After the first error, open the bot's Sentry project and check that the event arrived and names a logger that starts with `rsc.`, not `red.rsc.`. Errors are rare, so this can take a few days.

7. Prefix commands. `!help` gets no reply. That is expected.

8. The scheduled backup. Cron runs with a shorter `PATH` than your shell, so the run by hand in step 15 of [The cutover](#the-cutover) does not prove the scheduled one. The morning after, check it.

   ```sh
   ls -l ~/backup/rsc_bot_db.dump
   tail -5 ~/backup/db_backup.log
   ```

   The dump has that morning's time. If the log says `docker` or `gcloud` was not found, give the crontab the `PATH` that the `bot_backup.sh` line already works with, or write the full path of the program into a `PATH=` line at the top of the crontab.

9. Watch the first match night. Keep the Red data folder, Red's unit file and `~/repos/rsc-red` until it has passed.

## Roll back to Red

Roll back when the new bot cannot serve a feature the next match night needs, and a fix on `master` with `/dev update` cannot be ready in time. Examples are a bot that does not reach `200` on `/healthz` and a cause that is not a line in `.env`, or commands that fail in every server. Fix forward for anything smaller.

Decide early. The rollback restores Red's data as it was at step 2 of [The cutover](#the-cutover). Nothing written after that reaches Red, and there is no tool that copies data from PostgreSQL back into Red's JSON. The longer the new bot runs, the more is lost:

- Settings changed with commands since the switch go back to their old values.
- Free agent check-ins made since the switch are missing, and check-outs come back.
- PermFA poll answers and deliveries since the switch are missing. A poll started since the switch does not exist in Red, and its DM buttons fail.
- A lobby opened since the switch is unknown to Red. Its teardown does nothing, so its channels stay until the manager's `teardown` command removes them. A lobby that the new bot ended is still open in Red's records.
- A trade the new bot announced can be announced again by Red. A substitute recorded since the switch does not expire under Red. Remove its roles by hand.
- Dev League role grants and mass-DM runs since the switch are not recorded in Red.
- LLM questions asked since the switch do not count against Red's daily caps. That costs at most a day of extra questions.
- Red's events cursor is behind. Red posts again every league event the new bot already posted, unless you move the cursor as step 1 below says.

The PostgreSQL database stays as it is. Nothing in the rollback deletes it.

1. If the new bot still answers, read the events cursor first. In each server, run `/rsc events status` and note the cursor ID.

2. Stop the new bot and keep it from starting at boot. If it is still running by hand from step 13 of the cutover, press Ctrl+C instead. If the cutover stopped before step 12, there is no unit yet, and `disable` says so. That is fine.

   ```sh
   sudo systemctl disable --now rsc-bot.service
   pgrep -af 'python -m rsc'
   ss -ltn 'sport = :8008'
   ```

   `pgrep` prints nothing, and nothing listens on 8008. Never start Red while the new bot runs.

3. Put Red's checkout back under its own name. Skip this step if the cutover stopped before its step 4, where the folder is moved.

   ```sh
   ls -d ~/repos/rsc ~/repos/rsc-red ~/repos/rsc-new
   mv ~/repos/rsc ~/repos/rsc-new
   mv ~/repos/rsc-red ~/repos/rsc
   ~/repos/rsc/.venv/bin/python -I -c 'import redbot; print(redbot.__version__)'
   git -C ~/repos/rsc log -1 --format='%h %s'
   ```

   Before the moves, `ls` prints `~/repos/rsc-red`, and `~/repos/rsc` if the clone in step 5 of the cutover ran, and reports that `~/repos/rsc-new` does not exist. If `~/repos/rsc` does not exist, run only the second `mv`. Afterwards Python prints Red's version, and `git log` shows the commit you noted in pre-flight step 4. The new bot's checkout waits in `~/repos/rsc-new` with its `.env`.

4. Start Red and enable it at boot again.

   ```sh
   sudo systemctl enable --now red2@rscbot2.service
   journalctl -u red2@rscbot2.service -f
   ```

   Wait for `Finished preparing caches.`, then press Ctrl+C to stop following the journal. Red has not changed since you stopped it, and it runs the commit you noted in pre-flight.

5. Check the listener.

   ```sh
   curl -s -o /dev/null -w '%{http_code}\n' -X POST localhost:8008/league_player_update
   ```

   It prints `501`, as in pre-flight.

6. Send Red's command list to Discord. In a staff channel, run this:

   ```
   !slash sync
   ```

   Red replies `Synced <n> commands.` `/dev` leaves Discord, and the list is the one `!slash list` showed in pre-flight. If the new bot synced less than a minute ago, Red's reply comes when Discord takes the sync.

7. If you noted cursor IDs in step 1, set Red's cursor in each server with `/rsc events cursor` and that ID.

8. Check that the other two Red instances still run.

   ```sh
   systemctl is-active red@RSCBot.service red@RSC6Mans.service
   ```

9. Tell staff the bot is back on the old version, and that check-ins, poll answers and setting changes made since the switch need to be made again.

10. Remove the `db_backup.sh` line from the crontab with `crontab -e`. It names `~/repos/rsc`, which holds Red's checkout again.

To try the cutover again later, start from [Back up everything](#back-up-everything). In step 4 of the cutover, also move the new bot's checkout back with `mv ~/repos/rsc-new ~/repos/rsc`, and in step 5 run `git pull --ff-only` in place of `git clone`. Skip step 7, because `.env` is still there, and skip the volume check in step 8. The import refuses the database, because it holds the first import and whatever the bot wrote. See [The importer refuses to write](#the-importer-refuses-to-write) for how to empty it first.

## After the rollback window

Do this once the first match night after the switch has passed without a rollback. After it, Red can no longer run this instance.

### Remove the cutover copies

The copies hold the bot token and every server's API keys. Move what you want to keep somewhere private first, such as `rscbot2-data.tar.gz`, the record of Red's last state.

```sh
ls -l ~/rsc-cutover
\rm -rf ~/rsc-cutover
```

The copy in the bucket, `gs://rsc-storage-bucket/rsc_bot_backup-before-cutover.tar.gz`, stays until you remove it.

### Keep the Red backup for the other two instances

`~/bin/bot_backup.sh` archives Red's whole data root, so it is also the backup of `RSCBot` and `RSC6Mans`. Keep its cron line while they run. It is a symlink into `~/repos/rsc/scripts`, which since the cutover is the new bot's checkout. The script is still there, marked Red only, so it may leave the repository. Replace the symlink with a copy now.

```sh
readlink ~/bin/bot_backup.sh
\cp --remove-destination ~/repos/rsc/scripts/bot_backup.sh ~/bin/bot_backup.sh
```

`readlink` prints the path into `~/repos/rsc` before the copy. If it prints nothing, the file is already a copy. After the copy `~/bin/bot_backup.sh` is a file of its own.

### Retire this Red instance

Only `rscbot2` is retired. `RSCBot` and `RSC6Mans` use the `red@` template and the same data root, and must keep running.

1. Check that the `red2@` template serves only `rscbot2`.

   ```sh
   systemctl list-units --all --no-pager 'red2@*'
   ls /etc/systemd/system/*.wants/ | grep 'red2@'
   ```

   Neither lists any instance other than `rscbot2`. `red2@rscbot2.service` shows as `inactive`, and the second command prints nothing, because the cutover disabled it.

2. Remove the unit's drop-in, and the template if nothing else uses it.

   ```sh
   sudo \rm -r /etc/systemd/system/red2@rscbot2.service.d
   sudo \rm /etc/systemd/system/red2@.service
   sudo systemctl daemon-reload
   ```

3. Archive the instance's data, then remove it and Red's old checkout. The data path is the `DATA_PATH` from step 3 of pre-flight. Step 5 of pre-flight showed that no other instance loads anything from the old checkout.

   ```sh
   (umask 077 && tar -C ~/.local/share/Red-DiscordBot/data -czf ~/backup/redv3_rscbot2_final.tar.gz rscbot2); echo "exit $?"
   \rm -rf ~/.local/share/Red-DiscordBot/data/rscbot2
   \rm -rf ~/repos/rsc-red
   ```

   Keep the archive wherever you keep secrets. It holds the bot token and every server's API keys.

4. Leave the `rscbot2` entry in `~/.config/Red-DiscordBot/config.json`. Red reads an entry only to start that instance. Never run `redbot-setup` on this host to remove it. It rewrites the registry that the other two instances depend on.

5. Check the other two instances.

   ```sh
   systemctl is-active red@RSCBot.service red@RSC6Mans.service
   ```

## Troubleshooting

### The bot prints one line that starts `Cannot start the bot.` and exits with code 2

A restart cannot fix any of these, so the unit stays stopped. `systemctl status rsc-bot.service` shows `status=2`, and `journalctl -u rsc-bot.service -n 20` has the line. Fix the cause, then run `sudo systemctl start rsc-bot.service`.

| The line says | Fix |
|---|---|
| `DISCORD_TOKEN, DATABASE_URL and OWNER_IDS are not set`, or names some of them | The bot did not find `.env`, or the values are empty. Check that `.env` is in the folder named by `WorkingDirectory=`, and check the names with `cut -d= -f1 .env` |
| `<NAME> is invalid` | Correct that value in `.env`. `OWNER_IDS` takes numbers separated by commas |
| `Discord rejected DISCORD_TOKEN` | The token in `.env` is not the bot's current token. If someone reset it in the developer portal, Red's copy is out of date too. Replace the `DISCORD_TOKEN=` line in `.env` with an editor. Do not type the token on a command line, where the shell history keeps it |
| `Discord refused the privileged intents` | Turn on the Presence, Server Members and Message Content intents on the application's **Bot** page in the developer portal |
| `The database schema is at` | The database lacks a migration. Run `env "$(grep '^DATABASE_URL=' .env)" .venv/bin/alembic upgrade head` from the checkout |
| `The log folder ... cannot be written` | Under the unit, systemd creates `/var/log/rsc-bot`. A start by hand writes to `logs/` in the checkout, which must belong to your user |

### The unit restarts every 5 seconds

The bot exits with code 1. Read the reason with `journalctl -u rsc-bot.service -n 50`. The most common cause is a database that does not accept connections. See [The database is down](#the-database-is-down).

### The importer reports keys it cannot account for

The report has `unaccounted` above 0, ends with `Some stored keys are unaccounted for. Nothing was written.`, and exits 1. Red stores a key the importer does not know. If this happens during the cutover, roll back. Red has not changed, and it starts as before once its checkout is moved back. Fix the importer on `master`, then try again.

### The importer refuses to write

The import ends with `The database already holds rows in <tables>. Nothing was written.` and exits 1. The database is not empty. During the cutover this means an earlier `--apply` ran. If it was the same final copy a minute ago, the data is already there, and you can go on to step 12.

If the database holds anything else, such as a rehearsal or a first attempt that was rolled back, empty it and import again. Do this only while the new bot is stopped, because it deletes everything in the database.

```sh
cd ~/repos/rsc
docker compose exec -T db dropdb -U rsc rsc
docker compose exec -T db createdb -U rsc rsc
env "$(grep '^DATABASE_URL=' .env)" .venv/bin/alembic upgrade head
env "$(grep '^DATABASE_URL=' .env)" .venv/bin/python scripts/import_red_settings.py ~/rsc-cutover/settings.json --apply
```

`--apply --force` also imports over the rows, but it keeps rows that the export does not have, such as LLM usage counted by the bot. Prefer an empty database.

### The sync seems to hang

The log says `Discord has not answered the command sync after 10 s.` Discord accepts one replacement of the command list a minute, and holds a second one back until the minute is up. The bot answers commands meanwhile. Wait for the `Synced` line. Do not restart with `--sync` again, which makes the wait longer.

`/dev sync` inside that minute shows a "Waiting for Discord" card that counts down and then becomes the result.

### `/dev` does not appear

- The first sync has not finished. Wait for the `Synced` line in the log.
- Your Discord client still shows the old list. Reload it with Ctrl+R.
- `/dev` is shown only to members with Administrator in that server.

### A member gets `Command not found.`

Their client still lists a command that the bot no longer has, such as `/intenttoplay`. It clears when the client reloads.

### Every command is answered twice

Red and the new bot both run on the token. Stop one at once.

```sh
systemctl is-active red2@rscbot2.service rsc-bot.service
pgrep -af 'redbot|python -m rsc'
```

### `Unable to bind web app to localhost:8008`

Another process holds the port, most likely Red. `ss -ltnp 'sport = :8008'` names it. The bot keeps running without the webhooks. Stop the other process, then restart the bot.

### `/dev update` refuses

Every refusal leaves the bot running on its current commit. The [table in Operations](operations.md#replies-that-mean-nothing-was-changed) lists each reply and its fix. The two that a new host is most likely to show:

- `Not updated. The checkout has changes that are not committed`. A file in the checkout was edited, or a file git does not ignore was left there. The unit file is the usual one. Edit the copy in `/etc/systemd/system`, never `deploy/rsc-bot.service`. Run `git status` in the checkout, and remove or restore what it lists.
- ``Not updated. `uv` is not on the bot's `PATH` ``. `uv` is in a folder the unit leaves out. Install it to `~/.local/bin`, or link it there.

### A rollback after `/dev update` did not finish

The journal repeats a line that starts `rsc update guard: The update to <new>` and says the update is not rolled back yet or cannot be rolled back. The line gives the reason, such as the output of `git reset --hard` or `uv sync --locked`, or a program missing from `PATH`. The bot stays down on purpose, so it never runs old code with the new build's dependencies. systemd starts it every 5 seconds, and each start tries the rollback again.

1. Stop the retries.

   ```sh
   sudo systemctl stop rsc-bot.service
   journalctl -u rsc-bot.service -n 50 --no-pager | grep 'rsc update guard'
   ```

2. Fix what the output names. Typical causes are a full disk (`df -h ~`), no network to PyPI or GitHub, or a file in the checkout that git cannot overwrite.

3. Run the two steps of the rollback yourself, to see them pass. The old commit is `old_sha` in the update record. Run these from the checkout the unit names.

   ```sh
   grep old_sha /var/lib/rsc-bot/pending_update.json
   git reset --hard <old_sha>
   UV_NO_DEV=1 uv sync --locked
   ```

4. Start the unit. The guard finds the checkout at the old commit, finishes the rollback, and exits. systemd then starts the old build, which posts the rollback report in the channel where `/dev update` ran.

   ```sh
   sudo systemctl start rsc-bot.service
   ```

Do not delete `pending_update.json` to make the bot start. Without it, nothing finishes the rollback, and the bot may start on code that does not match its environment. [Operations](operations.md#when-the-new-build-does-not-start) describes the guard.

### The database is down

`/healthz` prints a `503` that names `database`, or the bot exits at start because it cannot connect. With the database down, settings still read from memory, but lobbies, polls and check-ins fail.

```sh
cd ~/repos/rsc
docker compose ps db
docker compose logs --tail 50 db
docker compose up -d db
```

The running bot reconnects by itself when the database is back. A bot that exited at start is started again by systemd 5 seconds later.

A full disk stops PostgreSQL from writing. Check with `df -h ~ /var/lib/docker`.
