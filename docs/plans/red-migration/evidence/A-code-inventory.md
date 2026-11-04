# A. Code-inventory validation of issue #10

Goal: check every code-inventory claim in RSC-NA/rsc#10 against the code on disk before the Red to discord.py migration starts.
Tree: `/home/xentrick/dev/rsc-migrate-off-red` at 967c01b. All commands run from that directory. Read-only. No repo file was edited. (Untracked `docs/plans/red-migration/` and `scripts/red_remaining.py` were already there and are not mine.)
Baseline used to tell DRIFTED from WRONG: `93e0882` (2026-10-28, the last commit on or before the issue date), via `git grep <commit>`.

Reusable scripts (scratchpad):
- `/tmp/claude-1000/-home-xentrick-dev-rsc/65d4a38b-268d-4f98-986a-606489d0ef51/scratchpad/dump_config_schema.py`: AST dump of every registered Config group. Run it with `python3 -I <script> /home/xentrick/dev/rsc-migrate-off-red`.

## 1. Red dependency inventory (body table)

| claim | verdict | evidence |
|---|---|---|
| 142 modules under `rsc/` | DRIFTED: 157 now (142 at 93e0882) | `find rsc -name '*.py' \| wc -l` |
| ~40k lines | DRIFTED: 42,559 (39,652 at 93e0882) | `find rsc -name '*.py' -print0 \| xargs -0 cat \| wc -l` |
| 44 modules import `redbot` | DRIFTED: 47 (44 at 93e0882). The 3 new ones are `combines/runner.py`, `devleague/runner.py` and `lobbies/runner.py`, which import `Group` | `rg -l '(from\|import) redbot' rsc \| wc -l` |
| 30 of them only import `app_commands` (or `Transform`) | WRONG: 32. 29 import only `app_commands` and 3 import `app_commands` plus `Transform` (`admin/admin.py`, `admin/audit.py`, `admin/members.py`). It was also 32 at 93e0882 | per-file import tally (loop in report header). Beyond those 32: 4 `app_commands, commands` (llm, members, transactions, welcome), 1 `Config, app_commands` (freeagents), core.py (`Config, app_commands, commands` + `Red`), abc.py (`Config as RedConfig` + `Red`), developer.py (`app_commands` + `RotatingFileHandler`), 4 `Group`, 3 `Red`-only (`__init__.py`, `views.py`, `admin/views.py`) |
| Bot object / entry point used in `rsc/__init__.py`, `core.py`, `abc.py`, `members/views/player_info.py`, `admin/views.py` | DRIFTED: `player_info.py` no longer imports Red. Its `isinstance(bot, Red)` check moved to `ready_cog()` in `rsc/views.py:7,25`. Current Red-type users: `rsc/__init__.py:5,54`, `core.py:15,139`, `abc.py:15,83`, `views.py:7,25`, `admin/views.py:28` | `rg -n '\bRed\b' rsc` |
| `admin/views.py` has 3x `cast("Red", interaction.client)` | DRIFTED: 0 now. Commit 15cb783 swapped them for 6 `discord.Interaction["Red"]` annotations (`admin/views.py:165,180,380,395,601,616`, with `Red` imported under `TYPE_CHECKING` at :28). There are still 3 `cast()` calls in the file, but they cast the result of `bot.get_cog()` to mixin types: `cast("RSCMixIn")` :188, `cast("AdminMixIn")` :403, `cast("AdminPermFAPollMixIn")` :626. A typed `bot` alone does not remove them, because the `get_cog` return also needs typing | `git show 15cb783 -- rsc/admin/views.py \| rg '^[-+].*cast'`; `rg -n 'cast\(' rsc/admin/views.py` |
| Bot attributes used are plain discord.py (`guilds`, `get_guild`, `wait_until_ready`, `tree`, `add_dynamic_items`, `add_view`, `fetch_application_emojis`) | VERIFIED. Full list: `wait_until_ready`, `guilds`, `get_guild`, `tree`, `get_cog`, `add_dynamic_items`, `remove_dynamic_items`, `get_partial_messageable`, `shard_count`, `add_view`, `is_owner`, `is_closed`, `fetch_user`, `fetch_application_emojis`, `create_application_emoji`, `dispatch`, `add_cog`. None is Red-only | `rg -o 'self\.bot\.\w+\|cog\.bot\.\w+\|bot\.\w+\(' rsc \| sort \| uniq -c` |
| Cog base is `redbot.core.commands.Cog` on `RSC` (`core.py`) | VERIFIED | `rsc/core.py:14,135` |
| 36 mixins | VERIFIED: 36 | `awk '/^class RSC\(/{f=1;next} f&&/commands.Cog,/{exit} f' rsc/core.py \| rg -c 'MixIn,'` |
| `CompositeMetaClass` = discord.py `CogMeta` + `ABCMeta` in `abc.py` | VERIFIED | `rsc/abc.py:13,1001` |
| 5 `@commands.Cog.listener` | VERIFIED: core.py:390 `on_ready`, welcome.py:27 and members.py:86 `on_member_join`, transactions.py:209 `on_raw_member_remove`, llm.py:86 `on_message` | `rg -n 'Cog\.listener' rsc` |
| `cog_load`/`cog_unload` are standard discord.py | VERIFIED: `core.py:177,186`. No `red_delete_data_for_user` or other `red_*` hooks | `rg -n 'def cog_(load\|unload)\|def red_' rsc` |
| `Config.get_conf(self, identifier=6349109713)` in `core.py` | VERIFIED, and it also passes `force_registration=True` | `rsc/core.py:141` |
| `register_guild` (5 keys) + 13 custom groups | VERIFIED: GUILD has 5 keys. The 13 custom groups are Admin, PermFAPoll, Ballchasing, Combines, DevLeague, Events, FreeAgents, LLM, LLMUsage, Thread, Numbers, Transactions, Welcome | `rg -n 'register_guild\|init_custom\|register_custom' rsc` |
| About 180 `.config` refs in 17 files | WRONG on files: 178 refs in **19** files (179 in 19 at 93e0882). A loose `\.config\b` match gives 187 in 26 files, but that includes 5 `rsc.llm.config` imports and 4 `redbot.core.config` import lines | `rg -o '\b(self\|cog\|self\.cog)\.config\b' rsc \| wc -l`; `rg -l '\b(self\|cog)\.config\b' rsc \| wc -l` |
| Heaviest: transactions 24, admin 24, llm 22, events 22, then core, ballchasing, welcome, thread | VERIFIED: 24/24/22/22, then core 13, ballchasing 12, welcome 10, thread 9 (tied with `combines/manager.py` 9) | `rg -c '\b(self\|cog)\.config\b' rsc \| sort -t: -k2 -nr` |
| `combines/lobby.py` takes a `redbot.core.config.Group` | DRIFTED: true, but 4 modules now use `Group`. `combines/lobby.py:14,78,119,137,148` (it does `async with store.LobbyMessages() as saved`, a locked read-modify-write), `lobbies/runner.py:20,62` (abstract `LobbyLeague.store() -> Group`), `combines/runner.py:6,28`, `devleague/runner.py:6,26`. Only lobby.py did at 93e0882 | `rg -n 'config import Group' rsc` |
| Owner check: `bot_owner_required()` in `checks.py` calls `bot.is_owner` | VERIFIED: `rsc/checks.py:29`. It gates 14 commands: 7 in `core.py` (`/rsc key/url/modmail/league/setup/timezone/loglevel`) and 7 in `events.py` (`/rsc events ...`). It is the only `is_owner` call | `rg -n 'is_owner' rsc`; `rg -n '@bot_owner_required' rsc \| wc -l` |
| 85 loggers named `red.rsc.*` | VERIFIED: 85 module-level loggers in 84 files (`llm/agent/budget.py` has 2: `red.rsc.llm.budget`, `red.rsc.llm.usage`). There are 86 `getLogger("red.rsc...")` calls in total because `/rsc loglevel` calls `getLogger("red.rsc").setLevel` at `core.py:640`. 5 other `getLogger` calls (root, `ballchasing`, `replay_parser`) | `rg -o 'getLogger\("red\.rsc[^"]*"\)' rsc \| wc -l`; `rg -n 'getLogger\(' rsc \| rg -v 'red\.rsc'` |
| `/log tail` in `developer.py` looks for Red's `RotatingFileHandler` (`baseStem == "latest"`) | WRONG on the name, VERIFIED on the mechanism. The command is `/logs tail` (group `logs`, `developer.py:62,81`), and the lookup is at `developer.py:11,186-197` | `rg -n 'name="' rsc/developer/developer.py` |
| `/log level` (Phase 4) | WRONG: it is `/rsc loglevel` (`core.py:634-641`), owner-only. It sets `red.rsc` and `ballchasing` | `rsc/core.py:634` |
| Logs go to `~/.local/share/Red-DiscordBot/data/rsc/core/logs/` | UNVERIFIABLE from code. Red's data path picks it, and nothing in `rsc/` names it | n/a (Red/on-disk agents) |
| App-command sync is decided by Red (`[p]slash`); we have no sync code | VERIFIED: no `tree.sync` or `copy_global_to` in `rsc/`. The only tree reads are `bot.tree.fetch_commands()` in `combines/manager.py:387` and `matches/matches.py:415`, which look up command IDs for clickable mentions. The cog defines **67** top-level app commands (21 groups, 0 context menus), measured by import. The "68 entries" figure is on-disk data | `rg -n '\.tree\b' rsc`; `.venv/bin/python -B -c 'import rsc.core as c; print(len([x for x in c.RSC.__cog_app_commands__ if x.parent is None]))'` |
| No `CommandTree.on_error` or `cog_app_command_error` in our code | VERIFIED. The only `.error` handlers are on the 5 `tasks.loop`s (`admin/sync.py:150`, `freeagents.py:82`, `admin/retire.py:94`, `events.py:124`, `transactions.py:201`) | `rg -n 'def on_error\|cog_app_command_error\|on_app_command_error\|@\w+\.error' rsc` |
| 35 `has_permissions` + 5 `bot_has_permissions` | VERIFIED: 35 and 5. Plus 14 `@bot_owner_required` and 10 `@elevated_role_required` | `rg -o 'app_commands\.checks\.\w+' rsc \| sort \| uniq -c` |
| No Red `checks`, `bank`, `i18n`, `data_manager` or `redbot.core.utils` imports | VERIFIED for `rsc/`. DRIFTED for tests: `tests/test_lobby_lifecycle.py:20-22` imports `redbot.core._drivers`, `data_manager` and `config` | `rg -n 'redbot' tests` |
| Red packaging: `info.json` (repo and cog) | VERIFIED, and there is a third: `tests/info.json` (marks tests as a disabled cog for Downloader). `rsc/info.json` holds `end_user_data_statement`, `min_bot_version 3.5.24` and `min_python_version [3,11,0]` | `git ls-files \| rg info.json` |
| `.vscode/launch.json` (`-m redbot rsc --dev --debug`) to remove | WRONG as a repo change. `.vscode/` is gitignored (`.gitignore:7`) and not tracked. The file exists only in the main checkout at `/home/xentrick/dev/rsc/.vscode/launch.json` with that content | `git ls-files \| rg vscode` (empty); `git check-ignore -v .vscode/launch.json` |
| Tests: `test_permfa_poll.py` and `test_events_poller.py` use `MagicMock(spec=Config)`; `test_player_card.py` and `test_discord_ui_fixes.py` import `Red` | DRIFTED: all 4 still true (`test_permfa_poll.py:8,67`, `test_events_poller.py:12,46`, `test_player_card.py:7,164`, `test_discord_ui_fixes.py:12,36`). New 5th file: `tests/test_lobby_lifecycle.py` builds a **real** Red JSON Config through private APIs (`_drivers.get_driver`, `data_manager.basic_config`, `config_module._config_cache`) at :44-56. 10 test files fake Config groups in total | `rg -n 'redbot' tests`; `rg -l '\.custom\b\|cog\.config\|\.config\s*=' tests \| wc -l` |
| "Test churn small for Red itself (4 test files)" | DRIFTED: 5 import Red, and 10 fake `config.custom` | same |

