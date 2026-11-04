"""Tests for the agent's tools.

The cog is a mock whose `RSCMixIn` helpers return real-shaped objects, so these
exercise the tools' aggregation and formatting without touching the API.
"""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from openai.types.responses import ResponseFunctionToolCall

from rsc.db import AdminSettings
from tests.memory_store import MemoryStore
from rsc.llm.agent.context import AgentContext, UserIdentity
from rsc.llm.agent.loop import _dispatch
from rsc.llm.agent.tools.league import (
    get_franchise,
    get_season_info,
    list_franchises,
    list_players,
    match_schedule,
)
from rsc.llm.agent.tools.rules import ask_rulebook, get_rule, search_rules_tool
from rsc.llm.agent.tools.stats import get_player_stats, get_team_stats, top_players, top_teams
from rsc.llm.config import TOOL_RESULT_MAX_CHARS
from rsc.llm.rulebook import load_rulebooks


def fn_call(name: str, args: dict) -> ResponseFunctionToolCall:
    """A tool call as the Responses API emits one."""
    return ResponseFunctionToolCall(type="function_call", name=name, arguments=json.dumps(args), call_id="call_1")


def franchise(
    id_: int,
    name: str,
    prefix: str,
    gm: str | None,
    tiers: tuple[str, ...] = ("Master",),
    agms: tuple[str, ...] = (),
) -> SimpleNamespace:
    return SimpleNamespace(
        id=id_,
        name=name,
        prefix=prefix,
        gm=SimpleNamespace(rsc_name=gm, discord_id=1000 + id_) if gm else None,
        agms=[SimpleNamespace(rsc_name=a, discord_id=2000 + i) for i, a in enumerate(agms)],
        tiers=[SimpleNamespace(name=tier) for tier in tiers],
        teams=[],
    )


def league_player(name: str, status: str = "FA", tier: str = "Master", team: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        player=SimpleNamespace(name=name, rsc_name=name, discord_id=42),
        status=status,
        tier=SimpleNamespace(name=tier),
        team=SimpleNamespace(name=team, franchise=SimpleNamespace(name="Some Franchise")) if team else None,
        captain=False,
        contract_length=2,
        current_mmr=1500,
    )


def player_stat(name: str, goals: int, rank: int, games: int = 10) -> SimpleNamespace:
    return SimpleNamespace(
        player=SimpleNamespace(name=name, rsc_name=name),
        goals=goals,
        goals_rank=rank,
        games_played=games,
    )


def season(*schedules: tuple[str, list[str] | None, str | None]) -> SimpleNamespace:
    """A season carrying one `SeasonTierData` per (tier, nights, start time).

    `get_season_info` reads every date field, so they all have to be present
    even when a test only cares about the schedule.
    """
    tier_data = [
        SimpleNamespace(
            tier=tier,
            schedule=None if nights is None else SimpleNamespace(match_nights=nights, match_start_time=start),
        )
        for tier, nights, start in schedules
    ]
    return SimpleNamespace(
        id=99,
        number=26,
        season_tier_data=tier_data,
        signups_open=datetime(2026, 7, 1, tzinfo=UTC),
        signup_close=datetime(2026, 7, 20, tzinfo=UTC),
        draft_date=datetime(2026, 8, 1, tzinfo=UTC),
        preseason_start_date=datetime(2026, 8, 5, tzinfo=UTC),
        regular_season_start=datetime(2026, 8, 12, tzinfo=UTC),
        regular_season_end=datetime(2026, 11, 4, tzinfo=UTC),
    )


@pytest.fixture
def cog():
    mock = MagicMock()
    mock.franchises = AsyncMock(return_value=[])
    mock.league_elevated_roles = AsyncMock(return_value=[])
    mock.players = AsyncMock(return_value=[])
    mock.player_count = AsyncMock(return_value=0)
    mock.tier_id_by_name = AsyncMock(return_value=7)
    mock.tier_player_stats = AsyncMock(return_value=[])
    mock.current_season = AsyncMock(return_value=SimpleNamespace(id=99, number=26))
    return mock


@pytest.fixture
def ctx(cog):
    guild = MagicMock()
    guild.id = 12345
    return AgentContext(
        cog=cog,
        guild=guild,
        client=MagicMock(),
        now=datetime(2026, 8, 10, tzinfo=UTC),
        identity=UserIdentity(name="nickm", discord_id=42),
    )


# Franchises and AGMs


