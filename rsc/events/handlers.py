"""Side effects the bot performs in response to league events.

Separate from `rsc.events.formatters` on purpose. That module's contract is that
everything it renders is untrusted API JSON destined for a channel that suppresses
mentions; handlers here deliberately ping people and edit members, so the two
should not share a namespace.

Handlers run inside `EventMixIn._run_handler`, which catches every exception so a
handler failure can never block the poll cursor. Within a guild's own scope they
run unconditionally - the category/action/severity filters only govern what
reaches the event log channel, never what gets processed. Scope is the one
exception: `EventMixIn._in_scope` drops another league's events before dispatch,
so a handler only ever sees this guild's league or a global event.
"""

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import discord

from rsc.enums import EventAction

if TYPE_CHECKING:
    from rsc.abc import RSCMixIn
    from rsc.events.models import LeagueEventData

log = logging.getLogger("red.rsc.events.handlers")

EventHandler = Callable[["RSCMixIn", discord.Guild, "LeagueEventData"], Awaitable[None]]


async def handle_player_traded(cog: "RSCMixIn", guild: discord.Guild, event: "LeagueEventData") -> None:
    """A trade was performed outside Discord, most likely through the web UI.

    Imported lazily. `rsc.transactions` is a large package that pulls in franchises,
    teams and settings, and importing it at module scope here would make the events
    package depend on transactions at import time.
    """
    from rsc.transactions.trade_announce import process_trade_event  # noqa: PLC0415

    await process_trade_event(cog, guild, event)


async def handle_member_banned(cog: "RSCMixIn", guild: discord.Guild, event: "LeagueEventData") -> None:
    """A ban flips the member's league player rows to Banned and releases them from any team, so their roles must follow.

    Covers bans made on the website. `MBN` is a private event, and the poller
    fetches private events whatever `IncludePrivate` says, so this runs in
    every guild whose API key can see them. A ban from `/admin members ban`
    syncs here a second time, which is harmless because the role writer only
    sends changes. That command announces the releases itself, so this handler
    must not, or each release card would post twice.
    """
    payload = event.payload
    discord_id = payload.get("discord_id") if isinstance(payload, dict) else None
    if not isinstance(discord_id, int) or isinstance(discord_id, bool):
        log.warning("Member ban event %d has no usable discord_id: %r", event.id, payload)
        return
    member = guild.get_member(discord_id)
    if member is None:
        return
    await cog._best_effort_sync_member(guild, member)


#: Optional side effects keyed by action. An action with no entry is logged and
#: dispatched but triggers nothing else.
EVENT_HANDLERS: dict[EventAction, EventHandler] = {
    EventAction.PLAYER_TRADED: handle_player_traded,
    EventAction.MEMBER_BANNED: handle_member_banned,
}