## 2. Stored data, as registered in code

| claim | verdict | evidence |
|---|---|---|
| One identifier, 14 groups, ~89 keys | VERIFIED: identifier `6349109713`, 14 groups, exactly 89 keys | `dump_config_schema.py` |
| `PermFAPoll` keyed by guild + poll | WRONG: keyed by **guild + tier_id**, so there is one poll record per tier. The record holds `PollId` | `permfa_poll.py:979,983,996` (`custom(POLL_CONFIG_GROUP, str(guild_id), str(poll.tier_id))`) |
| `LLMUsage` keyed by guild + user | VERIFIED with a caveat: user ID `0` is the guild-wide bucket | `llm/agent/service.py:205-207` |
| `Combines`/`DevLeague`: category, active flag, `LobbyMessages`, `DevLeagueRoleUsers` | VERIFIED but incomplete. Combines also has `CombinesApi` (a secret URL/key) and DevLeague has `DevLeagueAnnounceChannel` | table below |
| Other group key counts (Admin 14, Transactions 12, Events 12, LLM 8, PermFAPoll 12, Ballchasing 5, FreeAgents 1, Welcome 4, Thread 3, Numbers 1, GUILD 5) | VERIFIED | table below |
| Typed shapes already exist in `rsc/types.py` | PARTLY. 10 TypedDicts (`AdminSettings`, `CombineSettings`, `DevLeagueSettings`, `LLMSettings`, `LLMUsageRecord`, `TransactionSettings`, `EventSettings`, `WelcomeSettings`, `ModThreadSettings`, `NumbersSettings`) have exactly the registered key names. Two problems: (a) **no TypedDict** exists for GUILD (plain dict, `core.py:78`), Ballchasing (plain dict, `ballchasing.py:49`), FreeAgents (`dict[str, list[CheckIn]]`) or PermFAPoll (`dict[str, Any]`, with its typed shape in the `PermFAPoll` dataclass in `admin/permfa_poll.py`, `to_dict`/`from_dict`); (b) **13 fields declare discord objects where Config stores int IDs**: `ActivityCheckMissingRole`, `IntentChannel`, `IntentMissingRole`, `CombinesCategory`, `LLMBlacklist`, `TransChannel`, `TransLogChannel`, `TransRole`, `WelcomeChannel`, `WelcomeRoles`, `PrimaryCategory`, `ManagementRole`, `NumbersRole`. The setters store `.id`, for example `welcome.py:173,191`, `admin.py:396,407`, `thread.py:375,378`, `llm.py:933`, `transactions.py:3119,3143`. These types cannot validate the stored JSON as written | AST compare script (inline in session); `rg -n '\.set\(.*\.id' rsc` |
| Secrets plain text: `ApiKey`, `OpenAIKey`, `AuthToken`, `CombinesApi` | VERIFIED as registered keys with no encryption in code | table below |

