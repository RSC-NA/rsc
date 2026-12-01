# Development

How to get a working copy running, how to test it, and the conventions the codebase follows.

## Prerequisites

- Python 3.11. [.python-version](../.python-version) pins `3.11.15`, which uv downloads if it isn't installed, so development, CI and production run the same interpreter. `pyproject.toml` allows `>=3.11,<3.12`.
- [uv](https://docs.astral.sh/uv/). Every command below goes through it, and production builds its environment with it too.
- A Discord application and bot token for a **test** bot, plus a test server you control. Never develop against the production bot.
- An RSC API key for the staging API (`https://staging-api.rscna.com/api/v1`), if you want the bot to do anything league-related.

## Set up the environment

```sh
git clone git@github.com:RSC-NA/rsc.git
cd rsc
uv sync                    # creates .venv with runtime + dev dependencies
uv run pre-commit install  # ruff, ty, codespell, and the uv lock, audit and sync hooks
```

`uv sync --group scripts` adds the extra packages the one-off utilities in [scripts/](../scripts/) need (OpenCV, matplotlib, and so on). The bot doesn't need them.

Three dependencies come from git rather than PyPI (see `[tool.uv.sources]` in [pyproject.toml](../pyproject.toml)):

| Package | Repo | Used for |
|---|---|---|
| `rscapi` | [RSC-NA/rsc-api-client](https://github.com/RSC-NA/rsc-api-client) | Generated client for the RSC website API |
| `python-ballchasing` | [xentrick/python-ballchasing](https://github.com/xentrick/python-ballchasing) | ballchasing.com API client |
| `replay-parser` | [xentrick/python-replay-parser](https://github.com/xentrick/python-replay-parser) | Reading Rocket League `.replay` headers |

## Run a development bot

The bot is a plain [discord.py](https://discordpy.readthedocs.io/) program started with `python -m rsc`. It reads its process settings from the environment or from a git-ignored `.env` file in the folder you start it from, and keeps everything else in PostgreSQL.

1. Start PostgreSQL from [compose.yaml](../compose.yaml) and create the schema:

   ```sh
   POSTGRES_PASSWORD=<password> docker compose up -d db
   export DATABASE_URL=postgresql://rsc:<password>@127.0.0.1:5432/rsc
   uv run alembic upgrade head
   ```

   If another PostgreSQL already listens on 5432, add `POSTGRES_PORT=5433` in front of the compose command and use that port in `DATABASE_URL`. Compose also reads both variables from `.env`.

   The compose project is named `rsc-bot` in `compose.yaml`, so the container is `rsc-bot-db-1` and the data is in the volume `rsc-bot_pgdata`, whatever the checkout folder is called. Two checkouts on one machine therefore share one database. A database that was started before the name was fixed is still in a volume named after its folder, such as `rsc_pgdata`. To keep using it, set `COMPOSE_PROJECT_NAME=<that folder's name>` in that checkout's `.env`, which overrides the name in the file.

   To start from settings a Red instance stored, import them with [scripts/import_red_settings.py](../scripts/import_red_settings.py), see [Scripts](scripts.md).

2. Copy [.env.example](../.env.example) to `.env` and fill in the three required values: `DISCORD_TOKEN` for your **test** bot, `DATABASE_URL`, and `OWNER_IDS` with your own Discord user ID. [Configuration: process settings](configuration.md#process-settings) lists every variable. The bot stops at startup with one line naming any that is missing.

3. In the Discord developer portal, turn on the three privileged gateway intents for the test application: Presence, Server Members and Message Content.

4. Register the slash commands on the first start only, and leave the bot running:

   ```sh
   uv run python -m rsc --sync
   ```

   `--sync` is for the first start of a bot account. Leave it off on every later start. The bot never registers commands on a normal start. After you change a command's name, options, choices or description, run `/dev sync` in Discord (bot owner only).

   Do not restart with `--sync` again and again. Discord slows down repeated syncs. In a live test the second and third `--sync` starts within two minutes waited 46 s and 32 s for Discord to answer, where the first took under a second. The sync runs in the background, so the bot connects and answers commands meanwhile. The log says `Syncing the commands with Discord in the background.` when it starts, warns after 10 s if Discord has not answered, and says `Synced 62 commands with Discord`, with the names it added and removed, when it ends. For the same reason `/dev sync` inside a minute of another sync shows a "Waiting for Discord" card until Discord takes it.

5. Configure the server (see [Configuration](configuration.md)): `/rsc url`, `/rsc key`, `/rsc league`. These commands are restricted to the bot owner, which is whoever `OWNER_IDS` names.

Add `--debug` to log at DEBUG whatever `LOG_LEVEL` says. It can be combined with `--sync`. A start at DEBUG is debug mode, the only mode that writes the full LLM requests to `logs/llm-debug.log`. `/rsc loglevel DEBUG` on a bot started without it does not write them. In a terminal the console log is drawn by rich, with coloured levels and boxed tracebacks. Piped to a file or another program, it is plain text. [Operations: logs](operations.md#logs) has the details.

Only one process may use a bot token at a time, so stop one copy before you start another. Two copies answer every command twice.

After editing code, restart the bot. Ctrl+C or SIGTERM closes it cleanly. The cog's `cog_unload()` stops the task loops, the DM queue and the web listener, and then the database pool closes. See [Architecture: lifecycle](architecture.md#lifecycle).

`uv run python -m rsc --check` loads every command without logging in to Discord or connecting to the database, checks the command list against Discord's limits, and exits non-zero with the reason if something is wrong. CI runs it against an environment that has only the runtime dependencies. Run it after changing imports, dependencies or the command lists.

### Debug in VS Code

`.vscode/` is git-ignored, so the launch configuration is not in the repository. Create `.vscode/launch.json` with this content:

```json
{
  "version": "0.2.0",
  "configurations": [
    {
      "name": "RSC bot",
      "type": "debugpy",
      "request": "launch",
      "python": "${workspaceFolder}/.venv/bin/python",
      "module": "rsc",
      "args": ["--debug"],
      "cwd": "${workspaceFolder}",
      "console": "integratedTerminal"
    },
    {
      "name": "RSC bot: sync commands, then run",
      "type": "debugpy",
      "request": "launch",
      "python": "${workspaceFolder}/.venv/bin/python",
      "module": "rsc",
      "args": ["--debug", "--sync"],
      "cwd": "${workspaceFolder}",
      "console": "integratedTerminal"
    }
  ]
}
```

Both entries need the Python Debugger extension, which provides the `debugpy` type. They run the bot from the checkout's own `.venv`, at DEBUG, in the integrated terminal, so the console log keeps its rich layout. Both are debug mode, so they write `logs/llm-debug.log`. Press F5 to start "RSC bot". Use the second entry only for the first start of a bot account, as with `--sync` on the command line.

### Adding a migration

Create a revision in [rsc/db/migrations/versions/](../rsc/db/migrations/versions/) and change [rsc/db/tables.py](../rsc/db/tables.py) to match. `uv run alembic check` compares the two. A revision may only expand the schema, because `/dev update` migrates while the old code is running and never downgrades. [Operations: migrations must only expand](operations.md#migrations-must-only-expand) states the rule, and `tests/test_migrations.py` enforces it.

### Adding or removing a slash command

[rsc/tree.py](../rsc/tree.py) holds two sets of top-level command names. `SYNCED_COMMANDS` is what Discord is told about. `UNPUBLISHED_COMMANDS` is defined in code but kept out of Discord, so those commands are neither listed nor runnable. A new top-level command has to go in one of them, and `tests/test_command_sync.py` fails with instructions until it does. Subcommands of an existing group need nothing.

### Testing the website webhooks locally

Combines and Dev League lobbies are driven by the website posting to the bot's web server, on `localhost:8008` unless `WEB_HOST` or `WEB_PORT` say otherwise. Two scripts fake those posts with the sample payloads in [data/combines/](../data/combines/) and [data/devleague/](../data/devleague/):

```sh
uv run --group scripts scripts/combines_lobby.py start <guild_id>
uv run --group scripts scripts/combines_lobby.py teardown <guild_id> <lobby_id>
uv run --group scripts scripts/devleague_lobby.py start <guild_id>
```

Run them with `--help` for options such as the number of games to start. Combines must be started in the guild (`/combinemanager start`) or the bot answers `503`.

## Tests

```sh
uv run pytest                     # unit tests only (the default)
uv run pytest tests/test_dm.py    # one file
uv run pytest --cov               # with coverage, written to /tmp/rsc.coverage
uv run pytest -m integration      # live calls to the staging API
```

- Unit tests mock Discord and the API. They need no network and have a 10 second per-test timeout.
- Database tests (`tests/test_db_*.py`, `tests/test_migrations.py`) run against a real PostgreSQL. Each pytest worker starts a throwaway cluster with the local `initdb` and `pg_ctl`, or uses the server in `TEST_DATABASE_URL` when it is set, as CI does. Without either they are skipped. Each test gets its own database, cloned from one at `alembic upgrade head`. They have a 30 second timeout because the migrations run in a subprocess.
- The bot tests (`tests/test_bot.py`, `tests/test_entrypoint.py`) build the real `RSCBot` with no Discord connection. [tests/discord_wire.py](../tests/discord_wire.py) feeds it raw interaction payloads and records the HTTP requests it would have sent.
- The update tests (`tests/test_update.py`, `tests/test_bootguard.py`, `tests/test_dev_update.py`) run real git on throwaway repositories under `tmp_path`, built by the `checkout` fixture in [tests/update_repos.py](../tests/update_repos.py). `uv`, the preflight and the migration are stand-in scripts there. `/dev update` ends in `git reset --hard`, so `tests/conftest.py` fails any test that starts `git` or `uv` in the project folder. It also gives each test its own `STATE_DIRECTORY`.
- Integration tests (the `tests/test_*_api.py` files and a few others marked `integration`) call the real staging API. They read credentials from `.env` and are excluded unless you pass `-m integration`. If staging is down or answers 5xx they are reported as skipped, not failed.
- To test against an API change that isn't on staging yet, run the website locally and point the tests at it:

  ```sh
  RSC_TEST_API_URL=http://127.0.0.1:8000/api/v1 uv run pytest -m integration
  ```

### `.env`

`.env` is git-ignored. The bot reads its process settings from it, and tests and most scripts load it with `python-dotenv`.

| Variable | Used by |
|---|---|
| `DISCORD_TOKEN`, `DATABASE_URL`, `OWNER_IDS` and the optional process settings | The bot. See [Configuration: process settings](configuration.md#process-settings) |
| `RSC_API_KEY` | Integration tests, scripts |
| `RSC_API_URL` | Integration tests, scripts |
| `RSC_TEST_API_URL` | Optional. Overrides the staging URL for integration tests |
| `OPENAI_API_KEY`, `OPENAI_API_ORG` | LLM tests that call OpenAI |
| `BALLCHASING_KEY` | ballchasing scripts |

[scripts/sync_lab.py](../scripts/sync_lab.py) is the exception. It reads `RSC_LAB_BOT_TOKEN`, `RSC_LAB_GUILD_ID` and `RSC_LAB_MEMBER_ID` from the shell and does not load `.env`.

The bot reads only its process settings from `.env`. Each server's API and service credentials live in the database, set with commands in Discord.

## Checks

The pre-commit hooks run all of these. To run them by hand:

```sh
uv run ruff check .
uv run ruff format .
uv run ty check            # the type checker; mypy config in pyproject is legacy, don't use it
uv run pre-commit run --all-files
```

The uv hooks keep `uv.lock` in sync with `pyproject.toml` and run `uv audit`, which fails the commit when a locked package has a known vulnerability. Production builds its environment from `uv.lock`.

Every package that `rsc/` imports has to be listed in `[project] dependencies`, even when another dependency would bring it in. `tests/test_dependencies.py` checks that.

## Conventions

These are the house rules visible across the codebase. Follow the surrounding code where it is more specific.

- **One mixin per feature.** New features go in a package under `rsc/` with a `XMixIn(RSCMixIn)` class, added to the base list of `RSC` in [rsc/core.py](../rsc/core.py). Anything another mixin needs to call is declared as an abstract method on `RSCMixIn` in [rsc/abc.py](../rsc/abc.py). See [Architecture](architecture.md).
- **Slash commands.** Commands are `app_commands`, grouped with `app_commands.Group`. Set `default_permissions` for visibility, and use the checks in [rsc/checks.py](../rsc/checks.py) for real enforcement: `bot_owner_required()` for operator-only settings, `elevated_role_required(...)` for league staff positions held in the API, `configured_role_required(...)` for a role the server configured in the bot.
- **API calls** go through `async with self.bot.api.client(guild.id) as client:`, never a new `ApiClient`, and take the league from `self.bot.api.league_id(guild.id)`. Don't catch `ApiException` in the mixin: `client()` turns it into an `ApiError` ([rsc/exceptions.py](../rsc/exceptions.py)) on the way out. To react to one error, catch its subclass (`except ConflictError:`) rather than comparing `exc.status` or the message text. The conversion happens as the block exits, so put that `try` around the `async with`, not inside it. A new subclass registers itself in its class statement, `class FooError(ApiError, codes={ErrorCodeEnum.FOO})` or `statuses={...}`. The codes are `rscapi.models.error_code_enum.ErrorCodeEnum`, generated from the website. In tests, build API errors with `api_exception(status, message, code=...)` or `api_error(...)` from [tests/utils.py](../tests/utils.py). They run rscapi's own response parsing, so `exc.data` is set exactly as it is in production. A test gives a mixin its API state with `bot=api_bot(guild.id, league=1)` from [tests/memory_store.py](../tests/memory_store.py). That sets the guild's `GuildSettings` in memory, and the real `ApiService` reads them.
- **Logging.** Use `GuildLogAdapter` from [rsc/logs.py](../rsc/logs.py) and pass `guild=` (and `match=`) so lines are prefixed with the server name. Loggers are named `red.rsc.<module>`.
- **Direct messages** always go through the one shared queue, `self._dm_helper.enqueue(...)`. Never create a second `DMHelper`; mark time-sensitive DMs `urgent=True`.
- **Discord UI.** New cards use Components V2 (`discord.ui.LayoutView`). Mentions meant to ping must be in message content or a V2 `TextDisplay`, never only inside an embed. Error and cancelled states use a red accent, timeouts yellow. See [plans/discord-ui-refresh.md](plans/discord-ui-refresh.md) for the full rules.
- **Persistent buttons** that must survive a restart are `DynamicItem`s with the state encoded in the `custom_id`, registered in `DYNAMIC_ITEMS` in [rsc/core.py](../rsc/core.py).
- **Typing.** Code is fully annotated and checked with `ty`. Narrow types with `isinstance`, generics or enums, not `typing.cast()`.
- **Preview/test commands** take a free-text option and dispatch on its value, so adding a case doesn't change the command signature and force a re-sync.
- **Tests.** Every behaviour change gets a unit test in `tests/test_<module>_*.py`. API contract changes get an integration test in the matching `*_api.py`.
- **Module READMEs.** Each feature package can carry a `README.md` with its command list. Update it in the same change as the commands.
- **Command reference.** [commands.md](commands.md) is generated from the commands Discord gets: those of the `RSC` and `Dev` cogs that `SYNCED_COMMANDS` in [rsc/tree.py](../rsc/tree.py) names. The commands in `UNPUBLISHED_COMMANDS` are named in the page's last line only. A check marked `__rsc_owner_only__`, as `bot_owner_required()` and the `/dev` owner check are, shows as "Bot owner only". After changing any command's name, description, options or checks, run `uv run python -m rsc.command_reference`. `tests/test_command_reference.py` fails while the page is stale.
- **Discord's command limits.** Discord refuses the whole `/dev sync` when one top-level command breaks a limit. The biggest is 8000 characters per top-level command, counting every name, description and choice in it, and a group such as `/admin` counts as one command. `tests/test_discord_limits.py` checks every command Discord gets against [rsc/command_limits.py](../rsc/command_limits.py) and names the one that broke. `python -m rsc --check` runs the same check, so CI and `/dev update` refuse a command list Discord would reject. To make room, shorten descriptions, swap a fixed choice list for autocomplete (as `StatusTransformer` in [rsc/transformers.py](../rsc/transformers.py) does), or move a subgroup out of its group (see issue #55).
