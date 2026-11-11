"""`GET /healthz` on the web listener. It answers 200 when the bot is connected to Discord and its database answers.

The body names the checks that failed and nothing else. The listener does not authenticate its
caller, so the reply holds no guild names, IDs or counts.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from aiohttp import web

log = logging.getLogger("rsc.health")

# A database that takes longer than this to answer `SELECT 1` is reported as down. It also bounds
# how long a probe waits for a connection when every pooled one is busy.
DATABASE_TIMEOUT = 2.0


def healthz(
    gateway_ready: Callable[[], bool],
    ping_database: Callable[[], Awaitable[None]],
    *,
    database_timeout: float = DATABASE_TIMEOUT,
) -> Callable[[web.Request], Awaitable[web.Response]]:
    """Build the handler from the two probes. `ping_database` raises when the database does not answer."""

    async def handler(_: web.Request) -> web.Response:
        failed = [] if gateway_ready() else ["gateway"]
        try:
            async with asyncio.timeout(database_timeout):
                await ping_database()
        except Exception as exc:
            # The type only. A driver's message can name the host and the database user.
            log.warning(f"Health check: the database did not answer ({type(exc).__name__}).")
            failed.append("database")
        return web.json_response({"status": "unavailable" if failed else "ok", "failed": failed}, status=503 if failed else 200)

    return handler
