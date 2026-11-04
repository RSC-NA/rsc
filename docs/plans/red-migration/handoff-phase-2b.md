# Phase 2b handoff

Phase 2b ports the remaining Red Config calls onto `self.store` and then deletes Red Config from the code. The goal and the decided rules are in the brief that started this work. In short: use each repository's atomic operation, delete the in-memory mirrors and the read-modify-write helpers, keep Discord I/O outside every transaction, keep member-visible behaviour the same, and add one commit per state area with every gate green and the bot still loadable on Red. Read [plan.md](plan.md), [data-layer.md](data-layer.md) and [validation.md](validation.md) first.

Development paused on 2026-11-04 at a clean boundary. No work in progress is uncommitted.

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

The test count went from 2479 at the start to 2499 at c628939.

## Area in progress: DM runs (nothing edited yet)

DM runs means the Admin `IntentDmLast*` and `ActivityCheckDmLast*` triples, onto `store.dm_runs` ([dm_runs.py](../../../rsc/db/state/dm_runs.py)). The code was read, but nothing was changed.

Call sites:

- `rsc/admin/admin.py:397-419` holds the four accessors `_set_intent_dm_last_run`, `_get_intent_dm_last_run`, `_set_activity_check_dm_last_run` and `_get_activity_check_dm_last_run`. Delete them.
- `rsc/admin/intents.py:523` reads the last run for the warning, and `:546` claims the run after the confirm.
- `rsc/admin/inactivity.py:644` reads, and `:667` claims.

The planned port:

1. Read with `last = await self.store.dm_runs.last(guild.id, DmRunKind.INTENT)` (or `ACTIVITY_CHECK`). Warn when `last and last.season == season.number`. Render the time with `discord.utils.format_dt(last.run_at, "F")`, which produces the same `<t:{int}:F>` text as today.
2. After the confirm, call `self.store.dm_runs.claim(guild.id, kind, seen=last, season=season.number, executor_id=interaction.user.id, now=datetime.now(UTC))` and match on `Claimed` or `Superseded` (both in `rsc.db.state.dm_runs`). On `Superseded(current)`, call `interaction.edit_original_response(embed=ErrorEmbed(...), view=None)` and queue nothing. The data-layer.md example text is "<@{current.executor_id}> just queued these DMs. Run the command again to see the warning and resend."
3. Behaviour note for the report. In the uncontended path staff see exactly what they see today. Only the losing admin of two concurrent confirms sees the new error, where today both would DM everyone. That is the race fix the brief decided, not an extra change, but name it in the final report.
4. Keep the `register_custom` defaults in `rsc/admin/admin.py:49-59` until the final commit (see "Why registrations stay" below).

Tests to change:

- `tests/test_inactive_check_dm.py:70` `_mock_cog` stubs `_get_activity_check_dm_last_run`, and lines 185, 216 and 217 assert on `_set_activity_check_dm_last_run`. Move the tests that run `dm_cmd` past the last-run read onto the real `store` fixture. Seed `AdminSettings(activity_check_msg_id=MSG_ID)` with `await store.settings.update(...)` in an async fixture. Tests that never reach the read (`fetch_missing`, the short-circuit tests, the embed tests) can keep `MemoryStore`.
- Replace `test_decline_queues_nothing`'s `assert_not_awaited` with `dm_runs.last(...) is None`. In `test_duplicate_run_warning`, seed a run with `run_at=datetime.fromtimestamp(1700000000, UTC)`, executor 999, and keep the `<t:1700000000:F>` assertion. In `test_run_claimed_before_queueing`, give `enqueue` a side effect that reads `dm_runs.last` so the test proves the claim lands before the first DM.
- Add a supersede test. Make `confirm_view.wait`'s side effect claim a run as another admin, then assert that nothing was enqueued and the final embed names that admin.
- `tests/test_intent_dm.py` has no test for the intent DM command's run tracking. Add an equivalent pair, or note the gap.

## Remaining areas, in order