async def test_list_franchises_returns_every_franchise(ctx, cog):
    """The failure that motivated the rewrite.

    Top-k retrieval returned five of thirty franchises and the model correctly
    reported it could not produce a full list. A tool call returns all of them.
    """
    cog.franchises.return_value = [franchise(i, f"Franchise {i}", f"F{i}", f"GM{i}") for i in range(30)]

    result = await list_franchises(ctx)

    assert "total=30" in result
    for i in range(30):
        assert f"GM: GM{i}" in result


async def test_list_franchises_fetches_agms_in_a_single_call(ctx, cog):
    """AGMs must cost no extra round trip.

    `FranchiseList` carries `agms` inline and prefetched, so the franchise list
    already answers this. Reaching for elevated roles would be both a second
    call and the wrong source -- AGMs are FranchiseStaff now.
    """
    cog.franchises.return_value = [
        franchise(i, f"Franchise {i}", f"F{i}", f"GM{i}", agms=("Assistant0",) if i == 0 else ()) for i in range(30)
    ]

    result = await list_franchises(ctx, include_agms=True)

    assert cog.franchises.await_count == 1
    assert cog.league_elevated_roles.await_count == 0
    assert "Assistant0" in result
    # A franchise with no AGM must still render, rather than being dropped.
    assert "AGMs: none" in result


async def test_list_franchises_omits_agms_when_not_asked(ctx, cog):
    cog.franchises.return_value = [franchise(1, "One", "O", "GM1", agms=("Assistant0",))]

    result = await list_franchises(ctx)

    assert "AGMs" not in result
    assert "Assistant0" not in result


async def test_list_franchises_renders_franchise_without_a_gm(ctx, cog):
    """`Franchise.gm` is nullable now -- a franchise between GMs must not crash
    or vanish from the list."""
    cog.franchises.return_value = [franchise(1, "One", "O", None)]

    result = await list_franchises(ctx)

    assert "GM: None" in result
    assert "One" in result


async def test_get_franchise_reports_missing_franchise(ctx, cog):
    cog.fetch_franchise = AsyncMock(return_value=None)

    assert "No franchise found" in await get_franchise(ctx, "Nonexistent")


# Players


async def test_list_players_reports_true_total_when_truncated(ctx, cog):
    """A capped list must never read as a complete one."""
    cog.players.return_value = [league_player(f"Player{i}") for i in range(25)]
    cog.player_count.return_value = 137

    result = await list_players(ctx, status="FA", limit=25)

    assert "total=137" in result
    assert "showing=25" in result


async def test_find_player_ignores_the_padding_the_model_sends(ctx, cog):
    """The bug this guards: a player who exists reported as not found.

    `gpt-5-mini` asks for a name lookup as
    `{"name": "frostybrew", "discord_id": 0, "me": false}`. Passed through,
    `discord_id=0` becomes a query parameter that matches nobody, so the API
    returns an empty list for a player it plainly has. Dispatch is the boundary
    that has to strip the padding, so the test goes through it.
    """
    cog.players.return_value = [league_player("FrostyBrew", status="RO", team="Pushwalkers")]

    result = await _dispatch(ctx, fn_call("find_player", {"name": "frostybrew", "discord_id": 0, "me": False}))

    assert cog.players.await_args.kwargs["name"] == "frostybrew"
    assert cog.players.await_args.kwargs["discord_id"] is None
    assert "FrostyBrew" in result
    assert "Some Franchise" in result


async def test_find_player_still_honours_a_real_discord_id(ctx, cog):
    cog.players.return_value = [league_player("FrostyBrew")]

    await _dispatch(ctx, fn_call("find_player", {"name": "", "discord_id": 174024053143764992, "me": False}))

    assert cog.players.await_args.kwargs["discord_id"] == 174024053143764992
    assert cog.players.await_args.kwargs["name"] is None


async def test_list_players_ignores_blank_filters(ctx, cog):
    """Blank strings are the same padding, and would filter on nothing."""
    cog.players.return_value = []
    cog.player_count.return_value = 0

    await _dispatch(ctx, fn_call("list_players", {"status": "RO", "tier": "Elite", "franchise": "", "team": "", "limit": 50}))

    assert cog.players.await_args.kwargs["franchise"] is None
    assert cog.players.await_args.kwargs["team_name"] is None
    assert cog.players.await_args.kwargs["tier_name"] == "Elite"


async def test_list_players_rejects_unknown_status(ctx):
    with pytest.raises(ValueError, match="unknown status"):
        await list_players(ctx, status="NOPE")


async def test_list_players_clamps_limit(ctx, cog):
    cog.players.return_value = []

    await list_players(ctx, limit=5000)

    assert cog.players.await_args.kwargs["limit"] == 50


# Stats


