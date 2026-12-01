"""Build the bot and run it until it stops. `rsc.__main__` imports this only after the update guard has run."""

import asyncio
import logging
import signal
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import discord
import uvloop
from pydantic import SecretStr

from rsc import bootguard, command_limits
from rsc.bot import RSCBot
from rsc.config import BotSettings, SettingsError
from rsc.const import RSC_COG_NAME
from rsc.db import SchemaBehindError
from rsc.logsetup import LogFiles, configure_logging
from rsc.sentry import init_sentry
from rsc.tree import command_list_problems
from rsc.update import Updater, scrub, secrets_of

log = logging.getLogger("rsc.main")

EXIT_ERROR = 1
# The environment is wrong. A restart cannot fix it, so a service manager can be told not to retry this code.
EXIT_CONFIG = 2


@dataclass(frozen=True)
class Stopped:
    """How a run of the bot ended."""

    code: int
    # With EXIT_CONFIG, the one line that says what to fix. With EXIT_ERROR, the error that stopped the bot.
    problem: str | None = None


async def run_until_stopped(bot: RSCBot, connect: Callable[[], Awaitable[None]]) -> None:
    """Run `connect()` until it ends or SIGTERM or SIGINT arrives, then close the bot.

    Closing unloads the cog, which stops its queues and its web listener, and then closes the
    database pool. Without the handlers a `systemctl stop` would end the process with none of that.
    """
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)

    async with bot:
        serving = asyncio.ensure_future(connect())
        stopping = asyncio.create_task(stop.wait())
        await asyncio.wait({serving, stopping}, return_when=asyncio.FIRST_COMPLETED)
        if stop.is_set():
            log.info("Stop signal received. Closing the bot.")
        for task in (serving, stopping):
            task.cancel()
        await asyncio.wait({serving, stopping})

    if not serving.cancelled() and (error := serving.exception()) is not None:
        raise error


async def serve(bot: RSCBot, connect: Callable[[], Awaitable[None]]) -> Stopped:
    """Run the bot until it stops, and say how it ended."""
    try:
        await run_until_stopped(bot, connect)
    # Discord's own messages are left out of both lines. Neither failure is fixed by a restart.
    except discord.PrivilegedIntentsRequired:
        problem = (
            "Cannot start the bot. Discord refused the privileged intents. Turn on the Presence, Server Members and "
            "Message Content intents for the application in the Discord developer portal, then start the bot again."
        )
        log.critical(problem)
        return Stopped(EXIT_CONFIG, problem)
    except discord.LoginFailure:
        problem = (
            "Cannot start the bot. Discord rejected DISCORD_TOKEN. Put the bot's current token in the environment "
            "or the .env file, as docs/configuration.md describes."
        )
        log.critical(problem)
        return Stopped(EXIT_CONFIG, problem)
    except SchemaBehindError as exc:
        # A restart cannot migrate the database. With an update waiting, `run()` turns this into a rollback,
        # because `/dev update` migrates before it restarts and the old build ran on this schema.
        log.critical(str(exc))
        return Stopped(EXIT_CONFIG, str(exc))
    except Exception as exc:
        log.critical("The bot stopped on an error.", exc_info=True)
        return Stopped(EXIT_ERROR, scrub(f"{type(exc).__name__}: {exc}", secrets_of(bot.settings)))
    return Stopped(0)


async def _run(settings: BotSettings, log_files: LogFiles, *, sync: bool, checkout: Path) -> Stopped:
    bot = RSCBot(settings, log_files=log_files, sync_on_start=sync, updater=Updater.for_settings(checkout, settings))
    return await serve(bot, lambda: bot.start(settings.discord_token.get_secret_value()))


async def preflight() -> list[str]:
    """Build the bot and load every command, with no Discord login and no database connection.

    Returns what would stop the bot from starting, would change which commands Discord gets, or
    would make Discord refuse the command list.
    Empty means the code is fit to start. CI runs it, `/dev update` runs it on the new code before
    it restarts, and it is safe to run beside a live bot.
    """
    # Built without reading the environment, so the result depends on the code alone. The token and
    # the database URL are placeholders that nothing uses, because nothing here logs in or connects.
    settings = BotSettings.model_construct(
        discord_token=SecretStr("preflight"),
        database_url=SecretStr("postgresql://preflight.invalid/preflight"),
        owner_ids=frozenset({0}),
        # Any free port, so the check never collides with the running bot's listener.
        web_port=0,
    )
    bot = RSCBot(settings)
    async with bot:
        try:
            await bot.load_commands()
        except Exception as exc:
            return [f"The commands failed to load. {type(exc).__name__}: {exc}"]
        if bot.get_cog(RSC_COG_NAME) is None:
            return [f"The {RSC_COG_NAME} cog is not loaded."]
        problems = command_list_problems({command.name for cog in bot.cogs.values() for command in cog.get_app_commands()})
        try:
            payloads = [command.to_dict(bot.tree) for command in bot.tree.get_commands()]
        except Exception as exc:
            problems.append(f"The command list cannot be sent to Discord. {type(exc).__name__}: {exc}")
        else:
            # One command over a limit makes Discord refuse the whole sync.
            problems += [f"Discord would refuse the command list. {line}" for line in command_limits.list_problems(payloads)]
        return problems


def check() -> int:
    """`python -m rsc --check`. Print what the preflight found and return the exit code."""
    problems = uvloop.run(preflight())
    for problem in problems:
        print(problem, file=sys.stderr)
    if not problems:
        print("Preflight passed. Every command loaded and the command lists match.")
    return EXIT_ERROR if problems else 0


def run(*, sync: bool, debug: bool, checkout: Path) -> int:
    """Read the settings and run the bot. Returns the exit code for the process.

    `debug` logs at DEBUG whatever `LOG_LEVEL` says. A start at DEBUG, by either one, is debug mode,
    the only mode that writes the LLM payloads to `llm-debug.log`.

    An update that is waiting on this start is rolled back at once when the environment cannot run
    the new build. The old build ran in this environment a minute ago, and a retry changes nothing.
    The exit code is then EXIT_ERROR, so the service manager starts the old build.
    """

    def cannot_start(problem: str, state_dir: Path) -> int:
        return EXIT_ERROR if bootguard.roll_back_failed_start(state_dir, checkout, problem) else EXIT_CONFIG

    try:
        settings = BotSettings.load()
    except SettingsError as exc:
        print(exc, file=sys.stderr)
        return cannot_start(str(exc), bootguard.state_directory())
    try:
        log_files = configure_logging(settings.log_dir, "DEBUG" if debug else settings.log_level)
    except OSError as exc:
        problem = f"Cannot start the bot. The log folder {settings.log_dir} cannot be written ({exc.strerror})."
        print(problem, file=sys.stderr)
        return cannot_start(problem, settings.state_directory)
    init_sentry(settings)

    stopped = uvloop.run(_run(settings, log_files, sync=sync, checkout=checkout))
    if stopped.code == EXIT_CONFIG and stopped.problem:
        return cannot_start(stopped.problem, settings.state_directory)
    if stopped.code == EXIT_ERROR and stopped.problem:
        bootguard.record_failed_start(settings.state_directory, stopped.problem)
    return stopped.code