Registered schema (every group is a custom group addressed with **string** identifiers, `str(guild.id)`, except GUILD, which is `register_guild`):

| Group | Identifiers (arity) | Registered at | Key = default |
|---|---|---|---|
| GUILD | guild (register_guild) | core.py:143 | `ApiKey=None`, `ApiUrl=None`, `League=None`, `ModmailBot=None`, `TimeZone='UTC'` |
| Admin | guild (1) | admin/admin.py:68-69 | `ActivityCheckMissingRole=None`, `ActivityCheckMsgId=None`, `ActivityCheckDmLastSeason=None`, `ActivityCheckDmLastRun=None`, `ActivityCheckDmLastExecutor=None`, `AgmMessage=None`, `Dates=None`, `IntentChannel=None`, `IntentMissingRole=None`, `IntentMissingMsg=None`, `IntentDmLastSeason=None`, `IntentDmLastRun=None`, `IntentDmLastExecutor=None`, `RetireAuditEnabled=True` |
| PermFAPoll | guild, tier_id (2) | admin/permfa_poll.py:202-203 | `PollId=None`, `TierId=None`, `TierName=None`, `Season=None`, `CreatedAt=None`, `ExpiresAt=None`, `CreatedBy=None`, `ClosedAt=None`, `ClosedBy=None`, `LastRemindAt=None`, `DmsCleaned=False`, `Recipients={}` (str(user_id) -> PollRecipient dict) |
| Ballchasing | guild (1) | ballchasing/ballchasing.py:124-125 | `AuthToken=None`, `TopLevelGroup=None`, `LogChannel=None`, `ManagerRole=None`, `ReportCategory=None` |
| Combines | guild (1) | combines/manager.py:36-37 | `Active=False`, `CombinesApi=None`, `CombinesCategory=None`, `LobbyMessages={}` (str(lobby_id) -> `LobbyMessages` pydantic dump) |
| DevLeague | guild (1) | devleague/devleague.py:33-34 | `DevLeagueRoleUsers=None`, `Active=False`, `DevLeagueCategory=None`, `DevLeagueAnnounceChannel=None`, `LobbyMessages={}` |
| Events | guild (1) | events/events.py:84-85 | `EventsEnabled=False`, `EventChannel=None`, `EventInterval=60`, `ConfirmedId=0`, `ConfirmedCreatedAt=None`, `SeenIds=[]`, `CategoryFilter=[]`, `ActionFilter=[]`, `SeverityFilter=[]`, `IncludePrivate=False`, `IncludeGlobal=True`, `TotalProcessed=0` |
| FreeAgents | guild (1) | freeagents/freeagents.py:34-35 | `CheckIns=[]` (list of `CheckIn{date,player,tier,visible}`) |
| LLM | guild (1) | llm/llm.py:72-73 | `LLMActive=False`, `LLMBlacklist=None`, `OpenAIKey=None`, `OpenAIOrg=None`, `LLMUserCooldown=20`, `LLMUserDailyCap=15`, `LLMGuildDailyCap=400`, `LLMPublicAsk=True` |
| LLMUsage | guild, user_id or `0` for the guild bucket (2) | llm/llm.py:75-76 | `day=None`, `count=0`, `tokens=0` |
| Thread | guild (1) | moderator/thread.py:21-22 | `PrimaryCategory=None`, `ManagementRole=None`, `Groups={}` (name -> `ThreadGroup{category,role}`) |
| Numbers | guild (1) | numbers/numbers.py:25-26 | `NumbersRole=None` |
| Transactions | guild (1) | transactions/transactions.py:138-139 | `TransChannel=None`, `TransDMs=False`, `TransLogChannel=None`, `TransNotifications=False`, `TransGMNotifications=False`, `TransRole=None`, `CutMessage=None`, `ContractExpirationMessage=None`, `Substitutes=[]`, `TradeAnnouncements=True`, `TradeRoleUpdates=True`, `AnnouncedTrades=[]` |
| Welcome | guild (1) | welcome/welcome.py:21-22 | `WelcomeChannel=None`, `WelcomeMsg=None`, `WelcomeRoles=[]`, `WelcomeStatus=True` |