1. DM runs (above).
2. PermFA. `rsc/admin/permfa_poll.py:979, 983, 996` are the Config reads and writes. `_permfa_poll_locks` and the per-(guild, tier) lock helper go. Use `store.permfa_polls` (`start`, `answer`, `record_delivery`, `mark_reminded`, `close`, `begin_sweep`, `forget_dm`, `finish_sweep`). The sweep edits DMs between `begin_sweep` and `finish_sweep` with no transaction open, as data-layer.md describes. Timestamps become aware datetimes. Every embed that showed `<t:{int}:F>` must render the same text through `discord.utils.format_dt` or `int(dt.timestamp())`. `tests/test_permfa_poll.py:8,40` imports Red `Config` and has a custom-group fake. Move it to the real store. `rsc/core.py` setup calls `setup_permfa_poll_timers` and `cog_unload` calls `cancel_permfa_poll_timers`, so check both. Also check where the feature defines its own `PollResponse` and `PollDelivery` enums. data-layer.md says the features import them from `rsc.db.state.permfa`.
3. Lobbies. `rsc/combines/runner.py:30` and `rsc/devleague/runner.py:28` return a Red `Group`. `rsc/lobbies/runner.py:20`, `rsc/combines/lobby.py:14`, `rsc/combines/runner.py:6` and `rsc/devleague/runner.py:6` import `redbot.core.config.Group`. Port onto `store.lobby_book(LobbyKind.COMBINE or DEV_LEAGUE, CardType)` with `save`, `record_dm`, `finish`, `get` and `open_ids`. The card is sent before `save`. A DM is recorded after it is sent. Teardown edits Discord after `finish` returns. `tests/test_lobby_lifecycle.py:20-22,50` uses Red's private `_drivers`, `data_manager` and `config` modules, and `tests/test_lobby_card.py:201` has a value-lock fake. Replace both with the real store.
4. Final commit. Generate the frozen Red schema snapshot first, then delete Config. See the next section.

## The final commit

1. Before deleting anything, generate `rsc/db/importer/red_schema.py` (or a similar module in the importer package). It holds the groups, identifier depth, keys and defaults that the code registers today. Its module docstring names the commit it was generated from. Generate it with a script from the live `register_*` and `init_custom` calls, not by hand.
2. Point `tests/test_settings_map_coverage.py` and `scripts/import_red_settings.py` at the snapshot. Today the coverage test reads the `register_*` calls from the code. The importer still has to read production's Red JSON at cutover.
3. Delete `self.config`, `Config.get_conf` in `rsc/core.py:151` and `register_guild` beside it, every `init_custom` and `register_custom`, the `defaults*` dicts that only fed registration, the leftover TypedDicts in `rsc/types.py` (`LLMUsageRecord`, `DevLeagueSettings` and any others only used for registration), and the `RedConfig` type on `RSCMixIn` in `rsc/abc.py`.
4. `scripts/red_remaining.py` must then report 0 "Red Config calls".

## Why registrations stay until the final commit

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
- The `docs/configuration.md` Red keys table still names `FreeAgents.CheckIns` and others. It was not edited because that file carries the user's own uncommitted change.

## Replaced tests so far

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

All gates passed at c628939 with 2499 tests. The Config count is 14.

## Gotchas

- The shell aliases `rm`, `cp` and `mv` to their `-i` forms, which hang forever on a prompt. Always write `\rm -f`, `\cp -f` and `\mv -f`.
- Run `unset VIRTUAL_ENV` before `uv`.
- Type-check with `uv run ty check`, never mypy. Do not use `typing.cast`.
- Never stage `docs/configuration.md` (the user's uncommitted change) or `docs/plans/red-migration/decisions.tsv` (the orchestrator's). Stage files by name.
- Database tests start a throwaway PostgreSQL cluster per pytest worker with the local `initdb`. A system PostgreSQL 17 also runs on this machine. It is not a test cluster, so leave it alone.
- ty flags `mock.await_args.kwargs` when the mock is typed as `AsyncMock`. Narrow `await_args` with `assert ... is not None` first.
- `IdList` and `StrSet` take a list when you call `Settings.replace`, because `replace` revalidates.
- Do not start the Discord bot.
