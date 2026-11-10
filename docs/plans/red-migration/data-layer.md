# Data layer design: settings documents plus relational state

This is the design `rsc/db/` implements. It won a two-candidate design bakeoff on 2026-11-04. The rest of this page is the winning candidate's rationale. The synthesis decision below records what changed in the bakeoff and during implementation, and the implementation wins where the two differ.

Goal, restated. Replace Red's `Config` with PostgreSQL 17 through SQLAlchemy 2.1 async and Alembic while the bot still runs on Red, behind a data layer that imports neither Red nor discord.py, so Phase 3 can swap the runner without touching it. The smallest change that meets this is one package, `rsc/db/`, that every `self.config` call site is ported onto. This candidate splits the 89 Red keys into two kinds of thing and gives each the structure it needs. Configuration becomes one validated, frozen pydantic document per (guild, feature), cached whole in memory. Runtime state becomes ordinary relational tables, where uniqueness and row locks replace the app-level locks and the read-modify-write races.

Evidence labels. **Measured** means I ran it. **Tested** means a test in `sketch/tests/` passes against a throwaway PostgreSQL 17.9 cluster I started in the scratchpad (59 tests, all green; `ty check rsc` clean; no `typing.cast`, no `redbot` or `discord` import under `rsc/db`). **Inferred** means reasoned, not run.

## Usage (caller's view)

Wiring. `RSCMixIn.config: RedConfig` (`abc.py:83-84`) becomes `RSCMixIn.store: Store`. `RSC.cog_load` opens it, `cog_unload` closes it. In Phase 3 the runner's `setup_hook` opens it and hands it to the cog. Nothing else changes in the lifecycle.

```python
store = await Store.open(DatabaseConfig(os.environ["DATABASE_URL"]))   # loads every settings document

# Settings. Synchronous, memory only, frozen, typed.
cfg = store.settings.get(LLMSettings, guild.id)        # LLMSettings(active=..., blacklist=frozenset{int}, ...)
tz  = store.settings.get(GuildSettings, guild.id).time_zone   # ZoneInfo, validated when the document loads

# The one settings write. A pure function over the document, applied under a row lock.
await store.settings.update(LLMSettings, guild.id, lambda s: s.replace(active=True))
await store.settings.update(LLMSettings, guild.id, lambda s: s.replace(blacklist=s.blacklist | {channel.id}))

# State. Each method is one short transaction. IDs are int, instants are aware datetimes.
added = await store.checkins.add(guild.id, CheckIn(player=u.id, tier="Elite", date=datetime.now(tz)))
won   = await store.trades.claim(guild.id, transaction_id)
await store.llm_usage.reserve(guild.id, user.id, day, guild_cap=400, user_cap=15)   # None, or the Cap that refused
await store.llm_usage.add_tokens(guild.id, user.id, day, ctx.usage.total)
```

Five real call sites, before and after, from different dominant patterns of the grounding. Line numbers are the `migrate-off-red` worktree at `967c01b`.

**1. Hot scalar read on every message (pattern 1). `llm/llm.py:98,118`.** Two awaited Config reads become one memory read and a set lookup.

```python
# before
if not await self._get_llm_status(guild):
    return
...
if message.channel.id in await self._get_llm_channel_blacklist(guild):
    return

# after
llm = self.store.settings.get(LLMSettings, guild.id)
if not llm.active:
    return
...
if message.channel.id in llm.blacklist:
    return
```

**2. Per-guild poll loop (pattern 2). `events/events.py:134-141,294-303`.** Settings and cursor are different kinds. The four-set persist becomes one compare-and-set statement.

```python
# before
if not await self._get_events_enabled(guild): return
settings = await self.config.custom("Events", str(guild.id)).all()
confirmed_id = settings["ConfirmedId"]; seen_ids = set(settings["SeenIds"])
...
await self._persist_poll(guild, plan, processed, confirmed_at)   # 4 separate Config sets

# after
cfg = self.store.settings.get(EventSettings, guild.id)
if not cfg.enabled: return
cursor = await self.store.event_cursors.get(guild.id)
if cursor is None:
    return await self._bootstrap_cursor(guild)
...
saved = await self.store.event_cursors.advance(
    guild.id, expect=cursor, confirmed_id=plan.confirmed_id,
    confirmed_created_at=confirmed_at, seen_ids=plan.seen_ids, processed=processed)
if saved is None:
    log.info("Cursor moved during the poll. The next tick replays the batch.", guild=guild)
```

**3. Startup mirror plus unlocked list RMW (patterns 3 and 5, AUDIT H-17). `freeagents/freeagents.py:44-48,237-242,361-401`.** The `_check_ins` cache, the populate step, the get/save pair and five mutators are deleted. The primary key is the rule.

```python
# before
checkin = CheckIn(date=str(datetime.now(tz)), player=interaction.user.id, tier=player.tier.name, visible=True)
await self.add_checkin(guild, checkin)         # read list, append, write list, replace cache

# after
checkin = CheckIn(player=interaction.user.id, tier=player.tier.name, date=datetime.now(tz))
if not await self.store.checkins.add(guild.id, checkin):
    return await interaction.followup.send(embed=ErrorEmbed(description="You are already checked in."), ephemeral=True)
```

