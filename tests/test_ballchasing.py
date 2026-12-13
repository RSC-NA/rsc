"""Ballchasing settings and /reportmatch score orientation."""

import asyncio
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from typing import NamedTuple
from unittest.mock import AsyncMock, MagicMock, patch

import ballchasing
import discord
import pytest
from pydantic import SecretStr
from ballchasing.exceptions import BallchasingFault, MissingAPIKey

from rsc.ballchasing.ballchasing import BallchasingMixIn, normalize_scores
from rsc.db import BallchasingSettings
from rsc.enums import MatchType

from .memory_store import MemoryStore
from .utils import command_callback

GUILD_ID = 1234


def _create_mixin(**attrs) -> BallchasingMixIn:
    """Create a BallchasingMixIn bypassing ABC restrictions and __init__."""
    saved = BallchasingMixIn.__abstractmethods__
    BallchasingMixIn.__abstractmethods__ = frozenset()
    try:
        mixin = object.__new__(BallchasingMixIn)
    finally:
        BallchasingMixIn.__abstractmethods__ = saved

    mixin._ballchasing_api = {}
    for k, v in attrs.items():
        setattr(mixin, k, v)
    return mixin


def _guild(guild_id: int = GUILD_ID) -> MagicMock:
    guild = MagicMock()
    guild.id = guild_id
    guild.name = "Test Guild"
    return guild


def _match(
    *,
    match_id: int = 1,
    day: int | None = 5,
    match_type: str = MatchType.REGULAR,
    home: str = "Bulls",
    away: str = "Sharks",
    tier: str = "Master",
    season: int = 20,
    reported_group: str | None = None,
) -> MagicMock:
    match = MagicMock()
    match.id = match_id
    match.day = day
    match.match_type = match_type
    match.home_team.name = home
    match.home_team.tier = tier
    match.home_team.latest_season = season
    match.away_team.name = away
    match.results = MagicMock(ballchasing_group=reported_group) if reported_group is not None else None
    return match


class TestNormalizeScores:
    def test_correct_orientation_is_unchanged(self):
        assert normalize_scores("Bulls", 3, 1, _match()) == (3, 1)

    def test_swapped_orientation_is_corrected(self):
        # Reporter typed the away team into the home field
        assert normalize_scores("Sharks", 3, 1, _match()) == (1, 3)

    def test_unrecognised_name_is_left_alone(self):
        assert normalize_scores("Wolves", 3, 1, _match()) == (3, 1)

    def test_matching_is_case_and_whitespace_insensitive(self):
        assert normalize_scores("  sharks ", 3, 1, _match()) == (1, 3)


class _ApiPatch(NamedTuple):
    ping: AsyncMock
    close: AsyncMock


@contextmanager
def _patch_api(ping: AsyncMock | None = None) -> Generator[_ApiPatch]:
    """Patch the network facing half of ballchasing.Api; the constructor is offline."""
    mocks = _ApiPatch(ping=ping or AsyncMock(), close=AsyncMock())
    with patch.multiple(ballchasing.Api, ping=mocks.ping, reconfigure_session=AsyncMock(), close=mocks.close):
        yield mocks


