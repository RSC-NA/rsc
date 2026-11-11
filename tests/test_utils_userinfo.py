"""`/userinfo`, driven through discord.py with a guild in the cache and no Discord connection."""

from typing import Any

import discord
import pytest
from pydantic import SecretStr
from sqlalchemy.engine import URL

from rsc.bot import RSCBot
from rsc.config import BotSettings

from .discord_wire import GUILD_ID, connect_wire, deliver_interaction, slash_command

CALLER_ID = 3003
OTHER_ID = 4004
GREEN_CIRCLE = "\N{LARGE GREEN CIRCLE}"


def _user(user_id: int, name: str) -> Any:
    return {"id": str(user_id), "username": name, "discriminator": "0", "avatar": None, "global_name": None, "bot": False}


def _member(user_id: int, name: str, *, with_user: bool = True) -> Any:
    member = {"roles": [], "joined_at": "2026-01-01T00:00:00+00:00", "deaf": False, "mute": False, "flags": 0}
    return member | ({"user": _user(user_id, name)} if with_user else {})


def _online(user_id: int, *activities: Any) -> Any:
    """The presence the gateway sends for a member who is online."""
    return {"user": {"id": str(user_id)}, "status": "online", "activities": list(activities), "client_status": {"desktop": "online"}}


EVERYONE: Any = {
    "id": str(GUILD_ID),
    "name": "@everyone",
    "permissions": "0",
    "position": 0,
    "color": 0,
    "hoist": False,
    "mentionable": False,
}
# What the gateway sends for the guild when the bot connects. Both members are online, and one is in a game.
GUILD: Any = {
    "id": str(GUILD_ID),
    "name": "Test League",
    "owner_id": str(CALLER_ID),
    "member_count": 2,
    "roles": [EVERYONE],
    "channels": [],
    "members": [_member(CALLER_ID, "caller"), _member(OTHER_ID, "other")],
    "presences": [_online(CALLER_ID), _online(OTHER_ID, {"name": "Rocket League", "type": 0, "created_at": 0})],
}


@pytest.fixture
async def bot(migrated_url: URL):
    settings = BotSettings(
        discord_token=SecretStr("not-a-real-token"),
        database_url=SecretStr(migrated_url.render_as_string(hide_password=False)),
        owner_ids=frozenset({1}),
        web_port=0,
        _env_file=None,
    )
    bot = RSCBot(settings)
    async with bot:
        await bot.setup_hook()
        bot._connection._add_guild_from_data(GUILD)
        yield bot


def _userinfo(*, about: int | None = None) -> Any:
    """`/userinfo [member]` as Discord sends it. Neither the caller nor the chosen member comes with a presence."""
    payload = slash_command("userinfo", user_id=CALLER_ID, guild_permissions=discord.Permissions.none())
    payload["member"]["user"]["username"] = "caller"
    if about is not None:
        payload["data"]["options"] = [{"type": 6, "name": "member", "value": str(about)}]
        payload["data"]["resolved"] = {
            "users": {str(about): _user(about, "other")},
            "members": {str(about): _member(about, "other", with_user=False) | {"permissions": "0"}},
        }
    return payload


async def test_userinfo_shows_the_callers_real_status_not_the_offline_one_an_interaction_carries(bot, monkeypatch):
    wire = connect_wire(bot, monkeypatch)

    await deliver_interaction(bot, _userinfo())

    (reply,) = wire.sent
    (embed,) = reply.message["embeds"]
    assert embed["author"]["name"] == f"{GREEN_CIRCLE} caller"
    assert embed["description"] == "Chilling in online status"


async def test_userinfo_shows_another_members_real_status_and_activity(bot, monkeypatch):
    wire = connect_wire(bot, monkeypatch)

    await deliver_interaction(bot, _userinfo(about=OTHER_ID))

    (reply,) = wire.sent
    (embed,) = reply.message["embeds"]
    assert embed["author"]["name"] == f"{GREEN_CIRCLE} other"
    assert embed["description"].strip() == "Playing: Rocket League"
