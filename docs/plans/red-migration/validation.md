# Issue #10 claims checked against code and data

## Status

This page lists what is true at commit `967c01b` for each claim in [RSC-NA/rsc#10](https://github.com/RSC-NA/rsc/issues/10) and its first comment. It was checked on 2026-11-04. The issue was created on 2026-10-28 at 23:59Z and last edited on 2026-10-29 at 17:51Z.

The checks used these sources:

- The repo at `967c01b`, in the `migrate-off-red` worktree.
- Red-DiscordBot 3.5.24 and discord.py 2.7.1, as installed in the worktree's `.venv`. Paths that start with `redbot/` or `discord/` are relative to `.venv/lib/python3.11/site-packages/`.
- A backup of the production instance `rscbot2`, taken on 2026-11-04 at 20:54Z while production ran commit `967c01b`. The user supplied the file. It was read only, and it was extracted outside the repo.
- The Red data of the local dev instance `rsc`, read on 2026-11-04, and a 2024-06-21 backup of the same dev instance.
- A 2023 archive of the legacy production bot `RSCBot`, which predates the `rsc` cog.
- The five reports in [evidence/](evidence/README.md). The stored-data report is not committed because it holds IDs and staff-written text. This page uses only its counts, key names, and type facts.

A claim is WRONG if it was false when the issue was last edited. A claim is DRIFTED if it was true then and has changed since. Run every command from the worktree root. `inspect_config.py` means `python3 -I docs/plans/red-migration/evidence/inspect_config.py --repo .`, followed by `--data <instance dir>` or by `--data /dev/null --schema-only`.

## Claims that are wrong or out of date

The first row changes the sync plan. The rest follow the order of the issue, then the comment.

| Issue says | True at `967c01b` | Verdict | Evidence |
|---|---|---|---|
| (comment) `enabled_slash_commands` has 69 entries, there is no hidden disabled set, and syncing the whole tree matches today | Production has 62 entries. Six top-level commands are in the tree but not enabled in production, so Discord does not show them. They are `clearallavailability`, `clearavailability`, `devtest`, `leagueinfo`, `mod`, and `staff`. Syncing the whole tree would publish all six. The stale entry is `intenttoplay`. The dev instance has the 69 entries the comment describes | WRONG | `inspect_config.py --data <rscbot2 dir>`, section "enabled_slash_commands". Definitions at `rsc/freeagents/freeagents.py:320,336`, `rsc/leagues/leagues.py:68`, `rsc/moderator/moderator.py:21`, `rsc/members/members.py:826`, `rsc/developer/developer.py:70` |
| (body) `enabled_slash_commands` has 68 entries | 62 in production and 69 on dev | WRONG | as above |
| 142 modules and about 40k lines under `rsc/` | 157 modules and 42,559 lines | DRIFTED | `find rsc -name '*.py' \| wc -l`; `find rsc -name '*.py' -print0 \| xargs -0 cat \| wc -l` |
| 44 modules import `redbot` | 47. The new ones are `combines/runner.py`, `devleague/runner.py`, and `lobbies/runner.py`, which import `Group` | DRIFTED | `rg -l '(from\|import) redbot' rsc \| wc -l` |
| 30 of those only import `app_commands` or `Transform` | 32. 29 import only `app_commands`, and 3 also import `Transform`. The count was 32 at the issue date too | WRONG | `for f in $(rg -l '^\s*(from\|import) redbot' rsc); do rg -N '^\s*(from\|import) redbot' "$f" \| rg -qv 'import (app_commands\|Transform)$' \|\| echo "$f"; done \| wc -l` |
| `rsc/admin/views.py` has three `cast("Red", interaction.client)` calls, and a typed `bot` removes them | None are left. Commit 15cb783 replaced them with 6 `discord.Interaction["Red"]` annotations. Three `cast()` calls on `bot.get_cog()` results remain at `:188`, `:403`, and `:626`, and a typed `bot` does not remove them | DRIFTED | `rg -c 'Interaction\["Red"\]' rsc/admin/views.py`; `rg -n 'cast\(' rsc/admin/views.py` |
| `rsc/members/views/player_info.py` uses the Red bot type | It no longer imports Red. The `isinstance(bot, Red)` check moved to `ready_cog()` in `rsc/views.py:25` | DRIFTED | `rg -n '\bRed\b' rsc` |
| About 180 `.config` references in 17 files | 178 references in 19 files. A looser match gives 187 in 26 files, because it also counts `rsc.llm.config` and `redbot.core.config` imports | WRONG | `rg -o '\b(self\|cog\|self\.cog)\.config\b' rsc \| wc -l`; the same with `rg -l` |
| `combines/lobby.py` takes a `redbot.core.config.Group` | Four modules import `Group`. They are `combines/lobby.py`, `lobbies/runner.py`, `combines/runner.py`, and `devleague/runner.py` | DRIFTED | `rg -n 'config import Group' rsc` |
| The log commands are `/log tail` and `/log level` | They are `/logs tail` and `/rsc loglevel`. `/rsc loglevel` is owner-only and sets the `red.rsc` and `ballchasing` loggers | WRONG | `rsc/developer/developer.py:62,81`; `rsc/core.py:634-641` |
| Four test files touch Red | Five test files import `redbot`. `tests/test_lobby_lifecycle.py` builds a real JSON `Config` through Red's private `_drivers`, `data_manager`, and `_config_cache`. Ten test files fake `Config` groups | DRIFTED | `rg -l redbot tests \| wc -l`; `rg -l '\.custom\b\|cog\.config\|\.config\s*=' tests \| wc -l` |
| Remove the `redbot` launch config in `.vscode/launch.json` | `.vscode/` is gitignored and not tracked, so removing the file is not a repo change. `docs/development.md:49` links to it | WRONG | `git ls-files .vscode` prints nothing; `git check-ignore -v .vscode/launch.json` |
| `info.json` exists for the repo and the cog | A third copy, `tests/info.json`, also exists | WRONG | `git ls-files \| rg info.json` |
| `rsc/abc.py` is about 960 lines | 1005 lines | DRIFTED | `wc -l rsc/abc.py` |
| `shard_count` is read in two places | One expression at `rsc/utils/utils.py:983` reads it twice | WRONG | `rg -n shard_count rsc` |
| Red cogs loaded on the instance are `downloader`, `permissions`, and `rsc` | Production loads `downloader` and `rsc` only. The dev instance also loads `permissions` | WRONG | `inspect_config.py`, core `packages` |
| `PermFAPoll` is keyed by guild and poll | It is keyed by guild and tier ID, so there is one record per tier. `PollId` is a value in the record. Production holds 5 records under this key | WRONG | `rsc/admin/permfa_poll.py:978-996` |
| Typed shapes for the stored data exist in `rsc/types.py` | Only key names match. Four groups have no TypedDict, and 13 fields are typed as discord objects but stored as int IDs | WRONG | [The `rsc/types.py` gaps](#the-rsctypespy-gaps) |
| The stale keys are the 10 listed | The dev file has 14 stale keys. The issue misses `GUILD.RapidApi`, `GUILD.WelcomeMsg`, `Admin.MatchDayTimes`, and `Admin.PermFAChannel`. Production has 2 | WRONG | [Stale keys](#stale-keys) |
| The secrets are `ApiKey`, `OpenAIKey`, `AuthToken`, and `CombinesApi` | `CombinesApi` is a URL, and the dev value holds no credentials. The list misses `LLM.OpenAIOrg`, the bot token in Red's core settings, `lobby_pass` inside `LobbyMessages`, and on dev the stale `GUILD.RapidApi` and `GLOBAL.ApiKey` | WRONG | `rsc/combines/manager.py:418-422`; [Secrets](#secrets) |
| We run Python 3.12.12, and Red is already behind us | `.python-version` is 3.11.15, `requires-python` is `>=3.11,<3.12`, and `uv.lock` resolves `==3.11.*`. That is inside Red's `<3.12` range | DRIFTED | `cat .python-version`; `rg -n requires-python pyproject.toml uv.lock`; commits d4f8bbf and 5129072 |
| Red pins discord.py 2.7.1, aiohttp 3.9.5, orjson, click, idna, markdown, and pygments | Red has 32 unconditional `==` pins. `[tool.uv] override-dependencies` lifts 9 of them, so locked aiohttp is 3.14.5. discord.py 2.7.1 is pinned and is also the newest release | DRIFTED | `rg '^Requires-Dist: ' .venv/lib/python3.11/site-packages/red_discordbot-3.5.24.dist-info/METADATA \| rg '==' \| rg -vc ';'`; `awk '/override-dependencies/,/\]/' pyproject.toml` |
| `uv audit` cannot pass because of Red's pins, so it is switched off | `uv audit --frozen` finds no known vulnerabilities in 105 packages. Neither pre-commit nor CI runs it | DRIFTED | `uv audit --frozen`; `.pre-commit-config.yaml:32-34` |
| Red's pins have no Python 3.14 wheels | At the pinned versions, `apsw`, `rapidfuzz`, `uvloop`, and `zstandard` have no cp314 wheel, and `frozenlist` and `multidict` have only the pure-Python wheel. Red's `typing-extensions==4.13.2` holds `pydantic` at 2.11.10, whose `pydantic-core` 2.33.2 has no cp314 wheel. With 6 more overrides, a binary-only resolve for 3.14 succeeds | DRIFTED | [evidence B](evidence/B-deps-deploy-audit.md) sections 1 and 6 |
| The README install is `[p]repo add`, `[p]cog install`, then `uv pip install -r requirements.txt` into Red's venv | The README builds the venv with `uv sync --locked --no-dev`. Without uv, it runs `pip install --no-deps -r requirements.txt` | DRIFTED | `README.md:20-23` |
| Pre-commit exports `requirements*.txt` for the Downloader install | The two `uv-export` hooks now produce a backup install source for hosts without uv | DRIFTED | `.pre-commit-config.yaml` |
| Production is the Red instance `rsc`, with data under `.../data/rsc` | Production is the instance `rscbot2` under `red2@rscbot2.service` on a Debian VPS. `rsc` is the dev instance. The production host also runs the Red instances `RSCBot` and `RSC6Mans` from the same data root | WRONG | `docs/deployment.md` |
| The production `owner` is empty, so owners come from the application | The stored `owner` is empty, and production starts Red with `--owner 138778232802508801` | WRONG | `docs/deployment.md:60`; `inspect_config.py`, core `owner` |
| (comment) Red answers `?` prefix commands | The production prefix is `!`. The dev prefix is `?` | WRONG | `inspect_config.py`, core `prefix` |
| `/league_player_update` is an empty stub that returns `None` | It returns 501 since f186ad9, which predates the issue | WRONG | `rsc/leagues/leagues.py:34-39` |
| `scripts/bot_backup.sh` tars the Red data directory | It tars `~/.local/share/Red-DiscordBot` and `~/.config/Red-DiscordBot`, aborts if `tar` exits above 1, and overwrites one object in `gs://rsc-storage-bucket`. On the production host the archive covers all three Red instances | DRIFTED | `scripts/bot_backup.sh:6-13`; commit ccd7820 |
| There is no CI, and `.github/` does not exist | `.github/workflows/ci.yml` runs lint, typing, a runtime import check, and pytest. It runs no `uv audit` and no image build | DRIFTED | `.github/workflows/ci.yml`; commit f8db8bd |
| How production is supervised is not recorded in the repo | `docs/deployment.md` documents `red2@rscbot2.service` with `Restart=always`, and a drop-in that sets `SENTRY_DSN` and runs `python -O -m redbot --no-prompt --owner ...` | DRIFTED | `docs/deployment.md:55-65` |
| `pandas` is a runtime dependency | It is in the `scripts` group | DRIFTED | `rg -n pandas pyproject.toml`; commit 44c99e8 |
| `[tool.ty.environment] extra-paths` holds absolute paths | The table is gone. `[tool.mypy] mypy_path` still holds three `/home/xentrick/dev/...` paths | DRIFTED | `rg -n '^\[tool\.(ty\|mypy)' pyproject.toml`; commit f8db8bd |
| `rsc/` reads no environment variables | `rsc/__init__.py:23,38` reads `SENTRY_DSN` and `SENTRY_ENVIRONMENT`, and `sentry_sdk` reads `SENTRY_RELEASE` | DRIFTED | `rg -n 'os\.environ\|getenv' rsc`; commit 4fdff56 |
| The audit is `docs/AUDIT.md` | It is `docs/plans/AUDIT.md` | DRIFTED | commit f91cd85 |
| Lobbies open during a deploy have no stored record | `LobbyMessages` in the `Combines` and `DevLeague` groups stores each lobby's card, channel, message, and DM IDs, and teardown reads it back. Production holds one such record. The quoted line is gone from `docs/plans/discord-ui-refresh.md` | DRIFTED | `rsc/combines/lobby.py:29-38`; `rg -n 'no stored record' docs` prints nothing |
| (comment) The `presences` intent is unused | `/userinfo` and `/serverinfo` read member status and activities | WRONG | `rsc/utils/utils.py:848-858,940,985-992` |
| (comment) The intents are `members`, `message_content`, guilds, and messages | `/userinfo` also reads `member.voice`, which needs `voice_states` | WRONG | `rsc/utils/utils.py:839` |
| (comment) Red replies "You are not permitted to use this command." to `guild_only` failures | `@app_commands.guild_only` raises nothing. It sets `allowed_contexts`, so Discord hides the command in DMs | WRONG | `discord/app_commands/commands.py:2521-2533` |
| (body) `commands.Bot.is_owner` does the same as Red's owner check | It differs for a team-owned app, for `--owner`, and for `--co-owner` | WRONG | [Red behaviours](#red-behaviours-the-issue-misses), owner row |
| (body) Today Red gives members the `ErrorEmbed` for `RscException` | Red wraps `RscException` in `CommandInvokeError` and replies ``Error in command 'x'.`` | WRONG | `rsc/exceptions.py:12`; `redbot/core/tree.py:281-302` |
| (comment) Add a `/dev traceback` command | `/logs traceback` exists and records every root-logger record that has `exc_info` | WRONG | `rsc/developer/developer.py:134`; `rsc/developer/recorder.py:32-41` |
| (comment) `?mydata` shows the `end_user_data_statement` | Red reads `__red_end_user_data_statement__` from the module. rsc never sets it, so `?mydata 3rdparty` lists rsc as having no statement | WRONG | `redbot/core/core_commands.py:622-625,640-660` |
| (comment) Only sends with no explicit `allowed_mentions` would start pinging | 13 explicit `AllowedMentions(...)` objects leave `everyone` unset, and each would allow `@everyone` | WRONG | `rg -n 'AllowedMentions\(' rsc \| rg -v 'everyone=False\|:\s*#' \| wc -l` |
| (comment) The role opt-in is at `rsc/transactions/transactions.py:2452` | It is at `:2499` and `:2528` | DRIFTED | `rg -n 'roles=True' rsc/transactions/transactions.py` |

## Red behaviours the issue misses

Each row is a behaviour that Red 3.5.24 gives the bot and that a plain `commands.Bot` on discord.py 2.7.1 does not give, or gives differently.

| Behaviour | Red 3.5.24 | Plain discord.py 2.7.1 | The replacement needs |
|---|---|---|---|
| Bot-wide `AllowedMentions` | Sets `AllowedMentions(everyone=False, roles=False)` when no `allowed_mentions` is passed (`redbot/core/bot.py:226-227`). A partial per-call object merges with it, so `AllowedMentions(users=True)` sends `parse=["users"]` | Has no bot default. A field left unset counts as allowed, so `AllowedMentions(users=True)` sends `parse=["everyone", "users", "roles"]` (`discord/mentions.py:116-146`). 13 call sites leave `everyone` unset, including the staff-written welcome and AGM text at `rsc/welcome/welcome.py:48` and `rsc/admin/agm.py:173` | `allowed_mentions=AllowedMentions(everyone=False, roles=False)` on the bot, and a test that checks the merged payload of `AllowedMentions(users=True)` |
| Intents | Uses `Intents.all()` (`redbot/core/bot.py:209-213`) | Uses only what the bot passes. Without `presences`, `/userinfo` and `/serverinfo` show every member offline with no activity. Without `voice_states`, `/userinfo` drops the voice field. Neither raises an error | At least `members`, `presences`, and `voice_states`. `Intents.default()` already includes `voice_states`, `guilds`, `guild_messages`, and `emojis_and_stickers`. Privileged intents must be on in the developer portal for each application |
| Startup chunking | With `presences` on, guilds that are not large skip chunk requests (`discord/state.py:532-534`) | Without `presences`, every guild is chunked at startup. The final cache is the same, and READY arrives later | Nothing while `presences` stays on |
| `message_content` intent | Included in `Intents.all()` | The LLM `on_message` listener reads `clean_content` only for messages that mention the bot (`rsc/llm/llm.py:106,123`). Discord sends the content of messages that mention the bot without the privileged intent, so `message_content` may be unneeded. This is untested | A staging test before the intent is dropped |
| Sharded bot class | `Red` subclasses `AutoShardedBot` (`redbot/core/bot.py:99-101`) | `commands.Bot.shard_count` is `None`, so `self.bot.shard_count > 1` at `rsc/utils/utils.py:983` raises `TypeError` in `/serverinfo` | `AutoShardedBot`, or `(self.bot.shard_count or 1) > 1` |
| SIGTERM and shutdown | Handles SIGHUP, SIGTERM, and SIGINT (`redbot/__main__.py:499-505`). Shutdown calls `red.close()`, which unloads extensions so `cog_unload` runs, then tears down the Config driver | `Client.run` catches only `KeyboardInterrupt` and installs no signal handlers (`discord/client.py:919-937`). SIGTERM from `systemctl stop` or `docker stop` ends the process without `cog_unload`, so `close_api_clients`, the DM queue stop, and the web runner cleanup do not run | A SIGTERM and SIGINT handler that awaits `bot.close()` and then closes the database pool |
| Root logging | Attaches every handler to the root logger. Root is at INFO, or DEBUG with `--debug`, and the `discord` logger is at INFO. Two rotating files, `latest` and `red`, each roll at 1 MB and keep up to 9 parts (`redbot/logging.py:287-384`). In production the 9 `red` parts span 2026-10-05 to 2026-11-04 | `Client.run` configures only the `discord` logger, and `start()` configures nothing. `rsc.*` INFO and DEBUG records go nowhere. `rsc/__init__.py:12` already runs `logging.basicConfig()` at import | Root level, a stdout handler, and a rotating file handler set by the entry point, without a second root handler on top of `basicConfig()`. `decisions.tsv` records on-disk rotating files as a requirement |
| `/rsc loglevel` and `/logs tail` | `/rsc loglevel` sets `red.rsc` and `ballchasing` (`rsc/core.py:634-641`). `/logs tail` finds Red's `RotatingFileHandler` on the root logger by type and by `baseStem == "latest"`, and reads the current part only (`rsc/developer/developer.py:11,184-197`) | Neither the handler class nor the `red.rsc` name exists | `/rsc loglevel` follows the logger rename. `/logs tail` finds the bot's own handler by reference |
| Sentry for command errors | Red's tree logs command errors with `log.exception`, and `LoggingIntegration(event_level=ERROR)` turns them into Sentry events. `rsc/__init__.py:40-41` says it relies on this | A custom `on_error` replaces the default logging. Whatever it does not log at ERROR with `exc_info` never reaches Sentry or the `ExceptionRecorder` behind `/logs traceback` | An `on_error` that logs every unexpected error with `exc_info` |
| Error replies | Replies per error type. See [Error replies](#error-replies) | Logs and sends nothing. The member sees "The application did not respond" | The same messages in the same branch order |
| Global `interaction_check` | Drops interactions from bots, and enforces ignored channels and guilds and the allow and block lists (`redbot/core/tree.py:358-377`) | No check | Nothing. Production and dev have empty lists and no ignores |
| Owner resolution | `_setup_owners` (`redbot/core/bot.py:1304-1316`) adds the owner of a user-owned app unless `--owner` or a stored `owner` is set. It adds team admins and developers only with `--team-members-are-owners`, and always adds `--co-owner` IDs. An empty owner set stops startup | `is_owner` uses `owner_id` or `owner_ids` when set. Otherwise it calls `application_info()`, and every team admin and developer counts as an owner (`discord/ext/commands/bot.py:537-552`). Production passes `--owner 138778232802508801` (`docs/deployment.md:60`) | `owner_ids` set to that ID, and a startup failure when the set is empty |
| `help_command` | Passes `help_command=None` and adds Red's own prefix `help` (`redbot/core/bot.py:241,245`) | `commands.Bot` installs `DefaultHelpCommand` | `help_command=None` |
| Prefix commands | Core, CogManagerUI, and Downloader answer on the prefix (`!` in production). Dev commands load only with `--dev`. Production disables `contact` | The default `on_message` processes prefix commands for the bot's `command_prefix` | A prefix that cannot match, or `when_mentioned` |
| Event loop | Installs `uvloop.EventLoopPolicy()` when `uvloop` imports (`redbot/__init__.py:292-302`). Red depends on `uvloop==0.21.0` on Linux | Uses the stock asyncio loop | `uvloop` declared and installed by the entry point, or the stock loop chosen on purpose |
| Cog-load failure | Loads each package under a 30 s `wait_for`. A failed `rsc` load is logged, and the bot stays up without the cog (`redbot/core/bot.py:1267-1299`) | An exception in `setup_hook` aborts startup, with no timeout | A runbook note on the different failure mode. `Restart=always` restarts the process |
| Command sync | `RedTree` keeps a global command out of the tree unless its name is in `enabled_slash_commands`. Red syncs only on `[p]slash sync` and never removes stale names (`redbot/core/tree.py:54-250`) | Every added command is in the tree. Nothing syncs on its own | An explicit sync path, and a decision on the 6 commands production does not enable |
| `Config` value lock | `async with store.LobbyMessages() as saved` serializes each read-modify-write on `LobbyMessages` (`rsc/combines/lobby.py:90,123,151`) | Not applicable once `Config` is gone | A transaction or row lock for per-lobby writes |
| `[p]traceback` | Keeps the last `CommandInvokeError` traceback in `bot._last_exception` | Not present | Nothing. `/logs traceback` covers it when `on_error` logs with `exc_info` |
| `?mydata forgetme` | Open to members (`allow_user_requests` is true in production and dev). It reports that rsc did not handle deletion, because rsc has no `red_delete_data_for_user` | Not present | A corrected data statement. See [Per-user data](#per-user-data) |
| Smaller losses | Warns about clock drift in `on_message`, calls `logging.captureWarnings(True)` with a `DeprecationWarning` filter, DMs owners about Red updates, and logs tree errors on the `red` logger | Not present | Log searches by logger name change with the rename |
| Launch command | Production runs `python -O`, which strips `assert` statements (`docs/deployment.md:60`) | The same if the new unit keeps `-O` | An explicit choice in the new unit |

### Error replies

Red's `RedTree.on_error` checks the error types in this order. Each reply goes through `_send_from_interaction` (`redbot/core/tree.py:252-264`). With no response yet, the reply is an ephemeral `send_message`. After a response or a `defer()`, it is an ephemeral `followup.send`. A followup after a public `defer()` replaces the public "thinking" message and stays public, which is Discord API behaviour inferred from the source. After the interaction token expires, the reply is a public `channel.send`. Red ignores per-command error handlers, and rsc has none.

| Error | Red reply | Lines in `redbot/core/tree.py` | Notes |
|---|---|---|---|
| `CommandNotFound` | "Command not found." Also logs a warning | 274-280 | Matters after a sync drops a command that clients still have cached |
| `CommandInvokeError` | ``Error in command 'x'.`` Users in `owner_ids` also see "Check your console or logs for details." Logs with `log.exception` on logger `red` | 281-302 | The `invoke_error_msg` setting overrides the text. It is `null` in production and dev. `RscException` subclasses `Exception` (`rsc/exceptions.py:12`) and lands here, so an `ErrorEmbed` for it is a visible change |
| `TransformerError` | `str(error)`, which reads `Failed to convert {value} to {Name}` | 303-306 | rsc transformers raise it at `rsc/transformers.py:27,31,106,118` |
| `BotMissingPermissions` | `I require the "Manage Roles" permission to execute that command.` | 307-320 | Red checks it before `CheckFailure`. A handler that catches only `CheckFailure` tells members they lack a permission the bot lacks. 5 sites |
| `NoPrivateMessage` | "That command is not available in DMs." | 321-325 | Only `has_role` and `has_any_role` raise it, and rsc uses neither |
| `CommandOnCooldown` | "This command is on cooldown. Try again" plus a relative timestamp, deleted after `retry_after` | 326-333 | rsc has no app-command cooldowns |
| `CheckFailure`, including `MissingPermissions` | "You are not permitted to use this command." | 337-340 | 35 `has_permissions` sites |
| Any other `AppCommandError` | No reply. Logs the error type with `log.exception` | 341-342 | |

## Stored data the importer must handle

Regenerate the schema with `inspect_config.py --data /dev/null --schema-only`. Regenerate the stored inventory with `inspect_config.py --data <instance dir>`, and keep its output out of the repo.

### Groups and identifiers

`Config.get_conf(self, identifier=6349109713, force_registration=True)` at `rsc/core.py:141` registers 14 groups with 89 keys. `GUILD` uses `register_guild`. The other 13 are custom groups addressed by string identifiers such as `str(guild.id)`. Key names and defaults are in [evidence A, section 2](evidence/A-code-inventory.md#2-stored-data-as-registered-in-code).

| Group | Identifiers | Keys | Registered in |
|---|---|---|---|
| `GUILD` | guild | 5 | `rsc/core.py` |
| `Admin` | guild | 14 | `rsc/admin/admin.py` |
| `PermFAPoll` | guild, tier ID | 12 | `rsc/admin/permfa_poll.py` |
| `Ballchasing` | guild | 5 | `rsc/ballchasing/ballchasing.py` |
| `Combines` | guild | 4 | `rsc/combines/manager.py` |
| `DevLeague` | guild | 5 | `rsc/devleague/devleague.py` |
| `Events` | guild | 12 | `rsc/events/events.py` |
| `FreeAgents` | guild | 1 | `rsc/freeagents/freeagents.py` |
| `LLM` | guild | 8 | `rsc/llm/llm.py` |
| `LLMUsage` | guild, user ID or `0` | 3 | `rsc/llm/llm.py` |
| `Thread` | guild | 3 | `rsc/moderator/thread.py` |
| `Numbers` | guild | 1 | `rsc/numbers/numbers.py` |
| `Transactions` | guild | 12 | `rsc/transactions/transactions.py` |
| `Welcome` | guild | 4 | `rsc/welcome/welcome.py` |

Identifier facts:

- `PermFAPoll`'s second identifier is the tier ID (`rsc/admin/permfa_poll.py:978-996`). There is one record per guild and tier. `TierId` in the record repeats the identifier, and `PollId` is a value. Production confirms the key shape.
- `LLMUsage`'s second identifier is a user ID, or `0` for the guild-wide bucket (`rsc/llm/agent/service.py:200-213`). `record_usage` updates both rows with an unsynchronised read-modify-write.
- Red's core `CUSTOM_GROUPS` registry gives depth 2 for `PermFAPoll` and `LLMUsage` and depth 1 for the rest.
- Every snowflake value is a JSON int. No ID is stored as a string.
- JSON object keys are strings. Guild and user identifiers need `int()`. The keys of `Thread.Groups` are free-text names, and the keys of `Recipients` and `LobbyMessages` are ID strings inside a value.

| Measure | Production `rscbot2` | Dev `rsc` |
|---|---|---|
| Storage backend | JSON | JSON |
| `cogs/RSC/settings.json` size | 42,534 bytes | 7,418 bytes |
| Top-level identifiers | `6349109713` only | `6349109713` only |
| Groups stored | 14, all registered | 15, including an unregistered flat `GLOBAL` group |
| First-level identifiers | 2 guilds | 2 guilds and the non-numeric `nickmdev` in `Transactions` and `Combines` |
| Leaf keys stored | 552 | 105 |
| Stale keys | 2 | 14 |
| Registered keys never stored | 13 | 22 |
| `LLMUsage` rows | 132 | 3 |
| `PermFAPoll` records | 5, with 15 to 34 recipients each | 1, with 1 recipient |
| `AnnouncedTrades` | 200 ints, the `ANNOUNCED_TRADES_MAX` cap | never stored |
| `DevLeagueRoleUsers` | 15 | 1 |
| `LLMBlacklist` | 2 | 1 |
| `FreeAgents.CheckIns` | 1 | 0 |
| `Thread.Groups` | 11 entries in each of 2 guilds | 3 |
| `LobbyMessages` | 1 record in `DevLeague`. `Combines` never stored | empty in `DevLeague`. `Combines` never stored |
| `SeenIds`, `Substitutes` | empty | empty |

### Stale keys

No code under `rsc/` reads any of these keys.

| Group | Production | Dev only |
|---|---|---|
| `LLM` | `SimilarityCount`, `SimilarityThreshold` (the only float) | the same two |
| `GLOBAL`, an unregistered group | none | `ApiKey`, `ApiUrl`. The `ApiKey` differs from both guilds' keys |
| `GUILD` | none | `WelcomeChannel`, `WelcomeRoles`, `WelcomeMsg` (copies of the `Welcome` values), `RapidApi` |
| `Combines` | none | `Capacity`, `Public`, both under `nickmdev` |
| `Ballchasing` | none | `ScoreReportCategory` (the old name of `ReportCategory`), `TimeZone` |
| `Admin` | none | `MatchDayTimes`, `PermFAChannel` |

The 2024 dev snapshot holds 12 of the 14 dev stale keys, all but `MatchDayTimes` and `PermFAChannel`. Red never deletes a stored key.

### Defaults and nulls

A key that was never stored reads as its registered default. Production never stored 13 keys. They are `Admin.RetireAuditEnabled`, `Transactions.ContractExpirationMessage`, `Transactions.TradeAnnouncements`, `Transactions.TradeRoleUpdates`, `Combines.LobbyMessages`, `LLM.LLMGuildDailyCap`, `LLM.LLMPublicAsk`, `LLM.LLMUserCooldown`, `LLM.LLMUserDailyCap`, `Events.ActionFilter`, `Events.CategoryFilter`, `Events.EventInterval`, and `Events.SeverityFilter`.

Two list keys default to `null`, not `[]`. They are `DevLeague.DevLeagueRoleUsers` (`rsc/devleague/devleague.py:17`) and `LLM.LLMBlacklist` (`rsc/llm/llm.py:33`). Stored nulls also appear in `PermFAPoll.ClosedBy`, `PermFAPoll.LastRemindAt`, and `Admin.ActivityCheckMsgId`.

### Datetime formats

The store uses five datetime formats. Each needs its own parser.

| Key | Format | Written by |
|---|---|---|
| `Events.ConfirmedCreatedAt` | ISO 8601 with a `T` and an offset | `.isoformat()` |
| `LLMUsage.day` | date only, `YYYY-MM-DD` | `usage_day()` |
| `PermFAPoll.CreatedAt`, `ExpiresAt`, `ClosedAt`, and `Recipients.*.responded_at` | Unix seconds as an int | `PermFAPoll.to_dict()` |
| `CheckIns[].date`, `Substitutes[].date` | `str(datetime)` with a space separator and the guild time zone's offset | `str(datetime.now(tz))` |
| `LobbyMessages.*.card.started_at` | ISO 8601 from pydantic's JSON dump | `LobbyCard` |

### Nested shapes

| Key | Shape |
|---|---|
| `Thread.Groups` | object of free-text name to `{category, role}`, both ints |
| `PermFAPoll.Recipients` | object of user-ID string to `{name, mmr, delivery, messages, response, responded_at}`. `messages` is a list of `[channel_id, message_id]` pairs. `mmr`, `response`, and `responded_at` can be null |
| `Combines.LobbyMessages`, `DevLeague.LobbyMessages` | object of lobby-ID string to `{card, channel_id, message_id, dms, executor_id}`. `card` holds `kind`, `lobby_id`, `tier`, `lobby_name`, `lobby_pass`, `home`, `away`, `lobby_maker`, `home_vc_url`, `away_vc_url`, `match_url`, and `started_at`. `dms` is a list of `[channel_id, message_id, side]` triples |
| `FreeAgents.CheckIns` | list of `{date, player, tier, visible}` |
| `Transactions.Substitutes` | list of `{date, franchise, gm, player_in, player_out, team}` |
| `Transactions.AnnouncedTrades`, `Events.SeenIds` | list of ints |
| `Welcome.WelcomeRoles`, `LLM.LLMBlacklist`, `DevLeague.DevLeagueRoleUsers` | list of ints |
| `Events.CategoryFilter`, `ActionFilter`, `SeverityFilter` | list of strings |

Free-text values are stored unchanged. They include `Admin.Dates`, `Admin.AgmMessage`, `Admin.IntentMissingMsg`, `Transactions.CutMessage`, and `Welcome.WelcomeMsg`, which holds `{member.mention}` placeholders.

### Secrets

These stored values are credentials, and all are plain text:

- `GUILD.ApiKey`, stored for both production guilds.
- `LLM.OpenAIKey` and `LLM.OpenAIOrg`.
- `Ballchasing.AuthToken`, stored for both production guilds.
- The bot `token` in Red's `core/settings.json`, outside the cog's file.
- `lobby_pass` inside each `LobbyMessages` card. Production holds one.
- On dev only, the stale `GUILD.RapidApi` and `GLOBAL.ApiKey`.

`Combines.CombinesApi` is a URL set through `_set_combines_api` (`rsc/combines/manager.py:421-422`), and the dev value holds no credentials. Production stores it for both guilds. `SENTRY_DSN` is outside `Config`, in the systemd drop-in.

### Per-user data

These keys hold Discord user IDs or user data:

- `LLMUsage`, one row per user per guild.
- `FreeAgents.CheckIns[].player`.
- `DevLeague.DevLeagueRoleUsers`.
- `PermFAPoll.Recipients`, with each user's name, MMR, delivery state, DM message IDs, and response, plus `CreatedBy` and `ClosedBy`.
- `Transactions.Substitutes[]`, through `gm`, `player_in`, and `player_out`.
- `LobbyMessages.*.executor_id` and the player names in `card.home` and `card.away`.
- `Admin.ActivityCheckDmLastExecutor` and `Admin.IntentDmLastExecutor`.

`rsc/info.json:12` says the cog "does not persistently store data or metadata about users", which these keys contradict.

### The `rsc/types.py` gaps

Ten TypedDicts match their group's key names. They are `AdminSettings`, `CombineSettings`, `DevLeagueSettings`, `LLMSettings`, `LLMUsageRecord`, `TransactionSettings`, `EventSettings`, `WelcomeSettings`, `ModThreadSettings`, and `NumbersSettings`. Four groups have none. `GUILD` and `Ballchasing` are plain dicts (`rsc/core.py:78`, `rsc/ballchasing/ballchasing.py:49`). `FreeAgents` types only the list element as `CheckIn`. `PermFAPoll` is the `PermFAPoll` dataclass in `rsc/admin/permfa_poll.py`.

Thirteen fields are typed as `discord.Role`, `discord.TextChannel`, or `discord.CategoryChannel`, while the setters store `.id` as an int. They are `ActivityCheckMissingRole`, `IntentChannel`, `IntentMissingRole`, `CombinesCategory`, `LLMBlacklist`, `TransChannel`, `TransLogChannel`, `TransRole`, `WelcomeChannel`, `WelcomeRoles`, `PrimaryCategory`, `ManagementRole`, and `NumbersRole`. These types cannot validate the stored JSON as written.

### Red core settings in production

The production `core/settings.json` has no `GUILD`, `MEMBER`, `USER`, `CHANNEL`, or `ROLE` overrides. `owner` is `null`, `invoke_error_msg` is `null`, and `whitelist` and `blacklist` are empty. `prefix` is `["!"]`, `packages` is `["downloader", "rsc"]`, and `disabled_commands` is `["contact"]`. `datarequests.allow_user_requests` is true. `enabled_user_commands` and `enabled_message_commands` are empty.

The Permissions cog is not loaded. ModLog has 0 cases and no guild settings. Downloader records one installed cog, `rsc`, from the repo `rscbot` on branch `master` at commit `967c01b`.

### State held only in memory

A restart loses this state, and no importer can carry it.

| State | Where | What a restart loses |
|---|---|---|
| Scheduled DMs | `DMHelper._scheduled`, `rsc/utils/dm.py:88`, fed by `/admin directmessage send_at:` | every future-dated DM, with no warning |
| Pending DM queue | `DMHelper._queue`, `rsc/utils/dm.py:84`. `cog_unload` calls `stop(drain=False)` | the unsent rest of a bulk send |
| Lobby background tasks | `LobbyRunner.background_tasks`, `rsc/lobbies/runner.py:107` | lobby creation in progress, and teardown inside its 30 s delay |
| Duplicate-webhook guard | `LobbyRunner.active_lobbies`, `rsc/lobbies/runner.py:106` | the guard. The channel-name check remains |
| Ballchasing upload ledger | `_bc_upload_ledger`, `rsc/ballchasing/ballchasing.py:138` | one hour of replay dedupe |
| Event poller runtime state | `_event_state`, `rsc/events/events.py:86` | backoff and the health alert flag. The cursor is stored |
| LLM per-user cooldown | `CooldownTracker._last`, `rsc/llm/agent/budget.py:80-90` | seconds-long cooldowns. Daily caps are stored |
| Exception recorder | `rsc/developer/recorder.py:30` | `/logs traceback` history |

## Red usage inventory at 967c01b

`scripts/red_remaining.py` counts what is left of Red. With `--gate` it exits 1 while anything remains, and it exits 1 at `967c01b`.

```
$ python3 -I scripts/red_remaining.py
redbot imports                  60 hits in  52 files
Red Config calls               150 hits in  19 files
red.* logger names              96 hits in  88 files
Red bot type                    40 hits in  21 files
red-discordbot dependency    pyproject.toml, uv.lock
Red info.json files          info.json, rsc/info.json, tests/info.json
```

`redbot imports` scans `rsc`, `tests`, and `scripts`. `Red Config calls` scans `rsc`. `red.* logger names` and `Red bot type` scan `rsc` and `tests`, and `Red bot type` also counts comments that name Red.

| Measure | Count | Command |
|---|---|---|
| Python modules under `rsc/` | 157 | `find rsc -name '*.py' \| wc -l` |
| Modules under `rsc/` that import `redbot` | 47 | `rg -l '(from\|import) redbot' rsc \| wc -l` |
| Of those, modules that import only `app_commands` or `Transform` | 32 | the loop in the claims table |
| Modules that import `redbot.core.config.Group` | 4 | `rg -l 'config import Group' rsc \| wc -l` |
| `self.config`, `cog.config`, and `self.cog.config` references | 178 in 19 files | `rg -o '\b(self\|cog\|self\.cog)\.config\b' rsc \| wc -l` |
| Module-level `red.rsc.*` loggers | 85 in 84 files | `rg -o '^\w+ = logging\.getLogger\("red\.rsc' rsc \| wc -l` |
| `getLogger("red.rsc...")` calls, including `/rsc loglevel` | 86 | `rg -o 'getLogger\("red\.rsc[^"]*"\)' rsc \| wc -l` |
| `red.rsc` strings, including a docstring at `rsc/transactions/transactions.py:215` | 87 | `rg -o 'red\.rsc' rsc \| wc -l` |
| Mixins on `RSC` | 36 | `awk '/^class RSC\(/{f=1;next} f&&/commands.Cog,/{exit} f' rsc/core.py \| rg -c 'MixIn,'` |
| `@commands.Cog.listener` uses | 5 | `rg -n 'Cog\.listener' rsc` |
| Top-level app commands | 67 | `.venv/bin/python -B -c 'import rsc.core as c; print(len([x for x in c.RSC.__cog_app_commands__ if x.parent is None]))'` |
| `has_permissions` and `bot_has_permissions` checks | 35 and 5 | `rg -o 'app_commands\.checks\.\w+' rsc \| sort \| uniq -c` |
| `@bot_owner_required` and `@elevated_role_required` | 14 and 10 | `rg -c '@bot_owner_required' rsc`; `rg -c '@elevated_role_required' rsc` |
| `is_owner` calls | 1 | `rg -n 'is_owner' rsc` |
| `tree.sync` calls | 0 | `rg -n '\.sync\(' rsc` |
| `@tasks.loop` loops | 5 | `rg -c 'tasks\.loop' rsc` |
| `allowed_mentions=` arguments | 36 | `rg -o 'allowed_mentions=' rsc \| wc -l` |
| `AllowedMentions(...)` objects that leave `everyone` unset | 13 | `rg -n 'AllowedMentions\(' rsc \| rg -v 'everyone=False\|:\s*#' \| wc -l` |
| Test files that import `redbot` | 5 | `rg -l redbot tests \| wc -l` |
| Test files that fake `Config` groups | 10 | `rg -l '\.custom\b\|cog\.config\|\.config\s*=' tests \| wc -l` |
| Red's unconditional `==` pins | 32 | `rg '^Requires-Dist: ' .venv/lib/python3.11/site-packages/red_discordbot-3.5.24.dist-info/METADATA \| rg '==' \| rg -vc ';'` |
| `override-dependencies` entries | 9 | `awk '/override-dependencies/,/\]/' pyproject.toml` |
| Lines in `rsc/abc.py` | 1005 | `wc -l rsc/abc.py` |

Red usage that the issue does not list:

- `from redbot.core import Config as RedConfig` types `RSCMixIn.config` (`rsc/abc.py:14,84`).
- `from redbot.logging import RotatingFileHandler` backs `/logs tail` (`rsc/developer/developer.py:11`).
- `isinstance(bot, Red)` guards persistent buttons in `ready_cog()` (`rsc/views.py:25`).
- `force_registration=True` makes `Config` reject unregistered attributes (`rsc/core.py:141`).
- `tests/test_lobby_lifecycle.py:20-22,44-56` uses Red's private `_drivers` and `_config_cache`.
- The CI `runtime` job imports `redbot.__main__` and `redbot.core.bot` (`.github/workflows/ci.yml:58`).
- pytest `addopts` disables the `aiohttp-json-rpc` and `anyio` plugins that Red pulls in (`pyproject.toml:165`).
- `pip` is a runtime dependency only because Red imports it at startup (`pyproject.toml:11-13`).

## Self-update from Discord

This section lists facts only.

### What `[p]cog update` does today

1. Downloader runs `git reset --hard origin/<branch>`, then `git pull --recurse-submodules -q --ff-only`, on its own clone under `<data>/cogs/RepoManager/repos/<name>` (`redbot/cogs/downloader/repo_manager.py:107-111,824-850`). A failed pull skips that repo's cogs.
2. It diffs the installed commit against the new HEAD with `git diff-tree`, per cog folder (`redbot/cogs/downloader/downloader.py:266-353`). A change to `uv.lock` or `pyproject.toml` alone does not mark `rsc` for update.
3. It pip-installs each cog's `info.json` `requirements` into `<data>/cogs/Downloader/lib` (`downloader.py:434-466`). `rsc/info.json` declares none.
4. It copies the cog folder into the CogManager install path with `shutil.copytree(..., dirs_exist_ok=True)` (`redbot/cogs/downloader/installable.py:115-136`). Files deleted from the repo stay in the install path, which is inferred from `dirs_exist_ok`.
5. It asks whether to reload, with reactions and a 30 s timeout, and only for loaded cogs (`downloader.py:1700-1743`). The success message names the updated cogs and reminds the owner to run `slash sync`. It shows no commit range (`downloader.py:1631-1667`).
6. `Core.reload` runs `_unload`, then `_load` (`redbot/core/core_commands.py:300-318`). `_load` re-executes every imported `rsc.*` module in place, then calls Red's own `load_extension` (`redbot/core/bot.py:1725-1744`). There is no rollback. If the new code fails to load, the bot runs without the `rsc` cog.
7. Production installs the cog through Downloader from the repo `rscbot` (`docs/deployment.md:11`), and builds the venv from `~/repos/rsc`. A `uv.lock` change needs `git pull && uv sync --locked --no-dev` before `cog update`, and a Red pin change needs a restart (`docs/deployment.md:85-94`).

### What discord.py's `reload_extension` does

1. Unloading removes the cogs, commands, listeners, and app commands that come from modules under `rsc`, then deletes every `rsc.*` entry from `sys.modules` (`discord/ext/commands/bot.py:912-955`). The reload re-imports every module.
2. If the new load raises, it calls the old module's `setup(bot)` and restores the old `sys.modules` entries (`discord/ext/commands/bot.py:1130-1154`). The old cog's `cog_unload` has already run by then (`rsc/core.py:186-214`).
3. The rollback fires only on an exception that escapes `setup`. `cog_load` swallows `ExceptionGroup` (`rsc/core.py:177-184`), and per-guild setup gathers errors with `return_exceptions=True` (`rsc/core.py:250-260`). A reload that breaks every guild's caches counts as a success.
4. `cog_unload` removes the dynamic items (`rsc/core.py:202`), and `setup` adds them back (`rsc/core.py:230`). A persistent view added with `add_view(..., message_id=...)` is replaced when added again and is not removed on unload (`discord/ui/view.py:940-955`, inferred).
5. `cog_unload` cancels the 5 task loops (`rsc/core.py:189-196`) and cleans up the web runner (`rsc/core.py:211-214`). `start_webapp` binds port 8008 again, and webhooks get connection refused during the gap.
6. Compared with a restart, a reload keeps only the gateway session and discord.py's guild and member cache. `setup()` rebuilds every cog cache for every guild either way, and the DM queue and lobby runner state are lost either way.
7. A bot class defined inside the `rsc` package is re-imported on reload. The running bot stays an instance of the old class, so `isinstance(client, RSCBot)` in the new code fails (inferred).

[Evidence E](evidence/E-self-update.md) holds the full report.

## Production facts still unverified

| Fact | How to check |
|---|---|
| Launch flags beyond `--owner`, `-O`, and `--no-prompt`, such as `--dev`, `--mentionable`, `--co-owner`, and `--team-members-are-owners` | `systemctl show red2@rscbot2.service -p ExecStart` on the production host |
| Whether the production application is team-owned | The application's page in the Discord developer portal, or `(await bot.application_info()).team` |
| Which privileged intents are on for the production application | The **Bot** page of the application in the developer portal |
| Which app commands Discord has registered for the production application, compared with the 62 enabled names | `[p]slash list` on production, or `await bot.tree.fetch_commands()` |
| Who posts to the webhooks on `localhost:8008`, and from which host | `ss -tnp '( sport = :8008 )'` on the production host during a combines or Dev League night |
| Time from process start to ready | The gap between the start line and `Finished preparing caches.` in `journalctl -u red2@rscbot2.service` |
| Whether Docker is installed on the production host | `docker --version` on the production host |
| Whether `message_content` is needed for the LLM listener | Run the staging bot without the intent and mention it |

The production backup settled the rest. It uses the JSON backend. It has no stale keys beyond the two `LLM` keys and no non-numeric identifiers. Its core settings have no per-guild admin or mod roles, no allow or block lists, and no ignores. The Permissions cog is not loaded, and ModLog has no cases. The legacy 2023 production bot had 16 Permissions rules, 632 ModLog cases, per-guild admin and mod roles, and disabled commands, and none of that carried over to `rscbot2`.

## Claims confirmed

- One `RSC(commands.Cog)` combines 36 mixins through `CompositeMetaClass`, which is `CogMeta` plus `ABCMeta` (`rsc/abc.py:1001`).
- The cog has 5 `@commands.Cog.listener` uses, standard `cog_load` and `cog_unload`, and no `red_*` hooks.
- Every bot attribute the cog uses is plain discord.py.
- `Config` uses identifier `6349109713`, `register_guild` with 5 keys, and 13 custom groups, for 14 groups and 89 keys.
- The heaviest `.config` users are `transactions.py` and `admin.py` with 24 each, and `llm.py` and `events.py` with 22 each.
- `bot_owner_required` calls `bot.is_owner` (`rsc/checks.py:29`). It is the only `is_owner` call, and it gates 14 commands.
- The cog has 85 module-level `red.rsc.*` loggers.
- The cog has no `CommandTree.on_error`, no `cog_app_command_error`, and no `tree.sync` call.
- The cog has 35 `has_permissions` and 5 `bot_has_permissions` checks.
- `rsc/` imports no Red `checks`, `bank`, `i18n`, `data_manager`, or `redbot.core.utils`.
- Red 3.5.24 declares `Requires-Python: >=3.8.1,<3.12`.
- The three git dependencies are locked to commits in `uv.lock`.
- Downloader installs no dependencies for the cog, because neither `info.json` has a `requirements` key.
- The aiohttp app listens on `localhost:8008` with 5 POST routes and no authentication.
- The repo has no Dockerfile, compose file, or systemd unit.
- Nothing in `rsc/`, `tests/`, or `scripts/` imports `trio`. `rsc/` imports neither `rich` nor `pip`. `pytz` has one import, in `rsc/core.py`.
- `[tool.mypy]` and `[tool.isort]` are still in `pyproject.toml`.
- AUDIT H-0, H-7, H-17, and C-5 say what the issue says they say.
- Red sets the `AllowedMentions(everyone=False, roles=False)` default and `Intents.all()`.
- Red's tree replies as the comment describes to `CommandInvokeError`, `has_permissions`, `bot_has_permissions`, `TransformerError`, and cooldowns.
- Red's global `interaction_check` drops bots and enforces ignores and the allow and block lists.
- The Dev cog loads only with `--dev`. Red does not persist presence across restarts.
- `datarequests.allow_user_requests` is true, and rsc does not implement `red_delete_data_for_user`.
- `Config` is a JSON file per cog, and old keys stay in the file.
- Production and dev have empty allow and block lists and no ignores.
- A deploy today is a code update plus a reload, and app command changes need a manual `[p]slash sync`.
