# Phase 2b handoff

Phase 2b ports the remaining Red Config calls onto `self.store` and then deletes Red Config from the code. The goal and the decided rules are in the brief that started this work. In short: use each repository's atomic operation, delete the in-memory mirrors and the read-modify-write helpers, keep Discord I/O outside every transaction, keep member-visible behaviour the same, and add one commit per state area with every gate green and the bot still loadable on Red. Read [plan.md](plan.md), [data-layer.md](data-layer.md) and [validation.md](validation.md) first.

Development paused on 2026-11-04 at a clean boundary and resumed on 2026-11-10, after trunk was merged in at `cf6b812` (the lobby queue, `ae8ce58`). **Phase 2b is done.** The last commit is the one that adds `scripts/red_schema.py`.

## Commits so far

`scripts/red_remaining.py` reported 38 "Red Config calls" at the start (360be79).

| Commit | Area | Config calls after |
|---|---|---|
| 94707c8 | FreeAgents check-ins | 36 |
| 5b6681c | DevLeague role users | 34 |
| 6732269 | AUDIT H-7 behaviour fix (Dev League grant recorded) | 34 |
| b2be6d5 | AUDIT.md marks H-7 and H-17 resolved | 34 |
| c94d4e6 | LLM usage and LLMBlacklist | 27 |
| 8798fe1 | Trades and Substitutes | 21 |
| c628939 | Events cursor | 14 |
| 9a168bf | DM runs | 6 |
| 44122b1 | PermFA | 3 |
| 9d32548 | Lobbies | 1 |
| (the commit after 9d32548) | Red schema snapshot, Config deleted | 0 |

The test count went from 2479 at the start to 2499 at c628939. The trunk merge at cf6b812 brought it to 2533, DM runs to 2537, PermFA to 2539, and lobbies to 2541. The final commit kept it at 2541.

## Done: DM runs

The four `_get/_set_*_dm_last_run` accessors are gone. `/admin intents dm` and `/admin inactivecheck dm` read `store.dm_runs.last` for the warning and render the time with `discord.utils.format_dt(run_at, "F")`, the same `<t:{int}:F>` text. After the confirm they call `store.dm_runs.claim(seen=last, ...)`. On `Superseded` they replace the prompt with a red error, "<@{executor}> just queued these DMs. Run the command again to see the warning and resend.", and queue nothing. That is the intended race fix. The uncontended path is unchanged for staff. The `register_custom` defaults in `rsc/admin/admin.py` stay until the final commit.

Tests. `tests/test_inactive_check_dm.py` gained an `admin_store` fixture (the real store with `activity_check_msg_id` seeded). Every test that reaches the last-run read now uses it. The short-circuit, fetch and embed tests keep `MemoryStore`. `test_decline_queues_nothing` asserts `dm_runs.last(...) is None` instead of a mocked setter. `test_duplicate_run_warning` seeds a real run and also checks `by <@999>`. `test_run_claimed_before_queueing` reads `dm_runs.last` inside `enqueue`, so it proves the claim lands before the first DM. Added `test_no_warning_for_a_previous_season` and `test_concurrent_confirm_loses_and_queues_nothing`. `tests/test_intent_dm.py` gained `TestDmRunTracking` with the intent command's warning test and its concurrent-confirm test.

## Done: PermFA

`rsc/admin/permfa_poll.py` now runs on `store.permfa_polls`. Its own `PollResponse`, `PollDelivery`, `PollRecipient` and `PermFAPoll` are gone, and the feature and `rsc/admin/views.py` import them from `rsc.db.state.permfa`. `_permfa_poll_locks`, `_permfa_poll_lock`, `_get_permfa_poll(s)`, `_find_permfa_poll` and `_save_permfa_poll` are deleted. `_now()` returns an aware datetime, and every `<t:{int}:X>` in the embeds is `discord.utils.format_dt`, which renders the same text. `permfa_poll_click`, `_permfa_poll_on_result` and `_record_permfa_poll_delivery` lost their unused `tier_id` parameter. The precheck still reads by (guild, tier) and compares the poll id. `POLL_CONFIG_GROUP`, `defaults_poll` and the two registration lines stay until the final commit. `rsc/core.py`'s `setup_permfa_poll_timers` and `cancel_permfa_poll_timers` calls are unchanged.