Note: `Welcome` registers `WelcomeChannel`/`WelcomeRoles` on its own custom group. The stale copies the issue lists are under GUILD, which is consistent.

## 3. Phase 1 facts and Red usage the issue does not mention

| claim | verdict | evidence |
|---|---|---|
| "we read `shard_count` in two places" | WRONG: one place, read twice in one expression, in `/serverinfo` | `rsc/utils/utils.py:983` (`rg -n shard_count rsc`); same at 93e0882 (`utils.py:975`) |
| A typed `bot` attribute "removes the three `cast("Red", ...)`" | DRIFTED: those casts are already gone (see §1). What remains is 6 `Interaction["Red"]` annotations and 3 `cast()` on `bot.get_cog(RSC_COG_NAME)` results | `rsc/admin/views.py:165-188,380-403,601-626` |
| How `bot` is typed in mixins | `RSCMixIn.bot: Red` and `RSCMixIn.config: RedConfig` (`abc.py:83-84`), `RSC.__init__(self, bot: Red)` (`core.py:139`), `setup(bot: Red)` (`__init__.py:54`). No mixin re-annotates it | `rg -n '\bbot\s*:\s*\S' rsc` |
| `rsc/__init__.py` setup is `async def setup(bot: Red)` + `add_cog` | DRIFTED: it now also calls `init_sentry()` first (`__init__.py:21-51,54-57`). That function reads `SENTRY_DSN` and `SENTRY_ENVIRONMENT` (and `sentry_sdk` reads `SENTRY_RELEASE`). The module also runs `logging.basicConfig()` at import (`:12`) | `rsc/__init__.py` |
| Phase 4: "Today `rsc/` reads no environment at all" | WRONG: `os.environ.get("SENTRY_DSN")` at `__init__.py:23`, `SENTRY_ENVIRONMENT` at `:38` | `rg -n 'os\.environ\|getenv' rsc` |

