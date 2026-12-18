# Architecture

How the bot is put together. One discord.py bot, `RSCBot`, loads one cog that is composed from feature mixins and talks to the RSC website API.

```
                 Discord gateway / interactions
                              │
                ┌─────────────▼──────────────┐
                │   RSCBot (discord.py 2.7)   │  owners, Store, command tree, logging, /dev
                │  ┌───────────────────────┐  │
                │  │   RSC cog (core.py)   │  │  ~35 mixins in one class
                │  │                       │  │
 website ──────►│  │  aiohttp :8008 ───────┼──┼── combines / devleague lobby webhooks
 (POST)         │  │  task loops ──────────┼──┼── nightly syncs, FA/sub expiry, event poller
                │  │  DMHelper queue ──────┼──┼── every DM the bot sends
                │  └──────────┬────────────┘  │
                └─────────────┼───────────────┘
                              │ rscapi (one ApiClient per guild)
          ┌───────────────────┼────────────────────┐
          ▼                   ▼                    ▼
   RSC website API          OpenAI           Combines / Dev League
   (per-guild URL+key,  (rules assistant)    lobby API (per guild)
    replays too)
```

## The bot

`python -m rsc` runs [rsc/\_\_main\_\_.py](../rsc/__main__.py), the entry point. It imports only the standard library and [rsc/bootguard.py](../rsc/bootguard.py), and runs the update guard first. The guard counts the start against an update in progress and puts the last build back when the new one is given up on. See [Operations: updating](operations.md#updating-with-dev-update). Only then does the entry point import [rsc/launch.py](../rsc/launch.py), which reads the process settings (`BotSettings` in [rsc/config.py](../rsc/config.py)), configures logging ([rsc/logsetup.py](../rsc/logsetup.py)), turns Sentry on if a DSN is set ([rsc/sentry.py](../rsc/sentry.py)), installs uvloop, and runs `RSCBot` until SIGTERM or SIGINT.

`RSCBot` in [rsc/bot.py](../rsc/bot.py) is a `commands.AutoShardedBot`. It decides the things every feature relies on:

- **Mentions.** The bot-wide `AllowedMentions(everyone=False, roles=False)`. A send that passes its own `AllowedMentions` is merged with it, so a message that only allows user mentions still cannot ping `@everyone` or a role. A send that needs role pings says `roles=True` itself.
- **Intents.** The defaults plus the privileged `members`, `presences` and `message_content`. `/userinfo` and `/serverinfo` read presences and voice states.
- **Owners.** `is_owner()` answers from `OWNER_IDS` alone. Discord is never asked, so members of the application's team are not owners.
- **No prefix commands.** `on_message` does nothing, so no message is parsed as a command. Cog listeners still receive every message, which is how the rules assistant answers mentions.
- **The store.** The bot builds the `Store`, connects it before any command loads, and closes it after the cog has unloaded.
- **The command tree.** `RSCTree` in [rsc/tree.py](../rsc/tree.py) admits only the commands in `SYNCED_COMMANDS`, ignores interactions from bots, and replies to failed commands (below).

The bot loads two extensions. [rsc/dev.py](../rsc/dev.py) holds the owner's `/dev` commands and loads first. [rsc/cog.py](../rsc/cog.py) adds the `RSC` cog. If the cog fails to load, the error is logged and the bot stays up with only `/dev`, so the owner can still act from Discord. The exception is the first start after `/dev update`. The cog loaded before the update, so the bot rolls the update back and exits, and the service manager starts the old build. If the database cannot be reached, startup stops.

### Slash command sync

The bot never registers commands with Discord on a normal start. `python -m rsc --sync` does it once at startup, in the background so the bot connects without waiting for Discord, and `/dev sync` (bot owner only) does it from Discord and replies with the commands added and removed. Both send exactly `SYNCED_COMMANDS`. The names in `UNPUBLISHED_COMMANDS` are defined in the cog but never enter the tree, so they cannot be synced or run. A top-level command in neither set fails `tests/test_command_sync.py`.

A sync replaces Discord's whole command list. So `RSCBot.sync_commands()` refuses to run while any command in `SYNCED_COMMANDS` is not loaded, which is the case when the cog failed to load. Without that, a sync from a half-started bot would delete every command but `/dev` for every member.

### Command errors

`reply_to_error()` in [rsc/tree.py](../rsc/tree.py) handles every error a slash command raises. It checks the error types in this order:

| Error | Reply |
|---|---|
| `CommandNotFound` | "Command not found." |
| `CommandInvokeError` (the command crashed) | ``Error in command 'name'.`` Bot owners also see "Check your console or logs for details." |
| `TransformerError` | The error text, such as "Failed to convert x to Member" |
| `BotMissingPermissions` | `I require the "Manage Roles" permission to execute that command.` |
| `NoPrivateMessage` | "That command is not available in DMs." |
| `CommandOnCooldown` | "This command is on cooldown. Try again" with a relative time. The reply deletes itself when the cooldown ends |
| Any other `CheckFailure`, including `MissingPermissions` | "You are not permitted to use this command." |
| Anything else | No reply |

The reply is an ephemeral response if the command has not answered yet, an ephemeral followup if it has, and a plain channel message once the interaction token has expired. A crash, a transformer that raised, and an unknown error are logged at ERROR with the traceback. Sentry and `/logs traceback` read those records, so an error handler that does not log them hides the error from both.

## The cog

Every feature lives in one cog, `RSC`, defined in [rsc/core.py](../rsc/core.py) and added to the bot by `setup()` in [rsc/cog.py](../rsc/cog.py). The extension is a separate small module because discord.py runs an extension's module a second time when it loads it, and running `rsc/core.py` twice would register every subcommand twice.

`RSC` has no feature code of its own beyond settings and `/help`. It inherits from about 35 mixins, one or more per feature package (`AdminSyncMixIn`, `TransactionMixIn`, `CombineMixIn`, …), plus `commands.Cog`. Because discord.py's `CogMeta` and `ABCMeta` are different metaclasses, the class uses `CompositeMetaClass` from [rsc/abc.py](../rsc/abc.py), which combines them.

`CogMeta` walks the full MRO, so slash commands and listeners declared on any mixin are registered on the cog. Groups that other mixins need to nest under live on small holder mixins rather than on `RSC` itself, to avoid circular imports: `/rsc` is on `RSCSettingsMixIn` ([rsc/settings.py](../rsc/settings.py)), and `/admin` and `/sync` are on their admin mixins. A mixin adds a sub-group with `parent=RSCSettingsMixIn.rsc_settings`.

### `RSCMixIn`: the shared contract

[rsc/abc.py](../rsc/abc.py) defines `RSCMixIn`, the abstract base every mixin inherits. It declares:

- The shared state attributes (`bot`, `store`, caches, `_dm_helper`, the two lobby runners). API access is not among them. It belongs to the bot, as `self.bot.api` (below).
- An abstract method for every function one mixin calls on another, for example `franchises()`, `league_player()`, `current_season()`, `_get_combines_category()`. The concrete implementation lives in the owning mixin.

When mixin A needs something from mixin B, add an abstract declaration to `RSCMixIn` and call it on `self`. Don't import B from A.

## Lifecycle

```
RSCBot.__init__        build the Store and, over its settings, the API service
   │
RSCBot.setup_hook()    connect the Store (fills the settings cache), load rsc.dev,
   │                   then rsc.cog. With --sync, start the command sync in the background
RSC.__init__           take the bot's Store, start DMHelper, build lobby runners
   │
cog_load()             subscribe the ballchasing rebuild to settings changes
   │
   ├──────────┐
on_ready() ───┴─► setup()   (serialised by _setup_lock; runs on load AND every on_ready/reconnect)
                    ├─ start_webapp()               bind WEB_HOST:WEB_PORT once
                    ├─ add_dynamic_items(...)       persistent buttons
                    └─ _prepare_caches()            fill every cache, and return what loaded and what failed
                         ├─ prepare_application_emojis() upload the "live" emoji if missing
                         ├─ load_rulebooks(force=True)   parse rule Markdown for the LLM
                         └─ for every guild, concurrently: _setup_guild()
                              ├─ bot.api.has_api()      without a url and key, skip every API cache
                              ├─ bot.api.has_league()   without a league, skip the league caches
                              └─ all at once: PermFA timers, ballchasing, tiers,
                                              franchises, teams, seasons, activity check
refresh_caches()       /dev refreshcache, under the same _setup_lock: read the settings again,
                       run _prepare_caches(), then empty the lazily filled caches of each
                       server that refreshed
cog_unload()           cancel loops and timers, remove dynamic items, drop DM queue,
                       close ballchasing sessions, stop the web server
RSCBot.close()         unload the extensions (which runs cog_unload), close the
                       gateway, close the API clients, then close the Store
```

Things worth knowing:

- `setup()` is **idempotent** and runs more than once: on cog load, and again on every `on_ready`, which fires after gateway reconnects. Everything it does must tolerate a second run. `start_webapp()` returns early if the server is already up. `setup()` never touches the API clients, so a reconnect cannot close one under a request that is still in flight.
- Guilds are prepared concurrently with `asyncio.gather(..., return_exceptions=True)`, so one broken guild (bad key, API down) doesn't leave the others without caches. Failures are logged with the guild name.
- Inside a guild every step runs to its end, so one read that fails doesn't stop the caches beside it from loading. A cache whose read failed keeps what it held. `_setup_guild()` returns a `GuildRefresh` ([rsc/bot.py](../rsc/bot.py)) with a count for each league cache that loaded and the error for each step that failed.
- A guild with no API URL/key skips every API-backed cache. A guild with an API but no league skips the league caches and logs a warning.
- `cog_unload()` **must** cancel every `tasks.loop`. `tasks.Loop` gives each cog instance its own copy, so a cog loaded a second time would otherwise start a second poller. If you add a loop, add its `.cancel()` there.
- The DM queue is discarded on unload, not drained, so shutdown never blocks behind a large batch of DMs.
- SIGTERM and SIGINT both end in `RSCBot.close()`. Without those handlers a `systemctl stop` would kill the process before `cog_unload()` ran.

## Configuration storage

Settings live in PostgreSQL, one document per (guild, feature) in [rsc/db/settings/docs.py](../rsc/db/settings/docs.py). `self.store` (`rsc.db.Store`) holds them: `self.store.settings.get(Doc, guild.id)` is a memory read, and `self.store.settings.update(...)` writes through to the database. The bot owns the store and the cog holds a reference to it, so the bot will not start without `DATABASE_URL`.

Runtime state (check-ins, substitutes, the Dev League role grants, the last mass-DM runs, PermFA polls, LLM usage counters, announced trades, the events cursor and open lobbies) lives in ordinary tables, each behind a repository on the store (`self.store.checkins`, `self.store.permfa_polls`, `self.store.lobby_book(...)` and so on, in [rsc/db/state/](../rsc/db/state/)). Each repository method is one short transaction, so no caller holds one across a Discord call. [Configuration](configuration.md) lists every setting and table.

The bot ran as a Red-DiscordBot cog until the migration in [plans/red-migration/](plans/red-migration/plan.md). Production's Red data is imported once at cutover with `scripts/import_red_settings.py`, which reads it against `scripts/red_schema.py`, a frozen copy of the keys the cog used to register.

## Talking to the RSC API

The RSC website exposes a REST API, and [rsc-api-client](https://github.com/RSC-NA/rsc-api-client) (`rscapi`) is the client generated from its schema.

- The bot owns one `ApiService` ([rsc/api.py](../rsc/api.py)) as `bot.api`. A mixin reaches it as `self.bot.api`. Code outside the cog needs only the bot to call the API.
- Each guild has its own API URL and key, set with `/rsc url` and `/rsc key` and cleared with `/rsc disconnect`, and a league ID, set with `/rsc league`. The service keeps no copy of them. It reads `GuildSettings` from the in-memory settings on every call, so a change applies to the next call and no API call queries the database.
- `has_api(guild.id)` and `has_league(guild.id)` say whether a guild is configured. `league_id(guild.id)` is the ID passed to almost every list call, and `find_league_id(guild.id)` is the same ID or `None`. `base_url(guild.id)` is the API URL that the website links are built from.
- `async with self.bot.api.client(guild.id) as client:` hands out one **long-lived** `ApiClient` per guild and deliberately doesn't close it, so calls reuse the HTTP session instead of paying a TLS handshake each time. The client has an exponential retry policy (`API_RETRIES` attempts, retrying server errors and stale-socket errors; `POST` is never retried, so a transaction can't be applied twice). It is replaced, and the old one closed, only when the guild's URL or key changes. `RSCBot.close()` closes every client once the cog has unloaded.
- For a guild with no URL or key, `client()` raises `NotConfiguredError`, and so does `league_id()` for a guild with no league. It is a `KeyError` and not an `RscException`, so a command that runs into it gives the generic error reply. Code that can run for an unconfigured guild checks `has_api()` and `has_league()` first.
- Errors: the generated client raises `ApiException`. `client()` catches it as it leaves the `async with` block and raises `ApiError` from [rsc/exceptions.py](../rsc/exceptions.py). rscapi parses the API's error envelope into `rscapi.models.Error` (`message`, `code`, `extra`), and `ApiError.from_exception()` picks a subclass by `code` (`SignupsClosedError` for `signups_closed`, `NoSignupSeasonError` for `no_signup_season`, `MemberBannedError` for `member_banned`) or by status (`NotFoundError` 404, `ConflictError` 409, `ServerError` 5xx). `NoSignupSeasonError` is the signup season lookup's 404. It is both a `SignupsClosedError` and a `NotFoundError`, so code that catches either one handles it. A body that isn't the envelope, such as a Cloudflare page or an empty body, gets the HTTP reason as its message and `code` `None`. Every `ApiError` is an `RscException`, which commands turn into an error embed with `ApiExceptionErrorEmbed`.
- Pagination helpers for list endpoints are in [rsc/pagination.py](../rsc/pagination.py).

The website also talks back: see [Web server](#web-server) and the [events poller](modules/events.md).

## Caches

To keep autocomplete and common lookups fast, the bot caches league data in memory per guild, filled during `_setup_guild()`:

| Cache | Filled by | Used for |
|---|---|---|
| tiers | `tiers()` | Tier autocomplete and colours |
| franchises (`_franchise_cache`) | `franchises()` | Franchise autocomplete |
| teams (`_team_cache`) | `teams()` | Team autocomplete |
| seasons | `load_season_cache()` | Season number ↔ ID mapping |
| elevated roles (`_elevated_role_cache`) | on demand, with expiry | `elevated_role_required` checks |

The tier, franchise and team name caches are also updated as a side effect of any call that lists those objects: names are merged in (`merge_name_cache()`), and an unfiltered list replaces the cache outright. A restart rebuilds everything.

Two more caches fill on first use and are per guild: LLM tool answers (`ToolCache`, 5 minutes) and the `/reportmatch` mention (`_reportmatch_mentions`), which is kept until the bot stops.

`/dev refreshcache` rebuilds all of this on a running bot. `RSC.refresh_caches()` reads the settings again, runs `_prepare_caches()`, which is the function startup runs, and then empties the caches that fill on first use for each server whose reads all succeeded. [rsc/dev.py](../rsc/dev.py) must not import the cog, so it calls `RSCBot.refresh_caches()`. That finds the cog by name, checks it against the `CacheOwner` protocol in [rsc/bot.py](../rsc/bot.py), and returns `None` when the cog is not loaded. The result is a `CacheRefresh`, which holds a `GuildRefresh` for each server. Errors cross that boundary as exceptions, and the card in `rsc/dev.py` removes secrets from their text before it shows them. [Operations](operations.md#refreshing-the-caches-with-dev-refreshcache) lists what a refresh reads and what it leaves alone.

## Permissions

Four layers, from coarse to strict:

1. **`default_permissions`** on a command or group controls who *sees* it in Discord. Server admins can override this per server in Discord's Integrations settings, so it is not security.
2. **`elevated_role_required(*positions)`** in [rsc/checks.py](../rsc/checks.py) allows members with Manage Server, or members the RSC API says hold one of the given staff positions in this league. API failures deny access.
3. **`configured_role_required(label, role)`** allows members with Manage Server, or members holding a role the server configured in the bot, such as the Numbers Committee role. With no role configured, only Manage Server passes.
4. **`bot_owner_required()`** restricts to the bot owners named in `OWNER_IDS`. Used for settings that could break the bot or leak data, such as API credentials and the event cursor.

Some features add their own role checks (for example, the ballchasing manager role, GM/AGM checks in transactions). The module pages list who can run each command.

## Background work

| Loop | Schedule (UTC) | Module |
|---|---|---|
| `sync_discord_roles` | daily 07:00, RSC 3v3 guild only (hard-coded ID) | [admin](modules/admin.md) |
| `retire_audit_loop` (also prunes old AI usage rows) | daily 09:00 | [admin](modules/admin.md) |
| `expire_sub_contract_loop` | daily 17:00 | [transactions](modules/transactions.md) |
| `expire_free_agent_checkins_loop` | daily 17:00 | [freeagents](modules/freeagents.md) |
| `rsc_events_loop` | every 30 s | [events](modules/events.md) |

Other timers: PermFA polls arm one-shot close timers from the database at startup, and the DM queue checks scheduled DMs every 30 seconds.

## Web server

`start_webapp()` runs an aiohttp server bound to `WEB_HOST` and `WEB_PORT`, which default to **`localhost:8008`**. By default it only listens on loopback, so whatever posts to it must run on the same host or come through a local reverse proxy. The routes have no authentication, so do not bind a public address.

| Route | Handler |
|---|---|
| `POST /combines_match` | Combines lobby runner: create lobby channels, announce, DM players |
| `POST /combines_event` | Combines lobby runner: game finished, tear down |
| `POST /devleague_match` | Dev League lobby runner: create |
| `POST /devleague_event` | Dev League lobby runner: tear down |
| `GET /combines_open`, `GET /devleague_open` | The lobby runner's open lobbies for `?guild_id=<id>` |
| `POST /league_player_update` | Placeholder, always `501`. League player changes arrive through the events poller instead |
| `GET /healthz` | [rsc/health.py](../rsc/health.py). `200` when the gateway is ready and the database answers `SELECT 1` within 2 seconds, `503` otherwise |

`/healthz` answers with `{"status": "ok", "failed": []}` or, for example, `{"status": "unavailable", "failed": ["gateway", "database"]}`. The body names the failed checks and nothing else. It holds no guild names, IDs or counts, because any local process can ask. The database check borrows a pooled connection for the one query. If every pooled connection stays busy for 2 seconds, the check reports the database as failed. The reply never waits longer than that for the database. A probe that passes is left out of the access log, because a container's health check asks every 30 seconds. A probe that fails is logged.

If the port is taken, the bot logs `Unable to bind web app to <host>:<port>` and carries on without the webhooks. See [lobbies](modules/lobbies.md), [combines](modules/combines.md) and [devleague](modules/devleague.md).

## Direct messages

[rsc/utils/dm.py](../rsc/utils/dm.py) holds `DMHelper`, the bot's single rate-limited DM queue (one DM per 1.5 seconds by default, retrying on rate limits). Every feature enqueues through `self._dm_helper`:

- `urgent=True` puts a DM ahead of everything waiting, for example a player's lobby details during a mass DM.
- `send_at` schedules a DM for later.
- `precheck` runs just before sending and can drop a DM that's no longer relevant.
- `on_result` reports the outcome per recipient.

Never create a second queue: two queues would double the send rate and trip Discord's limits.

## Persistent buttons

Buttons that must keep working after a restart (Intent to Play DMs, activity checks, PermFA polls, the `/playerinfo` card buttons, the combines replay location button, Refresh on the `/match` pending card) are discord.py `DynamicItem`s. Their guild, season or other state is encoded in the `custom_id` and matched by a regex, so one registration in `DYNAMIC_ITEMS` ([rsc/core.py](../rsc/core.py)) serves every message ever sent. A button that needs the cog gets it from `ready_cog()` in [rsc/views.py](../rsc/views.py), which tells the clicker the bot is still starting if setup hasn't finished. Other views are ordinary timed views.

## Discord UI

- Shared embed classes (`BlueEmbed`, `SuccessEmbed`, `ErrorEmbed`, `ApiExceptionErrorEmbed`, …) are in [rsc/embeds.py](../rsc/embeds.py).
- Newer cards (transactions, lobby cards, player card, match results, sign-up) use **Components V2** `LayoutView`s. A V2 message can't carry `content` or `embeds`, and can never be edited back into an embed message. `ConfirmLayoutView` in [rsc/views.py](../rsc/views.py) is the V2 confirm/cancel prompt, with an optional Dry run button. `choice` holds the `Choice` pressed, or None after a timeout. It stops taking clicks before it answers one, and answers each click with one `edit_message`. Its prompt is sent with no pings, since a mention in a V2 text display pings. `api_error_view` is the V2 counterpart of `ApiExceptionErrorEmbed`. `send_view` in the same file shows a V2 view as the response, or as a followup when the command has already deferred.
- Mentions only ping from message content or a V2 `TextDisplay`, never from inside an embed.
- The ongoing redesign and its rules are tracked in [plans/discord-ui-refresh.md](plans/discord-ui-refresh.md).

## Logging

Loggers are named `rsc.<module>` and wrapped in `GuildLogAdapter` ([rsc/logs.py](../rsc/logs.py)), which prefixes `[Guild Name]` and `[Match id]` when you pass `guild=` or `match=`.

Only the entry point configures logging, through `configure_logging()` in [rsc/logsetup.py](../rsc/logsetup.py). Nothing calls `logging.basicConfig()` at import. Records go to stdout and to a rotating `rsc.log` in `LOG_DIR`. The stdout handler is rich's when stdout is a terminal and a plain one otherwise. The root logger sits at `LOG_LEVEL`, or at DEBUG with `--debug`, the `discord` logger at INFO, and `/rsc loglevel` changes `rsc` and `ballchasing` at runtime.

A start at DEBUG is debug mode. Only then are the LLM loggers (`rsc.llm.*` and the `openai` client library) pinned at DEBUG and given a second rotating file, `llm-debug.log`, capped at 60 MB. Their DEBUG records hold whole questions and API request payloads, so in every mode a filter (`SharedOutputFilter`) keeps them out of stdout, `rsc.log` and `/logs traceback`, and Sentry ignores everything below INFO. That filter is why `/rsc loglevel DEBUG` on a bot started without debug mode writes no payload anywhere. Their INFO and higher records reach the shared outputs like any other logger's. Both files are created readable by the bot's user only. See [Operations](operations.md#debug-mode-and-the-llm-payloads).

## Code map

| Path | Contents |
|---|---|
| [rsc/\_\_main\_\_.py](../rsc/__main__.py) | Entry point: `python -m rsc`, `--sync`, `--check`, `--debug`. Runs the update guard before it imports the bot |
| [rsc/launch.py](../rsc/launch.py) | Reads the settings, runs the bot until it stops, handles the signals, and holds the preflight behind `--check` |
| [rsc/bootguard.py](../rsc/bootguard.py) | The state directory, the pending-update record, the update guard and the subprocess runner. It imports only the standard library |
| [rsc/update.py](../rsc/update.py) | `Updater` behind `/dev update`, and the reply and report texts |
| [rsc/bot.py](../rsc/bot.py) | `RSCBot`: intents, mentions, owners, the store, the API service, extension loading |
| [rsc/api.py](../rsc/api.py) | `ApiService`: each guild's API client, league ID and API URL, and the translation of API errors |
| [rsc/tree.py](../rsc/tree.py) | `RSCTree`: the command allowlist, error replies, the check that ignores bots |
| [rsc/config.py](../rsc/config.py) | `BotSettings`: the process settings from the environment and `.env` |
| [rsc/logsetup.py](../rsc/logsetup.py), [rsc/sentry.py](../rsc/sentry.py) | Logging setup and Sentry setup |
| [rsc/dev.py](../rsc/dev.py), [rsc/cog.py](../rsc/cog.py) | The two extensions: the owner's `/dev` commands, and the one that adds the `RSC` cog |
| [rsc/core.py](../rsc/core.py) | The `RSC` cog: mixin list, lifecycle, web server, `/rsc` settings, `/help`, `/whatami` |
| [rsc/abc.py](../rsc/abc.py) | `RSCMixIn` contract, `CompositeMetaClass` |
| [rsc/settings.py](../rsc/settings.py) | Holder for the `/rsc` group |
| [rsc/checks.py](../rsc/checks.py) | `bot_owner_required`, `elevated_role_required`, `configured_role_required` |
| [rsc/const.py](../rsc/const.py) | Role names, timeouts, URLs, role permission sets, Discord copy |
| [rsc/enums.py](../rsc/enums.py) | Enums mirroring API values (status, staff positions, transaction types, …) |
| [rsc/embeds.py](../rsc/embeds.py), [rsc/views.py](../rsc/views.py) | Shared embeds and views |
| [rsc/exceptions.py](../rsc/exceptions.py) | `RscException` and API error translation |
| [rsc/logs.py](../rsc/logs.py) | `GuildLogAdapter` |
| [rsc/pagination.py](../rsc/pagination.py) | Paging over API list endpoints |
| [rsc/transformers.py](../rsc/transformers.py), [rsc/types.py](../rsc/types.py) | App command transformers and typed dicts |
| `rsc/<feature>/` | One package per feature. See [Modules](modules/README.md) |
| [rsc/resources/](../rsc/resources/) | Images, fonts, emoji, help text, and the rulebook Markdown |
| [tests/](../tests/) | pytest suite. See [Development](development.md#tests) |
| [scripts/](../scripts/) | One-off operational utilities. See [Scripts](scripts.md) |
| [data/](../data/) | Sample API and webhook payloads for tests and scripts |
