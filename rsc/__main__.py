"""Start the bot with `python -m rsc`.

python -m rsc           run the bot
python -m rsc --sync    register the slash commands with Discord once, then run the bot
python -m rsc --check   load every command without Discord or the database, and say what is wrong
"""

import argparse
import asyncio
import logging
import signal
import sys
from collections.abc import Awaitable, Callable, Sequence

import discord
import uvloop
from pydantic import SecretStr

from rsc.bot import RSCBot
from rsc.config import BotSettings, SettingsError
from rsc.const import RSC_COG_NAME
from rsc.logsetup import LogFiles, configure_logging
from rsc.sentry import init_sentry
from rsc.tree import command_list_problems

log = logging.getLogger("rsc.main")

EXIT_ERROR = 1
# The environment is wrong. A restart cannot fix it, so a service manager can be told not to retry this code.
EXIT_CONFIG = 2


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


async def serve(bot: RSCBot, connect: Callable[[], Awaitable[None]]) -> int:
    """Run the bot until it stops, and return the exit code for the process."""
    try:
        await run_until_stopped(bot, connect)
    # Discord's own messages are left out of both lines. Neither failure is fixed by a restart.
    except discord.PrivilegedIntentsRequired:
        log.critical(
            "Cannot start the bot. Discord refused the privileged intents. Turn on the Presence, Server Members and "
            "Message Content intents for the application in the Discord developer portal, then start the bot again."
        )
        return EXIT_CONFIG
    except discord.LoginFailure:
        log.critical(
            "Cannot start the bot. Discord rejected DISCORD_TOKEN. Put the bot's current token in the environment "
            "or the .env file, as docs/configuration.md describes."
        )
        return EXIT_CONFIG
    except Exception:
        log.critical("The bot stopped on an error.", exc_info=True)
        return EXIT_ERROR
    return 0


async def _run(settings: BotSettings, log_files: LogFiles, *, sync: bool) -> int:
    bot = RSCBot(settings, log_files=log_files, sync_on_start=sync)
    return await serve(bot, lambda: bot.start(settings.discord_token.get_secret_value()))


async def preflight() -> list[str]:
    """Build the bot and load every command, with no Discord login and no database connection.

    Returns what would stop the bot from starting or would change which commands Discord gets.
    Empty means the code is fit to start. CI runs it, and it is safe to run beside a live bot.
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
            for command in bot.tree.get_commands():
                command.to_dict(bot.tree)
        except Exception as exc:
            problems.append(f"The command list cannot be sent to Discord. {type(exc).__name__}: {exc}")
        return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m rsc", description="Run the RSC Discord bot.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--sync", action="store_true", help="register the slash commands with Discord at startup, then keep running")
    mode.add_argument("--check", action="store_true", help="load every command without Discord or the database, then exit")
    args = parser.parse_args(argv)

    if args.check:
        problems = uvloop.run(preflight())
        for problem in problems:
            print(problem, file=sys.stderr)
        if not problems:
            print("Preflight passed. Every command loaded and the command lists match.")
        return EXIT_ERROR if problems else 0

    try:
        settings = BotSettings.load()
    except SettingsError as exc:
        print(exc, file=sys.stderr)
        return EXIT_CONFIG
    try:
        log_files = configure_logging(settings.log_dir, settings.log_level)
    except OSError as exc:
        print(f"Cannot start the bot. The log folder {settings.log_dir} cannot be written ({exc.strerror}).", file=sys.stderr)
        return EXIT_CONFIG
    init_sentry(settings)

    return uvloop.run(_run(settings, log_files, sync=args.sync))


if __name__ == "__main__":
    sys.exit(main())