Red usage not in the issue (each one is current, with its purpose and the replacement cost):

| Usage | Where | What it is for | Replacement difficulty |
|---|---|---|---|
| `from redbot.core import Config as RedConfig` | `rsc/abc.py:14,84` | The type of `RSCMixIn.config` | Easy. It becomes the repository/session type. Every `.config` caller (178 refs) changes anyway |
| `from redbot.core.config import Group` | `combines/lobby.py:14`, `lobbies/runner.py:20`, `combines/runner.py:6`, `devleague/runner.py:6` | The lobby store. `LobbyLeague.store(guild) -> Group` returns the Combines/DevLeague custom group. `lobby.py` does locked read-modify-write on `LobbyMessages` (`:90,123,151`) and reads it at `:138` | Medium. It needs a `lobby_messages` table keyed by (guild, kind, lobby_id) with per-row upsert/delete. Config's value lock currently serializes the dict edits, so the replacement needs a transaction or row lock |
| `from redbot.logging import RotatingFileHandler` | `developer/developer.py:11,186-197` | `/logs tail` finds the active log file by `isinstance(..., RotatingFileHandler) and baseStem == "latest"` | Easy-medium. Swap in a stdlib handler the bot owns (or a ring buffer) and look it up by reference rather than by type |
| `isinstance(bot, Red)` at runtime | `rsc/views.py:25` (`ready_cog`) | The persistent-button readiness guard used by `members/views/player_info.py:72,142` | Easy. Use `isinstance(bot, RSCBot)` or a typed `bot.rsc` attribute |
| `from redbot.core import _drivers, data_manager` / `config as config_module` / `Config` | `tests/test_lobby_lifecycle.py:20-22,44-56` | Stands up a real JSON Config on `tmp_path` through Red's **private** `_drivers` and `_config_cache` | Medium. Replace with a SQLite (aiosqlite) fixture once the store exists. Until then it breaks on any Red internals change |
| `force_registration=True` | `rsc/core.py:141` | Makes Config reject unregistered attributes | Behaviour to keep. The DB schema gives the same guarantee for free |
| Sentry depends on Red logging app-command errors | `rsc/__init__.py:40-41` (comment: "command errors (Red logs them with log.exception)") | `LoggingIntegration(event_level=ERROR)` turns logged errors into Sentry events | Easy, but required. The new `CommandTree.on_error` must `log.exception(...)`, or Sentry silently stops getting command errors |
| `ExceptionRecorder` + `/logs traceback` | `developer/recorder.py`, `developer/developer.py:50-56,133-180` | Already replaces Red's `[p]traceback` (last 25 exceptions from the root logger) | None. The comment's "`/dev traceback`" checklist item already exists as `/logs traceback` |
| `discord.Interaction["Red"]` x6 | `rsc/admin/views.py:165,180,380,395,601,616` | Typing only | Easy |