One data-layer change. `PermFAPolls.start` answered a unique-key conflict (two admins, no existing row) with its own text, "Another admin just started a poll for this tier." Staff saw "A PermFA conversion poll for **Elite** is already open until ..." in that race before. Now the loser runs `start` again, so the feature's `blocked` check judges the winner's poll and the text is unchanged. data-layer.md records it.

The sweep calls `begin_sweep`, edits each DM with no transaction open, calls `forget_dm` after each edit, then `finish_sweep`. The old sweep stopped if the poll was replaced mid-sweep. The new one keeps editing the old DMs, because `forget_dm` and `finish_sweep` match nothing. A replacement cannot happen anyway, because `start` is blocked until `dms_cleaned`.

Tests. `tests/test_permfa_poll.py` dropped the Red `Config` import and the `FakeGroup` fake. Tests that read or write a poll use the real `store`. `_store` brings a poll to a state through the repository's own calls (`start`, `record_delivery`, `answer`, `mark_reminded`, `close`, `finish_sweep`), not raw SQL. Every assertion was kept, with datetimes for the old integers. `test_round_trips_through_dict`, `test_defaults_only_record_is_no_poll` and `test_tolerates_missing_keys` were deleted, because `to_dict`, `from_dict` and the Red record shape are gone. Parsing Red's records is the importer's job, and `tests/test_import_red_settings.py` covers a record with no `PollId` or `TierId`. Added: concurrent clicks and deliveries from ten recipients lose nothing, a click and a late DM during the sweep's edits are answered at once, two admins starting a poll at once (one starts, the other sees "already open"), a repeat reminder's warning text, a poll closed while the reminder was being confirmed, and `<t:...>` text checks on the click, closed, results and started embeds.

## Done: Lobbies

`LobbyLeague.store(guild)`, which returned a Red `Group`, is now the `LobbyLeague.book` property, `self.cog.store.lobby_book(self.kind, LobbyCard)`. The subclasses' `store` methods are gone, and no `redbot.core.config.Group` import remains. `rsc/combines/lobby.py` lost the `LobbyMessages` model and `lobby_messages`. `post_lobby` sends the card, then calls `book.save`. `_record_dm` calls `book.record_dm` after the DM is sent and edits the DM to Final when it returns False. `finish_lobby` calls `book.finish` and then edits Discord, and like before it falls back to the entry it was given when another teardown already finished the lobby. The trunk's two queue reads moved too: `has_card` in `create_channels` is `book.get(...) is not None`, and `open_lobbies` adds `book.open_ids(...)`. `LobbyKind` and `LobbyTeam` are no longer defined in `rsc/combines/views.py`; it imports them from `rsc.db.state.lobbies`, as the features do.

One edge case reads differently. A saved card that no longer validates used to count as "has a card", so creation skipped posting one. `book.get` returns None for it (and logs it), so creation now posts a fresh card over it. No member sees a difference unless the stored card is corrupt.

Tests. The behaviour assertions in `tests/test_lobby_runner.py`, `tests/test_lobby_lifecycle.py` and `tests/test_devleague_runner.py` are unchanged. Their storage setup changed, because it stubbed Red Config. The runner rig now takes the real `store`, seeds cards with `Rig.save_card`, and the teardown tests save a real card instead of patching `lobby_messages`. `TestAnnounce.test_posts_the_card_for_this_system` checked the Config group name, and now checks that the book `post_lobby` gets saves where this system reads. The lifecycle test dropped Red's private `_drivers`, `data_manager` and `config` modules and runs on the real store. It lost one assertion, `not store.LobbyMessages.get_lock().locked()`, because Red's value lock no longer exists. `tests/test_lobby_card.py` dropped the `_Value` lock fake. `test_round_trips_through_json` became `test_round_trips_through_the_database`. The two `store()` tests in the runner tests became book tests that save through the league and read the kind's book. Added `test_dm_recorded_after_the_entry_was_read_is_edited_too` and `test_dm_delivered_during_teardown_turns_final_exactly_once` (20 lobbies, each racing `finish_lobby` against a DM's `record_dm`, each DM edited exactly once). `tests/test_startup.py` needed no change.

