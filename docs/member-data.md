# Member data

What the bot stores about Discord members, where it is kept, and for how long. This replaces the statement in Red's `info.json`, which said the bot stored no data about users. That was not true, and the file left with Red.

The bot keeps its data in one PostgreSQL database on the production host, in the log files on the same host, and in Sentry error reports. Data the bot reads from the RSC API, such as a player's name, MMR, team and tier, stays in memory and is read again after a restart, except where a table below copies it.

## In the database

Each row belongs to one server. The tables are defined in [rsc/db/tables.py](../rsc/db/tables.py).

| Table | What it holds about members | When it is removed |
|---|---|---|
| `llm_usage` | Per member and day, how many questions the member asked the rules assistant and how many tokens the answers used. Member `0` is the server's total | After 90 days, by the daily retire-audit loop |
| `fa_checkins` | The member ID of each free agent checked in for a match night, with the tier, the time and whether the entry is shown | When the member checks out, when staff clear the board, or at the first daily check after midnight in the server's time zone |
| `devleague_role_users` | The member IDs the bot gave the Dev League interest role, with the time. The bot gives the role once per member | Never by the bot |
| `permfa_polls` | The member IDs of who started and who closed each PermFA poll | When a new poll for the same tier starts |
| `permfa_recipients` | For each member a poll was sent to, the member ID, name and MMR, whether the DM was delivered, the answer, and when they answered | With its poll |
| `permfa_dm_messages` | The DM channel and message IDs of the poll's DMs, so the bot can delete them later | When the bot has deleted those DMs, or with its poll |
| `substitutes` | The member IDs of the GM, the player subbed in and the player subbed out, with the franchise, team, tier and time | When the substitution expires |
| `lobbies` | The member ID of whoever started the lobby, and the lobby card, which has the players' names, the lobby name and the lobby password | When the lobby is torn down |
| `lobby_dms` | The DM channel and message IDs of each lobby's DMs | With its lobby |
| `dm_runs` | The member ID of the staff member who started the last Intent to Play or activity check DM run, with the season and the time | When the next run of the same kind replaces it |

`guild_settings` holds each server's settings, which are channel and role IDs, API keys, and texts that staff wrote, such as the welcome message. `announced_trades` holds RSC transaction IDs, and `event_cursors` holds the position in the league events feed. None of the three holds member data.

The questions members ask the rules assistant are not stored in the database.

## In the log files

The log files are in `/var/log/rsc-bot` on the production host. Only the bot's user can read them. See [Operations: logs](operations.md#logs).

- `rsc.log` and its older parts, up to 55 MB in all. Lines can name members and servers.
- `llm-debug.log` and its older parts, up to 60 MB in all. The bot writes this file only in debug mode, which the operator turns on at startup (`--debug` or `LOG_LEVEL=DEBUG`) to diagnose a problem. It then holds each full request to OpenAI, with the member's question, the tool calls and their results. Without debug mode the bot does not create the file and logs no full request anywhere. Parts from an earlier debug start stay on disk until the operator deletes them.

The same records as `rsc.log` also go to the systemd journal, which keeps them as long as the host's journal settings say.

## In Sentry

When `SENTRY_DSN` is set, each error the bot logs is sent to Sentry with its traceback, the values of local variables in the stack, and the log lines at INFO and above that came before it. Those can name members. API keys are removed from the variables before an event leaves the host, and the SDK's collection of personal data is off. The DEBUG records that hold the full LLM requests never reach Sentry, in debug mode or out of it. The code is in [rsc/sentry.py](../rsc/sentry.py).

## In backups

`scripts/db_backup.sh` dumps the whole database every day to `~/backup/rsc_bot_db.dump` on the host and to one object in the `rsc-storage-bucket` Google Cloud Storage bucket. Each run replaces the latest dump in both places. The host also keeps one dated copy for each of the last 7 days. See [Deployment: back up and restore](deployment.md#back-up-and-restore).

## Asking for data to be removed

Members have no command to see or remove their data. Red's `!mydata` commands left with Red. A member who asks for their data to be removed asks league staff, and the bot owner deletes the rows on the host.
