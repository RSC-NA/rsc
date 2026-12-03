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


CONTAINER, TEXT_DISPLAY, SEPARATOR = 17, 10, 14


@dataclass(frozen=True)
class Card:
    """A Components V2 message that is one container, read back from the payload Discord would get."""

    title: str
    # The text displays under the title, in order. Separators are left out.
    body: tuple[str, ...]
    colour: discord.Colour | None
    ephemeral: bool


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

    @property
    def card(self) -> Card:
        """The message as a card. Fails when it is anything but one container of a title and text."""
        message = self.message
        flags = discord.MessageFlags._from_value(message.get("flags", 0))
        assert flags.components_v2, f"not a Components V2 message: {message}"
        assert not message.get("content") and not message.get("embeds"), f"a card carries no content or embed: {message}"
        (container,) = message["components"]
        assert container["type"] == CONTAINER, container
        parts = container["components"]
        assert {part["type"] for part in parts} <= {TEXT_DISPLAY, SEPARATOR}, parts
        title, *body = (part["content"] for part in parts if part["type"] == TEXT_DISPLAY)
        assert title.startswith("## "), title
        colour = container.get("accent_color")
        return Card(title.removeprefix("## "), tuple(body), None if colour is None else discord.Colour(colour), flags.ephemeral)


@dataclass
class Wire:
    sent: list[Sent] = field(default_factory=list)
    # The commands Discord lists for the bot. A sync replaces them, and a fetch reads them.
    commands: list[Any] = field(default_factory=list)
    # The application emojis Discord holds for the bot. An upload adds one, and a fetch reads them.
    emojis: list[Any] = field(default_factory=list)

    _arrived: asyncio.Event = field(default_factory=asyncio.Event)

    def record(self, request: Sent) -> None:
        self.sent.append(request)
        self._arrived.set()

    def to(self, url_part: str, method: str | None = None) -> list[Sent]:
        return [request for request in self.sent if url_part in request.url and method in (None, request.method)]

    async def wait_for(self, url_part: str, *, count: int = 1) -> list[Sent]:
        """Wait until the bot has made `count` requests to `url_part`, and return them. For a command that is still running."""
        async with asyncio.timeout(5):
            while len(self.to(url_part)) < count:
                self._arrived.clear()
                await self._arrived.wait()
        return self.to(url_part)


def _listed(number: int, command: Any) -> Any:
    """A command as Discord lists it, which is the command it was sent plus what Discord adds."""
    return dict(command, id=str(number), application_id=str(APPLICATION_ID), version="1")


def discord_lists(*names: str) -> list[Any]:
    """Top-level commands as Discord lists them, for `Wire.commands` in a test that needs some there before a sync."""
    return [_listed(n, {"name": name, "description": "A command", "type": 1}) for n, name in enumerate(names, 1)]


def connect_wire(bot: RSCBot, monkeypatch: pytest.MonkeyPatch) -> Wire:
    """Replace the two functions that put requests on the network. Everything above them is discord.py's own code."""
    wire = Wire()

    async def bot_request(route: Any, **kwargs: Any) -> Any:
        body = kwargs.get("json")
        wire.record(Sent(route.method, route.url, body))
        if route.url.endswith("/commands"):
            if route.method == "PUT":
                wire.commands = [_listed(n, command) for n, command in enumerate(body or [], 1)]
            # Discord answers a bulk command update with the commands it now holds, as it answers a fetch.
            return wire.commands
        if route.url.endswith("/emojis"):
            if route.method == "POST":
                wire.emojis.append({"id": str(900 + len(wire.emojis)), "name": kwargs["json"]["name"], "animated": True})
                return wire.emojis[-1]
            return {"items": wire.emojis}
        return MESSAGE

    async def interaction_request(self: AsyncWebhookAdapter, route: Any, **kwargs: Any) -> Any:
        wire.record(Sent(route.method, route.url, kwargs.get("payload")))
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


def running_commands() -> set[asyncio.Task[Any]]:
    """The tasks discord.py is running commands in right now."""
    return {task for task in asyncio.all_tasks() if task.get_name() == "CommandTree-invoker"}


async def deliver_interaction(bot: RSCBot, payload: Any) -> None:
    """Hand the payload to discord.py as the gateway would, and wait for the command to finish."""
    bot._connection.parse_interaction_create(payload)
    if invokers := running_commands():
        await asyncio.wait(invokers)