The daily loop's per-row `remove_checkin` (the `list.remove` `ValueError` crash) becomes `for c in await self.store.checkins.expire_before(guild.id, midnight_today_in_tz): log.debug(...)`. One `DELETE .. RETURNING`.

**4. Whole-record RMW under a per-entity lock (pattern 4). `admin/permfa_poll.py:604-632`.** The `asyncio.Lock` dict, the load, the mutate and the save collapse into one call whose outcomes are a closed set.

```python
# before
async with self._permfa_poll_lock(guild.id, tier_id):
    poll = await self._get_permfa_poll(guild.id, tier_id)
    if not poll or poll.poll_id != poll_id: return PollClickResult(self._permfa_poll_inactive_embed(guild), keep_buttons=False)
    recipient = poll.recipients.get(user_id)
    ...
    recipient.response = str(response); recipient.responded_at = now
    await self._save_permfa_poll(guild.id, poll)

# after
match await self.store.permfa_polls.answer(guild.id, poll_id, user_id, response, _now()):
    case Inactive():              return PollClickResult(self._permfa_poll_inactive_embed(guild), keep_buttons=False)
    case NotRecipient():          return PollClickResult(YellowEmbed(title="Free Agent Conversion", description="This poll was not sent to you."), keep_buttons=False)
    case Closed(poll, recipient): return PollClickResult(self._permfa_poll_closed_embed(guild, poll, recipient), keep_buttons=False)
    case Answered(poll, recipient): return PollClickResult(self._permfa_poll_dm_embed(guild, poll, recipient), keep_buttons=True)
```

**5. Bounded dedup claimed before the side effect (pattern 6). `transactions/trade_announce.py:475-479,517-533`.** The `.all()`, the membership test, the append and the trim become one insert that only one caller wins.

```python
# before
settings = await cog.config.custom("Transactions", str(guild.id)).all()
...
elif transaction_id is not None and transaction_id in settings["AnnouncedTrades"]: skip_reason = "it was already announced"
...
await _record_announced(cog, guild, transaction_id)      # append, trim to 200, set
await announce_trade(cog, guild, response)

# after
cfg = cog.store.settings.get(TransactionSettings, guild.id)
if not cfg.trade_announcements:   skip_reason = "announcements are disabled"
elif too_old:                     skip_reason = "the event is older than the announcement window"
elif transaction_id is not None and not await cog.store.trades.claim(guild.id, transaction_id):
    skip_reason = "it was already announced"
else:
    await announce_trade(cog, guild, response)           # claim-before-send, as the old comment requires
```

**6. Counter increment with day rollover (pattern 7). `llm/agent/service.py:195-213`.** Ten to sixteen Config operations become one upsert.

```python
# before: for scope in (user_id, 0): read day, maybe reset 3 keys, read+set count, read+set tokens
# after
await cog.store.llm_usage.record(guild.id, user_id, usage_day(now), tokens=tokens)
```

Phase 2c replaced `record` with `reserve` before the agent runs and `add_tokens` after it.

**7. Check-then-claim (AUDIT-adjacent). `admin/intents.py:522-545`.** The warning read stays. The claim becomes compare-and-set on what the admin saw.

```python
# before
last_season, last_run, last_executor = await self._get_intent_dm_last_run(guild)   # shown as a warning
...confirm...
await self._set_intent_dm_last_run(guild, season.number, int(datetime.now(UTC).timestamp()), interaction.user.id)

# after
last = await self.store.dm_runs.last(guild.id, DmRunKind.INTENT)
if last and last.season == season.number:
    desc += f"\n\n{WARN} Intent DMs were already sent for this season {format_dt(last.run_at, 'F')}" + (f" by <@{last.executor_id}>" if last.executor_id else "")
...confirm...
match await self.store.dm_runs.claim(guild.id, DmRunKind.INTENT, seen=last, season=season.number,
                                     executor_id=interaction.user.id, now=datetime.now(UTC)):
    case Superseded(current):
        return await interaction.edit_original_response(embed=ErrorEmbed(description=f"<@{current.executor_id}> just queued these DMs. Run the command again to see the warning and resend."), view=None)
    case Claimed(): ...
```

**8. Lobby DM callback racing teardown (pattern 4b). `combines/lobby.py:118-135,147-160`.** The value-lock `async with` blocks become two calls whose race is decided by a row lock.

```python
# before
async with store.LobbyMessages() as saved:
    raw = saved.get(str(card.lobby_id))
    if raw is not None:
        raw.setdefault("dms", []).append([msg.channel.id, msg.id, team.value]); return
# the match ended while this DM was in flight...
await msg.edit(view=card.render(viewer=team, final=True))

# after
if await book.record_dm(guild.id, card.lobby_id, LobbyDm(msg.channel.id, msg.id, team)):
    return
await msg.edit(view=card.render(viewer=team, final=True))        # book.finish already removed the lobby
```

`finish_lobby` becomes `entry = await book.finish(guild.id, lobby_id)`, which removes the lobby and returns every DM recorded up to that instant.

**Also mechanical (not shown in full).** Thread autocomplete reads `self.store.settings.get(ThreadSettings, guild.id).groups` with no `await`. `should_get_devleague_role` per member in the nightly sync (`admin/sync.py:113`) becomes one `granted = await self.store.devleague_roles.snapshot(guild.id)` before the loop and `m.id not in granted` inside it. The LLM blacklist add and remove are the `update` lambdas above, and removing an absent channel no longer raises.

