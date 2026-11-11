# Developer

**Package:** [rsc/developer/](../../rsc/developer/) · **Mixin(s):** `DeveloperMixIn` · **Also:** the `Dev` cog in [rsc/dev.py](../../rsc/dev.py)

Debugging helpers for whoever runs the bot. `/logs tail` shows the end of the bot's current log file in Discord, and `/logs traceback` shows the full traceback of a recent exception, so you can see what went wrong without a shell on the host. `/dev sync` registers the bot's slash commands with Discord. `/devtest` is a no-op command that is not registered with Discord.

## Using it

- After something fails, run `/logs traceback` to see the newest exception the bot logged, privately. Pick an older one from the `exception` autocomplete, which lists each by age, logger and exception line. A traceback too long for one message shows its end, where the raise site is, with the full text attached as a file.
- Run `/logs tail` to see the last 1984 bytes of the log, privately, for the lines around an error.
- After a command's name, options or description change, run `/dev sync`. It replies privately with every command Discord now lists. Discord can take up to a minute to answer when syncs are repeated in a short time, and the reply arrives when it does.

## Commands

| Command | Who can run it | What it does |
|---|---|---|
| `/devtest` | Manage Server | Private "Developer test successful!" reply. Not registered with Discord, so it cannot be run. See [command sync](../architecture.md#slash-command-sync). |
| `/dev sync` | Bot owner. Hidden from members without Administrator, and not available in DMs | Registers the commands in `SYNCED_COMMANDS` with Discord, then replies privately with their names. Anyone else is told "You are not permitted to use this command." |
| `/logs tail` | Manage Server | Private code block with the last 1984 bytes of the bot's `rsc.log`, starting at a whole line. |
| `/logs traceback [exception]` | Manage Server | Private reply with a recent exception's logger, time, message and traceback. Without `exception`, the newest. |

## Configuration

None.

## Background work

None.

## How it works

- [developer.py](../../rsc/developer/developer.py): `DeveloperMixIn` and `tail_code_block()`.
- [recorder.py](../../rsc/developer/recorder.py): `ExceptionRecorder` and `CapturedException`.

`get_latest_log_file()` returns the path of the file handler the entry point installed, which the bot holds as `bot.log_files.main` ([logsetup.py](../../rsc/logsetup.py)). A process started without log files, such as a test, has none, and `/logs tail` then says it cannot find the log. `/logs tail` reads the last 1984 bytes plus one, drops everything up to the first newline so the block starts on a whole line, and decodes it as UTF-8 with replacement characters, since the cut can land mid-character.

`ExceptionRecorder` is a `logging.Handler` that `DeveloperMixIn.__init__` adds to the root logger and `RSC.cog_unload()` removes. It keeps the last 25 log records that carry an exception (`log.exception(...)`, or `exc_info=` as discord.py passes for task loop and view errors), from any logger, with an id, time, logger name, message and formatted traceback. Command errors reach it because the command tree logs each one with its exception ([tree.py](../../rsc/tree.py)). The recorder skips DEBUG records from the LLM loggers, such as a timeout the OpenAI client retried. 25 is the most choices Discord autocomplete shows.

Both commands render through `tail_code_block()`, which keeps the end of the text, cuts at a line boundary to fit Discord's 2000-character message limit, and puts a zero-width space between backticks so a log line can't close the code block early.

## Gotchas

- Anyone with Manage Server can read the tail of the bot's log and the stored tracebacks, which can include API request and response details.
- `/logs traceback` only sees exceptions logged while the cog is loaded. Its history starts empty at every restart, and holds the last 25.
- `/dev sync` replies "Not synced." and sends Discord nothing while the `RSC` cog is not loaded. A sync replaces the whole list, so it would otherwise remove every other command. Fix the cog and restart first.
- `/dev` lives in its own extension, outside the `RSC` cog, so it still answers when the cog fails to load. It cannot register itself. On a new bot account, start once with `python -m rsc --sync`.
