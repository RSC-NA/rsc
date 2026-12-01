# Configuration

Everything the bot needs set up, in one place. The process reads a handful of values from its environment at startup, listed under [Process settings](#process-settings). Everything else is **per server** (guild). Those settings are stored in PostgreSQL as one settings document per feature, and each server's secrets are set with commands. The bot's own bookkeeping is in PostgreSQL tables. Both survive restarts and updates.

Each table lists the settings an admin sets. Keys the bot writes for its own bookkeeping (cursors, usage counters, open lobbies) are listed at the end. The module pages have the full detail.

## Process settings

The bot reads these once at startup, from the environment or from a git-ignored `.env` file in the folder it starts in. The environment wins when both set a value. [.env.example](../.env.example) is a template. They are parsed by `BotSettings` in [rsc/config.py](../rsc/config.py).

| Variable | Required | Default | What |
|---|---|---|---|
| `DISCORD_TOKEN` | Yes | | The bot token |
| `DATABASE_URL` | Yes | | PostgreSQL URL, such as `postgresql://rsc:<password>@127.0.0.1:5432/rsc` |
| `OWNER_IDS` | Yes | | Discord user IDs of the bot owners, separated by commas or spaces. Only these users pass the bot owner checks. Members of the application's team are not owners unless listed |
| `LOG_DIR` | No | `logs` | Folder for the log files, created if missing. The production unit sets it to `/var/log/rsc-bot`. See [Operations: logs](operations.md#logs) |
| `LOG_LEVEL` | No | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`. A start with `python -m rsc --debug` uses `DEBUG` whatever this says. A start at `DEBUG` is debug mode, which also writes the full LLM requests, members' questions included, to `llm-debug.log`. See [Operations: debug mode](operations.md#debug-mode-and-the-llm-payloads) |
| `STATE_DIRECTORY` | No | `state` | Folder for the bot's small state files, created if missing. See [State directory](#state-directory) |
| `WEB_HOST` | No | `localhost` | Address the webhook listener binds. Leave it at `localhost` on a host, because the webhook routes do not authenticate their caller. See [Deployment: network](deployment.md#network) |
| `WEB_PORT` | No | `8008` | Port the webhook listener binds. For the bot in a container, the value in `.env` sets the port published on the host's loopback, and the listener inside the container stays on 8008 |
| `SENTRY_DSN` | No | | Turns on error reporting. See [External services: Sentry](external-services.md#sentry) |
| `SENTRY_ENVIRONMENT` | No | `production` | Environment name on Sentry events |
| `SENTRY_RELEASE` | No | | Release name on Sentry events |

`.env` holds the bot token, so keep it readable only by the bot's user (`chmod 600 .env`). Docker Compose reads the same file for `POSTGRES_PASSWORD` and `POSTGRES_PORT`, which the bot itself ignores. When the environment and `.env` both set a variable, the environment wins, so a value the systemd unit sets, such as `LOG_DIR`, cannot be changed from `.env`.

A missing or invalid value stops startup with one line that names the variable, and exit code 2. An empty value counts as missing. The token and the database URL are never written to a log.

A token that Discord rejects stops the bot the same way, with one line that says `DISCORD_TOKEN` was rejected and exit code 2. So does a privileged intent that is not switched on. The line names the Presence, Server Members and Message Content intents, which are turned on for the application in the Discord developer portal. A restart fixes none of these, so a service manager should not retry exit code 2.

The bot also exits with code 2 when the database lacks a migration that the code has. The line says to run `alembic upgrade head`. See [Operations](operations.md#the-bot-stops-and-says-to-run-alembic-upgrade-head).

### State directory

`STATE_DIRECTORY` names the folder where the bot keeps two small files between restarts.

| File | What |
|---|---|
| `pending_update.json` | The update that `/dev update` is applying or that the bot is restarting into. It is deleted once the report is posted. See [Operations: updating](operations.md#updating-with-dev-update) |
| `synced_commands.sha256` | A hash of the command list last sent to Discord, written by every successful sync. The update report compares it with the loaded commands |

Both are written to a temporary file and then renamed, so a crash never leaves half a file. Both are readable only by the user the bot runs as, and so is the folder when the bot creates it.

A systemd unit with `StateDirectory=` creates the folder and sets `STATE_DIRECTORY` itself, so production needs no line for it. The production unit's folder is `/var/lib/rsc-bot`. When systemd lists several folders, the bot uses the first. Without the variable the folder is `state/` in the folder the bot starts in, which git ignores.

This one variable is read before the rest of the settings, by code that uses only the standard library ([rsc/bootguard.py](../rsc/bootguard.py)). In `.env` write it as a plain `STATE_DIRECTORY=/path` line.

## 1. Connect the server to the RSC API

Only the bot owner can run these. Without them, nothing league-related works in that server.

| Setting | Key | Command |
|---|---|---|
| API URL, e.g. `https://www.rscna.com/api/v1` | `ApiUrl` | `/rsc url` |
| API key | `ApiKey` | `/rsc key` |
| Both at once, in a form | | `/rsc setup` |
| Which RSC league this server is | `League` | `/rsc league` (pick from a list) |
| Server time zone, used for match days, DM schedules and daily caps | `TimeZone` (default `UTC`) | `/rsc timezone` |
| ModMail bot players are pointed to | `ModmailBot` (default is RSC's ModMail bot) | `/rsc modmailbot` |

Check them with `/rsc settings`. Changing the URL or key rebuilds the API connection immediately; tier, franchise and team caches fill on the next reload.

## 2. Discord roles and channels the bot expects

Several features find roles by their exact name. Create these before turning features on:

| Role | Used by |
|---|---|
| `League` | Everyone in the league; lobby voice access; transactions |
| `General Manager`, `Assistant GM`, `Captain` | Transactions, sync |
| `Free Agent`, `PermFA`, `PermFA in Waiting`, `Draft Eligible`, `Spectator` | Sign-up, transactions, sync |
| `Former Player`, `Former GM`, `Former Staff`, `Former Admin` | Retirements, sync |
| `Subbed Out`, `IR` | Subs and injured reserve |
| `Admin` | Combines `start`; the ceiling for the bot's role commands |
| `Muted` | Optional, Combines lobby channels |
| `Dev League Interest` | Dev League opt-in |
| One per tier, named exactly like the tier, plus `<Tier>FA` | Tiers, transactions, `/tiers` |
| One per franchise | Created by `/admin sync franchiseroles` |

Transaction commands check that the roles a move changes exist before they call the API, and refuse with the missing names if not, so a missing role never leaves a move half done. The names are constants in [rsc/const.py](../rsc/const.py). `/admin sync requiredroles` creates most of them; it does not create `Draft Eligible`, `Former GM`, `Admin`, `Dev League Interest`, or the tier roles (use `/admin sync tiers` for those).

Each franchise also needs a `<franchise-name>-transactions` channel (lowercase, dashes); `/admin sync transactionchannels` creates them.

## 3. Feature settings

### Welcome — [welcome](modules/welcome.md)

| Key | Default | Command |
|---|---|---|
| `WelcomeChannel` | none | `/welcome channel` |
| `WelcomeMsg` | none | `/welcome message` (`{member.mention}` is replaced) |
| `WelcomeRoles` | `[]` | `/welcome roles`, up to 4. Also re-added by cuts and syncs as the default roles |
| `WelcomeStatus` | `True` | `/welcome toggle`. Turns the message on or off; new members get the roles either way |

### Transactions — [transactions](modules/transactions.md)

| Key | Default | Command |
|---|---|---|
| `TransChannel` | none | `/transactions transactionchannel` |
| `TransLogChannel` | none | `/transactions logchannel` |
| `TransRole` | none | `/transactions role`. Committee log posts are skipped if unset |
| `TransNotifications` | `False` | `/transactions notifications` |
| `TransGMNotifications` | `False` | `/transactions gmnotifications` |
| `TransDMs` | `False` | `/transactions toggledm` |
| `CutMessage` | none | `/transactions cutmsg` |
| `TradeAnnouncements` | `True` | `/transactions tools tradeannouncements` |
| `TradeRoleUpdates` | `True` | `/transactions tools traderoleupdates` |

### Admin — [admin](modules/admin.md)

| Key | Default | Command |
|---|---|---|
| `Dates` | none | `/admin dates` (shown by `/dates`, read by the rules assistant) |
| `AgmMessage` | none | `/admin agm message` |
| `IntentChannel`, `IntentMissingRole`, `IntentMissingMsg` | none | `/admin intents missingchannel`, `missingrole`, `missingmsg` |
| `ActivityCheckMissingRole` | none | `/admin inactivecheck role` |
| `RetireAuditEnabled` | `True` | `/admin retire audit` |

### Match reporting (ballchasing) — [ballchasing](modules/ballchasing.md)

| Key | Default | Command |
|---|---|---|
| `AuthToken` | none | `/ballchasing key`. Checked with ballchasing before saving, and takes effect immediately |
| `TopLevelGroup` | none | `/ballchasing toplevelgroup` |
| `ReportCategory` | none | `/ballchasing category` (holds the `<tier>-score-reporting` channels) |
| `LogChannel` | none | `/ballchasing log` |
| `ManagerRole` | none | `/ballchasing manager` |

### Events feed — [events](modules/events.md)

Setup commands are bot owner only.

| Key | Default | Command |
|---|---|---|
| `EventChannel` | none | `/rsc events channel` |
| `EventsEnabled` | `False` | `/rsc events toggle` |
| `EventInterval` | `60` s (30–3600) | `/rsc events interval` |
| `IncludePrivate` | `False` | `/rsc events private` |
| `IncludeGlobal` | `True` | `/rsc events global` |
| `CategoryFilter`, `ActionFilter`, `SeverityFilter` | `[]` | `/rsc events filter` |

### Rules assistant (LLM) — [llm](modules/llm.md)

| Key | Default | Command |
|---|---|---|
| `OpenAIKey` | none | `/llm apikey` |
| `OpenAIOrg` | none | `/llm organization` (needed for `/llm summarize`) |
| `LLMActive` | `False` | `/llm toggle` |
| `LLMUserCooldown` | `20` s | `/llm cooldown` |
| `LLMUserDailyCap`, `LLMGuildDailyCap` | `15`, `400` | `/llm dailycap` |
| `LLMBlacklist` | none | `/llm blacklist add`, `rm` (channels the assistant ignores) |
| `LLMPublicAsk` | `True` | No command |

Models and token limits are code constants in [rsc/llm/config.py](../rsc/llm/config.py).

### Combines — [combines](modules/combines.md)

| Key | Default | Command |
|---|---|---|
| `CombinesCategory` | none | `/combinemanager category`. `stop` keeps it. If the category is deleted, `start` and `settings` say so |
| `CombinesApi` | none | `/combinemanager api`, e.g. `https://devleague.rscna.com/c-api/` |
| `Active` | `False` | `/combinemanager start`, `stop` |

### Dev League — [devleague](modules/devleague.md)

| Key | Default | Command |
|---|---|---|
| `DevLeagueCategory` | none | `/devleaguemanager category` |
| `DevLeagueAnnounceChannel` | none | `/devleaguemanager announcements`. Without it there are no lobby cards or DMs |
| `Active` | `False` | `/devleaguemanager enable`, `disable` |

The Dev League API URL is fixed in code (`https://devleague.rscna.com`).

### Tickets — [moderator](modules/moderator.md)

| Key | Default | Command |
|---|---|---|
| `PrimaryCategory` | none | `/thread category` |
| `ManagementRole` | none | `/thread role` |
| `Groups` | `{}` | `/thread groups add`, `rm` (name → category and role) |

### Numbers — [numbers](modules/numbers.md)

| Key | Default | Command |
|---|---|---|
| `NumbersRole` | none | `/numbers role` |

### Modules with no settings

[franchises](modules/franchises.md), [freeagents](modules/freeagents.md), [teams](modules/teams.md), [tiers](modules/tiers.md), [members](modules/members.md), [trackers](modules/trackers.md), [matches](modules/matches.md), [stats](modules/stats.md), [seasons](modules/seasons.md), [leagues](modules/leagues.md), [extras](modules/extras.md), [developer](modules/developer.md), [utils](modules/utils.md) and [lobbies](modules/lobbies.md) store nothing an admin sets. They depend on the API connection, the roles above, and the time zone.

## 4. State the bot keeps for itself

Don't edit these by hand; they're listed so you know what a backup contains.

| Stored in | Red key it replaces | What |
|---|---|---|
| `dm_runs` table | `Admin.IntentDmLast*`, `Admin.ActivityCheckDmLast*` | Last mass-DM run of each kind. A second admin confirming at the same moment is told who just queued them |
| `admin` settings document, `activity_check_msg_id` | `Admin.ActivityCheckMsgId` | The running activity check |
| `permfa_polls`, `permfa_recipients`, `permfa_dm_messages` tables | `PermFAPoll` (guild, tier), one record per tier | Open and past PermFA polls, their recipients and the DM message IDs still to clean up |
| `substitutes`, `announced_trades` tables | `Transactions.Substitutes`, `Transactions.AnnouncedTrades` | Active sub contracts; trades already announced |
| `fa_checkins` table | `FreeAgents.CheckIns` | Match-night availability board |
| `event_cursors` table | `Events.ConfirmedId`, `ConfirmedCreatedAt`, `SeenIds`, `TotalProcessed` | The poller's cursor. `/rsc events cursor` moves it |
| `lobbies`, `lobby_dms` tables | `Combines.LobbyMessages`, `DevLeague.LobbyMessages` | Open lobbies' cards and DM message IDs |
| `devleague_role_users` table | `DevLeague.DevLeagueRoleUsers` | Members the bot recorded for the Dev League interest role |
| `llm_usage` table, one row per (guild, member, day) | `LLMUsage.day`, `count`, `tokens` | Daily question and token counts per member; member `0` is the server total |

## Development and test settings

Tests and scripts read their own variables from the same `.env` file. See [Development: .env](development.md#env).
