"""`/llm blacklist` against the real settings store."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import discord

from rsc.db import LLMSettings, Store
from rsc.llm.llm import LLMMixIn

from .utils import command_callback

GUILD_ID = 395806681994493964


def _mixin(store: Store) -> LLMMixIn:
    saved = LLMMixIn.__abstractmethods__
    LLMMixIn.__abstractmethods__ = frozenset()
    try:
        mixin = object.__new__(LLMMixIn)
    finally:
        LLMMixIn.__abstractmethods__ = saved
    mixin.store = store
    mixin.bot = MagicMock(is_owner=AsyncMock(return_value=True))
    return mixin


def _channel(channel_id: int) -> MagicMock:
    return MagicMock(spec=discord.TextChannel, id=channel_id, mention=f"<#{channel_id}>")


CHANNELS = {i: _channel(i) for i in (11, 12, 13)}


def _interaction() -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = MagicMock(spec=discord.Guild, id=GUILD_ID)
    interaction.guild.get_channel = MagicMock(side_effect=CHANNELS.get)
    interaction.response.send_message = AsyncMock()
    return interaction


async def _run(mixin: LLMMixIn, command, *args) -> discord.Embed:
    interaction = _interaction()
    await command_callback(command)(mixin, interaction, *args)
    return interaction.response.send_message.await_args.kwargs["embed"]


async def _add(mixin: LLMMixIn, channel_id: int) -> discord.Embed:
    return await _run(mixin, LLMMixIn._llm_blacklist_add_cmd, CHANNELS[channel_id])


async def _rm(mixin: LLMMixIn, channel_id: int) -> discord.Embed:
    return await _run(mixin, LLMMixIn._llm_blacklist_rm_cmd, CHANNELS[channel_id])


async def _shown(mixin: LLMMixIn) -> str | None:
    return (await _run(mixin, LLMMixIn._llm_blacklist_show_cmd)).fields[0].value


async def test_show_lists_channels_in_the_order_they_were_added(store):
    mixin = _mixin(store)
    for channel_id in (13, 11, 12):
        await _add(mixin, channel_id)

    assert await _shown(mixin) == "<#13>\n<#11>\n<#12>"
    assert store.settings.get(LLMSettings, GUILD_ID).blacklist == (13, 11, 12)


async def test_settings_list_the_blacklist_in_the_same_order(store):
    mixin = _mixin(store)
    for channel_id in (12, 11):
        await _add(mixin, channel_id)

    embed = await _run(mixin, LLMMixIn._llm_settings_cmd)

    assert next(f.value for f in embed.fields if f.name == "LLM Channel Blacklist") == "<#12>\n<#11>"


async def test_adding_a_listed_channel_again_keeps_one_entry(store):
    mixin = _mixin(store)
    await _add(mixin, 11)
    await _add(mixin, 12)

    embed = await _add(mixin, 11)

    assert embed.title == "LLM Channel Blacklisted"
    assert store.settings.get(LLMSettings, GUILD_ID).blacklist == (11, 12)


async def test_rm_keeps_the_order_of_the_rest(store):
    mixin = _mixin(store)
    for channel_id in (11, 12, 13):
        await _add(mixin, channel_id)

    embed = await _rm(mixin, 12)

    assert embed.title == "LLM Blacklist Removed"
    assert store.settings.get(LLMSettings, GUILD_ID).blacklist == (11, 13)


async def test_rm_of_an_unlisted_channel_says_so(store):
    """It used to raise ValueError from list.remove."""
    mixin = _mixin(store)
    await _add(mixin, 11)

    embed = await _rm(mixin, 12)

    assert embed.colour == discord.Colour.red()
    assert embed.description == "<#12> is not on the LLM channel blacklist."
    assert store.settings.get(LLMSettings, GUILD_ID).blacklist == (11,)


async def test_concurrent_adds_all_survive(store):
    mixin = _mixin(store)

    await asyncio.gather(*(_add(mixin, channel_id) for channel_id in CHANNELS))

    assert sorted(store.settings.get(LLMSettings, GUILD_ID).blacklist) == [11, 12, 13]


async def test_an_unset_blacklist_shows_none(store):
    assert await _shown(_mixin(store)) == "None"
