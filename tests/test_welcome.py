from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from rsc.db import WelcomeSettings
from rsc.welcome.welcome import WelcomeMixIn, defaults_guild
from tests.memory_store import MemoryStore

GUILD_ID = 1234


@pytest.fixture
def member() -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.guild = MagicMock(spec=discord.Guild)
    member.guild.id = GUILD_ID
    member.mention = "<@1>"
    member.add_roles = AsyncMock()
    return member


@pytest.fixture
def channel() -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.send = AsyncMock()
    return channel


def _cog(channel: discord.TextChannel, *, enabled: bool, roles: list[discord.Role]) -> MagicMock:
    cog = MagicMock()
    cog._get_welcome_roles = AsyncMock(return_value=roles)
    cog._get_welcome_channel = AsyncMock(return_value=channel)
    cog.store = MemoryStore(GUILD_ID, WelcomeSettings(message="Welcome {member.mention}!", status=enabled))
    return cog


class TestOnJoin:
    async def test_enabled_posts_the_message(self, member, channel):
        await WelcomeMixIn.on_join_welcome(_cog(channel, enabled=True, roles=[]), member)

        channel.send.assert_awaited_once()
        assert channel.send.await_args is not None
        assert channel.send.await_args.kwargs["content"] == "Welcome <@1>!"

    async def test_disabled_posts_nothing(self, member, channel):
        await WelcomeMixIn.on_join_welcome(_cog(channel, enabled=False, roles=[]), member)

        channel.send.assert_not_awaited()

    async def test_disabled_still_gives_the_roles(self, member, channel):
        role = MagicMock(spec=discord.Role)

        await WelcomeMixIn.on_join_welcome(_cog(channel, enabled=False, roles=[role]), member)

        member.add_roles.assert_awaited_once_with(role)


class TestWelcomeRoles:
    async def test_deleted_roles_are_skipped_and_the_saved_ids_kept(self):
        role = MagicMock(spec=discord.Role)
        guild = MagicMock(spec=discord.Guild, id=GUILD_ID)
        guild.get_role = MagicMock(side_effect=lambda rid: role if rid == 11 else None)
        cog = MagicMock(store=MemoryStore(GUILD_ID, WelcomeSettings(roles=(11, 12))))

        assert await WelcomeMixIn._get_welcome_roles(cog, guild) == [role]
        assert cog.store.settings.get(WelcomeSettings, GUILD_ID).roles == (11, 12)


def test_message_is_on_by_default():
    # Servers that never ran /welcome toggle were already posting the message
    assert defaults_guild["WelcomeStatus"] is True
