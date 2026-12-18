from functools import partial
from unittest.mock import AsyncMock, MagicMock, create_autospec
from zoneinfo import ZoneInfo

import discord
import pytest
from rscapi.models.league import League

from rsc.core import RSC
from rsc.db import GuildSettings
from rsc.leagues.leagues import LeagueMixIn

from .memory_store import api_bot
from .utils import command_callback

CMD_DISCONNECT = command_callback(RSC._rsc_disconnect)
CMD_SETTINGS = command_callback(RSC._rsc_settings)

MODMAIL_ID = 575252669443211264
LEAGUE_ID = 2


def _cog(guild, **configuration):
    """The cog with a real settings store and ApiService. `league` runs for real unless a test replaces it."""
    configured = api_bot(guild.id, **configuration)
    cog = create_autospec(RSC, instance=True)
    cog.bot = MagicMock(api=configured.api, is_owner=AsyncMock(return_value=True))
    cog.store = configured.store
    cog._get_modmail_bot.return_value = MODMAIL_ID
    cog.league.side_effect = partial(LeagueMixIn.league, cog)
    return cog


def _interaction(guild):
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.response.send_message = AsyncMock()
    return interaction


def _fields(interaction) -> dict[str, str]:
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    return {f.name: f.value for f in embed.fields}


class TestDisconnect:
    async def test_clears_the_api_credentials_and_keeps_the_rest(self, mock_guild):
        cog = _cog(mock_guild, league=LEAGUE_ID)
        await cog.store.settings.update(
            GuildSettings, mock_guild.id, lambda s: s.replace(modmail_bot=MODMAIL_ID, time_zone="America/New_York")
        )
        interaction = _interaction(mock_guild)

        await CMD_DISCONNECT(cog, interaction)

        settings = cog.store.settings.get(GuildSettings, mock_guild.id)
        assert settings.api_key is None
        assert settings.api_url is None
        assert settings.league == LEAGUE_ID
        assert settings.modmail_bot == MODMAIL_ID
        assert settings.time_zone == ZoneInfo("America/New_York")
        assert not cog.bot.api.has_api(mock_guild.id)
        assert interaction.response.send_message.await_args.kwargs["ephemeral"] is True


class TestSettings:
    async def test_configured_guild_shows_the_league_name(self, mock_guild):
        cog = _cog(mock_guild, league=LEAGUE_ID)
        cog.league.side_effect = None
        cog.league.return_value = MagicMock(spec=League)
        cog.league.return_value.name = "RSC 2v2"
        interaction = _interaction(mock_guild)

        await CMD_SETTINGS(cog, interaction)

        fields = _fields(interaction)
        assert fields["API Key"] == "Configured"
        assert fields["League"] == "RSC 2v2"

    async def test_disconnected_guild_shows_the_kept_league_id(self, mock_guild):
        cog = _cog(mock_guild, league=LEAGUE_ID, url=None, key=None)
        interaction = _interaction(mock_guild)

        await CMD_SETTINGS(cog, interaction)

        fields = _fields(interaction)
        assert fields["API Key"] == "Not Configured"
        assert fields["API URL"] == "Not Configured"
        assert fields["League"] == f"{LEAGUE_ID} (API not configured)"

    @pytest.mark.parametrize("configuration", [{}, {"url": None, "key": None}], ids=["api only", "nothing"])
    async def test_guild_without_a_league_shows_not_configured(self, configuration, mock_guild):
        cog = _cog(mock_guild, **configuration)
        interaction = _interaction(mock_guild)

        await CMD_SETTINGS(cog, interaction)

        assert _fields(interaction)["League"] == "Not Configured"
