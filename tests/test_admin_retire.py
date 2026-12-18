"""Departed player reconciliation.

The guardrail tests are the point of this file. `find_departed_players` feeds a
bulk retire, so a false "they left the server" is a player wrongly removed from
the league. Every case below exists to prove a specific way that cannot happen.
"""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import discord
import pytest

from rsc.admin.models import DepartedReport
from rsc.admin.retire import (
    AUDIT_ABORT_FLOOR,
    AUDIT_MEMBER_FETCH_LIMIT,
    AdminRetireMixIn,
)
from rsc.db import AdminSettings, Store
from rsc.db.state.llm_usage import GUILD_BUCKET
from rsc.enums import Status
from rsc.views import Choice

from .confirm_fakes import Staff
from .utils import command_callback
from .memory_store import MemoryStore, api_bot

GUILD_ID = 395806681994493964


def _create_mixin(**attrs):
    """Create an AdminRetireMixIn instance bypassing ABC restrictions."""
    saved = AdminRetireMixIn.__abstractmethods__
    AdminRetireMixIn.__abstractmethods__ = frozenset()
    try:
        m = object.__new__(AdminRetireMixIn)
    finally:
        AdminRetireMixIn.__abstractmethods__ = saved
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


def _make_league_player(discord_id: int | None, status: Status = Status.ROSTERED, team: str | None = "Team", franchise: str = "Franchise"):
    lp = MagicMock()
    lp.status = status
    lp.player = MagicMock()
    lp.player.discord_id = discord_id
    if team:
        lp.team = MagicMock()
        lp.team.name = team
        lp.team.franchise = MagicMock()
        lp.team.franchise.name = franchise
    else:
        lp.team = None
    return lp


def _paged(players):
    async def _iter(*args, **kwargs):
        for p in players:
            yield p

    return _iter


@pytest.fixture
def guild():
    g = MagicMock(spec=discord.Guild)
    g.id = GUILD_ID
    g.name = "RSC 3v3"
    g.unavailable = False
    g.member_count = 1000
    g.members = [MagicMock()] * 1000
    g.chunked = True
    return g


@pytest.fixture
def mixin(guild):
    bot = MagicMock()
    bot.is_closed.return_value = False
    bot.guilds = [guild]

    bot.api = api_bot(guild.id, league=1).api

    m = _create_mixin(bot=bot)
    m._ensure_chunked = AsyncMock(return_value=True)
    m._resolve_members_by_id = AsyncMock(return_value=([], [], []))
    m.paged_players = _paged([])
    m._get_event_channel = AsyncMock(return_value=MagicMock(spec=discord.TextChannel))
    m._try_post_embeds = AsyncMock()
    m.store = MemoryStore(guild.id, AdminSettings(retire_audit_enabled=True))
    m.bulk_retire_players = AsyncMock()
    m._format_truncated_list = AdminRetireMixIn._format_truncated_list
    return m


class TestFindDepartedPlayers:
    async def test_reports_players_discord_confirmed_as_gone(self, mixin, guild):
        players = [_make_league_player(i) for i in range(100, 200)]
        mixin.paged_players = _paged(players)
        mixin._resolve_members_by_id.return_value = ([], [100, 101], [])

        report = await mixin.find_departed_players(guild)

        assert report.aborted is None
        assert report.departed == [100, 101]
        assert report.total_active == 100
        mixin._resolve_members_by_id.assert_awaited_once()
        assert mixin._resolve_members_by_id.await_args.kwargs["fetch_limit"] == AUDIT_MEMBER_FETCH_LIMIT

    async def test_lookup_failures_are_never_actionable(self, mixin, guild):
        """'Could not tell' is not 'they left'."""
        mixin.paged_players = _paged([_make_league_player(i) for i in range(100, 200)])
        mixin._resolve_members_by_id.return_value = ([], [], [100, 101, 102])

        report = await mixin.find_departed_players(guild)

        assert report.departed == []
        assert report.lookup_failed == [100, 101, 102]

    async def test_cache_miss_that_resolves_is_not_departed(self, mixin, guild):
        """A `get_member` miss whose `fetch_member` succeeds lands in `found`, not `left_guild`."""
        resolved = MagicMock(spec=discord.Member)
        mixin.paged_players = _paged([_make_league_player(100)])
        mixin._resolve_members_by_id.return_value = ([resolved], [], [])

        report = await mixin.find_departed_players(guild)

        assert report.departed == []

    async def test_only_active_statuses_are_checked(self, mixin, guild):
        mixin.paged_players = _paged(
            [
                _make_league_player(100, status=Status.ROSTERED),
                _make_league_player(101, status=Status.FORMER),
                _make_league_player(102, status=Status.DROPPED),
                _make_league_player(103, status=Status.BANNED),
                _make_league_player(104, status=Status.FREE_AGENT),
            ]
        )

        report = await mixin.find_departed_players(guild)

        assert report.total_active == 2
        assert sorted(mixin._resolve_members_by_id.await_args.args[1]) == [100, 104]

    async def test_players_without_a_discord_id_are_skipped(self, mixin, guild):
        mixin.paged_players = _paged([_make_league_player(100), _make_league_player(None)])

        report = await mixin.find_departed_players(guild)

        assert report.total_active == 1


