"""scripts/sync_season_probe.py still imports and builds its cog, with no network.

The probe itself needs the live API. These run the cog it builds against a faked
transport, so a change to how the bot reaches the API cannot break the probe unseen.
"""

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from rscapi import Configuration
from rscapi.models.error_code_enum import ErrorCodeEnum
from rscapi.rest import RESTResponse

from rsc.exceptions import NotFoundError

from .utils import NO_SIGNUP_SEASON_BODY

SCRIPT = Path(__file__).parent.parent / "scripts" / "sync_season_probe.py"


def _load_probe():
    spec = importlib.util.spec_from_file_location("sync_season_probe", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


probe = _load_probe()


def _not_found() -> RESTResponse:
    body = AsyncMock(return_value=NO_SIGNUP_SEASON_BODY.encode())
    return RESTResponse(SimpleNamespace(status=404, reason="Not Found", headers={}, read=body))


@pytest.fixture
async def client(monkeypatch):
    configuration = Configuration(host="https://probe.invalid/api/v1", api_key={"Api-Key": "key"}, api_key_prefix={"Api-Key": "Api-Key"})
    async with probe.GetOnlyClient(configuration) as client:
        monkeypatch.setattr(client.rest_client, "request", AsyncMock(return_value=_not_found()))
        yield client


@pytest.fixture
def guild():
    guild = MagicMock(spec=discord.Guild)
    guild.id = probe.GUILD_ID
    return guild


async def test_the_cog_reaches_the_read_only_client_through_bot_api(client):
    api = probe.ProbeCog(client).bot.api

    assert api.league_id(probe.GUILD_ID) == probe.LEAGUE
    async with api.client(probe.GUILD_ID) as handed_out:
        assert handed_out is client


async def test_a_read_by_the_cog_is_one_get_and_its_error_is_the_bots_own(client, guild):
    with pytest.raises(NotFoundError) as refused:
        await probe.ProbeCog(client).next_signup_season(guild)

    assert refused.value.code is ErrorCodeEnum.NO_SIGNUP_SEASON
    (sent,) = client.rest_client.request.await_args_list
    assert sent.args[0] == "GET"
    assert client.count(f"league={probe.LEAGUE}") == 1


async def test_the_unknown_league_lane_asks_through_the_same_client(client, guild):
    with pytest.raises(NotFoundError):
        await probe.UnknownLeagueSignupCog(client).next_signup_season(guild)

    assert client.count(f"league={probe.UNKNOWN_LEAGUE}") == 1


async def test_anything_but_a_get_is_refused_before_it_is_sent(client):
    with pytest.raises(RuntimeError, match="read-only"):
        await client.call_api("POST", "https://probe.invalid/api/v1/members/")

    client.rest_client.request.assert_not_awaited()
