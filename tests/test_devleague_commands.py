from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from rsc.devleague.devleague import SITE_UNAVAILABLE, DevLeagueMixIn
from rsc.exceptions import SiteUnavailable

from .utils import command_callback


@pytest.fixture
def interaction(mock_member) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = mock_member.guild
    interaction.user = mock_member
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    return interaction


@pytest.mark.parametrize(
    ("command", "call"),
    [
        (DevLeagueMixIn.dev_league_status_cmd, "dev_league_status"),
        (DevLeagueMixIn.dev_league_checkin_cmd, "dev_league_check_in"),
        (DevLeagueMixIn.dev_league_checkout_cmd, "dev_league_check_out"),
    ],
)
async def test_site_down_says_so_once_without_raising(interaction, command, call):
    with patch(f"rsc.devleague.devleague.api.{call}", AsyncMock(side_effect=SiteUnavailable("down"))):
        await command_callback(command)(MagicMock(), interaction)

    # Raising would have the command tree post a second, generic error
    interaction.followup.send.assert_awaited_once()
    assert interaction.followup.send.await_args is not None
    assert interaction.followup.send.await_args.kwargs["ephemeral"] is True
    assert interaction.followup.send.await_args.kwargs["embed"].description == SITE_UNAVAILABLE


def _mixin(store) -> DevLeagueMixIn:
    saved = DevLeagueMixIn.__abstractmethods__
    DevLeagueMixIn.__abstractmethods__ = frozenset()
    try:
        mixin = object.__new__(DevLeagueMixIn)
    finally:
        DevLeagueMixIn.__abstractmethods__ = saved
    mixin.store = store
    return mixin


@pytest.mark.parametrize("command", [DevLeagueMixIn.dev_league_optin_cmd, DevLeagueMixIn.dev_league_optout_cmd])
async def test_opting_in_or_out_ends_automatic_grants(store, mock_member, command):
    """Either choice is the member's own, so the role sync must never grant the role to them again."""
    interaction = MagicMock(spec=discord.Interaction, guild=mock_member.guild, user=mock_member)
    interaction.response.send_message = AsyncMock()
    mock_member.add_roles = AsyncMock()
    mock_member.remove_roles = AsyncMock()
    mixin = _mixin(store)
    assert await mixin.should_get_devleague_role(mock_member) is True

    with patch("rsc.devleague.devleague.utils.get_devleague_role", AsyncMock(return_value=MagicMock(spec=discord.Role))):
        await command_callback(command)(mixin, interaction)

    assert await mixin.should_get_devleague_role(mock_member) is False


async def test_a_member_in_another_guild_is_unaffected(store, mock_member):
    mixin = _mixin(store)
    await store.devleague_roles.mark(mock_member.guild.id + 1, mock_member.id)

    assert await mixin.should_get_devleague_role(mock_member) is True
