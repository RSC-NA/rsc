from unittest.mock import AsyncMock, MagicMock

import discord

from rsc.admin.admin import AdminMixIn
from rsc.db import AdminSettings
from rsc.embeds import EmbedLimits

from .memory_store import MemoryStore
from .utils import command_callback

CMD_SETTINGS = command_callback(AdminMixIn._admin_settings_cmd)


def _mixin(guild, settings):
    saved = AdminMixIn.__abstractmethods__
    AdminMixIn.__abstractmethods__ = frozenset()
    try:
        m = object.__new__(AdminMixIn)
    finally:
        AdminMixIn.__abstractmethods__ = saved
    m.store = MemoryStore(guild.id, settings)
    m._get_intent_missing_role = AsyncMock(return_value=None)
    m._get_intent_channel = AsyncMock(return_value=None)
    return m


def _interaction(guild):
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.response.send_message = AsyncMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _sent(interaction) -> list[list[discord.Embed]]:
    first = interaction.response.send_message.await_args.kwargs["embeds"]
    return [first, *(c.kwargs["embeds"] for c in interaction.followup.send.await_args_list)]


async def test_short_settings_fit_in_one_message(mock_guild):
    settings = AdminSettings(agm_message="Welcome AGM", gm_transfer_message="Welcome GM", dates="Week 1")
    interaction = _interaction(mock_guild)

    await CMD_SETTINGS(_mixin(mock_guild, settings), interaction)

    [embeds] = _sent(interaction)
    assert {e.title: e.description for e in embeds[1:]} == {
        "Admin AGM Message": "Welcome AGM",
        "Admin GM Transfer Message": "Welcome GM",
        "Admin Dates Setting": "Week 1",
    }


async def test_long_messages_spill_into_followups_under_the_total_limit(mock_guild):
    """Discord rejects a message whose embeds total over 6000 characters."""
    settings = AdminSettings(agm_message="a" * 4000, gm_transfer_message="g" * 1975, dates="d" * 4000)
    interaction = _interaction(mock_guild)

    await CMD_SETTINGS(_mixin(mock_guild, settings), interaction)

    messages = _sent(interaction)
    assert len(messages) > 1
    assert all(sum(map(len, embeds)) <= EmbedLimits.Total for embeds in messages)
    assert [e.title for embeds in messages for e in embeds][1:] == [
        "Admin AGM Message",
        "Admin GM Transfer Message",
        "Admin Dates Setting",
    ]