## Done: the final commit

1. `docs/plans/red-migration/evidence/dump_red_schema.py` read every `init_custom`, `register_guild` and `register_custom` call at `9d32548` with `ast` and wrote `scripts/red_schema.py`: 14 groups, 89 keys, each group's identifier depth and defaults, in a frozen `RedGroup`. The output was checked equal to what the old coverage test read from the code. The generator stays with the evidence, because it finds nothing now.
2. `tests/test_settings_map_coverage.py` reads `RED_SCHEMA` instead of parsing the code. `scripts/import_red_settings.py` derives `DEPTH` from it and treats a group as registered when it is in `RED_SCHEMA`.
3. Deleted: `self.config`, `Config.get_conf` and `register_guild` in `rsc/core.py`, every `init_custom` and `register_custom`, the `defaults_guild`, `defaults_usage`, `defaults`, `defaults_poll` and `POLL_CONFIG_GROUP` constants, the `CombineSettings`, `DevLeagueSettings` and `LLMUsageRecord` TypedDicts in `rsc/types.py`, and `config: RedConfig` on `RSCMixIn`. A script removed the registrations and defaults by AST. Three why-comments that sat on deleted defaults moved to where the value lives now: the trade switches and the welcome default to `rsc/db/settings/docs.py`, the cursor watermark to `rsc/db/state/event_cursor.py`. The `# Config` section headers became `# Settings`.
4. Tests. `TestTransactionDefaults` asserted the Red `defaults` dict. It now asserts the same values on `TransactionSettings()`, and that a new guild has no substitutes. `test_welcome.py`'s default check reads `WelcomeSettings().status`.
5. The cog still constructs and loads on Red without a Config. `RSC(bot)` builds with `store` and no `config` attribute.

`scripts/red_remaining.py` reports 0 "Red Config calls". The redbot imports left are the runner-level ones Phase 3 removes: `redbot.core.bot.Red` (7, two of them in tests), `redbot.core.app_commands` (39, with `commands` in 5), `redbot.core.app_commands.Transform` (3) and `redbot.logging.RotatingFileHandler` (1).

## Remaining areas, in order

1. DM runs. Done, see above.
2. PermFA. Done, see above. `rsc/admin/permfa_poll.py:979, 983, 996` are the Config reads and writes. `_permfa_poll_locks` and the per-(guild, tier) lock helper go. Use `store.permfa_polls` (`start`, `answer`, `record_delivery`, `mark_reminded`, `close`, `begin_sweep`, `forget_dm`, `finish_sweep`). The sweep edits DMs between `begin_sweep` and `finish_sweep` with no transaction open, as data-layer.md describes. Timestamps become aware datetimes. Every embed that showed `<t:{int}:F>` must render the same text through `discord.utils.format_dt` or `int(dt.timestamp())`. `tests/test_permfa_poll.py:8,40` imports Red `Config` and has a custom-group fake. Move it to the real store. `rsc/core.py` setup calls `setup_permfa_poll_timers` and `cog_unload` calls `cancel_permfa_poll_timers`, so check both. Also check where the feature defines its own `PollResponse` and `PollDelivery` enums. data-layer.md says the features import them from `rsc.db.state.permfa`.
3. Lobbies. Done, see above. `rsc/combines/runner.py:30` and `rsc/devleague/runner.py:28` return a Red `Group`. `rsc/lobbies/runner.py:20`, `rsc/combines/lobby.py:14`, `rsc/combines/runner.py:6` and `rsc/devleague/runner.py:6` import `redbot.core.config.Group`. Port onto `store.lobby_book(LobbyKind.COMBINE or DEV_LEAGUE, CardType)` with `save`, `record_dm`, `finish`, `get` and `open_ids`. The card is sent before `save`. A DM is recorded after it is sent. Teardown edits Discord after `finish` returns. `tests/test_lobby_lifecycle.py:20-22,50` uses Red's private `_drivers`, `data_manager` and `config` modules, and `tests/test_lobby_card.py:201` has a value-lock fake. Replace both with the real store.
4. Final commit. Done, see above.