class TestPrepareBallchasing:
    async def test_unchanged_token_reuses_the_session(self):
        existing = MagicMock(auth_key="token")
        existing.close = AsyncMock()
        mixin = _create_mixin(store=MemoryStore(GUILD_ID, BallchasingSettings(auth_token=SecretStr("token"))))
        mixin._ballchasing_api = {GUILD_ID: existing}

        with _patch_api() as api:
            await mixin.prepare_ballchasing(_guild())
            api.ping.assert_not_awaited()

        existing.close.assert_not_awaited()
        assert mixin._ballchasing_api[GUILD_ID] is existing

    async def test_changed_token_swaps_and_closes(self):
        existing = MagicMock(auth_key="old")
        existing.close = AsyncMock()
        mixin = _create_mixin(store=MemoryStore(GUILD_ID, BallchasingSettings(auth_token=SecretStr("new"))))
        mixin._ballchasing_api = {GUILD_ID: existing}

        with _patch_api() as api:
            await mixin.prepare_ballchasing(_guild())
            api.ping.assert_awaited_once()
            # The fresh instance is kept, not closed.
            api.close.assert_not_awaited()

        assert mixin._ballchasing_api[GUILD_ID].auth_key == "new"
        existing.close.assert_awaited_once()

    async def test_no_token_is_a_noop(self):
        mixin = _create_mixin(store=MemoryStore(GUILD_ID))

        with _patch_api() as api:
            await mixin.prepare_ballchasing(_guild())
            api.ping.assert_not_awaited()

        assert mixin._ballchasing_api == {}

    @pytest.mark.parametrize(
        ("error", "raises"),
        [
            # A rejected key is guild config, so it's swallowed rather than
            # reaching setup's error logging (and Sentry).
            (MissingAPIKey(), nullcontext()),
            (asyncio.CancelledError(), pytest.raises(asyncio.CancelledError)),
        ],
    )
    async def test_failed_ping_closes_the_session_it_opened(self, error, raises):
        """ping() lazily opens a ClientSession; nobody else holds the instance."""
        existing = MagicMock(auth_key="old")
        existing.close = AsyncMock()
        mixin = _create_mixin(store=MemoryStore(GUILD_ID, BallchasingSettings(auth_token=SecretStr("new"))))
        mixin._ballchasing_api = {GUILD_ID: existing}

        with _patch_api(ping=AsyncMock(side_effect=error)) as api:
            with raises:
                await mixin.prepare_ballchasing(_guild())
            api.close.assert_awaited_once()

        # The working instance is left in place rather than swapped for a dead one.
        assert mixin._ballchasing_api[GUILD_ID] is existing
        existing.close.assert_not_awaited()


CMD_KEY = command_callback(BallchasingMixIn._bc_key)


def _key_interaction(guild: MagicMock) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.response = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _sent_description(interaction: MagicMock) -> str:
    return interaction.followup.send.await_args.kwargs["embed"].description


class TestBcKeyCommand:
    async def test_accepted_key_is_saved_and_used_now(self):
        existing = MagicMock(auth_key="old")
        existing.close = AsyncMock()
        guild = _guild()
        mixin = _create_mixin(store=MemoryStore(GUILD_ID), bot=MagicMock(get_guild=MagicMock(return_value=guild)))
        mixin.store.settings.subscribe(BallchasingSettings, mixin._ballchasing_settings_changed)
        mixin._ballchasing_api = {GUILD_ID: existing}
        interaction = _key_interaction(guild)

        with _patch_api() as api:
            await CMD_KEY(mixin, interaction, "  new  ")
            api.close.assert_not_awaited()
            # The settings subscription finds the new client already in place.
            api.ping.assert_awaited_once()

        token = mixin.store.settings.get(BallchasingSettings, GUILD_ID).auth_token
        assert token is not None
        assert token.get_secret_value() == "new"
        assert mixin._ballchasing_api[GUILD_ID].auth_key == "new"
        existing.close.assert_awaited_once()
        assert "saved" in _sent_description(interaction)

    @pytest.mark.parametrize(
        ("error", "message"),
        [
            (MissingAPIKey(), "rejected"),
            (BallchasingFault({"error": "down"}), "Couldn't reach"),
        ],
    )
    async def test_unverified_key_is_not_saved(self, error, message):
        existing = MagicMock(auth_key="old")
        existing.close = AsyncMock()
        mixin = _create_mixin(store=MemoryStore(GUILD_ID, BallchasingSettings(auth_token=SecretStr("old"))))
        mixin._ballchasing_api = {GUILD_ID: existing}
        interaction = _key_interaction(_guild())

        with _patch_api(ping=AsyncMock(side_effect=error)) as api:
            await CMD_KEY(mixin, interaction, "bad")
            api.close.assert_awaited_once()

        assert mixin.store.settings.get(BallchasingSettings, GUILD_ID).auth_token == SecretStr("old")
        assert mixin._ballchasing_api[GUILD_ID] is existing
        existing.close.assert_not_awaited()
        assert message in _sent_description(interaction)
