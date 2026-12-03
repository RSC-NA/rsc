"""Run the bot's whole lifecycle with no Discord connection. Started as a subprocess by tests/test_entrypoint.py.

    python tests/offline_bot.py <database url> <log folder> [<checkout>]

It prints READY once the bot is set up, waits for a signal the way the real process does, and
prints what it found after the bot closed.

With a checkout it also does what `python -m rsc` does around an update. The update guard runs
first, on the state directory the environment names. After setup the bot is told it is ready, and
the title and text of the report card it would post to Discord are printed after a POSTED line.
"""

import asyncio
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import asyncpg
import uvloop
from pydantic import SecretStr

from rsc import bootguard
from rsc.bot import RSCBot
from rsc.config import BotSettings
from rsc.const import RSC_COG_NAME
from rsc.launch import run_until_stopped
from rsc.logsetup import configure_logging
from rsc.update import Updater
from tests.discord_wire import MESSAGE, Sent


async def main(database_url: str, log_dir: str, checkout: Path | None) -> None:
    settings = BotSettings(
        discord_token=SecretStr("not-a-real-token"),
        database_url=SecretStr(database_url),
        owner_ids=frozenset({1}),
        web_port=0,
        state_directory=bootguard.state_directory(),
        _env_file=None,
    )
    updater = Updater.for_settings(checkout, settings) if checkout is not None else None
    bot = RSCBot(settings, log_files=configure_logging(Path(log_dir), "INFO"), updater=updater)

    async def post(route: Any, **kwargs: Any) -> Any:
        card = Sent(route.method, route.url, kwargs["json"]).card
        print("\n".join([f"POSTED {route.url}", card.title, *card.body]), flush=True)
        return MESSAGE

    async def connect() -> None:
        await bot.setup_hook()
        print(f"READY cog_loaded={bot.get_cog(RSC_COG_NAME) is not None}", flush=True)
        dev = bot.get_cog("Dev")
        if checkout is not None and dev is not None:
            # The gateway's READY event, delivered to the listener that reports a finished update.
            on_ready = dict(dev.get_listeners())["on_ready"]
            with patch.object(bot.http, "request", post):
                await on_ready()
            print("REPORTED", flush=True)
        # Stands in for the gateway connection, which runs until the bot is closed.
        await asyncio.Event().wait()

    await run_until_stopped(bot, connect)

    conn = await asyncpg.connect(database_url)
    try:
        open_connections = await conn.fetchval(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND application_name = 'rsc-bot'"
        )
    finally:
        await conn.close()
    print(f"STOPPED cog_loaded={bot.get_cog(RSC_COG_NAME) is not None} bot_database_connections={open_connections}", flush=True)


if __name__ == "__main__":
    update_checkout = Path(sys.argv[3]) if len(sys.argv) > 3 else None
    if update_checkout is not None and bootguard.guard_start(bootguard.state_directory(), update_checkout):
        sys.exit(1)
    uvloop.run(main(sys.argv[1], sys.argv[2], update_checkout))