## The final commit

1. Before deleting anything, generate `rsc/db/importer/red_schema.py` (or a similar module in the importer package). It holds the groups, identifier depth, keys and defaults that the code registers today. Its module docstring names the commit it was generated from. Generate it with a script from the live `register_*` and `init_custom` calls, not by hand.
2. Point `tests/test_settings_map_coverage.py` and `scripts/import_red_settings.py` at the snapshot. Today the coverage test reads the `register_*` calls from the code. The importer still has to read production's Red JSON at cutover.
3. Delete `self.config`, `Config.get_conf` in `rsc/core.py:151` and `register_guild` beside it, every `init_custom` and `register_custom`, the `defaults*` dicts that only fed registration, the leftover TypedDicts in `rsc/types.py` (`LLMUsageRecord`, `DevLeagueSettings` and any others only used for registration), and the `RedConfig` type on `RSCMixIn` in `rsc/abc.py`.
4. `scripts/red_remaining.py` must then report 0 "Red Config calls".

## Why registrations stayed until the final commit

`tests/test_settings_map_coverage.py` reads the registered keys from the code's `register_*` calls, so deleting one breaks the gate. Each area commit therefore ports every call site but leaves its registration. `init_custom` and `register_custom` do not match the `red_remaining.py` pattern, so the count still falls per area.

## Discoveries and decisions

- `IdList` already existed in `rsc/db/settings/base.py` (for WelcomeRoles). The blacklist now uses it, and `IdSet` had no other user, so it was deleted. data-layer.md records this under "Changed during implementation".
- The importer needed no code change for the ordered blacklist, because pydantic parses the list straight into the tuple. Its test now imports `[33, 31, 32]` and checks the order. `tests/golden/settings/llm.json` now holds `[702, 701]`, an order the old sorted `IdSet` would have rewritten, so the golden test pins the new contract.
- `/llm blacklist add` on a listed channel still replies with success and leaves the list unchanged. `rm` on an unlisted channel replies with a red error embed: "<#id> is not on the LLM channel blacklist."
- H-7. The Dev League role was granted at four sites: `/signup` (`rsc/members/members.py`), admin sign-up (`rsc/admin/members.py`), the nightly sync, and the single-member sync (`rsc/admin/sync.py`). Each one's `should_get_devleague_role` check became `add_devleague_role = await self.store.devleague_roles.mark(guild.id, member.id)`. That is one line, an atomic claim that records the member and returns whether this call was first. The tradeoff is that the member is recorded before the role is added, so a failed role add (or a missing "Dev League Interest" role) is not retried automatically. `/devleague optin` still works. This is documented in docs/modules/devleague.md and AUDIT.md.
- The cut path (`rsc/transactions/transactions.py`, around line 800) still calls `should_get_devleague_role(interaction.user)`. It checks the executor, not the cut player. It grants nothing, because `update_cut_player_discord` ignores the flag (docs/modules/transactions.md already notes this). It was left alone and is out of scope.
- The H-7 tests fail on the pre-fix code, but they fail because the stubbed mixin's abstract `should_get_devleague_role` returns None. With the real implementation, the pre-fix code would return `[True, True]` instead of `[True, False]`.
- The trade handler now checks the age before the claim. In the old code a too-old trade was never recorded, and the new order keeps that. The only difference is the log line when a trade is both too old and already announced.
- The FA expiry loop now walks `self.bot.guilds` instead of the deleted cache's keys. `setup()` already ran for every guild in `bot.guilds`, so the set is the same.
- `Substitutes.remove` now takes the `Substitute` instead of an id, because `Substitute.id` is `int | None` and the callers could not narrow it without a cast. `Substitutes.clear(guild_id)` was added for `/transactions tools clearsublist`.
- `usage_day` now returns a `date`.
- The events cursor. A guild with no `event_cursors` row has never bootstrapped, which replaces the old "ConfirmedId is 0 and no timestamp" test, and `_parse_dt` is deleted. The backlog skip keeps the previous `confirmed_created_at` when the newest event has none, as the old code did. `/rsc events status` shows 0, "Never", 0 and 0 for a guild with no row, as before.
- Two tests seed rows with raw SQL through `store._db`, following the precedent in `tests/test_db_settings_evolution.py`. They are the LLM budget tests in `tests/test_llm_budget.py`, which need counts up to 9999.
- The `docs/configuration.md` state table now says where each key lives. It names the PermFA and lobby Red groups until those ports land.