class TestGuardrails:
    async def test_aborts_when_bot_is_disconnected(self, mixin, guild):
        mixin.bot.is_closed.return_value = True
        mixin.paged_players = MagicMock(side_effect=AssertionError("must not page the API"))

        report = await mixin.find_departed_players(guild)

        assert report.aborted
        assert report.departed == []
        mixin._resolve_members_by_id.assert_not_awaited()

    async def test_aborts_when_guild_is_unavailable(self, mixin, guild):
        guild.unavailable = True
        mixin.paged_players = MagicMock(side_effect=AssertionError("must not page the API"))

        report = await mixin.find_departed_players(guild)

        assert report.aborted
        assert report.departed == []

    async def test_aborts_when_chunking_fails(self, mixin, guild):
        """A cold cache makes every player look like they left."""
        mixin._ensure_chunked.return_value = False
        mixin.paged_players = MagicMock(side_effect=AssertionError("must not page the API"))

        report = await mixin.find_departed_players(guild)

        assert report.aborted
        assert report.departed == []
        mixin._resolve_members_by_id.assert_not_awaited()

    async def test_aborts_on_a_thin_member_cache(self, mixin, guild):
        guild.members = [MagicMock()] * 500  # 50% of member_count
        mixin.paged_players = MagicMock(side_effect=AssertionError("must not page the API"))

        report = await mixin.find_departed_players(guild)

        assert report.aborted
        assert "member cache" in report.aborted
        assert report.departed == []

    async def test_aborts_when_too_much_of_the_league_looks_gone(self, mixin, guild):
        mixin.paged_players = _paged([_make_league_player(i) for i in range(100, 200)])
        mixin._resolve_members_by_id.return_value = ([], list(range(100, 140)), [])

        report = await mixin.find_departed_players(guild)

        assert report.aborted
        assert "sanity limit" in report.aborted
        assert report.departed == []

    async def test_small_absolute_counts_are_not_blocked_by_the_ratio(self, mixin, guild):
        """A tiny league with two leavers crosses the ratio without being suspicious."""
        departed = list(range(100, 100 + AUDIT_ABORT_FLOOR - 1))
        mixin.paged_players = _paged([_make_league_player(i) for i in range(100, 120)])
        mixin._resolve_members_by_id.return_value = ([], departed, [])

        report = await mixin.find_departed_players(guild)

        assert report.aborted is None
        assert report.departed == departed


class TestAuditLoop:
    async def test_posts_a_report_and_retires_nobody(self, mixin, guild):
        mixin.paged_players = _paged([_make_league_player(i) for i in range(100, 200)])
        mixin._resolve_members_by_id.return_value = ([], [100], [])

        report = await mixin.run_retire_audit(guild)

        assert report is not None
        assert report.departed == [100]
        mixin._try_post_embeds.assert_awaited_once()
        mixin.bulk_retire_players.assert_not_awaited()

    async def test_skips_when_disabled(self, mixin, guild):
        await mixin.store.settings.update(AdminSettings, guild.id, lambda s: s.replace(retire_audit_enabled=False))

        assert await mixin.run_retire_audit(guild) is None
        mixin._try_post_embeds.assert_not_awaited()

    async def test_skips_a_guild_without_a_league(self, mixin, guild):
        mixin.bot.api = api_bot(guild.id).api

        assert await mixin.run_retire_audit(guild) is None
        mixin._try_post_embeds.assert_not_awaited()

    async def test_skips_without_an_event_channel(self, mixin, guild):
        mixin._get_event_channel.return_value = None

        assert await mixin.run_retire_audit(guild) is None
        mixin._try_post_embeds.assert_not_awaited()

    async def test_one_bad_guild_does_not_kill_the_loop(self, mixin, guild):
        second = MagicMock(spec=discord.Guild)
        second.id = 999
        second.name = "Other"
        mixin.bot.guilds = [guild, second]
        mixin.run_retire_audit = AsyncMock(side_effect=[RuntimeError("boom"), None])
        mixin.prune_llm_usage = AsyncMock()

        await AdminRetireMixIn.retire_audit_loop.coro(mixin)

        assert mixin.run_retire_audit.await_count == 2