**How mechanical is the port.** The 58 settings keys are pass-through accessors, `await self._get_x(guild)` returning `self.config.custom(G, str(guild.id)).K()`. A codemod reads each accessor body to get (group, key), looks the pair up in the importer's `SETTINGS_MAP`, which already names the document class and field, and rewrites every caller to `self.store.settings.get(Doc, guild.id).field`. Setters become the `update` lambda. The accessors are then deleted. The 31 state keys, about 40 of the 150 call sites (inferred from the callgraph), are hand-ported feature by feature, because each has a different atomic operation. Accessors that resolve to Discord objects (`_trans_channel`, `_get_intent_role`) keep existing, but read the store. Their job is the id-to-object resolution, which is real logic.

## Problem

The 89 keys are two different things stored one way. Red's JSON file had one tool (whole-value get and set) and the bot built the rest on top of it. Configuration is read often, written rarely by staff, and wants to stay in memory. Runtime state is a set, a counter, a claim or a lifecycle, and Red could only express it as a list or dict rewritten whole, which is where H-17, H-7, the usage counters, the substitutes list and the intent claim race come from. Constraints from the grounding that shape this design.

- Reads are free today (`json.py:134-139`). `LLMActive` runs per message, Thread `Groups` per keystroke, `TimeZone` at 15 sites. They must stay in memory.
- `/dev update` runs `alembic upgrade head` while the bot is connected, and the previous commit must run on the new schema.
- Two datetime formats, five identifier arities, and `null` list defaults mean the boundary needs real parsing, not a straight dump.
- Discord I/O sits inside two locks (PermFA sweep, lobby store) and must leave the transaction.

## Shape

### Two kinds, split key by key

A key is **state** if correctness depends on more than last-writer-wins on one value. That means a counter, a set whose members are added or removed by runtime events, a claim, a lifecycle with child rows, or anything carrying a timestamp. Everything else is a **setting**: a scalar or small bounded collection that staff edit with a command, even when the bot occasionally clears a dead id. Staff-edited collections (blacklist, welcome roles, thread groups) stay settings because `update` runs under a row lock, so their RMW is already atomic, and they are read on hot paths.

| Red group | Settings document (`kind`) | State |
|---|---|---|
| GUILD (5) | `guild`. All 5. `ApiKey` is a `SecretStr`. `TimeZone` is a `ZoneInfo`. | none |
| Admin (14) | `admin`. 8 keys. | The two `*DmLast*` triples become `dm_runs`, one row per (guild, kind). A claim is a state transition. |
| PermFAPoll (12) | none | `permfa_polls` + `permfa_recipients` + `permfa_dm_messages`. A lifecycle with children. |
| Ballchasing (5) | `ballchasing`. All 5. | none |
| Combines (4) | `combines`. `Active`, `CombinesApi`, `CombinesCategory`. | `LobbyMessages` becomes `lobbies` + `lobby_dms`. |
| DevLeague (5) | `devleague`. `Active`, `DevLeagueCategory`, `DevLeagueAnnounceChannel`. | `DevLeagueRoleUsers` becomes `devleague_role_users`. `LobbyMessages` shares `lobbies`. |
| Events (12) | `events`. 8 keys (flags, channel, interval, three filters). | `ConfirmedId`, `ConfirmedCreatedAt`, `SeenIds`, `TotalProcessed` become one `event_cursors` row. |
| FreeAgents (1) | none | `fa_checkins`. |
| LLM (8) | `llm`. All 8, `OpenAIKey` secret, blacklist a `frozenset[int]`. | none |
| LLMUsage (3) | none | `llm_usage`, user 0 is the guild bucket. |
| Thread (3) | `thread`. All 3. `groups` is read per keystroke. | none |
| Numbers (1) | `numbers`. | none |
| Transactions (12) | `transactions`. 10 keys. | `Substitutes` becomes `substitutes`. `AnnouncedTrades` becomes `announced_trades`. |
| Welcome (4) | `welcome`. All 4. | none |

Counted. 58 keys are settings in 11 documents, 31 keys are state in 12 tables (13 tables with `guild_settings`). 58 + 31 = 89. Judgement calls worth challenging.

- `Events.SeenIds` is a `bigint[]` column on the cursor row, not a child table. It is only ever loaded whole and replaced whole, it is bounded by the watermark lag, and it must move atomically with `ConfirmedId`. A child table would add delete-and-insert churn for no query it serves.
- `LobbyMessages.card` stays JSONB. SQL never looks inside it. The repository validates it into the feature's `LobbyCard` on read, through a generic `LobbyBook[CardType]`, so the data layer does not import the Combines feature.
- `ActivityCheckMsgId` and `EventChannel` are written by the bot at runtime (cleared when the channel is gone). They stay settings. The write is one scalar, last write wins, and the clear now goes through `update` like any other.
- A settings document holds no timestamps. `tests/test_settings_compat.py` enforces it. Anything with an instant is state.

### The settings document

`rsc/db/settings/base.py` and `docs.py`. One frozen pydantic model per feature, registered by its `kind` class variable (`Settings.registry`, derived, never hand-listed; a duplicate kind raises at import). Rules each model follows, each enforced by a test.

