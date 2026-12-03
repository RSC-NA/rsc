"""Boundary checks shared by the data layer. Private to `rsc.db`."""

import inspect
from collections.abc import Callable
from datetime import datetime


def aware(value: datetime, name: str = "datetime") -> datetime:
    """Reject a naive datetime before it reaches the driver.

    asyncpg would encode a naive value for a timestamptz column using the host's
    local zone, which is a silent wrong-instant bug. Failing here makes the mistake
    loud at the one place every write passes through.
    """
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware, got a naive datetime")
    return value


def require_sync(fn: Callable[..., object], name: str) -> None:
    """A callback that runs under a row lock must not await, so no Discord call can sit inside a transaction."""
    if inspect.iscoroutinefunction(fn):
        raise TypeError(f"{name} runs inside a transaction and must be a plain function, not a coroutine function")


def require_not_awaitable(value: object, name: str) -> None:
    if inspect.isawaitable(value):
        if inspect.iscoroutine(value):
            value.close()
        raise TypeError(f"{name} returned an awaitable. It runs inside a transaction and must not await")