class TestUsagePruning:
    """The loop also deletes AI usage rows older than 90 days, per guild."""

    USER = 55
    OTHER_GUILD = 999

    @pytest.fixture
    async def days(self, mixin, guild, store: Store) -> dict[str, date]:
        """Both guilds hold a usage row from 91 days ago, 89 days ago and today."""
        today = datetime.now(UTC).date()
        days = {"old": today - timedelta(days=91), "recent": today - timedelta(days=89), "today": today}
        for guild_id in (guild.id, self.OTHER_GUILD):
            for day in days.values():
                await store.llm_usage.reserve(guild_id, self.USER, day, guild_cap=None, user_cap=None)
        mixin.store = store
        mixin.bot.guilds = [guild, MagicMock(spec=discord.Guild, id=self.OTHER_GUILD)]
        mixin.timezone = AsyncMock(return_value=ZoneInfo("UTC"))
        mixin.run_retire_audit = AsyncMock()
        return days

    async def kept(self, store: Store, guild_id: int, days: dict[str, date]) -> set[str]:
        """The names of the days that still have both the member's row and the guild bucket."""
        return {
            name
            for name, day in days.items()
            if (await store.llm_usage.today(guild_id, self.USER, day)).count
            and (await store.llm_usage.today(guild_id, GUILD_BUCKET, day)).count
        }

    async def test_old_rows_go_and_recent_rows_stay(self, mixin, guild, store, days):
        await AdminRetireMixIn.retire_audit_loop.coro(mixin)

        assert await self.kept(store, guild.id, days) == {"recent", "today"}
        assert await self.kept(store, self.OTHER_GUILD, days) == {"recent", "today"}

    async def test_a_failed_audit_does_not_stop_the_pruning(self, mixin, guild, store, days):
        mixin.run_retire_audit.side_effect = RuntimeError("api down")

        await AdminRetireMixIn.retire_audit_loop.coro(mixin)

        assert await self.kept(store, guild.id, days) == {"recent", "today"}

    async def test_one_guild_failing_to_prune_does_not_stop_the_others(self, mixin, guild, store, days):
        mixin.timezone.side_effect = [RuntimeError("no timezone"), ZoneInfo("UTC")]

        await AdminRetireMixIn.retire_audit_loop.coro(mixin)

        assert await self.kept(store, guild.id, days) == {"old", "recent", "today"}
        assert await self.kept(store, self.OTHER_GUILD, days) == {"recent", "today"}


def _interaction(guild):
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.user = MagicMock(spec=discord.Member)
    interaction.user.id = 222222222
    interaction.user.display_name = "Admin"
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


class TestRetireDepartedCommand:
    @pytest.fixture(autouse=True)
    def _defer(self):
        with patch("rsc.admin.retire.utils.safe_defer", new_callable=AsyncMock):
            yield

    async def test_dry_run_is_the_default(self, mixin, guild):
        mixin.find_departed_players = AsyncMock(return_value=DepartedReport(departed=[100, 101], total_active=50))
        interaction = _interaction(guild)

        await command_callback(AdminRetireMixIn._admin_retire_departed_cmd)(mixin, interaction)

        mixin.bulk_retire_players.assert_not_awaited()
        embed = interaction.followup.send.await_args.kwargs["embed"]
        assert "Dry run" in embed.footer.text

    @pytest.mark.parametrize("choice", [Choice.CANCEL, None], ids=["cancel", "timeout"])
    async def test_cancel_or_timeout_retires_nobody(self, mixin, guild, staff: Staff, choice):
        staff.choice = choice
        mixin.find_departed_players = AsyncMock(return_value=DepartedReport(departed=[100, 101], total_active=50))
        interaction = _interaction(guild)

        await command_callback(AdminRetireMixIn._admin_retire_departed_cmd)(mixin, interaction, apply=True)

        mixin.bulk_retire_players.assert_not_awaited()

    async def test_confirming_retires_the_departed_players(self, mixin, guild, staff: Staff):
        report = DepartedReport(departed=[100, 101], total_active=50, lookup_failed=[300], labels={100: "Free Agent"})
        mixin.find_departed_players = AsyncMock(return_value=report)
        mixin.build_bulk_retire_embed = MagicMock(return_value=discord.Embed())
        interaction = _interaction(guild)

        await command_callback(AdminRetireMixIn._admin_retire_departed_cmd)(mixin, interaction, apply=True)

        # The prompt names who will be retired, and who could not be checked
        assert "<@100> `100` - Free Agent" in staff.prompt
        assert "**Could Not Verify**\n`300`" in staff.prompt
        assert "retire **2** player(s)" in staff.prompt
        mixin.bulk_retire_players.assert_awaited_once()
        assert mixin.bulk_retire_players.await_args.kwargs["discord_ids"] == [100, 101]
        # Durable audit trail of who ran it and what changed.
        mixin._try_post_embeds.assert_awaited_once()

    async def test_an_aborted_audit_never_reaches_the_confirmation(self, mixin, guild, staff: Staff):
        mixin.find_departed_players = AsyncMock(return_value=DepartedReport(aborted="cache is cold", departed=[]))
        interaction = _interaction(guild)

        await command_callback(AdminRetireMixIn._admin_retire_departed_cmd)(mixin, interaction, apply=True)

        assert staff.prompts == []
        mixin.bulk_retire_players.assert_not_awaited()
