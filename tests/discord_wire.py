"""Drive a real `RSCBot` with no Discord connection.

Raw gateway payloads go in through discord.py's own parser, and the HTTP requests the bot would
send come out as recorded calls. Nothing here opens a socket.
"""

import asyncio
from dataclasses import dataclass, field
from typing import Any

import discord
import pytest
from discord.webhook.async_ import AsyncWebhookAdapter

from rsc.bot import RSCBot

APPLICATION_ID = 77
CHANNEL_ID = 11
GUILD_ID = 22

MESSAGE: Any = {
    "id": "500",
    "channel_id": str(CHANNEL_ID),
    "author": {"id": str(APPLICATION_ID), "username": "rsc", "discriminator": "0", "avatar": None, "bot": True},
    "content": "",
    "timestamp": "2026-01-01T00:00:00+00:00",
    "edited_timestamp": None,
    "tts": False,
    "mention_everyone": False,
    "mentions": [],
    "mention_roles": [],
    "attachments": [],
    "embeds": [],
    "pinned": False,
    "type": 0,
}


@dataclass
class Sent:
    """One HTTP request the bot made."""

    method: str
    url: str
    body: Any

    @property
    def message(self) -> dict[str, Any]:
        """The message fields, wherever this kind of request carries them."""
        return self.body.get("data", self.body)


@dataclass
class Wire:
    sent: list[Sent] = field(default_factory=list)

    def to(self, url_part: str) -> list[Sent]:
        return [request for request in self.sent if url_part in request.url]


def connect_wire(bot: RSCBot, monkeypatch: pytest.MonkeyPatch) -> Wire:
    """Replace the two functions that put requests on the network. Everything above them is discord.py's own code."""
    wire = Wire()

    async def bot_request(route: Any, **kwargs: Any) -> Any:
        body = kwargs.get("json")
        wire.sent.append(Sent(route.method, route.url, body))
        if route.url.endswith("/commands"):
            # Discord answers a bulk command update with the commands it now holds.
            return [dict(command, id=str(n), application_id=str(APPLICATION_ID), version="1") for n, command in enumerate(body or [], 1)]
        return MESSAGE

    async def interaction_request(self: AsyncWebhookAdapter, route: Any, **kwargs: Any) -> Any:
        wire.sent.append(Sent(route.method, route.url, kwargs.get("payload")))
        if route.url.endswith("/callback"):
            return {"interaction": {"id": "9", "type": 2}}
        return MESSAGE

    # What login() learns from Discord: who the bot is.
    me = discord.ClientUser(state=bot._connection, data=MESSAGE["author"])
    monkeypatch.setattr(bot._connection, "user", me)
    monkeypatch.setattr(bot._connection, "application_id", APPLICATION_ID)
    monkeypatch.setattr(bot.http, "request", bot_request)
    monkeypatch.setattr(AsyncWebhookAdapter, "request", interaction_request)
    return wire


def slash_command(
    name: str,
    subcommand: str | None = None,
    *,
    user_id: int,
    user_is_bot: bool = False,
    options: dict[str, str] | None = None,
    guild_permissions: discord.Permissions | None = None,
) -> Any:
    """The INTERACTION_CREATE payload Discord sends when a user runs `/name [subcommand] [options]`.

    It is a DM interaction unless `guild_permissions` is given. Then it comes from a server member who holds them.
    """
    arguments = [{"type": 3, "name": key, "value": value} for key, value in (options or {}).items()]
    data: dict[str, Any] = {"id": "5", "name": name, "type": 1}
    data["options"] = [{"type": 1, "name": subcommand, "options": arguments}] if subcommand else arguments
    user = {"id": str(user_id), "username": "someone", "discriminator": "0", "avatar": None, "global_name": None, "bot": user_is_bot}
    payload: dict[str, Any] = {
        "id": "9",
        "application_id": str(APPLICATION_ID),
        "type": 2,
        "token": "interaction-token",
        "version": 1,
        "attachment_size_limit": 1000,
        "channel_id": str(CHANNEL_ID),
        "data": data,
        "locale": "en-US",
        "entitlements": [],
        "authorizing_integration_owners": {},
        "app_permissions": "0",
    }
    if guild_permissions is None:
        payload["user"] = user
    else:
        payload["guild_id"] = str(GUILD_ID)
        payload["member"] = {
            "user": user,
            "roles": [],
            "joined_at": "2026-01-01T00:00:00+00:00",
            "deaf": False,
            "mute": False,
            "flags": 0,
            "permissions": str(guild_permissions.value),
        }
    return payload


async def deliver_interaction(bot: RSCBot, payload: Any) -> None:
    """Hand the payload to discord.py as the gateway would, and wait for the command to finish."""
    bot._connection.parse_interaction_create(payload)
    invokers = [task for task in asyncio.all_tasks() if task.get_name() == "CommandTree-invoker"]
    if invokers:
        await asyncio.wait(invokers)