async def test_top_players_ranks_by_server_rank(ctx, cog):
    """Ranking happens here, not in the model."""
    cog.tier_player_stats.return_value = [
        player_stat("Third", 5, 3),
        player_stat("First", 20, 1),
        player_stat("Second", 12, 2),
    ]

    result = await top_players(ctx, stat="goals", tier="Master", limit=3)
    rows = [line for line in result.splitlines() if "|" in line and not line.startswith("RANK")]

    assert "First" in rows[0]
    assert "Second" in rows[1]
    assert "Third" in rows[2]


async def test_top_players_honours_min_games(ctx, cog):
    cog.tier_player_stats.return_value = [
        player_stat("Regular", 20, 1, games=15),
        player_stat("Cameo", 30, 2, games=1),
    ]

    result = await top_players(ctx, stat="goals", tier="Master", min_games=5)

    assert "Regular" in result
    assert "Cameo" not in result


async def test_top_players_rejects_unknown_stat(ctx):
    assert "ERROR" in await top_players(ctx, stat="vibes", tier="Master")


async def test_top_players_clamps_limit(ctx, cog):
    cog.tier_player_stats.return_value = [player_stat(f"P{i}", 100 - i, i + 1) for i in range(40)]

    result = await top_players(ctx, stat="goals", tier="Master", limit=99)
    rows = [line for line in result.splitlines() if line and line[0].isdigit()]

    assert len(rows) == 15


# Season


@pytest.fixture
def season_cog(cog):
    cog.store = MemoryStore(12345, AdminSettings(dates=""))
    return cog


async def test_get_season_info_reports_one_schedule_when_tiers_agree(ctx, season_cog):
    """Tiers normally share a schedule, so it reads as the league's, not each tier's."""
    season_cog.current_season.return_value = season(
        ("Master", ["Monday", "Wednesday"], "22:00:00"),
        ("Elite", ["Monday", "Wednesday"], "22:00:00"),
    )

    result = await get_season_info(ctx)

    assert "Match nights: Monday, Wednesday at 22:00" in result
    assert "Master" not in result


async def test_get_season_info_names_the_tiers_when_schedules_differ(ctx, season_cog):
    """Reporting one tier's nights as the league's would be confidently wrong."""
    season_cog.current_season.return_value = season(
        ("Master", ["Monday"], "22:00:00"),
        ("Elite", ["Monday"], "22:00:00"),
        ("Rival", ["Tuesday"], "21:30:00"),
    )

    result = await get_season_info(ctx)

    line = next(ln for ln in result.splitlines() if ln.startswith("Match nights:"))
    assert line == "Match nights: Monday at 22:00 (Master, Elite); Tuesday at 21:30 (Rival)"


async def test_get_season_info_renders_nights_without_a_start_time(ctx, season_cog):
    """The 2.1.4-shaped response: `match_start_time` is new in rscapi 2.1.5 and
    is read-only, so an API that has not populated it yet sends None."""
    season_cog.current_season.return_value = season(("Master", ["Monday", "Wednesday"], None))

    result = await get_season_info(ctx)

    assert "Match nights: Monday, Wednesday" in result
    assert " at " not in result


async def test_get_season_info_omits_the_line_when_no_tier_has_a_schedule(ctx, season_cog):
    season_cog.current_season.return_value = season(("Master", None, None))

    result = await get_season_info(ctx)

    assert "Match nights" not in result
    assert "Season: 26" in result


def test_match_schedule_tolerates_a_season_without_tier_data():
    """`current_season` is typed `Any` and some callers hand back a trimmed
    season, so a missing `season_tier_data` must read as 'unknown', not raise."""
    assert match_schedule(SimpleNamespace(number=26)) == ""
    assert match_schedule(SimpleNamespace(number=26, season_tier_data=None)) == ""


# Rules


@pytest.fixture(autouse=True)
async def _rulebooks():
    await load_rulebooks()


async def test_get_rule_returns_text_and_records_citation(ctx):
    result = await get_rule(ctx, "5.7.3", book="competitive")

    assert "5.7.3" in result
    assert "RSC Rules 5.7.3" in ctx.citations


async def test_get_rule_disambiguates_across_books(ctx):
    """Rule numbers repeat across books, so an unqualified lookup must show which is which."""
    result = await get_rule(ctx, "3.1")

    assert result.count("===") >= 4  # at least two labelled blocks
    assert "RSC Rules 3.1" in result
    assert "Behavioral 3.1" in result


async def test_get_rule_reports_missing_rule(ctx):
    assert "No rule" in await get_rule(ctx, "99.99", book="competitive")


