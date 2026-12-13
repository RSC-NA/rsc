"""/reportmatch score orientation."""

from unittest.mock import MagicMock


from rsc.ballchasing.ballchasing import BallchasingMixIn, normalize_scores
from rsc.enums import MatchType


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
