import asyncio
from unittest.mock import AsyncMock, MagicMock

import discord

from rsc.utils.utils import rename_role

ROLE_ID = 42
NEW_NAME = "The Ocean (newgm)"


def _named(role_id: int, name: str) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    return role


def _role(cached_name: str) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = ROLE_ID
    cached = MagicMock(spec=discord.Role)
    cached.name = cached_name
    role.guild.get_role = MagicMock(return_value=cached)
    role.edit = AsyncMock()
    return role


class TestRenameRole:
    async def test_waits_for_discord_to_report_the_new_name_when_the_cache_is_stale(self):
        role = _role("The Ocean (oldgm)")
        event = asyncio.Event()
        bot = MagicMock(spec=discord.Client)

        async def wait_for(event_name, check, **_kwargs):
            assert event_name == "guild_role_update"
            assert check(_named(ROLE_ID, "The Ocean (oldgm)"), _named(ROLE_ID, NEW_NAME))
            assert not check(_named(ROLE_ID, NEW_NAME), _named(ROLE_ID, "The Ocean (oldgm)"))
            assert not check(_named(7, NEW_NAME), _named(7, NEW_NAME))
            await event.wait()

        bot.wait_for = wait_for
        rename = asyncio.ensure_future(rename_role(bot, role, NEW_NAME))
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        role.edit.assert_awaited_once_with(name=NEW_NAME, reason=None)
        assert not rename.done()
        event.set()
        await rename

    async def test_returns_at_once_when_the_cache_already_has_the_new_name(self):
        role = _role(NEW_NAME)
        bot = MagicMock(spec=discord.Client)
        bot.wait_for = AsyncMock(side_effect=lambda *a, **k: asyncio.sleep(3600))

        await asyncio.wait_for(rename_role(bot, role, NEW_NAME), timeout=1)

        role.edit.assert_awaited_once_with(name=NEW_NAME, reason=None)

    async def test_a_missing_update_event_is_logged_and_not_raised(self):
        role = _role("The Ocean (oldgm)")
        bot = MagicMock(spec=discord.Client)
        bot.wait_for = AsyncMock(side_effect=TimeoutError)

        await rename_role(bot, role, NEW_NAME)

        role.edit.assert_awaited_once()