- Every field has a default, so `Model()` always validates. A missing row, a missing key and a key an older commit never wrote all read as the default. This is Red's read-time default merge, kept. The importer writes only the keys Red stored, so a later change to a default still reaches guilds that never set the value.
- Fields are immutable (`tuple`, `frozenset`, a read-only mapping). The cached instance is shared by every reader. Red returned a deep copy per read to get the same safety. Here it costs nothing.
- Types are the domain types. `Snowflake = Annotated[int, Field(gt=0)]` (a plain `int` alias, so no wrapper call at 150 sites). `TimeZone` stores an IANA name and holds a `ZoneInfo`. `Secret` stores plain text as Red did but prints `**********`. `None` for a list key (`LLMBlacklist`, `DevLeagueRoleUsers`) reads as empty.
- JSON keys are snake_case and permanent. The importer owns the mapping from Red's PascalCase names, and nothing else knows them.

### The settings store and its cache

`rsc/db/settings/store.py`. **`SettingsStore` owns the cache. Nothing else keeps a copy.**

- **Fill.** `Store.open()` loads the whole `guild_settings` table, about 30 rows. There is no miss path. A (guild, kind) with no row reads as the document's defaults. `Store.open` raises if the database is unreachable, so the bot fails at startup, not on the first command.
- **Read.** `get(kind, guild_id)` is a dictionary lookup that never awaits. **Measured** at 120 to 180 ns per call. That is the whole cost of `LLMActive` per message, Thread `Groups` per keystroke and `TimeZone` at 15 sites.
- **Write.** `update(kind, guild_id, fn)` opens a transaction, ensures the row exists, takes `SELECT .. FOR UPDATE`, parses the committed document (not the cache), applies `fn`, computes the changed top-level keys and writes `doc = doc || patch`. Then it publishes the committed value to the cache before returning. Two concurrent updates compose because the second reads what the first committed. **Tested** with 30 concurrent blacklist additions that all survive. **Measured** about 4 ms per update on WSL2 localhost, which is the cost of three round trips and is paid only on staff commands.
- **Write keeps the cache correct.** A publish is accepted only if its `version` is newer than the cached one. A sweep that read version 5 cannot overwrite our own commit of version 6. The cache can only move forward.
- **Another process writes the database.** A script, `psql`, or the data migration inside `alembic upgrade head`. A `BEFORE UPDATE` trigger on `guild_settings` bumps `version` on every write by anyone, including a bare `UPDATE` that forgot to. A background task calls `refresh()` every 5 seconds (configurable). It selects the table, compares versions, and reloads the rows that moved. So a foreign write is visible to the bot within the sweep interval, with no extra connection to keep alive. **Tested** with a second `Store` on the same database and with a raw SQL `UPDATE`. `subscribe(kind, listener)` fires for foreign writes too, so a derived object (the ballchasing client built from `AuthToken`) rebuilds on a script's edit with no extra code. Since Phase 3b the API service needs no listener, because it reads `ApiUrl`, `ApiKey` and `League` from the cache on every call. `/dev update` closes and restarts the bot after migrating anyway, so a restart reloads everything.
- **Failure behaviour.** A document that fails validation (someone hand-edited garbage) is logged and the last good value stays cached. The sweep never crashes the bot. If the database goes down, settings reads keep working from memory and only state operations fail. Red had no such split.
- **Known sharp edges.** The sweep is poll-based, not push. A foreign write can be up to one interval stale. Rows are never deleted by the bot, so the sweep never evicts; to reset a guild, write the defaults back.

State tables have no cache at all. Each read is one indexed query on a table of a handful of rows. **Measured** 2 to 3 ms per one-shot query on WSL2 localhost (mostly `BEGIN`, the statement and `COMMIT`). No state read sits on the message or keystroke path. The nightly per-member role check takes one `snapshot()` before its loop. The `_check_ins` mirror, `_permfa_poll_locks` and the cog's second copy of the league id are deleted, so each piece of state has one owner. Phase 3b removed the league copy, and `bot.api.league_id()` reads the settings cache.

### State modules, and how each race is fixed

`rsc/db/state/*.py`. Each repository method is one transaction that it opens and closes itself. A caller cannot hold one across Discord I/O, and no session or row leaves the method. No `asyncio.Lock` remains in the data layer.