## 4. In-memory state a restart loses

| claim / item | verdict | evidence |
|---|---|---|
| "Lobby records: lobbies open during the deploy won't turn Final (no stored record)" | DRIFTED: lobby records are persisted now. `LobbyMessages` (card, channel and message IDs, DMs, executor) is stored per lobby in the Combines/DevLeague Config groups and read back by `finish_lobby` | `combines/lobby.py:29-38,90,138,151`; `types.py:137-147`; the phrase is no longer in `docs/plans/discord-ui-refresh.md` (`rg -n 'no stored record' docs` is empty) |

State that matters and is lost on restart:

| State | Where | What is lost | Impact |
|---|---|---|---|
| Scheduled DMs `DMHelper._scheduled` | `utils/dm.py:88,258-261`. Fed by `/admin directmessage send_at:` (`admin/admin.py:325-357`) | Every future-dated DM | **High**. The staff member was told "DM ... scheduled for X" and it never sends. No warning is given |
| Pending DM queue `DMHelper._queue` | `utils/dm.py:84`. `cog_unload` calls `stop(drain=False)` (`core.py:203-205`) | Unsent DMs from bulk intent / activity-check / PermFA / lobby sends | **High during a run**. Bulk sends are paced at one per `rate` s, so a deploy mid-run drops the rest |
| Lobby background tasks `LobbyRunner.background_tasks` | `lobbies/runner.py:107,109-112`. Teardown sleeps `TEARDOWN_DELAY=30` (:98,358) | Lobby creation in progress, and any teardown inside its 30 s window | Medium. Voice channels and card can be left behind. The `LobbyMessages` record survives but nothing retries the teardown |
| `LobbyRunner.active_lobbies` | `lobbies/runner.py:106` | The duplicate-webhook guard | Low. After a restart only the channel-name check remains |
| Ballchasing upload ledger `_bc_upload_ledger` | `ballchasing/ballchasing.py:138,221-250` (TTL 3600 s) | Fingerprint -> replay ID dedupe within the last hour | Medium-low. A re-report within an hour of a restart can double-upload |
| Event poller runtime `_event_state` (`EventPollState`) | `events/events.py:86`; `events/models.py:160-176` | Backoff, health alert flag, `watermark_history` | Low. The docstring says loss costs at most a duplicate health alert. The cursor (`ConfirmedId`, `SeenIds`) is persisted |
| LLM per-user cooldown `CooldownTracker._last` | `llm/agent/budget.py:80-90` | Seconds-long cooldowns | None (intentional). Daily caps are persisted in `LLMUsage` |
| Exception recorder entries | `developer/recorder.py:30` | `/logs traceback` history | Low |

