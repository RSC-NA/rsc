import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import discord

from rsc.enums import Status
from rsc.freeagents.freeagents import FreeAgentMixIn
from rsc.db import Store
from rsc.db.state.checkins import CheckIn
from tests.utils import command_callback

GUILD_ID = 395806681994493964


def _create_mixin(**attrs):
    saved = FreeAgentMixIn.__abstractmethods__
    FreeAgentMixIn.__abstractmethods__ = frozenset()
    try:
        m = object.__new__(FreeAgentMixIn)
    finally:
        FreeAgentMixIn.__abstractmethods__ = saved
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


TZ = ZoneInfo("America/New_York")


def _mixin(store: Store, guild) -> FreeAgentMixIn:
    mixin = _create_mixin(store=store, timezone=AsyncMock(return_value=TZ))
    mixin.bot = MagicMock(guilds=[guild])
    return mixin


def _interaction(guild, user_id: int = 111) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.user = MagicMock(spec=discord.Member, id=user_id)
    interaction.response.send_message = AsyncMock()
    return interaction


def _sent_embed(interaction) -> discord.Embed:
    return interaction.response.send_message.await_args.kwargs["embed"]


def _checkin(player: int, tier: str = "Premier", date: datetime | None = None, visible: bool = True) -> CheckIn:
    return CheckIn(player=player, tier=tier, date=date or datetime.now(TZ), visible=visible)


def _members(guild, *ids: int) -> None:
    members = {i: MagicMock(spec=discord.Member, id=i, display_name=f"player{i}") for i in ids}
    guild.get_member = MagicMock(side_effect=members.get)


async def _availability(mixin, guild, tier: str) -> discord.Embed:
    interaction = _interaction(guild)
    with patch("rsc.freeagents.freeagents.utils.tier_color_by_name", AsyncMock(return_value=None)):
        await command_callback(FreeAgentMixIn._fa_availability_cmd)(mixin, interaction, tier)
    return _sent_embed(interaction)


def _listed(embed: discord.Embed) -> list[str]:
    value = embed.fields[0].value if embed.fields else None
    return value.split("\n") if value else []


# --- /freeagent availability ---


class TestAvailability:
    async def test_lists_only_the_tiers_visible_members(self, store, mock_guild):
        mixin = _mixin(store, mock_guild)
        _members(mock_guild, 1, 2, 3)
        await store.checkins.add(mock_guild.id, _checkin(1, "Premier"))
        await store.checkins.add(mock_guild.id, _checkin(2, "Master"))
        await store.checkins.add(mock_guild.id, _checkin(3, "Premier", visible=False))
        await store.checkins.add(mock_guild.id, _checkin(4, "Premier"))  # left the guild

        assert _listed(await _availability(mixin, mock_guild, "premier")) == ["player1"]

    async def test_no_checkins_says_so(self, store, mock_guild):
        mixin = _mixin(store, mock_guild)

        embed = await _availability(mixin, mock_guild, "Premier")

        assert embed.description == "No players have checked in for the **Premier** tier"

    async def test_lists_in_check_in_order(self, store, mock_guild):
        mixin = _mixin(store, mock_guild)
        _members(mock_guild, 1, 2)
        now = datetime.now(TZ)
        await store.checkins.add(mock_guild.id, _checkin(2, date=now))
        await store.checkins.add(mock_guild.id, _checkin(1, date=now - timedelta(minutes=5)))

        assert _listed(await _availability(mixin, mock_guild, "Premier")) == ["player1", "player2"]

    async def test_a_sub_hides_the_player(self, store, mock_guild, mock_member):
        mixin = _mixin(store, mock_guild)
        _members(mock_guild, mock_member.id)
        await store.checkins.add(mock_guild.id, _checkin(mock_member.id))

        await mixin.update_freeagent_visibility(mock_guild, mock_member, False)

        assert _listed(await _availability(mixin, mock_guild, "Premier")) == []
        assert await store.checkins.get(mock_guild.id, mock_member.id) is not None


# --- /freeagent checkin ---


async def _check_in(mixin, guild, user_id: int, confirm: bool = True, while_prompting=None) -> MagicMock:
    interaction = _interaction(guild, user_id)
    view = MagicMock(prompt=AsyncMock(side_effect=while_prompting), result=confirm)
    player = MagicMock(status=Status.FREE_AGENT)
    player.tier.name = "Premier"
    mixin.is_match_day = AsyncMock(return_value=True)
    mixin.players = AsyncMock(return_value=[player])
    with (
        patch("rsc.freeagents.freeagents.CheckInView", return_value=view),
        patch("rsc.freeagents.freeagents.utils.role_by_name", AsyncMock(return_value=None)),
    ):
        await command_callback(FreeAgentMixIn._fa_checkin_cmd)(mixin, interaction)
    return interaction