| Race | Structural fix | Evidence |
|---|---|---|
| **H-17** `CheckIns` duplicate and `list.remove` crash | Primary key `(guild_id, player_id)`. `add` is `INSERT .. ON CONFLICT DO NOTHING` and returns whether this call won. Expiry is `DELETE .. RETURNING`, no per-row remove. | Tested, 20 concurrent adds, one winner |
| **H-7** `DevLeagueRoleUsers` dropped entries | Primary key `(guild_id, user_id)`, `mark` is an idempotent insert. The other half of H-7 (signup never records the grant) is a behaviour fix in the ported callers, which already call `mark`. | Tested, 50 concurrent marks all present |
| `LLMUsage` lost increments | `INSERT .. ON CONFLICT DO UPDATE SET count = count + 1` for the guild bucket and then the user row, so locks are taken in one order. A new day inserts a new row, so the rollover reset disappears. | Tested, 60 concurrent questions, exact totals |
| `LLMUsage` cap overshoot (Phase 2c) | `reserve` adds `WHERE count < :cap` to each upsert, so the row lock and the cap test are one statement. A user-cap refusal rolls the transaction back, so the bucket's increment goes with it. `release` gives the question back on `AgentError`. | Tested, 25 concurrent reservations against a cap of 7, exactly 7 admitted |
| `Substitutes` lost update | Surrogate `id`. `add` is an insert, `remove(id)` is an idempotent delete. Natural unique key also rejects a double-submitted sub. | Sketch, not yet tested |
| `AnnouncedTrades` dedup | `claim` is `INSERT .. ON CONFLICT DO NOTHING` plus an in-transaction prune to the newest 200. Exactly one caller wins an id, even across processes. | Tested, 10 concurrent claims, one winner; prune keeps newest |
| Intent and activity "claim the run" | `dm_runs.run_no` compare-and-set. The admin's claim succeeds only if the last run is still the one they saw. The loser is told who ran it and when. A deliberate repeat is still allowed, it just cannot be blind. | Tested, 3 racing claims, one wins |
| Events cursor vs `/rsc events cursor` (extra) | `advance` is `UPDATE .. WHERE rev = :expected`. A poll in flight loses to an admin's move instead of overwriting it. | Tested |
| PermFAPoll per (guild, tier) lock | The poll row's `SELECT .. FOR UPDATE` in a short transaction serializes clicks, delivery callbacks, remind, close and sweep, across processes too. `start` runs the feature's `blocked` predicate under that lock, and the unique `(guild_id, tier_id)` key arbitrates the no-existing-row case. | Tested |
| `LobbyMessages` value lock | `record_dm` takes the lobby row `FOR SHARE` and inserts. `finish` takes it `FOR UPDATE`, reads and deletes the DMs, then deletes the lobby. A DM that loses the race gets `False` and edits itself Final, as the old `else` branch did. | Tested, concurrent `finish` and `record_dm` never lose a DM |
| Staff RMW (`LLMBlacklist`, `Thread.Groups`, `WelcomeRoles`) | `settings.update` under the row lock. | Tested |
| `_get_welcome_roles` rewriting on read | Removed. Reads never write. Stale role ids are filtered at read time. Pruning, if wanted, is an explicit `update`. | By construction |

The LLM daily cap overshoot was left out of the storage port and fixed in Phase 2c. Before that, `check_budget` read the count before the agent call and `record_usage` added to it afterwards, so concurrent questions could all pass (grounding, LLMUsage item 3). `check_budget` now reserves the question as its last step.

**Discord I/O stays outside the transaction.** Two places held a lock across it.

- *PermFAPoll sweep.* `begin_sweep` is a transaction that locks the poll, sets `closed_at` and returns the DM refs. The feature then edits the DMs with no transaction open. After each edit it calls `forget_dm`, one `DELETE` keyed by `poll_id`. `finish_sweep` is one `UPDATE`. If an admin starts a new poll for the tier meanwhile, the old poll's rows are gone (`ON DELETE CASCADE`) and those statements match nothing. The old "re-read under the lock and compare `poll_id`" step is the key. **Tested** with a poll replaced mid-sweep.
- *Lobby store.* The card is sent first, then `save` runs. Each DM is sent by the DM queue, then `record_dm` runs. Teardown edits Discord after `finish` returns. Every Discord call is before or after a single short transaction.

### Typed domain values across the boundary

Repositories take `guild_id: int` and return frozen dataclasses (`CheckIn`, `Substitute`, `PermFAPoll`, `Cursor`, `DmRun`, `LobbyRecord[C]`) with `int` ids and aware `datetime` instants. A naive datetime raises `ValueError` before it reaches asyncpg, which would otherwise encode it in the host's local zone. SQLAlchemy is Core only (`rsc/db/tables.py`), so there is no ORM session, identity map or lazy load to leak. `Database` is not exported from `rsc.db`. `rsc.db.tables` and `sqlalchemy` are banned outside `rsc/db`, `scripts/` and `tests/` through ruff's `flake8-tidy-imports.banned-api` (the exact glob syntax needs checking in the first PR; an `import-linter` forbidden contract is the fallback). No `typing.cast` anywhere. Narrowing uses `isinstance` and `match`. The one `assert isinstance(value, kind)` in `SettingsStore.get` is the narrowing that replaces a cast.

The enums the tables persist (`LobbyKind`, `LobbyTeam`, `PollResponse`, `PollDelivery`) move into the data layer and the features import them from there. That deletes a second definition, per migrate-callers-then-delete-legacy.

### Migrations are expand-only

Baseline `0001` runs `schema.sql` verbatim (split at top-level semicolons, because asyncpg takes one statement per execute). `tests/test_schema_matches_tables.py` runs alembic's `compare_metadata` between the migrated database and `rsc/db/tables.py` and fails on any difference. **Tested**, zero diff. `tests/test_no_select_star.py` forbids star-selects, because asyncpg caches prepared statements per connection and a star-select fails once after a migration adds a column under a running process. Rules for later revisions. Add tables, add nullable or defaulted columns, add indexes. Never drop, rename or retype in a release that the previous commit must survive. A new constraint goes in `NOT VALID`, then `VALIDATE`. A planned test lints new revisions for `drop_*`, `alter_column` and `rename` and requires a `# contract: <release>` marker.

