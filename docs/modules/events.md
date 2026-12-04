# Events

**Package:** [rsc/events/](../../rsc/events/) · **Mixin(s):** `EventMixIn`

The RSC website keeps a feed of league events: signings, cuts, trades, waiver claims, notices, and system problems such as a failed nightly MMR pull or a tracker that could not be merged. This module polls that feed for each server and posts the events as cards (Components V2) in a log channel staff choose, so staff can see what happened on the website without checking it. It also passes each event to the rest of the bot, which is how a trade made on the website gets announced in the transactions channel.

It is off by default and is set up by the bot operator.

## Using it

**Bot operator, setting it up**

1. Make sure the server's RSC API key, URL and league are configured (the poller skips any server without them).
2. `/rsc events channel` to pick the log channel or thread. The reply warns if the bot lacks Send Messages or Embed Links there.
3. `/rsc events toggle` to turn polling on. On the first poll the bot starts from the newest event; nothing older is posted.
4. Optionally `/rsc events interval` (default 60 seconds), `/rsc events filter` to limit what is posted, `/rsc events private` to post non-public events to the log channel too (the bot acts on them either way, but only sees them with an admin API key), and `/rsc events global` to include or exclude events with no league (only visible to a superuser key).

**Staff, day to day**

- Read the log channel. Each event is one card: the title, then severity (above info), category, event ID and time, then the body, then a footer with who did it, the object ID, the task, and Global or Private. Warning, error and critical events have a yellow, red and dark red stripe; info events use the formatter's own colour (blue for the generic card).
- `/rsc events status` shows whether the poller is healthy, where its cursor is, and the last error.
- `/rsc events replay <id>` re-renders one event's card privately (or posts it to the log channel with `post`). It does not move the cursor.
- If the poller fails 5 times in a row a red "League Event Poller Unhealthy" card is posted once; a green "Recovered" card follows when it works again.

## Commands

All are under `/rsc events`. The `/rsc` group has `default_permissions` of Administrator, so members without it do not see it. Every subcommand also requires the bot owner (`OWNER_IDS`).

| Command | Who can run it | What it does |
|---|---|---|
| `/rsc events settings` | bot owner | Shows enabled state, interval, whether private events are posted, the global flag, log channel and filters. |
| `/rsc events status` | bot owner | Shows loop state, confirmed event ID, latest event time, pending dedup IDs, lifetime and since-start counts, last poll, last success, consecutive failures and last error. |
| `/rsc events replay <id> [post]` | bot owner | Fetches one event by ID and shows its card privately, or posts it to the log channel with `post: True`. |
| `/rsc events toggle` | bot owner | Turns polling on or off for this server. |
| `/rsc events channel <channel>` | bot owner | Sets the log channel (text channel or thread). |
| `/rsc events interval <seconds>` | bot owner | Sets the poll interval, 30 to 3600 seconds. |
| `/rsc events private` | bot owner | Toggles posting non-public events to the log channel. They are fetched, dispatched and handled either way. |
| `/rsc events global` | bot owner | Toggles including events that belong to no league. |
| `/rsc events cursor <id>` | bot owner | After a confirm prompt, moves the cursor so events at or below `id` count as done. Rewinding re-processes and re-posts everything above it. |
| `/rsc events filter` | bot owner | Opens three menus (categories, actions, severities) to choose what is posted. Empty means all. Each change saves immediately. |

## Configuration

Settings are stored in PostgreSQL as the `EventSettings` document ([docs.py](../../rsc/db/settings/docs.py)), one per guild. The cursor is state: one row per guild in the `event_cursors` table through `store.event_cursors` ([event_cursor.py](../../rsc/db/state/event_cursor.py)), with no row until the first poll. The Red key is the name the settings importer reads from Red's data.

| Field | Red key | Default | Set by |
|---|---|---|---|
| `enabled` | `EventsEnabled` | `False` | `/rsc events toggle` |
| `channel` | `EventChannel` | `None` | `/rsc events channel`; cleared automatically if the channel is deleted or the bot loses permission |
| `interval` | `EventInterval` | `60` | `/rsc events interval` |
| `include_private` | `IncludePrivate` | `False` | `/rsc events private` |
| `include_global` | `IncludeGlobal` | `True` | `/rsc events global` |
| `category_filter` | `CategoryFilter` | empty | `/rsc events filter` |
| `action_filter` | `ActionFilter` | empty | `/rsc events filter` |
| `severity_filter` | `SeverityFilter` | empty | `/rsc events filter` |
| cursor `confirmed_id` | `ConfirmedId` | no row | The poller (cursor watermark); `/rsc events cursor` |
| cursor `confirmed_created_at` | `ConfirmedCreatedAt` | no row | The poller; `/rsc events cursor` |
| cursor `seen_ids` | `SeenIds` | no row | The poller (IDs above the watermark already handled) |
| cursor `total_processed` | `TotalProcessed` | no row | The poller |

Filters store the API's short codes, for example `TRN` or `PTR`.

## Background work