class TestCheckIn:
    async def test_confirmed_check_in_is_stored_in_the_players_tier(self, store, mock_guild):
        mixin = _mixin(store, mock_guild)

        await _check_in(mixin, mock_guild, 1)

        checkin = await store.checkins.get(mock_guild.id, 1)
        assert checkin is not None
        assert checkin.tier == "Premier"
        assert checkin.visible is True

    async def test_declined_check_in_stores_nothing(self, store, mock_guild):
        mixin = _mixin(store, mock_guild)

        await _check_in(mixin, mock_guild, 1, confirm=False)

        assert await store.checkins.get(mock_guild.id, 1) is None

    async def test_already_checked_in_is_refused(self, store, mock_guild):
        mixin = _mixin(store, mock_guild)
        await store.checkins.add(mock_guild.id, _checkin(1))

        interaction = await _check_in(mixin, mock_guild, 1)

        assert _sent_embed(interaction).description == "You are already checked in for today"

    async def test_two_racing_confirms_store_one_check_in(self, store, mock_guild):
        """AUDIT H-17. Both pass the already-checked-in test before either stores."""
        mixin = _mixin(store, mock_guild)
        both_prompted = asyncio.Barrier(2)

        first, second = await asyncio.gather(
            _check_in(mixin, mock_guild, 1, while_prompting=both_prompted.wait),
            _check_in(mixin, mock_guild, 1, while_prompting=both_prompted.wait),
        )

        assert first.response.send_message.await_count == second.response.send_message.await_count == 0
        assert [c.player for c in await store.checkins.in_guild(mock_guild.id)] == [1]


# --- /freeagent checkout ---


async def _check_out(mixin, guild, user_id: int) -> MagicMock:
    interaction = _interaction(guild, user_id)
    with patch("rsc.freeagents.freeagents.CheckOutView", return_value=MagicMock(prompt=AsyncMock(), result=True)):
        await command_callback(FreeAgentMixIn._fa_checkout_cmd)(mixin, interaction)
    return interaction


class TestCheckOut:
    async def test_removes_only_that_player(self, store, mock_guild):
        mixin = _mixin(store, mock_guild)
        await store.checkins.add(mock_guild.id, _checkin(1))
        await store.checkins.add(mock_guild.id, _checkin(2))

        await _check_out(mixin, mock_guild, 1)

        assert [c.player for c in await store.checkins.in_guild(mock_guild.id)] == [2]

    async def test_not_checked_in_is_refused(self, store, mock_guild):
        mixin = _mixin(store, mock_guild)

        interaction = await _check_out(mixin, mock_guild, 1)

        assert _sent_embed(interaction).description == "You are not currently checked in..."


# --- /clearavailability and /clearallavailability ---


class TestClearAvailability:
    async def test_clears_only_that_tier(self, store, mock_guild):
        mixin = _mixin(store, mock_guild)
        await store.checkins.add(mock_guild.id, _checkin(1, "Premier"))
        await store.checkins.add(mock_guild.id, _checkin(2, "Master"))

        await command_callback(FreeAgentMixIn._clear_fa_availability)(mixin, _interaction(mock_guild), "premier")

        assert [c.tier for c in await store.checkins.in_guild(mock_guild.id)] == ["Master"]

    async def test_clear_all(self, store, mock_guild):
        mixin = _mixin(store, mock_guild)
        await store.checkins.add(mock_guild.id, _checkin(1, "Premier"))
        await store.checkins.add(mock_guild.id, _checkin(2, "Master"))

        await command_callback(FreeAgentMixIn._clear_all_fa_availability)(mixin, _interaction(mock_guild))

        assert await store.checkins.in_guild(mock_guild.id) == []


# --- expiry loop ---


class TestExpireLoop:
    async def test_expires_check_ins_from_before_today_in_the_guild_zone(self, store, mock_guild):
        mixin = _mixin(store, mock_guild)
        midnight = datetime.combine(datetime.now(TZ).date(), datetime.min.time(), tzinfo=TZ)
        await store.checkins.add(mock_guild.id, _checkin(1, date=midnight - timedelta(minutes=1)))
        await store.checkins.add(mock_guild.id, _checkin(2, date=midnight))

        await mixin.expire_free_agent_checkins_loop.coro(mixin)

        assert [c.player for c in await store.checkins.in_guild(mock_guild.id)] == [2]


# --- free_agents / permanent_free_agents ---


def _paged(items):
    """Stub for a `paged_*` method, which is an async generator rather than a coroutine."""

    async def _iter(*args, **kwargs):
        for item in items:
            yield item

    return MagicMock(side_effect=_iter)


class TestFreeAgentsApi:
    async def test_free_agents_pages_players(self, mock_guild):
        """A tier's FA pool is unbounded, so it must page rather than ask for one big `limit`."""
        mixin = _create_mixin()
        mixin.paged_players = _paged([MagicMock()])

        result = await mixin.free_agents(mock_guild, tier_name="Premier")
        assert len(result) == 1
        mixin.paged_players.assert_called_once_with(mock_guild, status=Status.FREE_AGENT, tier_name="Premier")

    async def test_permanent_free_agents_pages_players(self, mock_guild):
        mixin = _create_mixin()
        mixin.paged_players = _paged([MagicMock()])

        result = await mixin.permanent_free_agents(mock_guild, tier_name="Premier")
        assert len(result) == 1
        mixin.paged_players.assert_called_once_with(mock_guild, status=Status.PERM_FA, tier_name="Premier")
