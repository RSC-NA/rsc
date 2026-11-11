# Developer

**Package:** [rsc/developer/](../../rsc/developer/) · **Mixin(s):** `DeveloperMixIn` · **Also:** the `Dev` cog in [rsc/dev.py](../../rsc/dev.py)

Debugging helpers for whoever runs the bot. `/logs tail` shows the end of the bot's current log file in Discord, and `/logs traceback` shows the full traceback of a recent exception, so you can see what went wrong without a shell on the host. `/dev sync` registers the bot's slash commands with Discord, and `/dev update` updates the bot from git and restarts it. `/devtest` is a no-op command that is not registered with Discord.

## Using it

- After something fails, run `/logs traceback` to see the newest exception the bot logged, privately. Pick an older one from the `exception` autocomplete, which lists each by age, logger and exception line. A traceback too long for one message shows its end, where the raise site is, with the full text attached as a file.
- Run `/logs tail` to see the last 1984 bytes of the log, privately, for the lines around an error.
- To deploy what is on the branch, run `/dev update` and wait for the report after the restart. [Operations: updating](../operations.md#updating-with-dev-update) has the steps and every reply.
- After a command's name, options or description change, run `/dev sync`. It replies privately with every command Discord now lists. Discord can take up to a minute to answer when syncs are repeated in a short time, and the reply arrives when it does.

## Commands

| Command | Who can run it | What it does |
|---|---|---|
| `/devtest` | Manage Server | Private "Developer test successful!" reply. Not registered with Discord, so it cannot be run. See [command sync](../architecture.md#slash-command-sync). |
| `/dev sync` | Bot owner. Hidden from members without Administrator, and not available in DMs | Registers the commands in `SYNCED_COMMANDS` with Discord, then replies privately with their names. Anyone else is told "You are not permitted to use this command." |
| `/dev update` | Bot owner. Hidden from members without Administrator, and not available in DMs | Fetches the branch the host has checked out, shows the new commits, then installs, checks and migrates. On success the bot restarts and posts a report in the channel. On failure it rolls back and shows the failed step. Takes no options. The replies are visible to the channel |
| `/logs tail` | Manage Server | Private code block with the last 1984 bytes of the bot's `rsc.log`, starting at a whole line. |
| `/logs traceback [exception]` | Manage Server | Private reply with a recent exception's logger, time, message and traceback. Without `exception`, the newest. |

## Configuration

No per-server settings. `/dev update` and the sync record use the process setting [`STATE_DIRECTORY`](../configuration.md#state-directory).

## Background work

On the first READY after a start, the `Dev` cog deletes the record of the update that start finished, if there is one, and posts its report. The record goes first, so a report is never posted twice. Later READY events in the same process, which Discord sends after a reconnect, post nothing.

## How it works

- [developer.py](../../rsc/developer/developer.py): `DeveloperMixIn` and `tail_code_block()`.
- [dev.py](../../rsc/dev.py): the `Dev` cog, with `/dev sync`, `/dev update` and the report after a restart.
- [update.py](../../rsc/update.py): `Updater`, which plans and applies an update, and the reply and report texts.
- [bootguard.py](../../rsc/bootguard.py): the state directory, the pending-update record, and the guard that runs at the top of every start.
- [recorder.py](../../rsc/developer/recorder.py): `ExceptionRecorder` and `CapturedException`.

`get_latest_log_file()` returns the path of the file handler the entry point installed, which the bot holds as `bot.log_files.main` ([logsetup.py](../../rsc/logsetup.py)). A process started without log files, such as a test, has none, and `/logs tail` then says it cannot find the log. `/logs tail` reads the last 1984 bytes plus one, drops everything up to the first newline so the block starts on a whole line, and decodes it as UTF-8 with replacement characters, since the cut can land mid-character.

`ExceptionRecorder` is a `logging.Handler` that `DeveloperMixIn.__init__` adds to the root logger and `RSC.cog_unload()` removes. It keeps the last 25 log records that carry an exception (`log.exception(...)`, or `exc_info=` as discord.py passes for task loop and view errors), from any logger, with an id, time, logger name, message and formatted traceback. Command errors reach it because the command tree logs each one with its exception ([tree.py](../../rsc/tree.py)). The recorder skips DEBUG records from the LLM loggers, such as a timeout the OpenAI client retried. 25 is the most choices Discord autocomplete shows.

Both commands render through `tail_code_block()`, which keeps the end of the text, cuts at a line boundary to fit Discord's 2000-character message limit, and puts a zero-width space between backticks so a log line can't close the code block early.

### `/dev update`

`Updater.plan()` fetches and returns either a `Change` or the reason nothing will be done. `Updater.apply()` runs the steps listed in `Updater._steps()` and returns `Restarting` or `StepFailed`. `describe()` turns any of these into the reply, so the text and the tests read the same value. The `Dev` cog only sends the replies and closes the bot.

The update is recorded in `pending_update.json` before the checkout changes, and the record moves through four states.

| State | Meaning | What a start does with it |
|---|---|---|
| `applying` | `/dev update` is changing the checkout | Puts the old commit back. The bot died half way |
| `restarting` | The new build is on disk and has not reported in | Counts the start. The third start puts the old commit back |
| `rolling_back` | The old commit is being restored | Restores it again, and exits |
| `rolled_back` | The old commit is on disk | Nothing. The bot starts and posts the rollback report |

`guard_start()` in `bootguard.py` does this at the top of `python -m rsc`, before anything outside the standard library is imported. A build whose imports fail is therefore still counted. A record that cannot be parsed never stops a start. The guard says so on stderr, and the bot deletes the file when it is ready.

Every program runs through `run_command()`. It takes an argument list and uses no shell and no stdin. It sets a time limit, and it removes `DISCORD_TOKEN` and `DATABASE_URL` from the environment. The migration alone is given the database URL. `tail()` removes every secret in `BotSettings`, and the database password on its own, before it cuts the output to its last 15 lines and 1200 characters.

Each successful sync writes a hash of the command list to `synced_commands.sha256`. The report compares it with the commands loaded after the restart and says to run `/dev sync` when they differ.

## Gotchas

- `/dev update` takes no branch, commit or URL on purpose. Someone who takes over an owner's Discord account can deploy only what is already on the branch.
- `/dev update` refuses a checkout with any untracked file that git does not ignore. Keep notes and scratch files out of the checkout, or ignore them.
- The update report goes to the channel the command was run in. If the bot cannot post there after the restart, the report is logged in `rsc.log` and not retried.
- A start with `--check` never counts against an update, and never rolls one back.

- Anyone with Manage Server can read the tail of the bot's log and the stored tracebacks, which can include API request and response details.
- `/logs traceback` only sees exceptions logged while the cog is loaded. Its history starts empty at every restart, and holds the last 25.
- `/dev sync` replies "Not synced." and sends Discord nothing while the `RSC` cog is not loaded. A sync replaces the whole list, so it would otherwise remove every other command. Fix the cog and restart first.
- `/dev` lives in its own extension, outside the `RSC` cog, so it still answers when the cog fails to load. It cannot register itself. On a new bot account, start once with `python -m rsc --sync`.
