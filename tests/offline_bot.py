"""Run the bot's whole lifecycle with no Discord connection. Started as a subprocess by tests/test_entrypoint.py.

    python tests/offline_bot.py <database url> <log folder>

It prints READY once the bot is set up, waits for a signal the way the real process does, and
prints what it found after the bot closed.
"""

import asyncio
import sys
from pathlib import Path

import asyncpg
import uvloop
from pydantic import SecretStr

from rsc.__main__ import run_until_stopped
from rsc.bot import RSCBot
from rsc.config import BotSettings
from rsc.const import RSC_COG_NAME
from rsc.logsetup import configure_logging


async def main(database_url: str, log_dir: str) -> None:
    settings = BotSettings(
        discord_token=SecretStr("not-a-real-token"),
        database_url=SecretStr(database_url),
        owner_ids=frozenset({1}),
        web_port=0,
        _env_file=None,
    )
    bot = RSCBot(settings, log_files=configure_logging(Path(log_dir), "INFO"))

    async def connect() -> None:
        await bot.setup_hook()
        print(f"READY cog_loaded={bot.get_cog(RSC_COG_NAME) is not None}", flush=True)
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
    uvloop.run(main(sys.argv[1], sys.argv[2]))