**How a JSONB document evolves under that rule.** **Tested** in `tests/test_evolution.py` across three simulated commits against one row.

- *Add a key.* Add a field with a default. No migration. The previous commit ignores the unknown key (`extra="ignore"`). Old rows read the default. The previous commit's own writes are a top-level merge (`doc || patch`), so they never delete the new key.
- *Rename a key.* Never in place. Release N declares the new field with `validation_alias=AliasChoices(new, old)` and `mirrors = {new: old}`, and ships a data revision that copies old to new (`UPDATE .. SET doc = doc || jsonb_build_object('new', doc->'old')`). `update` writes both keys. A rollback to N-1 still reads a current `old`. Release N+1 drops the alias and the mirror, and the old key is inert data. An optional contract revision (`doc - 'old'`) ships only once nothing older than N+1 can run. A type change is a rename to a new key name.
- *Remove a key.* Stop reading it. The model ignores it. Every field has a default, so the previous commit never required it. Delete the data in a later contract revision, or never.
- *Guard rails.* `test_every_document_builds_from_nothing` fails the build if a field lacks a default. `tests/golden/<kind>.json` holds the previous release's document and must still parse.

### The importer

`scripts/import_red_settings.py`. Two layers. `parse(red)` is pure, Red's nested JSON in, an `ImportPlan` plus stale keys and anomalies out. `apply(db, plan)` is one transaction of upserts on natural keys. **Tested** on a Red-shaped fixture covering every group, including a second run that leaves identical rows. Default is a dry run that prints the report. `--apply` commits. `--groups Welcome,Thread` imports a subset, so Phase 2 can import each group as its call sites are ported.

| Red group and shape | Becomes |
|---|---|
| `GUILD`, `Admin` (8 keys), `Ballchasing`, `Combines`, `DevLeague`, `Events` (8), `LLM`, `Thread`, `Numbers`, `Transactions` (10), `Welcome` | `guild_settings` row per (guild, kind). Sparse document built from the stored keys only. A stored `null` means unset. An invalid value is dropped and listed. `LLMBlacklist: null` reads as empty. |
| `Admin.*DmLastSeason/Run/Executor` | `dm_runs` row if season and run are both present. Unix seconds become an aware instant. A half-filled pair is listed. |
| `PermFAPoll[guild][tier]` | `permfa_polls` (key is `PollId`; `Recipients` keys go `str` to `int`; unix seconds to instants), `permfa_recipients`, `permfa_dm_messages`. No `PollId` or `TierId` skips the record and lists it. An answer with no time is stamped with the poll's creation time and listed. |
| `LLMUsage[guild][user or 0]` | `llm_usage`, `day` parsed to a `date`. Counts with no valid day are listed. |
| `FreeAgents.CheckIns` | `fa_checkins`. `str(datetime)` with a space and offset parses with `fromisoformat`. Duplicate players (H-17 evidence) keep the earliest and are listed. |
| `Transactions.Substitutes` | `substitutes`. The natural key makes the upsert idempotent. A missing `tier` is `NULL`. |
| `Transactions.AnnouncedTrades` | `announced_trades`, inserted in stored order so `seq` keeps newest last. Trimmed to 200. |
| `Events.ConfirmedId/ConfirmedCreatedAt/SeenIds/TotalProcessed` | one `event_cursors` row, only if the guild was bootstrapped. A bad timestamp becomes unset and is listed. |
| `DevLeague.DevLeagueRoleUsers` (`null` or list) | `devleague_role_users` rows. |
| `Combines/DevLeague.LobbyMessages` | `lobbies` (card JSONB as stored) and `lobby_dms`. A non-numeric lobby id is listed. |
| Unregistered group (`GLOBAL`), non-numeric guild id (`nickmdev`), stale keys (`SimilarityCount`, `RapidApi`, ...) | not imported; each listed in the report so the 552 production keys are all accounted for. |

Re-running over a database the bot has since changed resets imported settings to the export. That is why the default is a dry run. A guard against importing over live data is an open question.

**A hand-synced list to watch.** `SETTINGS_MAP` (Red key to field) is hand-written once and reused by the codemod. `tests/test_settings_map_coverage.py` fails when a key is unmapped. It compares the map against `scripts/red_schema.py`, the 89 keys the cog registered, frozen by `docs/plans/red-migration/evidence/dump_red_schema.py` just before Phase 2b deleted the registrations.

### Tests

`tests/conftest.py`. Every test gets its own real PostgreSQL database and nothing is mocked. A session-scoped fixture builds a template database by running the real `alembic upgrade head` in a subprocess, exactly as `/dev update` does. Each test clones it with `CREATE DATABASE .. TEMPLATE`, a file copy. The `store` fixture opens a `Store` with the sweep off. A `second_store` fixture is a second process's view of the same database. Concurrency tests use `asyncio.gather` over real pooled connections. CI uses a `postgres:17` service container, and local runs use the compose `db` service. This replaces five hand-written Config fakes (about 120 storage-semantic tests in 10 files) with the real thing, and removes `test_lobby_lifecycle.py`'s use of Red's private `_drivers`.

### Interface depth

