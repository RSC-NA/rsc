# Operations

Running the bot day to day: where to look when something breaks, and how to fix the common cases.

## Logs

The bot writes every record to stdout and to rotating files in `LOG_DIR` (default `logs/` in the folder the bot starts in):

```
logs/
    rsc.log            current log
    rsc.log.1 … .10    older parts, newest first. Each part is up to 5 MB
    llm-debug.log      everything the rules assistant logs, DEBUG included
    llm-debug.log.1 … .5   older parts. Each part is up to 10 MB
```

`rsc.log` keeps up to 55 MB, several times what the Red deployment kept (1 MB in each of 9 parts, about a month). Both files are created readable only by the user the bot runs as, because they hold member messages. A restart does not start a new file.

Every line from the bot comes from a logger named `rsc.<module>` and starts with `[Guild Name]` when a guild is involved, so `grep '\[RSC 3v3\]'` or `grep rsc.transactions` narrows things quickly. Under Red these loggers were named `red.rsc.<module>`, so saved searches need the prefix dropped.

`LOG_LEVEL` sets the level at startup (default `INFO`). Change it at runtime with `/rsc loglevel <level>` (bot owner only). It sets both `rsc` and `ballchasing`, and resets on restart. `/logs tail` shows the end of `rsc.log` in Discord, and `/logs traceback` shows recent errors.

The [LLM assistant](modules/llm.md) always logs at DEBUG to `llm-debug.log`, whatever the level elsewhere. That file has each full OpenAI request, including the member's question, tool call arguments and tool results. It is the fastest way to see why an answer went wrong (grep `Original Question`, `'arguments':`, or `rsc.llm.usage`). Those DEBUG records never reach stdout, `rsc.log` or Sentry, so the file is the one place that holds them. Treat it as sensitive and keep it on the host.

## Health checks

| Check | How |
|---|---|
| Is the cog loaded? | Run `/whatami`. If the cog failed to load, the log has `The RSC cog failed to load` and only `/dev` answers |
| Is a guild configured? | `/rsc settings` in that guild: API key, URL, league, ModMail bot, time zone |
| Did startup finish? | Log line `Finished preparing caches.` after each load or reconnect |
| Did a guild fail setup? | Log lines `Setup Error`, `Unhandled error preparing guild`, or `has no league configured`, prefixed with the guild name |
| Is the webhook server up? | `curl -s -o /dev/null -w '%{http_code}\n' -X POST localhost:8008/league_player_update` on the host should print `501`. Use `WEB_HOST` and `WEB_PORT` if they are set |
| Is the events feed flowing? | See the [events](modules/events.md) page for its status command |

## Common problems

### Slash commands are missing or out of date

The commands weren't synced after a change. Run `/dev sync` (bot owner only), which replies with the commands Discord now lists. If `/dev` itself is missing, start the bot once with `python -m rsc --sync`. A command that still doesn't appear may be one the bot keeps out of Discord on purpose, listed in `UNPUBLISHED_COMMANDS` in [rsc/tree.py](../rsc/tree.py). Members only see commands their permissions allow; server admins can also hide commands per role in Discord's Server Settings > Integrations.

A member who runs a command Discord still lists but the bot no longer has is told "Command not found." Sync to clear it.

### Every command in one server says the API isn't configured

That guild has no API URL, key or league. Run `/rsc settings` there, then set whatever is missing with `/rsc url`, `/rsc key`, `/rsc league` (bot owner only). Setting the key or URL rebuilds the API client immediately; the league caches fill on the next restart or reconnect.

### Startup logs `401` / `403` from the RSC API

The guild's API key is wrong, expired or lacks permission for that league. Get a new key from the website admins and set it with `/rsc key`.

### Startup logs `502` / `504` / timeouts

The RSC API was down or slow while the bot started, so that guild's caches are empty and autocomplete returns nothing. Once the API is back, restart the bot to rebuild them. API calls themselves retry server errors a few times before failing.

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

## Routine tasks

| Task | How |
|---|---|
| Deploy a change | [Deployment: updating](deployment.md#updating) |
| Back up | [scripts/bot_backup.sh](../scripts/bot_backup.sh), see [Deployment: backups](deployment.md#backups) |
| Update the rulebook the assistant uses | [llm: rulebooks](modules/llm.md) |
| Add a new RSC server | Invite the bot, then configure it as in [Configuration](configuration.md) |
| Start of season | See the [staff guide](staff-guide.md#season-calendar) |
| Check data consistency | The validation scripts in [Scripts](scripts.md) |

## Getting the bot's attention in an emergency

- Stop the service. SIGTERM closes the bot cleanly. The task loops, the webhook listener and the DM queue stop, and then the database pool closes. There is no command that unloads the features and leaves the bot online.