Rebuilt from Config or the API on `setup()`, so no loss: `_permfa_poll_timers` (re-armed at `core.py:320`), `_check_ins` (FA cache, `core.py:318`), inactivity view (`add_view` from `ActivityCheckMsgId`, `admin/inactivity.py:72`), `_api_conf`, `_api_clients`, `_league`, `_tier_cache`, `_franchise_cache`, `_team_cache`, `_season_cache`, `_elevated_role_cache` (TTL), `_ballchasing_api`, `_bc_group_cache`, `ToolCache`, `GraphicCache`, `_reportmatch_mentions`, rulebook `_INDEXES`, `_live_emoji`. The 7 `DYNAMIC_ITEMS` buttons survive by design (`core.py:84-92`).

## 5. Reads of `is_owner`, `allowed_mentions`, intents, `tree`/sync

| claim / item | verdict | evidence |
|---|---|---|
| `bot.is_owner` | 1 call site: `rsc/checks.py:29`. It backs 14 commands | `rg -n 'is_owner' rsc` |
| `owner_ids` / `application_info` | 0 reads | `rg -n 'owner_ids\|application_info' rsc` |
| `allowed_mentions` | 36 explicit `allowed_mentions=` kwargs. None reads the bot default. Roles opt in at `transactions.py:2499,2528` (comment cites `:2452`, now DRIFTED to these lines), `moderator/thread.py:224,266`, `admin/inactivity.py:165,468`, `admin/intents.py:593`. Module constants: `llm/llm.py:66 NO_MENTIONS`, `combines/lobby.py:26 LOBBY_MENTIONS` | `rg -o 'allowed_mentions=\S+' rsc \| sort \| uniq -c`; `rg -n 'roles=True' rsc` |
| intents | 0 reads of `discord.Intents` / `bot.intents`. Implicit `members` dependence: 2 `on_member_join`, 1 `on_raw_member_remove`, 54 `get_member(`, 9 `.members`. Implicit `message_content`: the LLM `on_message` reads `clean_content` only for messages that mention the bot (`llm.py:106,123`; `clean_question` at :623). Reply-chained messages are skipped (:114). Inferred: Discord delivers content of messages that mention the bot without the privileged intent, so `message_content` may not be needed. Verify against the Discord docs before dropping it | `rg -n 'discord\.Intents\|\.intents\b' rsc` (empty); `rg -o 'get_member\(' rsc \| wc -l` |
| `tree` / sync | 0 `sync` calls. 2 tree reads: `combines/manager.py:387`, `matches/matches.py:415` (`fetch_commands()` then `fetch_commands(guild=guild)`, to build command mentions). Commands are walked via cog methods `walk_app_commands`/`get_app_commands` (`core.py:449,666,721`) | `rg -n '\.tree\b\|\.sync\(' rsc` |

