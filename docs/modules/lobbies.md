# Lobbies

**Package:** [rsc/lobbies/](../../rsc/lobbies/) · **Mixin(s):** none (used by `CombineMixIn` and `DevLeagueMixIn`)

This is the shared engine behind [combines](./combines.md) and [Dev League](./devleague.md) game channels. Both websites tell the bot the same two things: "these lobbies are starting" and "this match is finished". `LobbyRunner` answers both webhooks once, for either system: it creates each lobby's home and away voice channels, posts the live lobby card and DMs every player, and on finish turns the card Final and deletes the channels. Each system plugs in a small `LobbyLeague` subclass with only what differs (settings, channel names, match link, a few extras).

Staff never use this module directly. Its effects show up through `/combinemanager` and `/devleaguemanager`.

## Using it

There is nothing to run here. What staff see:

- A lobby starts on the website → two voice channels appear in the configured category and a LIVE card is posted and DMed to each player.
- A match finishes on the website → the card and DMs turn Final right away, and the voice channels disappear 30 seconds later.
- Something is stuck → `/combinemanager teardown` or `/devleaguemanager teardown` (both use this module's shared command body) ends it now. Turning the system off (`/combinemanager stop`, `/devleaguemanager disable`) ends every open lobby the same way.
- The website is down or slow → the player commands that call it (`/combines checkin`, `checkout`, `lobbyinfo`, `active`, and `/devleague status`, `checkin`, `checkout`) wait up to 10 seconds, then answer privately with "Couldn't reach the combines website. Try again in a moment." (or the same for the Dev League website). The bot logs a warning, not a traceback.

## Commands

This package defines no commands of its own. [commands.py](../../rsc/lobbies/commands.py) holds the shared body of the two teardown commands:

| Command | Who can run it | What it does |
|---|---|---|
| `/combinemanager teardown [lobby_id]` | Manage Server | Ends one open combine lobby, or all of them, without the 30 second grace period. |
| `/devleaguemanager teardown [match_id]` | Manage Server | The same for Dev League matches. |

A lobby counts as open if it is queued or being created, still has a saved card, or has a voice channel named for it in the category or its overflow categories. Ending a queued lobby stops it from being created. Asking for an ID that is neither, or running it with no ID when nothing is open, gives an error. Replies are private. The reply lists what was ended and which IDs failed (usually missing permissions), green if all ended and orange otherwise.

## Configuration

None of its own. The runner reads and writes each system's saved lobby cards through `LobbyLeague.book`, the system's `LobbyBook` in the `lobbies` and `lobby_dms` tables ([lobbies.py](../../rsc/db/state/lobbies.py)), and reads that system's active flag, category and announcement channel through its `LobbyLeague`. See the [combines](./combines.md#configuration) and [Dev League](./devleague.md#configuration) pages.

## Background work

**Web server and routes.** [rsc/core.py](../../rsc/core.py) `start_webapp()` builds one aiohttp application and binds it to `localhost:8008`:

| Route | Handler |
|---|---|
| `POST /combines_match` | combines `LobbyRunner.start_game` |
| `POST /combines_event` | combines `LobbyRunner.handle_event` |
| `POST /devleague_match` | Dev League `LobbyRunner.start_game` |
| `POST /devleague_event` | Dev League `LobbyRunner.handle_event` |
| `GET /combines_open?guild_id=<id>` | combines `LobbyRunner.list_open` |
| `GET /devleague_open?guild_id=<id>` | Dev League `LobbyRunner.list_open` |
| `POST /league_player_update` | `league_player_update_handler` in [leagues](./leagues.md) (returns 501) |
| `GET /healthz` | `healthz` in [rsc/health.py](../../rsc/health.py). See [Architecture: web server](../architecture.md#web-server) |

The server starts once in `setup()` (re-running on reconnect is a no-op) and is cleaned up in `cog_unload()`. If the port cannot be bound the bot logs "Unable to bind web app to localhost:8008" and carries on without webhooks.

**`start_game` (match route).**

1. Body must be a JSON object of lobbies keyed by ID; each value is parsed as a `CombinesLobby`. Bad JSON, a non-object, a lobby that fails validation, or no lobbies → `400`.
2. For each distinct `guild_id` in the batch: bot not in that guild, or the system not active there → `503`.
3. Otherwise queue every lobby not already queued or up, and reply `200` immediately, so a slow Discord rate limit cannot make the website time out. The website sends every game it has each time staff press the button, so a repeat press queues only the new ones. Each webhook logs one INFO line, such as `Dev League: queued 2 new matches (2730, 2731), 13 already queued or up`.

**The queue.** Each system has one queue and one worker, which starts lobbies one at a time in the order they arrived, so lobbies never race each other for category room or channel order. Before starting a lobby the worker checks it wasn't finished while it waited. A lobby that fails is logged and released, so the next press queues it again. One still unfinished after 120 seconds is given up the same way, so a stuck Discord request cannot hold up the rest. When the queue empties, each category that got new channels is sorted with at most one position update (Dev League only). Unloading the cog stops the worker and drops what is still queued; the next press sends it again.

**`list_open` (open route).** Replies `{"lobbies": [ids]}` with every lobby open in the guild (see `open_lobbies` below), sorted. A missing or non-numeric `guild_id` gives `400`, a guild the bot isn't in `503`. The test scripts' `teardown <guild_id> --all` reads it, then sends a finished event for each ID.

**`handle_event` (event route).** Body parsed as a `CombineEvent`. Bad JSON or validation failure → `400`; bot not in the guild → `503`; `message_type` other than `"Finished Game"` → `501`; no `match_id` → `400`. Otherwise reply `200` and tear the lobby down in a background task. It does not check whether the system is active; switching a system off already ends every open lobby, so a late finished event finds nothing left to end.

**Starting one lobby** (`create_channels`). Brings the lobby fully up and keeps any part already there, so a lobby left half made, or sent again after a restart, is finished instead of duplicated. If both voice channels exist and its card is saved, it logs a warning (`... is already up. Skipping.`) and leaves it alone, still claimed so later presses skip it. Otherwise it skips the lobby, logging why, if: the system was turned off meanwhile, no category is set, none of the players are in the server, or there is no `League` role. Then it creates whichever voice channel is missing in the target category (the configured one, or the first overflow category `<name>-2` to `<name>-4` with room, creating it if needed, once the configured one has more than 40 channels; user limit 5; everyone can view; League can connect, speak, stream and chat; plus the system's extra overwrites), posts the card if there isn't one and the system has an announcement channel, and logs `Started <lobby>` at INFO.

**Card and DMs** ([rsc/combines/lobby.py](../../rsc/combines/lobby.py)). The card is sent with mentions limited to users, so every player named on it is pinged. The card and its message IDs are saved after the card is sent, one row per lobby. Each player in the server is then queued an urgent DM through the shared DM queue, with a line saying their team and whether they make the lobby. A precheck drops any DM still queued when the match has already ended. Each DM that is sent has its message ID recorded with the lobby. One sent after teardown already ran is edited to Final on the spot. The database decides that race: recording takes a shared lock on the lobby's row and teardown takes an exclusive one, so a DM is either recorded before teardown reads the list or finds the lobby gone, never lost between them.

**Teardown** (`teardown`). Removes the lobby from the in-memory active set, loads its saved entry, asks the system for a final score, forgets the entry (which returns every DM recorded up to that moment), and redraws the channel post and every DM as Final. No database transaction is open during the Discord edits. Then, after a 30 second sleep unless called with `delay=False`, deletes every voice channel in the category and overflow categories whose name parses to that lobby ID. A channel that is already gone (a second teardown of the same match, or staff deleting it by hand) counts as deleted. A teardown started by the event route that fails anyway is logged as `Error tearing down <lobby>` with its traceback. `end_now` runs teardown with no delay for a list of IDs and returns the ones that failed.

## How it works

- [runner.py](../../rsc/lobbies/runner.py): `LobbyLeague` (abstract: `store`, `active`, `category`, `announce_channel`, `channel_name`, `match_url`; optional `extra_overwrites`, `sort_key`, `final_score`) and `LobbyRunner` (webhook handlers, the queue and its worker, creation, overflow categories, sorting, announce, teardown, `open_lobbies`, `end_now`).
- [channels.py](../../rsc/lobbies/channels.py): the `<tier>-<id>-<home|away>` channel name format, `parse_lobby_channel` and `is_lobby_channel`. Teardown finds channels by parsing names, comparing the ID as a number so lobby 1 never matches lobby 101.
- [commands.py](../../rsc/lobbies/commands.py): slash command bodies shared by combines and Dev League. `teardown_command` is the whole body of `/combinemanager teardown` and `/devleaguemanager teardown`: it checks the ID against `open_lobbies`, defers, runs `end_now` and replies. `ended_lines` builds the "Ended ..." and "Unable to end ..." lines, which `/combinemanager stop` and `/devleaguemanager disable` also use, worded with each league's `noun` and `nouns` ("lobby"/"lobbies" or "match"/"matches").
- [api.py](../../rsc/lobbies/api.py): `get_json`, the one request helper both API clients ([rsc/combines/api.py](../../rsc/combines/api.py) and [rsc/devleague/api.py](../../rsc/devleague/api.py)) go through. It makes a GET with proxy environment variables honoured and a 10 second total timeout, then parses the JSON reply with the caller's parser. Every failure (no connection, a timeout, a 5xx, a reply that isn't JSON, or one the parser rejects) is raised as `SiteUnavailable` from [rsc/exceptions.py](../../rsc/exceptions.py). `json_object` rejects a reply that isn't a JSON object. The player commands catch `SiteUnavailable`, log a warning and send the private "couldn't reach the website" reply; combines' `final_score` catches it and leaves the score off the Final card.

The two implementations:

| | Combines (`CombinesLeague`, [rsc/combines/runner.py](../../rsc/combines/runner.py)) | Dev League (`DevLeague`, [rsc/devleague/runner.py](../../rsc/devleague/runner.py)) |
|---|---|---|
| Lobby book (`LobbyKind`) | `COMBINE` | `DEV_LEAGUE` |
| Announcement channel | any channel named `combines-announcements` | `DevLeagueAnnounceChannel` setting |
| Channel name tier | as sent (`veteran-81-home`) | slug (`splus-101-home`) |
| Match link | `https://devleague.rscna.com/combine/<id>` | `https://devleague.rscna.com/match/<id>` |
| Extra overwrites | `Muted` role: view, no connect/speak | none |
| Channel order (`sort_key`) | where Discord puts it | sorted by tier (S+ to F), ID, home before away, once per emptied queue |
| Final score | read from the combines API | none |

The runners are created once in `RSC.__init__` as `self._combines_runner` and `self._devleague_runner`. The card builder (`LobbyCard`) and its storage helpers live in [rsc/combines/views.py](../../rsc/combines/views.py) and [rsc/combines/lobby.py](../../rsc/combines/lobby.py), not in this package. Sample payloads are in `data/combines/` and `data/devleague/`; `scripts/combines_lobby.py` and `scripts/devleague_lobby.py` post them to the local server (`start <guild_id> [--games N]`, `teardown <guild_id> <id>`).

## Gotchas

- The routes have no authentication. Safety rests on the server binding to `localhost` only.
- A `200` from the match route only means the batch was accepted. Per-lobby failures are logged, not reported back.
- Duplicate protection is an in-memory set of lobbies queued or up. It is lost on restart. After that, a lobby whose channels and saved card still exist is recognised as already up and left alone.
- The 30 second delay is an in-memory sleep. A restart in that window leaves the voice channels behind (the card is already Final); teardown commands clean them up.
- Teardown only looks in the configured category and its `-2` to `-4` overflow categories. Channels moved elsewhere are not found.
- When every overflow category is full, new lobbies go into the configured category anyway.
- Combines teardown asks the combines site for the final score before it deletes anything. When the site is down, each lobby with a saved card waits up to 10 seconds for that, so `/combinemanager stop` or `teardown` with many open lobbies can take a while before it replies.