The public surface is `Store` with `settings` (`get`, `update`, `subscribe`, `refresh`) and nine repositories with 2 to 10 operations each, each named for a domain act. Behind it sit transactions, row locks, upserts, JSON diffing, the cache and its sweep, version ordering, instant and id typing, and the dialect. Callers never coordinate several calls to finish one operation, with one honest exception. The PermFA sweep is three calls (`begin_sweep`, `forget_dm`, `finish_sweep`) because Discord I/O must sit between them. That is temporal decomposition, kept deliberately and documented in the module. A key has exactly one home, decided by the table above, so there is one way to read and one way to write each thing.

Module map.

```
rsc/db/engine.py            DatabaseConfig, Database (private)        rsc/db/store.py     Store
rsc/db/tables.py            Core tables (private)                     rsc/db/_util.py     aware()
rsc/db/settings/base.py     Settings, Snowflake, IdList, Secret, TimeZone, FrozenMap
rsc/db/settings/docs.py     the 11 documents                          rsc/db/settings/store.py   SettingsStore
rsc/db/state/               checkins substitutes devleague_roles dm_runs llm_usage trades
                            event_cursor permfa lobbies
migrations/                 env.py (async), versions/0001_baseline.{py,sql}
scripts/import_red_settings.py       tests/ conftest + 8 test modules
```

Implemented and tested in the sketch. Settings store, all race-critical repository methods, PermFA, lobbies, importer, baseline migration, fixtures. `raise NotImplementedError` bodies remain for plain reads and trivial writes (`CheckIns.remove/set_visible/clear`, `Substitutes.due/remove/in_guild`, `PermFAPolls.in_guild/find/mark_reminded/close`, `LobbyBook.get/open_ids`, `LlmUsage.prune`, `AnnouncedTrades.contains`).

## Synthesis decision

Two candidates were sketched and tested against a real PostgreSQL 17. Candidate 1 gave every feature its own typed table and its own store, and kept the cache fresh with LISTEN/NOTIFY. Candidate 2, this design, became the base. It has one `Store` entry point instead of eleven store attributes, and a new setting needs no migration. Its version sweep with `subscribe()` also keeps derived objects such as the API client current after a script edits the database, which candidate 1 left stale until the next `setup()`. More of it was implemented and tested: 59 tests against candidate 1's 26 checks.

No cross-model judge ran. The configured judge pool is the same model family as the orchestrator, and a same-family judge is not allowed.

Taken from candidate 1:

- `SettingsStore.update` and the PermFA mutation path raise `TypeError` for an async callback or an awaitable result, so Discord I/O cannot run inside a transaction.
- `tests/test_migrations.py` holds the expand-only lint. It rejects a drop or rename without a `CONTRACT` marker, a type or name change, and a NOT NULL column without a server default. It also runs `alembic check`.
- `tests/test_store_boundaries.py` fails the build when code outside `rsc/db/`, `scripts/` and `tests/` imports `sqlalchemy`, `asyncpg` or `rsc.db.tables`. It replaces the ruff `banned-api` idea in the Shape section, and answers the open question about it.
- Bot sessions set `lock_timeout` to 2 s and `statement_timeout` to 10 s. Migrations set `lock_timeout` to 5 s.

Taken later, in Phase 2c. Candidate 1 reserved an LLM question before the agent runs and released it on failure, which closes the cap overshoot. The operator accepted the one change members can see: an answer that crashes outside the `AgentError` path still costs one question.

Changed during implementation:

- `CombinesApi` is stored as `api_url`, a plain string, because it is a URL and not a credential.
- `SettingsStore.get` narrows with a check that raises `TypeError`, because production runs `python -O`, which strips `assert`.
- The importer keeps one ledger entry per stored key and exits 1 if a key is unaccounted. Its upserts skip rows that already match, so a second `--apply` changes no rows and bumps no versions. Since Phase 2c the second run also needs `--force`, because `--apply` refuses a database that already holds rows. It reports every repair as an anomaly and prints no values.
- `STATE_KEYS` lists the PermFAPoll and LLMUsage keys, and `tests/test_settings_map_coverage.py` checks that all 89 registered keys map exactly once.
- `PermFAPolls.start` no longer answers a unique-key conflict with its own text. The loser runs again, so the feature's `blocked` check judges the winner's poll and staff see the same "already open" message as before.
- `LLMSettings.blacklist` is an ordered `IdList`, not a `frozenset`, because `/llm blacklist show` and `/llm settings` list channels in the order staff added them. `add` appends only if the channel is absent. `IdSet` had no other user and is gone.

## Tradeoffs accepted