## New findings not in the issue

1. `PermFAPoll` is keyed by (guild, **tier_id**), not (guild, poll). A schema built from the issue table would be wrong (`permfa_poll.py:979-996`).
2. `rsc/types.py` TypedDicts match key names but declare discord objects for 13 fields that are stored as int IDs. GUILD, Ballchasing, FreeAgents and PermFAPoll have no TypedDict in `types.py`. "types.py already describes the schema" holds for names only.
3. Scheduled DMs (`/admin directmessage send_at:`) and the pending DM queue are memory-only. This is the biggest restart-loss item now, more important than lobby records, which are already persisted.
4. `LLMUsage` uses user ID `0` as a guild-wide bucket, and `record_usage` (`llm/agent/service.py:204-213`) is an unsynchronized read-modify-write over 3 values. That race is not in the issue's list for item 5.
5. The new tree `on_error` must `log.exception`, because Sentry's `LoggingIntegration` depends on Red logging command errors (`__init__.py:40-41`).
6. `rsc/__init__.py` reads env (Sentry) and runs `logging.basicConfig()` at import. Phase 4's `BotSettings` should absorb `SENTRY_DSN`/`SENTRY_ENVIRONMENT`, and the plain bot's logging setup must not double-attach root handlers.
7. `/logs traceback` already exists, so the comment's `/dev traceback` item is done. The Phase 4 command names are `/logs tail` and `/rsc loglevel`.
8. `tests/test_lobby_lifecycle.py` uses Red private internals (`_drivers`, `_config_cache`). It is the hardest test to port and needs a real DB fixture.
9. `.vscode/launch.json` is gitignored, so removing it is not a repo change. `tests/info.json` is a third info.json to delete.
10. `rsc/info.json` `end_user_data_statement` says the cog "does not persistently store data or metadata about users". The registered schema stores user IDs (`LLMUsage` per user, `CheckIns.player`, `DevLeagueRoleUsers`, PermFAPoll `Recipients`, `Substitutes`). Fix the statement before publishing it elsewhere.
11. `rsc/abc.py` is 1005 lines now, not ~960 (`wc -l rsc/abc.py`). The audit file the issue cites as `docs/AUDIT.md` is at `docs/plans/AUDIT.md`.
12. `DevLeague` shows that `DevLeagueRoleUsers` defaults to `None`, not `[]` (`devleague/devleague.py:17`). The import must treat None and empty alike.