async def test_search_rules_returns_excerpts_with_citations(ctx):
    result = await search_rules_tool(ctx, "substitution", book="competitive", limit=3)

    assert "RSC Rules" in result
    assert ctx.citations


async def test_rules_tools_reject_unknown_book(ctx):
    with pytest.raises(ValueError, match="unknown rulebook"):
        await get_rule(ctx, "1.1", book="madeup")


async def test_ask_rulebook_uses_the_subagent_and_shares_usage(ctx):
    ctx.client.responses = MagicMock()
    ctx.client.responses.create = AsyncMock(
        return_value=SimpleNamespace(
            output_text="You may not. See RSC Rules 5.6.3.2.",
            usage=SimpleNamespace(
                input_tokens=4000,
                output_tokens=50,
                input_tokens_details=SimpleNamespace(cached_tokens=0),
                output_tokens_details=SimpleNamespace(reasoning_tokens=0),
            ),
        )
    )

    result = await ask_rulebook(ctx, "can a permFA sub for the same franchise twice in a row")

    assert "5.6.3.2" in result
    # Sub-agent spend must count against the same ceiling as the main loop.
    assert ctx.usage.input_tokens == 4000


async def test_ask_rulebook_sends_only_scoped_sections(ctx):
    """Section scoping is the saving; a whole book would be far larger."""
    ctx.client.responses = MagicMock()
    ctx.client.responses.create = AsyncMock(return_value=SimpleNamespace(output_text="ok", usage=None))

    await ask_rulebook(ctx, "can a permFA sub twice in a row", book="competitive")

    assert ctx.client.responses.create.await_args is not None
    sent = ctx.client.responses.create.await_args.kwargs["input"][0]["content"]
    assert len(sent) < 25_000, "sub-agent context should be section scoped, not the whole book"


# Output budget


@pytest.mark.parametrize("count", [200])
async def test_tool_output_respects_the_char_budget(ctx, cog, count):
    cog.franchises.return_value = [franchise(i, f"Franchise Number {i}", f"FN{i}", f"GeneralManager{i}") for i in range(count)]

    result = await list_franchises(ctx)

    assert len(result) <= TOOL_RESULT_MAX_CHARS + 200


async def test_get_player_stats_includes_goal_differential(ctx, cog):
    cog.players.return_value = [league_player("Striker")]
    cog.player_stats = AsyncMock(
        return_value=SimpleNamespace(games_played=40, goals=50, team_goals_in_games=113, opponent_goals_in_games=74)
    )

    result = await get_player_stats(ctx, name="Striker")

    assert "Team Goals In Games: 113" in result
    assert "Opponent Goals In Games: 74" in result
    assert "Goal Differential: 39" in result


async def test_get_player_stats_omits_goal_differential_without_goals_in_games(ctx, cog):
    cog.players.return_value = [league_player("Striker")]
    cog.player_stats = AsyncMock(return_value=SimpleNamespace(games_played=40, goals=50, team_goals_in_games=None))

    result = await get_player_stats(ctx, name="Striker")

    assert "Goal Differential" not in result


async def test_get_player_stats_maps_wins_losses_and_per_game(ctx, cog):
    """The API names these games_won / games_lost and has no per-game fields."""
    cog.players.return_value = [league_player("Striker")]
    cog.player_stats = AsyncMock(return_value=SimpleNamespace(games_played=40, games_won=26, games_lost=14, goals=50, points=15000))

    result = await get_player_stats(ctx, name="Striker")

    assert "Wins: 26" in result
    assert "Losses: 14" in result
    assert "Goals Per Game: 1.25" in result
    assert "Points Per Game: 375.0" in result


async def test_get_team_stats_maps_api_field_names(ctx, cog):
    cog.team_id_by_name = AsyncMock(return_value=3)
    cog.team_stats = AsyncMock(return_value=SimpleNamespace(games_played=40, games_won=30, games_lost=10, goals=150, opponent_goals=90))

    result = await get_team_stats(ctx, team="Sharks")

    assert "Wins: 30" in result
    assert "Losses: 10" in result
    assert "Goals Against: 90" in result


async def test_top_teams_by_wins(ctx, cog):
    cog.tier_team_stats = AsyncMock(
        return_value=[
            SimpleNamespace(team=SimpleNamespace(name="Second"), games_won=20, games_played=30),
            SimpleNamespace(team=SimpleNamespace(name="First"), games_won=25, games_played=30),
        ]
    )

    result = await top_teams(ctx, stat="wins", tier="Master")
    rows = [line for line in result.splitlines() if line and line[0].isdigit()]

    assert "First | 25" in rows[0]
    assert "Second | 20" in rows[1]