- **`rsc_events_loop`**, a `discord.ext.tasks` loop ticking every 30 seconds. Each server is polled when its own interval is due. Start times are staggered randomly at startup. A failed poll backs off exponentially (30 s × 2^failures, at most 900 s). The loop is cancelled on cog unload and restarts itself if it ever crashes.
- **Posting.** Cards go to the log channel packed into as few messages as Discord's limits allow (40 components and 4000 characters each), one second apart, with all mentions disabled. Other features that report to this channel (trade diagnostics, retirement reports) still send embeds, one per message. At most 25 events are processed per server per tick.
- **Backlog skip.** If more than 500 events are waiting above the cursor, the bot jumps the cursor to the newest event and posts one "League Event Backlog Skipped" card with the ID range instead of the events.
- **Re-broadcast.** Every in-scope event is dispatched as the bot event `rsc_league_event` with `(guild, LeagueEventData)`, regardless of display filters. Listen with `@commands.Cog.listener()` `on_rsc_league_event`. No listener uses it yet.
- **Handlers.** `EVENT_HANDLERS` in [handlers.py](../../rsc/events/handlers.py) maps an action to a side effect. `PTR` (player traded) calls `process_trade_event` in [rsc/transactions/trade_announce.py](../../rsc/transactions/trade_announce.py), which announces the trade in the transactions channel. Because of that, `PTR` events are never posted to the log channel (`SUPPRESSED_ACTIONS`), though `/rsc events replay` still shows them. `MBN` (member banned) reads `discord_id` from the payload and, if that member is in the server, re-syncs their roles and nickname, so a ban made on the website takes effect in Discord. A ban made with `/admin members ban` syncs a second time here, which changes nothing. The handler never announces anything: the event carries no transactions, so a ban made on the website posts no RELEASED card, the same as a cut made on the website. A ban made with the command has its cards posted by the command, so the event never posts a second one. `MBN` is a private event; the poller always fetches private events, so the handler runs whatever `include_private` says, as long as the API key can see private events. `MUB` (member unbanned) has no handler because an unban changes no rows.

## How it works

- [events.py](../../rsc/events/events.py): `EventMixIn`, the poll loop, cursor handling, posting, the `/rsc events` commands, and the API calls.
- [models.py](../../rsc/events/models.py): tuning constants, `LeagueEventData` (the bot's own frozen copy of an event, independent of the generated `rscapi` models), `EventPollState` (per-server runtime state, not saved), and `plan_batch`, the pure function that decides what to process and how far the cursor may move.
- [formatters.py](../../rsc/events/formatters.py): cards. Dedicated layouts for `PTR`, `WCW`/`WCL` (waiver claim won/lost), `TMF`/`TLC` (tracker merge failed / tracker link conflict, first 5 entries) and the nightly task's system events. `MTS`, and `TVF` during an Orbit outage, show how many lookups were skipped and the top 8 error types with example tracker IDs; `TVF`/`PSF`/`MPF`/`TKF` stage aborts show the error type, the stage, the message and the last 12 lines of the traceback. A `TLC` comes from the nightly link spider or, with `stage` `signup`, from a sign-up whose tracker link is already held; a sign-up entry shows the link, who holds it and which tracker, and who was signing up. Everything else, including actions this bot does not know, gets a generic card: top-level values as lines, nested values in one JSON block cut at 1000 characters. A formatter that throws falls back to the generic card. Every card fits one message on its own.
- [handlers.py](../../rsc/events/handlers.py): side effects per action, kept apart from formatters because handlers ping people and edit members while formatter output is untrusted text sent with mentions off.
- [views.py](../../rsc/events/views.py): the filter menus and the cursor confirm prompt.

**API calls** (via `rscapi.IntegrationsApi`, see [external services](../external-services.md) and [the events API requests](../integrations/events-api-requests.md)):

- Poll: `GET /api/v1/integrations/events/` with `ordering=id`, `id__gt=<confirmed_id>`, `limit=min(len(seen_ids) + 25, 1000)`, `is_public` omitted so private events come back too (whether one is posted is `include_private`, checked after the fetch), and either `league=<league id>` or, when `include_global` is on, `guild_id=<guild id>&include_global=true`.
- Newest event (bootstrap and backlog skip): same endpoint with `ordering=-id&limit=1`.
- Replay: `GET /api/v1/integrations/events/<id>/`.

**Cursor.** The cursor is the bot's own; the website keeps no "read" flag. `confirmed_id` only advances to an ID first seen at least 5 minutes earlier (`WATERMARK_LAG`), because Postgres hands out IDs before commit and a lower ID can appear after a higher one. IDs above the watermark that were already handled sit in `seen_ids` so they are not repeated. State is saved once per tick in one statement, and only when something changed. The save is a compare-and-set: if `/rsc events cursor` or a backlog skip moved the cursor while the poll ran, the poll's save is dropped and the next tick reads from the new position.

**Scope.** With `include_global` on, the API returns events for any league sharing this server. `_in_scope` drops events from other leagues before dispatch or handlers run, so a sibling league's trade is never announced here. Events with no league are always in scope.

**Filters are display only.** They never go to the API: filtering server-side would hide the highest ID and stall the cursor. Every in-scope event is dispatched and handled whatever the filters say. `include_private` is one of these filters: it decides whether a non-public event is posted, not whether it is read, so the poll, the bootstrap and the backlog skip always see the same events.

## Gotchas

- Turning it on never posts history. The first poll starts at the newest event. Use `/rsc events cursor` to rewind on purpose.
- `include_global` defaults to on, and every server with it on logs its own copy of global events.
- Events are posted on the next poll, so up to one interval late. The cursor confirms them about 5 minutes later; until then they are re-read each poll and `seen_ids` (saved on the cursor row) stops them being posted twice.
- Handlers run before state is saved, so a crash or restart mid-batch re-runs the batch's handlers. Handlers must be idempotent (the trade announcer keeps its own dedup).
- If the log channel is deleted or the bot loses permission there, the channel setting is cleared and events keep being processed without being posted. Set the channel again.
- The interval is checked on the 30 second tick, so the real interval is rounded up to a multiple of 30 seconds.
- Private events only reach the bot if the server's API key has admin privileges. Without that, `/rsc events private` changes nothing and the `MBN` handler never runs, so a ban made on the website does not reach Discord until the member's roles are next synced.
