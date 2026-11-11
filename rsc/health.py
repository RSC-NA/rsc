"""`GET /healthz` on the web listener. It answers 200 when the bot is connected to Discord and its database answers.

The body names the checks that failed and nothing else. The listener does not authenticate its
caller, so the reply holds no guild names, IDs or counts.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from aiohttp import web
from aiohttp.web_log import AccessLogger

log = logging.getLogger("rsc.health")

HEALTH_PATH = "/healthz"
# A database that takes longer than this to answer `SELECT 1` is reported as down. It also bounds
# how long a probe waits for a connection when every pooled one is busy.
DATABASE_TIMEOUT = 2.0

# Probes that ran out of time and are still giving their connection up. Held so they are not collected mid-flight.
_abandoned: set[asyncio.Future[None]] = set()


def healthz(
    gateway_ready: Callable[[], bool],
    ping_database: Callable[[], Awaitable[None]],
    *,
    database_timeout: float = DATABASE_TIMEOUT,
) -> Callable[[web.Request], Awaitable[web.Response]]:
    """Build the handler from the two probes. `ping_database` raises when the database does not answer."""

    async def handler(_: web.Request) -> web.Response:
        failed = [] if gateway_ready() else ["gateway"]
        if not await _answers(ping_database, database_timeout):
            failed.append("database")
        return web.json_response({"status": "unavailable" if failed else "ok", "failed": failed}, status=503 if failed else 200)

    return handler


async def _answers(ping: Callable[[], Awaitable[None]], within: float) -> bool:
    probe = asyncio.ensure_future(ping())
    done, _ = await asyncio.wait({probe}, timeout=within)
    if not done:
        # Cancelled and not awaited. The driver can take seconds more to drop a connection to a
        # database that has stopped answering, and the reply must not wait for that.
        probe.cancel()
        _abandoned.add(probe)
        probe.add_done_callback(_forget)
        log.warning(f"Health check: the database did not answer within {within:g} s.")
        return False
    if (error := probe.exception()) is not None:
        # The type only. A driver's message can name the host and the database user.
        log.warning(f"Health check: the database did not answer ({type(error).__name__}).")
        return False
    return True


def _forget(probe: asyncio.Future[None]) -> None:
    _abandoned.discard(probe)
    if not probe.cancelled():
        # Read, so asyncio does not report an error that nobody was left to look at.
        probe.exception()


class QuietHealthAccessLogger(AccessLogger):
    """aiohttp's access log, without the health probes that passed. A container's health check asks every 30 seconds."""

    def log(self, request: web.BaseRequest, response: web.StreamResponse, time: float) -> None:
        if request.path == HEALTH_PATH and response.status == 200:
            return
        super().log(request, response, time)