- We accept up to one sweep interval (5 s) of staleness for a foreign writer's settings change, in exchange for no LISTEN/NOTIFY connection, no reconnect logic and no extra failure mode. Own writes are read immediately.
- We accept that settings are documents, so the database cannot enforce "this channel id is a channel". Pydantic does, at load and write. A typo in a key cannot happen (`replace` rejects unknown names), but a raw SQL edit can put bad data in, and the store keeps the last good value rather than crashing.
- We accept that `settings.update` takes a lambda, a little noisier than `set_x(value)`. In exchange there is one write verb, composition under a row lock, and no stale-cache write.
- We accept deleting about 110 pass-through accessors and the 26 test files that patch them by name. Tests move to the real-database fixture. This is churn, bought to avoid keeping a shallow pass-through layer that would stay a second way to do the same thing.
- We accept that PermFA recipients and DM refs are child rows, so reads load a poll in three queries (poll, recipients, refs). Polls have at most about 34 recipients. The cost is small and the structure removes the whole-record rewrite.
- We accept no cache on state. Each read costs a round trip (2 to 3 ms measured). That is fine because no state read is on a per-message or per-keystroke path. If one becomes hot, its repository gets a read-through inside itself, not a mirror beside it.
- We accept that `llm_usage` keeps one row per user per day instead of overwriting. Growth is users times active days, tiny at 132 rows today. Since Phase 2c the retire-audit loop calls `prune` for each guild once a day and keeps 90 days.
- We accept that `PermFAPoll`'s unix-second integers become aware datetimes, so the embeds that interpolate `<t:{expires_at}:F>` change to `format_dt(...)` or `int(dt.timestamp())`. This is a visible diff at about ten sites and not a behaviour change.
- We accept that secrets stay plain text in the database, as in Red's JSON. `SecretStr` only stops accidental logging.
- We accept that `Substitute.date` and `CheckIn.date` become one instant (`timestamptz`), where Red stored a string carrying the guild's offset. Calendar-day comparisons use the guild zone, as the loops already do.

## Alternatives considered

- **A Red-style key-value table, `(group, identifiers, key, value jsonb)`.** Smallest port and the importer is trivial. It loses on depth. Every race stays (a list value is still read, edited and rewritten), there is nothing for the database to enforce, and callers still coordinate read and write themselves. It moves Red's weakness into Postgres.
- **All relational, one typed column per settings key.** Strongest typing in the database. It loses because 58 scalar keys across 11 groups would mean a migration for every added setting, which fights expand-only, and the hot-path cache would still be needed. Rename and removal become column work that the previous commit has to survive. A JSONB document gives the same validated shape with evolution handled in code.
- **One JSONB document per guild, everything inside.** Simplest schema. It puts counters and sets back inside a document, so every runtime write rewrites and locks the whole guild, and it recreates H-17 and H-7 under a row lock instead of removing them.
- **LISTEN/NOTIFY invalidation instead of a version sweep.** Faster visibility (milliseconds). It adds a dedicated connection that must reconnect, a trigger payload contract, and a failure mode where a silent drop leaves the cache stale forever unless a sweep exists anyway. The sweep alone is correct, so the push is an optimization I would add only if 5 s ever hurts.
- **Read-through TTL cache.** Bounded staleness without a trigger. It makes every first read after expiry do I/O on the hot path and leaves a window where our own write is invisible unless we also write through. A complete cache with a version has no miss.
- **ORM declarative models with `AsyncSession`.** The conventional choice. It loses here because nothing needs an identity map or unit of work, and session-bound rows are exactly what must not leak. Core with frozen dataclasses has less to misuse.
- **Keep the accessors and re-implement them over the store.** Least test churn. It keeps a shallow pass-through layer, so a caller can reach a setting two ways, and an agent copying the nearest example may take the old one.
- **Mirror state in memory (keep `_check_ins`).** Fast reads. It is split ownership: two writers' view of one set. Deleted.
- **Advisory locks or `SERIALIZABLE` for the claims.** Works but hides the invariant in a lock protocol. A primary key or a compare-and-set column states it in the schema, where the next reader sees it.
- **Reserve-then-settle for the LLM caps.** Closes the overshoot. Left out of the storage port and added in Phase 2c.

## Open questions and risks

- Is a poll-based 5 s sweep acceptable for foreign writes, or does an operator expect `psql` edits to land instantly? If instant, should the `NOTIFY` push be added on top of the sweep?
- Answered in Phase 2c. The LLM caps use reserve-then-settle (increment before the agent call, release on `AgentError`). It closes the cap overshoot and counts a question that crashes mid-flight.
- Answered in Phase 2c. `--apply` refuses a database that holds a row in any table the importer writes, and `--force` imports over them.
- Does production hold the invariants the new constraints assume? Examples are one check-in per player, `response` and `responded_at` both set or both null in every recipient, and `mmr` fitting an `int`. The importer lists violations, but the first production dry run is the real test, and a violation may mean loosening a constraint.
- `ck_permfa_recipients_answered` and the one-live-poll-per-tier key encode today's behaviour. Is that the intended product rule, or should a tier be allowed several open polls?
- `rsc/info.json` says the cog stores no user data, while this schema stores user ids in eight tables. Does the statement change before the schema ships (grounding finding 10)?
- Should secrets be encrypted at rest now (`pgcrypto` or an app key), or stay plain as in Red?
- Is `llm_usage` history worth keeping beyond the 90-day prune, for cost reporting?
- The ruff `banned-api` glob syntax for `sqlalchemy.*` is unverified. Is `import-linter` already acceptable as the fallback?
- Answered in Phase 2c. The retire-audit loop (daily 09:00) calls `llm_usage.prune` for each guild.
- Will `asyncpg` ever sit behind PgBouncer? Nothing here uses `LISTEN`, but prepared statements would need `statement_cache_size=0`.

## Next implementation step

Land the scaffold as its own commit (`rsc/db/`, `schema.sql`, the baseline revision, `conftest.py`, `compose.yaml` wiring and the CI service container) with the 59 sketch tests, then port the 58 settings keys with the accessor codemod, one feature group per commit.
