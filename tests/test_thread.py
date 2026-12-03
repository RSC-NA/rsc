from unittest.mock import AsyncMock, MagicMock

import discord

from rsc.db import ThreadGroup, ThreadSettings
from rsc.moderator.thread import ThreadMixIn
from tests.memory_store import MemoryStore
from tests.utils import command_callback

GUILD_ID = 4321


def _interaction() -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = MagicMock(spec=discord.Guild, id=GUILD_ID)
    interaction.response.send_message = AsyncMock()
    return interaction


class TestThreadGroups:
    async def test_add_keeps_the_other_groups(self):
        cog = MagicMock(store=MemoryStore(GUILD_ID, ThreadSettings(groups={"Mods": ThreadGroup(category=1, role=2)})))
        category = MagicMock(spec=discord.CategoryChannel, id=3)
        role = MagicMock(spec=discord.Role, id=4)

        await command_callback(ThreadMixIn._thread_groups_add)(cog, _interaction(), "Stats", category, role)

        groups = cog.store.settings.get(ThreadSettings, GUILD_ID).groups
        assert dict(groups) == {"Mods": ThreadGroup(category=1, role=2), "Stats": ThreadGroup(category=3, role=4)}

    async def test_rm_removes_only_that_group(self):
        groups = {"Mods": ThreadGroup(category=1, role=2), "Stats": ThreadGroup(category=3, role=4)}
        cog = MagicMock(store=MemoryStore(GUILD_ID, ThreadSettings(groups=groups)))

        await command_callback(ThreadMixIn._thread_groups_rm)(cog, _interaction(), "Mods")

        assert dict(cog.store.settings.get(ThreadSettings, GUILD_ID).groups) == {"Stats": ThreadGroup(category=3, role=4)}

    async def test_autocomplete_lists_matching_groups(self):
        groups = {"Mods": ThreadGroup(category=1, role=2), "Stats": ThreadGroup(category=3, role=4)}
        cog = MagicMock(store=MemoryStore(GUILD_ID, ThreadSettings(groups=groups)))

        choices = await ThreadMixIn.thread_autocomplete(cog, _interaction(), "sta")

        assert [c.value for c in choices] == ["Stats"]