## Replaced tests before the 2026-11-10 resume

The tests replaced since then are listed in each "Done" section above.

- `tests/test_freeagents.py`: 17 tests asserted the `_check_ins` cache and the mocked `_get_check_ins` and `_save_check_ins`. They were replaced by 13 tests that drive `/freeagent availability`, `checkin`, `checkout`, the clear commands and the expiry loop against the real store. One of them is the H-17 race: two confirms run under `asyncio.gather`, both pass the gate, and one row is stored.
- `tests/test_startup.py`: `test_populates_fa_cache_without_api_config` was deleted because the cache is gone. One assertion on `_populate_free_agent_cache` was dropped, and the ballchasing assertion stays.
- `tests/test_llm_budget.py`: the `FakeRecord`, `FakeValue` and `FakeConfig` classes were replaced by the real store. Three tests were added: recorded questions count toward both caps, 40 concurrent `record_usage` calls lose nothing, and a new day reads zero.
- `tests/test_trade_announce.py`: the `FakeValue`, `FakeGroup` and `FakeConfig` classes and the `trade_settings` dict were replaced. Process tests use the real store, and render tests use `MemoryStore`. Added a concurrent same-trade test and not-recorded assertions on the stale path.
- `tests/test_transactions.py`: `TestGetSub` and `TestSubExpiryWithoutSubbedOutRole` used mocked `_get_substitutes` and `_rm_substitute`. They now use the real store. Added expiry-loop, sublist and clearsublist tests, plus one where a sub stored during the loop survives.
- `tests/test_events_poller.py`: the Red `Config` fake and the Red-keyed dict were replaced by the real store, with every assertion kept. Added a test where an admin cursor move during a poll wins, and two status tests.
- `tests/test_members.py`: the signup stub now stubs `store.devleague_roles.mark` instead of `should_get_devleague_role`.
- `tests/test_db_races.py`, `tests/test_db_settings.py`, `tests/test_import_red_settings.py` and `tests/test_db_state.py` were updated for the tuple blacklist and the new `Substitutes` methods.

## Verify the current state

```
cd /home/xentrick/dev/rsc-migrate-off-red
unset VIRTUAL_ENV
uv run ruff check .
uv run ruff format --check .
uv run ty check
uv run pytest -n auto
uv run python scripts/red_remaining.py -v
```

All gates pass at the end of Phase 2b with 2541 tests. The Config count is 0.

## Gotchas

- The shell aliases `rm`, `cp` and `mv` to their `-i` forms, which hang forever on a prompt. Always write `\rm -f`, `\cp -f` and `\mv -f`.
- Run `unset VIRTUAL_ENV` before `uv`.
- Type-check with `uv run ty check`, never mypy. Do not use `typing.cast`.
- Never stage `docs/plans/red-migration/decisions.tsv` (the orchestrator's). Stage files by name. The user committed their `docs/configuration.md` edit in `2e84968`, so that file is updated with each port now.
- Database tests start a throwaway PostgreSQL cluster per pytest worker with the local `initdb`. A system PostgreSQL 17 also runs on this machine. It is not a test cluster, so leave it alone.
- ty flags `mock.await_args.kwargs` when the mock is typed as `AsyncMock`. Narrow `await_args` with `assert ... is not None` first.
- `IdList` and `StrSet` take a list when you call `Settings.replace`, because `replace` revalidates.
- Do not start the Discord bot.
