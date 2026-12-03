import ast
import logging
import re
from datetime import UTC, datetime
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from rscapi.models.error_code_enum import ErrorCodeEnum
from rscapi.models.franchise_gm import FranchiseGM
from rscapi.models.franchise_list import FranchiseList
from rscapi.models.intent_to_play import IntentToPlay
from rscapi.models.member_intent import MemberIntent
from rscapi.models.member_intent_data import MemberIntentData
from rscapi.models.season import Season

from rsc import const
from rsc.admin.sync import AdminSyncMixIn
from rsc.admin.sync_job import SyncHolder, hold_guild
from rsc.admin.views import ConfirmSyncView
from rsc.enums import Status
from rsc.exceptions import DiscordNameTooLong
from rsc.franchises.franchises import FranchiseMixIn, FranchiseStaff
from rsc.leagues.leagues import LeagueMixIn
from rsc.transactions import writer
from rsc.transactions.writer import SyncKind

from .sync_fakes import (
    DESERT_ROLE,
    MEMBER_ID,
    OCEAN_ROLE,
    TIERS,
    agm_franchise,
    discord_requests,
    league_player,
    role_names,
    summary_card,
    sync_guild,
    sync_interaction,
    sync_member,
    sync_role,
    view_text,
)
from .utils import api_error, command_callback


def _create_mixin(**attrs):
    saved = AdminSyncMixIn.__abstractmethods__
    AdminSyncMixIn.__abstractmethods__ = frozenset()
    try:
        m = object.__new__(AdminSyncMixIn)
    finally:
        AdminSyncMixIn.__abstractmethods__ = saved
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


def _make_franchise(name: str, gm_discord_id: int | None = None):
    franchise = MagicMock()
    franchise.id = 1
    franchise.name = name
    franchise.gm = MagicMock()
    franchise.gm.discord_id = gm_discord_id
    return franchise


def _league_player(discord_id: int, status: Status, name: str = "someone"):
    p = MagicMock()
    p.id = discord_id
    p.status = status
    p.player = MagicMock()
    p.player.discord_id = discord_id
    p.player.name = name
    return p


def _another_playing_member():
    return _league_player(999, Status.ROSTERED)


async def _rows(*rows):
    for row in rows:
        yield row


def _never_grants() -> MagicMock:
    """A store in which every member already has a Dev League decision recorded."""
    return MagicMock(devleague_roles=MagicMock(mark=AsyncMock(return_value=False)))


class _SyncOverTheFranchiseList(AdminSyncMixIn, FranchiseMixIn):
    """Runs the real franchise lookups, so a test fakes only the franchise list the API returns."""


_SyncOverTheFranchiseList.__abstractmethods__ = frozenset()


class TestTransactionChannelSync:
    @pytest.fixture
    def interaction(self, mock_guild):
        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = mock_guild
        interaction.edit_original_response = AsyncMock()
        return interaction

    @pytest.fixture
    def category(self):
        category = MagicMock(spec=discord.CategoryChannel)
        category.text_channels = []
        return category

    @pytest.fixture
    def mixin(self, mock_guild):
        mixin = _create_mixin()
        mixin.franchises = AsyncMock(return_value=[_make_franchise("Active One"), _make_franchise("Active Two")])
        mixin.get_franchise_transaction_channel_name = AsyncMock(side_effect=lambda name: f"{name.lower().replace(' ', '-')}-transactions")
        mixin.get_franchise_transaction_channel = AsyncMock()
        mixin._trans_role = AsyncMock(return_value=None)

        mock_guild.default_role = MagicMock(spec=discord.Role)
        mock_guild.get_member = MagicMock(return_value=None)
        return mixin

    @patch("rsc.admin.sync.ConfirmSyncView")
    async def test_transaction_channel_sync_keeps_create_only_as_default(
        self,
        mock_confirm_view_cls,
        mixin,
        interaction,
        category,
        mock_guild,
    ):
        confirm_view = MagicMock()
        confirm_view.prompt = AsyncMock()
        confirm_view.wait = AsyncMock()
        confirm_view.result = True
        mock_confirm_view_cls.return_value = confirm_view

        existing_channel = MagicMock(spec=discord.TextChannel)
        existing_channel.name = "active-one-transactions"
        existing_channel.mention = "#active-one-transactions"

        stale_channel = MagicMock(spec=discord.TextChannel)
        stale_channel.name = "old-transactions"
        stale_channel.delete = AsyncMock()

        created_channel = MagicMock(spec=discord.TextChannel)
        created_channel.name = "active-two-transactions"
        created_channel.mention = "#active-two-transactions"
        created_channel.send = AsyncMock()

        category.text_channels = [existing_channel, stale_channel]
        mixin.get_franchise_transaction_channel.side_effect = [existing_channel, None]
        mock_guild.create_text_channel = AsyncMock(return_value=created_channel)

        await command_callback(AdminSyncMixIn._validate_transaction_channels)(mixin, interaction, category)

        stale_channel.delete.assert_not_awaited()
        mock_guild.create_text_channel.assert_awaited_once()
        embed = interaction.edit_original_response.await_args.kwargs["embed"]
        assert "Deleted" not in [field.name for field in embed.fields]

    @patch("rsc.admin.sync.ConfirmSyncView")
    async def test_transaction_channel_sync_deletes_stale_when_requested(
        self,
        mock_confirm_view_cls,
        mixin,
        interaction,
        category,
    ):
        confirm_view = MagicMock()
        confirm_view.prompt = AsyncMock()
        confirm_view.wait = AsyncMock()
        confirm_view.result = True
        mock_confirm_view_cls.return_value = confirm_view

        active_channel = MagicMock(spec=discord.TextChannel)
        active_channel.name = "active-one-transactions"
        active_channel.mention = "#active-one-transactions"

        stale_channel = MagicMock(spec=discord.TextChannel)
        stale_channel.name = "old-transactions"
        stale_channel.delete = AsyncMock()

        category.text_channels = [active_channel, stale_channel]
        mixin.franchises = AsyncMock(return_value=[_make_franchise("Active One")])
        mixin.get_franchise_transaction_channel.side_effect = [active_channel]

        await command_callback(AdminSyncMixIn._validate_transaction_channels)(mixin, interaction, category, delete_stale=True)

        stale_channel.delete.assert_awaited_once()
        embed = interaction.edit_original_response.await_args.kwargs["embed"]
        deleted_field = next(field for field in embed.fields if field.name == "Deleted")
        assert deleted_field.value == "old-transactions"


async def _sync_nonplaying(guild, members, rows=(), *, franchises=None, effective_players=None, dryrun=False, confirmed=True):
    """Run `/admin sync nonplaying` over a server holding `members`, with `rows` as the effective league player read."""
    guild.members = members
    guild.get_member = MagicMock(side_effect={m.id: m for m in members}.get)
    mixin = object.__new__(_SyncOverTheFranchiseList)
    mixin.tiers = AsyncMock(return_value=TIERS)
    mixin._get_welcome_roles = AsyncMock(return_value=[])
    mixin.franchises = AsyncMock(return_value=[_ocean()] if franchises is None else franchises)
    mixin.paged_members = MagicMock()
    mixin.effective_players = MagicMock(return_value=effective_players or _rows(*rows, _another_playing_member()))
    interaction = sync_interaction(guild)

    with patch("rsc.admin.sync.ConfirmSyncView") as confirm:
        confirm.return_value.prompt = AsyncMock()
        confirm.return_value.wait = AsyncMock()
        confirm.return_value.result = confirmed
        await command_callback(AdminSyncMixIn._sync_nonplaying_cmd)(mixin, interaction, dryrun)
    return interaction, mixin, confirm


def _member(guild, discord_id, held=(), nick="someone"):
    member = sync_member(guild, held, nick)
    member.id = discord_id
    member.mention = f"<@{discord_id}>"
    return member


def _ocean(gm_id=7):
    return FranchiseList(name="The Ocean", prefix="OCE", gm=FranchiseGM(rsc_name="someone", discord_id=gm_id))


def _preview(interaction, confirm):
    if confirm.called:
        return confirm.return_value.prompt.await_args.kwargs["embed"]
    return interaction.edit_original_response.await_args.kwargs["embeds"][0]


class TestNonPlayingCandidates:
    """`/admin sync nonplaying` finds its members in the server, not in the API's member list.

    A member is synced when they hold a league role or a nickname prefix, or are a
    GM or AGM, and their effective row is missing or Dropped, Former or Banned.
    """

    @pytest.fixture
    def guild(self):
        return sync_guild()

    async def test_a_stale_agm_with_no_member_record_loses_the_agm_role(self, guild):
        stale = _member(guild, 111, held=[const.AGM_ROLE])

        interaction, _, _ = await _sync_nonplaying(guild, [stale])

        assert role_names(stale) == set()
        assert "**Changed** 1" in summary_card(interaction)

    async def test_a_member_with_only_a_prefix_loses_it(self, guild):
        prefixed = _member(guild, 111, nick="OCE | someone")

        await _sync_nonplaying(guild, [prefixed])

        assert prefixed.display_name == "someone"
        assert role_names(prefixed) == {const.FORMER_PLAYER_ROLE}

    @pytest.mark.parametrize("held", [[], [const.SPECTATOR_ROLE], [const.FORMER_PLAYER_ROLE]], ids=["no roles", "spectator", "former"])
    async def test_a_member_with_no_league_role_and_no_prefix_is_left_alone(self, guild, held):
        plain = _member(guild, 111, held=held)

        interaction, _, confirm = await _sync_nonplaying(guild, [plain])

        assert discord_requests(plain) == 0
        assert "**0** of 1" in _preview(interaction, confirm).description

    @pytest.mark.parametrize("status", [Status.DROPPED, Status.FORMER, Status.BANNED])
    async def test_a_member_whose_row_says_they_left_is_stripped(self, guild, status):
        left = _member(guild, 111, held=[const.LEAGUE_ROLE, OCEAN_ROLE, "Premier"], nick="OCE | someone")

        await _sync_nonplaying(guild, [left], [_league_player(111, status)])

        assert role_names(left) == {const.FORMER_PLAYER_ROLE}
        assert left.display_name == "someone"

    async def test_a_playing_member_is_left_alone(self, guild):
        rostered = _member(guild, 111, held=[const.LEAGUE_ROLE, const.AGM_ROLE, OCEAN_ROLE, "Premier"], nick="OCE | someone")

        await _sync_nonplaying(guild, [rostered], [_league_player(111, Status.ROSTERED)])

        assert discord_requests(rostered) == 0

    async def test_the_run_reads_no_member_list_from_the_api(self, guild):
        member = _member(guild, 111, held=[const.LEAGUE_ROLE])

        _, mixin, _ = await _sync_nonplaying(guild, [member])

        mixin.paged_members.assert_not_called()
        assert role_names(member) == set()

    async def test_the_preview_counts_the_members_and_lists_who_would_lose_a_prefix(self, guild):
        """Staff must see how many prefixes a run strips before confirming."""
        player = _member(guild, 1, held=[const.LEAGUE_ROLE], nick="ABC | alice")
        unprefixed = _member(guild, 2, held=[const.LEAGUE_ROLE], nick="bob")
        agm = _member(guild, MEMBER_ID, held=[const.AGM_ROLE, OCEAN_ROLE], nick="OCE | nickm")
        gm = _member(guild, 7, held=[const.GM_ROLE, OCEAN_ROLE], nick="OCE | someone")
        plain = _member(guild, 5, nick="dave")

        interaction, _, confirm = await _sync_nonplaying(guild, [player, unprefixed, agm, gm, plain], franchises=[agm_franchise()])

        preview = _preview(interaction, confirm)
        assert "**4** of 5" in preview.description
        (field,) = preview.fields
        assert field.name == "Losing a Prefix (1)"
        assert field.value == player.mention

    async def test_a_long_prefix_list_is_cut_to_fit_the_preview(self, guild):
        """Discord caps a field value at 1024 characters."""
        members = [_member(guild, i, nick=f"ABC | p{i}") for i in range(101, 126)]

        interaction, _, confirm = await _sync_nonplaying(guild, members, dryrun=True)

        (field,) = _preview(interaction, confirm).fields
        assert field.name == "Losing a Prefix (25)"
        assert "...and 5 more" in field.value
        assert len(field.value) <= 1024

    async def test_a_dry_run_counts_and_logs_a_member_with_league_roles_and_no_api_record(self, guild, caplog):
        member = _member(guild, 111, held=[const.LEAGUE_ROLE, DESERT_ROLE], nick="DES | someone")

        with caplog.at_level(logging.DEBUG, logger="rsc.admin.sync_job"):
            interaction, _, confirm = await _sync_nonplaying(guild, [member], dryrun=True)

        assert discord_requests(member) == 0
        confirm.assert_not_called()
        assert _preview(interaction, confirm).footer.text == "Dry run. Nothing was changed."
        (card,) = interaction.channel.posted
        assert "**Would change** 1" in view_text(card.views[-1])
        (logged,) = [record.getMessage() for record in caplog.records if "Dry run." in record.getMessage()]
        assert f"Member {member.id}. Adds {const.FORMER_PLAYER_ROLE}. Removes {const.LEAGUE_ROLE}, {DESERT_ROLE}." in logged

    async def test_declining_changes_nobody(self, guild):
        member = _member(guild, 111, held=[const.LEAGUE_ROLE], nick="OCE | someone")

        await _sync_nonplaying(guild, [member], confirmed=False)

        assert discord_requests(member) == 0

    async def test_an_api_failure_is_reported_and_changes_nobody(self, guild):
        member = _member(guild, 111, held=[const.LEAGUE_ROLE])

        async def failing():
            raise api_error(500, "Down")
            yield

        interaction, _, confirm = await _sync_nonplaying(guild, [member], effective_players=failing())

        assert discord_requests(member) == 0
        confirm.assert_not_called()
        assert "Down" in interaction.edit_original_response.await_args.kwargs["embed"].description

    async def test_an_empty_franchise_list_stops_before_anyone_is_changed(self, guild):
        member = _member(guild, 111, held=[const.AGM_ROLE])

        interaction, _, _ = await _sync_nonplaying(guild, [member], franchises=[])

        assert discord_requests(member) == 0
        assert "Refusing to build an AGM map" in interaction.edit_original_response.await_args.kwargs["embed"].description

    @pytest.mark.parametrize("rows", [[], [_league_player(222, Status.DROPPED)]], ids=["no rows", "only a row that left"])
    async def test_a_read_with_no_playing_members_stops_before_anyone_is_changed(self, guild, rows):
        member = _member(guild, 111, held=[const.AGM_ROLE])

        interaction, _, confirm = await _sync_nonplaying(guild, [member], effective_players=_rows(*rows))

        assert discord_requests(member) == 0
        confirm.assert_not_called()
        embed = interaction.edit_original_response.await_args.kwargs["embed"]
        assert embed.title == "Error"
        assert "No league players were read" in embed.description
        assert "Nobody was changed" in embed.description


class _SyncOverTheLeague(AdminSyncMixIn, FranchiseMixIn, LeagueMixIn):
    """Runs the real season rule too, so a test fakes only the seasons, rows and intents the API returns."""


_SyncOverTheLeague.__abstractmethods__ = frozenset()

S27 = Season.model_construct(id=11, number=27, end_date=datetime(2026, 11, 22, tzinfo=UTC))
S28 = Season.model_construct(id=12, number=28, end_date=datetime(2027, 4, 4, tzinfo=UTC))


class TestNonPlayingCandidatesAcrossSeasons:
    """A member whose only row is in the season that ended keeps it while sign-ups are open, unless they declared "not returning"."""

    @staticmethod
    async def _run(*, signups_open, not_returning=False):
        guild = sync_guild()
        pending = _member(guild, MEMBER_ID, held=[const.LEAGUE_ROLE, OCEAN_ROLE, "Premier"], nick="OCE | nickm")
        guild.members = [pending]
        guild.get_member = MagicMock(side_effect={MEMBER_ID: pending}.get)
        rows = [league_player(Status.ROSTERED, season=27), league_player(Status.FREE_AGENT, season=28, discord_id=999)]
        number_of = {S27.id: S27.number, S28.id: S28.number}
        declared = MemberIntent(player=MemberIntentData(rsc_name="nickm", discord_id=MEMBER_ID))
        closed = api_error(404, "Signups are closed.", code=ErrorCodeEnum.NO_SIGNUP_SEASON)

        mixin = object.__new__(_SyncOverTheLeague)
        mixin.tiers = AsyncMock(return_value=TIERS)
        mixin._get_welcome_roles = AsyncMock(return_value=[])
        mixin.franchises = AsyncMock(return_value=[_ocean()])
        mixin.current_season = AsyncMock(return_value=S28)
        mixin.next_signup_season = AsyncMock(return_value=S28) if signups_open else AsyncMock(side_effect=closed)
        mixin.seasons = AsyncMock(side_effect=lambda _guild, number=None: [s for s in (S27, S28) if s.number == number])
        intents = [IntentToPlay(season=28, missing=False, returning=False, player=declared)] if not_returning else []
        mixin.player_intents = AsyncMock(return_value=intents)
        mixin.paged_players = MagicMock(side_effect=lambda _guild, season=None: _rows(*(r for r in rows if r.season == number_of[season])))

        with patch("rsc.admin.sync.ConfirmSyncView") as confirm:
            confirm.return_value.prompt = AsyncMock()
            confirm.return_value.wait = AsyncMock()
            confirm.return_value.result = True
            await command_callback(AdminSyncMixIn._sync_nonplaying_cmd)(mixin, sync_interaction(guild), False)
        return pending

    async def test_a_member_who_has_not_declared_keeps_their_roles_while_sign_ups_are_open(self):
        pending = await self._run(signups_open=True)

        assert discord_requests(pending) == 0
        assert role_names(pending) == {const.LEAGUE_ROLE, OCEAN_ROLE, "Premier"}

    async def test_a_member_who_declared_not_returning_is_stripped(self):
        leaving = await self._run(signups_open=True, not_returning=True)

        assert role_names(leaving) == {const.FORMER_PLAYER_ROLE}
        assert leaving.display_name == "nickm"

    async def test_a_member_who_has_not_declared_is_stripped_once_sign_ups_close(self):
        pending = await self._run(signups_open=False)

        assert role_names(pending) == {const.FORMER_PLAYER_ROLE}
        assert pending.display_name == "nickm"


class TestNonPlayingSyncGeneralManager:
    @pytest.fixture
    def guild(self):
        return sync_guild()

    @staticmethod
    async def _run(guild, members, franchise, rows=(), *, dryrun=False):
        interaction, mixin, _ = await _sync_nonplaying(guild, members, rows, franchises=[franchise], dryrun=dryrun)
        return interaction, mixin

    @pytest.mark.parametrize(
        "rows",
        [[], *([_league_player(MEMBER_ID, status)] for status in (Status.DROPPED, Status.FORMER, Status.BANNED))],
        ids=["no row", "dropped", "former", "banned"],
    )
    async def test_a_general_manager_who_is_not_playing_keeps_the_franchise_role_and_prefix(self, guild, rows):
        gm = sync_member(guild, held=[const.LEAGUE_ROLE, const.GM_ROLE, OCEAN_ROLE], nick="OCE | someone")

        await self._run(guild, [gm], _ocean(gm.id), rows)

        assert role_names(gm) == {const.LEAGUE_ROLE, const.GM_ROLE, OCEAN_ROLE}
        assert gm.display_name == "OCE | someone"

    async def test_a_general_manager_who_lost_the_franchise_role_and_prefix_gets_them_back(self, guild):
        gm = sync_member(guild, held=[const.GM_ROLE, const.FORMER_PLAYER_ROLE], nick="someone")

        await self._run(guild, [gm], _ocean(gm.id))

        assert role_names(gm) == {const.LEAGUE_ROLE, const.GM_ROLE, OCEAN_ROLE}
        assert gm.display_name == "OCE | someone"

    async def test_a_franchise_without_its_role_is_reported_and_the_run_goes_on(self, guild):
        gm = sync_member(guild, held=[const.LEAGUE_ROLE, const.GM_ROLE, OCEAN_ROLE], nick="OCE | someone")
        other = _member(guild, MEMBER_ID + 1, held=[const.LEAGUE_ROLE, DESERT_ROLE], nick="DES | other")
        tundra = FranchiseList(name="The Tundra", prefix="TUN", gm=FranchiseGM(rsc_name="someone", discord_id=gm.id))

        interaction, _ = await self._run(guild, [gm, other], tundra)

        assert role_names(gm) == {const.LEAGUE_ROLE, const.GM_ROLE, OCEAN_ROLE}
        assert gm.display_name == "OCE | someone"
        assert role_names(other) == {const.FORMER_PLAYER_ROLE}
        assert other.display_name == "other"
        card = summary_card(interaction)
        assert "### Failures (1)" in card
        assert f"{gm.mention} [RSC 3v3] Expected franchise role does not exist: The Tundra (someone)" in card

    async def test_a_dry_run_counts_a_general_manager_and_writes_nothing(self, guild):
        gm = sync_member(guild, held=[const.GM_ROLE, const.FORMER_PLAYER_ROLE], nick="someone")

        interaction, _ = await self._run(guild, [gm], _ocean(gm.id), dryrun=True)

        assert discord_requests(gm) == 0
        preview = interaction.edit_original_response.await_args.kwargs["embeds"][0]
        assert preview.footer.text == "Dry run. Nothing was changed."
        assert "**1** of 1" in preview.description

    async def test_the_preview_does_not_list_a_general_manager_as_losing_a_prefix(self, guild):
        """A non-playing GM is synced as a GM, which sets the franchise prefix."""
        gm = sync_member(guild, held=[const.LEAGUE_ROLE, const.GM_ROLE, OCEAN_ROLE], nick="OCE | someone")

        interaction, _ = await self._run(guild, [gm], _ocean(gm.id), dryrun=True)

        preview = interaction.edit_original_response.await_args.kwargs["embeds"][0]
        assert not [f for f in preview.fields if f.name.startswith("Losing a Prefix")]

    async def test_a_general_manager_who_is_playing_is_not_touched(self, guild):
        gm = sync_member(guild, held=[const.LEAGUE_ROLE, const.GM_ROLE, OCEAN_ROLE, "Premier"], nick="OCE | someone")

        await self._run(guild, [gm], _ocean(gm.id), [_league_player(MEMBER_ID, Status.ROSTERED)])

        assert discord_requests(gm) == 0

    async def test_an_assistant_gm_who_is_not_playing_keeps_the_franchise_role_and_prefix(self, guild):
        agm = sync_member(guild, held=[const.LEAGUE_ROLE, const.AGM_ROLE, OCEAN_ROLE, "Premier"], nick="OCE | nickm")

        await self._run(guild, [agm], agm_franchise())

        assert role_names(agm) == {const.LEAGUE_ROLE, const.AGM_ROLE, OCEAN_ROLE}
        assert agm.display_name == "OCE | nickm"

    async def test_a_member_who_is_not_playing_and_holds_no_franchise_post_is_stripped(self, guild):
        member = sync_member(guild, held=[const.LEAGUE_ROLE, OCEAN_ROLE, "Premier"], nick="OCE | nickm")

        await self._run(guild, [member], _ocean(gm_id=7))

        assert role_names(member) == {const.FORMER_PLAYER_ROLE}
        assert member.display_name == "nickm"

    async def test_the_run_reads_the_franchise_list_once(self, guild):
        gm = sync_member(guild, held=[const.LEAGUE_ROLE, const.GM_ROLE, OCEAN_ROLE], nick="OCE | someone")
        other = _member(guild, MEMBER_ID + 1, held=[const.LEAGUE_ROLE, DESERT_ROLE], nick="DES | other")

        _, mixin = await self._run(guild, [gm, other], _ocean(gm.id))

        assert mixin.franchises.await_count == 1


class TestConfirmSyncViewPrompt:
    """A command that deferred to build a preview can only edit its original response."""

    @staticmethod
    def _interaction(*, deferred):
        interaction = MagicMock(spec=discord.Interaction)
        interaction.response = MagicMock()
        interaction.response.is_done = MagicMock(return_value=deferred)
        interaction.response.send_message = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        return interaction

    async def test_deferred_command_gets_the_preview_above_the_prompt(self):
        interaction = self._interaction(deferred=True)
        preview = discord.Embed(title="Preview")

        await ConfirmSyncView(interaction).prompt(embed=preview)

        interaction.response.send_message.assert_not_awaited()
        embeds = interaction.edit_original_response.await_args.kwargs["embeds"]
        assert [e.title for e in embeds] == ["Preview", "API Sync"]

    async def test_fresh_command_answers_with_the_prompt(self):
        interaction = self._interaction(deferred=False)

        await ConfirmSyncView(interaction).prompt()

        interaction.edit_original_response.assert_not_awaited()
        embeds = interaction.response.send_message.await_args.kwargs["embeds"]
        assert [e.title for e in embeds] == ["API Sync"]


class TestPlayerSyncNicknameTooLong:
    """`/admin sync players` walks the whole league in one command.

    A member whose RSC name plus franchise prefix will not fit in a discord
    nickname is a data problem, not a bug, and it turns up mid-run. Their roles
    are applied before the rename is attempted, so the run has to report the
    member and keep going rather than lose the rest of the league to it.
    """

    @pytest.fixture
    def interaction(self, mock_guild):
        return sync_interaction(mock_guild)

    @staticmethod
    def _member(discord_id, name):
        m = MagicMock(spec=discord.Member)
        m.id = discord_id
        m.display_name = name
        m.mention = f"<@{discord_id}>"
        return m

    @pytest.fixture
    def members(self, mock_guild):
        by_id = {
            111: self._member(111, "cosmo6430"),
            222: self._member(222, "someone"),
        }
        mock_guild.get_member = MagicMock(side_effect=by_id.get)
        return by_id

    @pytest.fixture
    def mixin(self, members):
        rows = _rows(
            _league_player(111, Status.ROSTERED, "cosmo6430 - INACTIVE USER - TRANSFER"),
            _league_player(222, Status.ROSTERED),
        )
        mixin = _create_mixin()
        mixin.tiers = AsyncMock(return_value=[])
        mixin.franchise_staff = AsyncMock(return_value=FranchiseStaff(gms={}, agms={}))
        mixin.effective_players = MagicMock(return_value=rows)
        return mixin

    async def _run(self, mixin, interaction, sync_mock):
        with (
            patch("rsc.admin.sync.ConfirmSyncView") as view_cls,
            patch("rsc.admin.sync.update_league_player_discord", sync_mock),
        ):
            view = MagicMock()
            view.prompt = AsyncMock()
            view.wait = AsyncMock()
            view.result = True
            view_cls.return_value = view

            await command_callback(AdminSyncMixIn._sync_players_cmd)(mixin, interaction, False)

    async def test_reports_the_member_and_finishes_the_run(self, mixin, interaction, members):
        too_long = DiscordNameTooLong(member_id=111, nickname="COS | cosmo6430 - INACTIVE USER - TRANSFER")
        sync_mock = AsyncMock(side_effect=[too_long, None])

        await self._run(mixin, interaction, sync_mock)

        # The second player still synced.
        assert sync_mock.await_count == 2
        assert sync_mock.await_args_list[1].kwargs["player"] is members[222]

        card = summary_card(interaction)
        assert card.startswith("## League Player Sync\nFinished. Checked 2 of 2 members.")
        assert f"{members[111].mention} Nickname too long, 42 characters where Discord allows 32." in card

    async def test_a_playing_row_with_no_member_in_the_server_is_listed_in_a_file_with_the_discord_id(self, mixin, interaction):
        mixin.effective_players = MagicMock(
            return_value=_rows(
                _league_player(111, Status.ROSTERED),
                _league_player(333, Status.FREE_AGENT, "Gone Player"),
                _league_player(444, Status.DROPPED, "Dropped Player"),
            )
        )

        await self._run(mixin, interaction, AsyncMock())

        card, listing = interaction.channel.posted
        assert "**Not in this server** 1" in view_text(card.views[-1])
        (attached,) = listing.files
        assert attached.fp.read().decode("utf-8").splitlines()[2:] == [
            "Discord ID  Status      Name",
            "333         Free Agent  Gone Player",
        ]


class TestMemberSyncAcrossSeasons:
    @pytest.fixture
    def interaction(self, mock_guild):
        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = mock_guild
        interaction.response = MagicMock()
        interaction.response.defer = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()
        return interaction

    async def _run(self, interaction, mock_member, effective_row):
        mixin = _create_mixin()
        mixin.tiers = AsyncMock(return_value=[])
        mixin._get_welcome_roles = AsyncMock(return_value=[])
        mixin.franchise_staff = AsyncMock(return_value=FranchiseStaff(gms={}, agms={}))
        mixin.effective_player = AsyncMock(return_value=effective_row)

        with (
            patch("rsc.admin.sync.update_league_player_discord", AsyncMock()) as sync,
            patch("rsc.admin.sync.update_nonplaying_discord", AsyncMock()) as strip,
        ):
            await command_callback(AdminSyncMixIn._sync_member_cmd)(mixin, interaction, mock_member)
        return sync, strip

    async def test_syncs_from_the_older_season_row_when_the_default_season_has_none(self, interaction, mock_member):
        row = _league_player(mock_member.id, Status.ROSTERED)

        sync, strip = await self._run(interaction, mock_member, row)

        sync.assert_awaited_once()
        assert sync.await_args is not None
        assert sync.await_args.kwargs["league_player"] is row
        strip.assert_not_awaited()
        card = view_text(interaction.followup.send.await_args.kwargs["view"])
        assert card.startswith(f"## Member Sync\nFinished. Synced {mock_member.mention}.")

    async def test_a_member_with_no_row_becomes_non_playing(self, interaction, mock_member):
        sync, strip = await self._run(interaction, mock_member, None)

        sync.assert_not_awaited()
        strip.assert_awaited_once()

    @pytest.mark.parametrize("status", [Status.DROPPED, Status.FORMER, Status.BANNED])
    async def test_a_general_manager_whose_row_says_they_left_keeps_the_franchise_role_and_prefix(self, status):
        guild = sync_guild()
        gm = sync_member(guild, held=[const.LEAGUE_ROLE, const.GM_ROLE, OCEAN_ROLE, "Premier"], nick="OCE | someone")
        mixin = object.__new__(_SyncOverTheFranchiseList)
        mixin.tiers = AsyncMock(return_value=TIERS)
        mixin._get_welcome_roles = AsyncMock(return_value=[])
        mixin.franchises = AsyncMock(return_value=[_ocean(gm.id)])
        mixin.effective_player = AsyncMock(return_value=league_player(status))

        await command_callback(AdminSyncMixIn._sync_member_cmd)(mixin, sync_interaction(guild), gm)

        assert role_names(gm) == {const.LEAGUE_ROLE, const.GM_ROLE, OCEAN_ROLE}
        assert gm.display_name == "OCE | someone"


class TestPlayerSyncLeavesRowsThatLeft:
    @pytest.mark.parametrize("status", [Status.DROPPED, Status.FORMER, Status.BANNED])
    async def test_a_member_whose_row_says_they_left_is_left_to_the_non_playing_sync(self, status):
        guild = sync_guild()
        left = sync_member(guild, held=[const.LEAGUE_ROLE, OCEAN_ROLE, "Premier"], nick="OCE | nickm")
        guild.get_member = MagicMock(return_value=left)
        mixin = _create_mixin(
            tiers=AsyncMock(return_value=TIERS),
            franchise_staff=AsyncMock(return_value=FranchiseStaff(gms={}, agms={})),
            effective_players=MagicMock(return_value=_rows(league_player(status))),
        )
        interaction = sync_interaction(guild)

        with patch("rsc.admin.sync.ConfirmSyncView") as confirm:
            confirm.return_value.prompt = AsyncMock()
            confirm.return_value.wait = AsyncMock()
            confirm.return_value.result = True
            await command_callback(AdminSyncMixIn._sync_players_cmd)(mixin, interaction, False)

        assert discord_requests(left) == 0
        assert "Checked 0 of 0 members" in summary_card(interaction)


class TestNightlySyncIsolatesMembers:
    async def test_a_refused_role_write_does_not_end_the_run(self, mock_guild, caplog):
        refused = MagicMock(spec=discord.Member)
        refused.id = 111
        refused.display_name = "above the bot"
        other = MagicMock(spec=discord.Member)
        other.id = 222
        other.display_name = "someone"
        mock_guild.get_member = MagicMock(side_effect={111: refused, 222: other}.get)

        rows = [_league_player(111, Status.ROSTERED), _league_player(222, Status.ROSTERED)]
        mixin = _create_mixin()
        mixin.bot = MagicMock()
        mixin.bot.guilds = [mock_guild]
        mixin.tiers = AsyncMock(return_value=[])
        mixin.franchise_staff = AsyncMock(return_value=FranchiseStaff(gms={}, agms={}))
        mixin.store = _never_grants()
        mixin._get_welcome_roles = AsyncMock(return_value=[])
        mixin.effective_players = MagicMock(return_value=_rows(*rows))

        forbidden = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Permissions")
        sync = AsyncMock(side_effect=[forbidden, None])

        with patch("rsc.admin.sync.update_league_player_discord", sync), caplog.at_level("INFO", logger="rsc"):
            await AdminSyncMixIn.sync_discord_roles.coro(mixin)

        assert sync.await_count == 2
        assert sync.await_args_list[1].kwargs["player"] is other

        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "above the bot" in warnings[0]
        assert "111" in warnings[0]
        assert len([r for r in caplog.records if "Sync summary. kind=nightly" in r.getMessage()]) == 1


class TestNightlyNonPlayingPass:
    @pytest.fixture
    def guild(self):
        return sync_guild()

    @staticmethod
    async def _nightly(guild, members, rows, caplog):
        guild.members = members
        guild.get_member = MagicMock(side_effect={m.id: m for m in members}.get)
        mixin = _create_mixin(
            bot=MagicMock(guilds=[guild]),
            tiers=AsyncMock(return_value=TIERS),
            franchise_staff=AsyncMock(return_value=FranchiseStaff(gms={}, agms={})),
            store=_never_grants(),
            _get_welcome_roles=AsyncMock(return_value=[]),
            effective_players=MagicMock(return_value=_rows(*rows)),
            paged_members=MagicMock(),
        )
        with caplog.at_level("INFO", logger="rsc.transactions.writer"):
            await AdminSyncMixIn.sync_discord_roles.coro(mixin)
        return mixin, [r.getMessage() for r in caplog.records if "Sync summary." in r.getMessage()]

    async def test_the_non_playing_pass_runs_after_the_player_sync_on_the_same_read(self, guild, caplog):
        playing = _member(guild, MEMBER_ID, held=[const.LEAGUE_ROLE, const.FREE_AGENT_ROLE, "Premier", "PremierFA"], nick="FA | nickm")
        dropped = _member(guild, 111, held=[const.LEAGUE_ROLE, OCEAN_ROLE, "Premier"], nick="OCE | someone")
        no_row = _member(guild, 222, held=[const.LEAGUE_ROLE, DESERT_ROLE], nick="DES | other")
        rows = [league_player(Status.FREE_AGENT), _league_player(111, Status.DROPPED)]

        mixin, lines = await self._nightly(guild, [playing, dropped, no_row], rows, caplog)

        nightly, nonplaying = lines
        assert "kind=nightly visited=1 changed=0 " in nightly
        assert "kind=nonplaying visited=2 changed=2 requests={'edit': 2} " in nonplaying
        for stripped in (dropped, no_row):
            assert role_names(stripped) == {const.FORMER_PLAYER_ROLE}
        assert mixin.effective_players.call_count == 1
        assert mixin.tiers.await_count == 1
        assert mixin.franchise_staff.await_count == 1
        mixin.paged_members.assert_not_called()

    @pytest.mark.parametrize(
        ("status", "held"),
        [
            (Status.ROSTERED, [const.LEAGUE_ROLE, OCEAN_ROLE, "Premier"]),
            (Status.IR, [const.LEAGUE_ROLE, const.IR_ROLE, OCEAN_ROLE, "Premier"]),
            (Status.FREE_AGENT, [const.LEAGUE_ROLE, const.FREE_AGENT_ROLE, "Premier", "PremierFA"]),
            (Status.PERM_FA, [const.LEAGUE_ROLE, const.PERM_FA_ROLE, "Premier", "PremierFA"]),
            (Status.DRAFT_ELIGIBLE, [const.LEAGUE_ROLE, const.DRAFT_ELIGIBLE, "Premier"]),
            (Status.PERMFA_W, [const.LEAGUE_ROLE, const.PERM_FA_WAITING_ROLE]),
        ],
    )
    async def test_a_playing_member_loses_an_agm_role_the_api_does_not_list(self, guild, caplog, status, held):
        """The non-playing sync used to sweep this role. A playing member is the player sync's now."""
        playing = _member(guild, MEMBER_ID, held=[*held, const.AGM_ROLE], nick="OCE | nickm")

        await self._nightly(guild, [playing], [league_player(status)], caplog)

        assert role_names(playing) == set(held)

    async def test_a_read_with_no_playing_members_changes_nobody(self, guild, caplog):
        member = _member(guild, 111, held=[const.LEAGUE_ROLE, OCEAN_ROLE], nick="OCE | someone")

        _, lines = await self._nightly(guild, [member], [_league_player(222, Status.DROPPED)], caplog)

        assert discord_requests(member) == 0
        assert "kind=nonplaying visited=0 changed=0 " in lines[1]


class TestSyncSummaryLine:
    COMMANDS: ClassVar = {
        "players": AdminSyncMixIn._sync_players_cmd,
        "nonplaying": AdminSyncMixIn._sync_nonplaying_cmd,
        "freeagent": AdminSyncMixIn._sync_freeagent_cmd,
        "drafteligible": AdminSyncMixIn._sync_drafteligible_cmd,
    }

    @pytest.fixture
    def guild(self):
        guild = sync_guild()
        next(r for r in guild.roles if r.name == const.AGM_ROLE).members = []
        return guild

    @pytest.fixture
    def member(self, guild):
        return sync_member(guild, held=[const.LEAGUE_ROLE, const.FREE_AGENT_ROLE], nick="FA | nickm")

    @staticmethod
    def _mixin(kind, member):
        row = league_player({"drafteligible": Status.DRAFT_ELIGIBLE, "freeagent": Status.FREE_AGENT}.get(kind, Status.ROSTERED))

        async def players_with(_guild, status):
            if status == row.status:
                yield row

        return _create_mixin(
            bot=MagicMock(guilds=[member.guild]),
            tiers=AsyncMock(return_value=TIERS),
            agm_franchise_map=AsyncMock(return_value={}),
            franchise_staff=AsyncMock(return_value=FranchiseStaff(gms={}, agms={})),
            store=_never_grants(),
            _get_welcome_roles=AsyncMock(return_value=[]),
            effective_player=AsyncMock(return_value=row),
            effective_players=MagicMock(return_value=_rows(_another_playing_member() if kind == "nonplaying" else row)),
            paged_players=players_with,
        )

    async def _sync(self, kind, member, mixin=None, *, dryrun=False, staff_wait=None):
        guild = member.guild
        guild.members = [member]
        guild.get_member = MagicMock(side_effect={member.id: member}.get)
        mixin = mixin or self._mixin(kind, member)
        interaction = sync_interaction(guild)

        with patch("rsc.admin.sync.ConfirmSyncView") as confirm:
            confirm.return_value.prompt = AsyncMock()
            confirm.return_value.wait = staff_wait or AsyncMock()
            confirm.return_value.result = True
            if kind == "nightly":
                await AdminSyncMixIn.sync_discord_roles.coro(mixin)
            elif kind == "member":
                await command_callback(AdminSyncMixIn._sync_member_cmd)(mixin, interaction, member)
            else:
                await command_callback(self.COMMANDS[kind])(mixin, interaction, dryrun)

    @staticmethod
    def _summaries(caplog, kind):
        return [r.getMessage() for r in caplog.records if f"Sync summary. kind={kind} " in r.getMessage()]

    @staticmethod
    def _requests(line):
        found = re.search(r"requests=(\{.*?\})", line)
        assert found is not None
        return sum(ast.literal_eval(found.group(1)).values())

    @pytest.mark.parametrize("kind", ["nightly", "players", "nonplaying", "member", "freeagent", "drafteligible"])
    async def test_each_sync_logs_one_line_with_what_it_sent(self, kind, member, caplog):
        with caplog.at_level("INFO", logger="rsc.transactions.writer"):
            await self._sync(kind, member)

        (line,) = self._summaries(caplog, kind)
        assert f"Sync summary. kind={kind} visited=1 changed=1 " in line
        assert "failed=0" in line
        assert discord_requests(member) > 0
        assert self._requests(line) == discord_requests(member)

    async def test_a_dry_run_visits_members_and_sends_nothing(self, member, caplog):
        with caplog.at_level("INFO", logger="rsc.transactions.writer"):
            await self._sync("players", member, dryrun=True)

        (line,) = self._summaries(caplog, "players")
        assert "kind=players visited=1 changed=0 requests={} failed=0" in line

    async def test_a_refused_member_is_counted_as_failed(self, member, caplog):
        member.edit.side_effect = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Permissions")

        with caplog.at_level("INFO", logger="rsc.transactions.writer"):
            await self._sync("nightly", member)

        (line,) = self._summaries(caplog, "nightly")
        assert "kind=nightly visited=1 changed=1" in line
        assert "failed=1" in line

    async def test_the_line_is_logged_when_the_command_raises(self, member, caplog):
        async def rows_then_a_dropped_connection(_guild):
            yield league_player(Status.ROSTERED)
            raise ConnectionResetError

        mixin = self._mixin("players", member)
        mixin.effective_players = rows_then_a_dropped_connection

        with caplog.at_level("INFO", logger="rsc.transactions.writer"), pytest.raises(ConnectionResetError):
            await self._sync("players", member, mixin)

        (line,) = self._summaries(caplog, "players")
        assert "kind=players visited=0 changed=0" in line

    async def test_api_reads_are_timed_and_the_wait_for_staff_is_not(self, member, caplog, monkeypatch):
        now = 0.0
        monkeypatch.setattr(writer.time, "perf_counter", lambda: now)

        def takes(seconds, result=None):
            async def read(*_args, **_kwargs):
                nonlocal now
                now += seconds
                return result

            return read

        async def rows(_guild):
            await takes(2.0)()
            yield league_player(Status.ROSTERED)

        mixin = self._mixin("players", member)
        mixin.tiers = takes(1.0, TIERS)
        mixin.franchise_staff = takes(0.5, FranchiseStaff(gms={}, agms={}))
        mixin.effective_players = rows

        with caplog.at_level("INFO", logger="rsc.transactions.writer"):
            await self._sync("players", member, mixin, staff_wait=takes(60.0))

        (line,) = self._summaries(caplog, "players")
        assert line.endswith("api_s=3.500 discord_s=0.000 elapsed_s=3.500")

    @pytest.mark.parametrize(
        ("command", "options"),
        [
            (AdminSyncMixIn._sync_players_cmd, ["dryrun"]),
            (AdminSyncMixIn._sync_nonplaying_cmd, ["dryrun"]),
            (AdminSyncMixIn._sync_freeagent_cmd, ["dryrun"]),
            (AdminSyncMixIn._sync_drafteligible_cmd, ["dryrun"]),
            (AdminSyncMixIn._sync_member_cmd, ["member"]),
        ],
    )
    def test_the_commands_keep_their_options(self, command, options):
        assert [p.name for p in command.parameters] == options


class TestSyncCommandsRunAsOneJob:
    @pytest.fixture
    def member(self):
        guild = sync_guild()
        return sync_member(guild, held=[const.LEAGUE_ROLE, const.DRAFT_ELIGIBLE], nick="DE | nickm")

    @staticmethod
    def _mixin():
        row = league_player(Status.FREE_AGENT)

        async def players_with(_guild, status):
            if status == row.status:
                yield row

        return _create_mixin(tiers=AsyncMock(return_value=TIERS), agm_franchise_map=AsyncMock(return_value={}), paged_players=players_with)

    @staticmethod
    async def _freeagent(mixin, interaction):
        with patch("rsc.admin.sync.ConfirmSyncView") as confirm:
            confirm.return_value.prompt = AsyncMock()
            confirm.return_value.wait = AsyncMock()
            confirm.return_value.result = True
            await command_callback(AdminSyncMixIn._sync_freeagent_cmd)(mixin, interaction, False)
        return confirm

    async def test_a_second_run_is_refused_and_names_who_started_the_first(self, member, caplog):
        member.guild.get_member = MagicMock(return_value=member)
        interaction = sync_interaction(member.guild)
        interaction.response.is_done.return_value = False

        with (
            hold_guild(member.guild.id, SyncHolder(SyncKind.PLAYERS, "<@7>")),
            caplog.at_level("INFO", logger="rsc.transactions.writer"),
        ):
            confirm = await self._freeagent(self._mixin(), interaction)

        embed = interaction.response.send_message.await_args.kwargs["embed"]
        assert embed.title == "Sync Already Running"
        assert "league player sync started by <@7>" in embed.description
        confirm.assert_not_called()
        assert discord_requests(member) == 0
        assert not [r for r in caplog.records if "Sync summary." in r.getMessage()]

    async def test_the_run_finishes_and_posts_its_card_after_the_interaction_token_expires(self, member):
        member.guild.get_member = MagicMock(return_value=member)
        interaction = sync_interaction(member.guild)
        expired = discord.NotFound(MagicMock(status=404, reason="Not Found"), {"code": 10015, "message": "Unknown Webhook"})
        post_progress = interaction.channel.send.side_effect

        async def post_then_expire(**kwargs):
            message = await post_progress(**kwargs)
            interaction.edit_original_response.side_effect = expired
            interaction.followup.send.side_effect = expired
            return message

        interaction.channel.send.side_effect = post_then_expire

        await self._freeagent(self._mixin(), interaction)

        assert role_names(member) == {const.LEAGUE_ROLE, const.FREE_AGENT_ROLE, "Premier", "PremierFA"}
        assert summary_card(interaction).startswith("## Free Agent Sync\nFinished. Checked 1 of 1 members.")


class TestNightlySyncDevLeagueRole:
    """The nightly sync gives the Dev League role once in a member's career, and records it only when it gives it.

    AUDIT H-7. The grant used to go unrecorded, so a member who removed the role got it back every night.
    """

    @pytest.fixture
    def guild(self):
        guild = sync_guild()
        guild.roles.append(sync_role(const.DEV_LEAGUE_ROLE, 0))
        return guild

    @staticmethod
    async def _nightly(store, member, status):
        guild = member.guild
        guild.members = [member]
        guild.get_member = MagicMock(side_effect={member.id: member}.get)
        mixin = _create_mixin(
            store=store,
            bot=MagicMock(guilds=[guild]),
            tiers=AsyncMock(return_value=TIERS),
            franchise_staff=AsyncMock(return_value=FranchiseStaff(gms={}, agms={})),
            _get_welcome_roles=AsyncMock(return_value=[]),
            effective_players=MagicMock(return_value=_rows(league_player(status))),
        )
        await AdminSyncMixIn.sync_discord_roles.coro(mixin)

    async def test_a_rostered_member_is_not_recorded_and_gets_the_role_as_a_free_agent_later(self, store, guild):
        member = sync_member(guild, held=[const.LEAGUE_ROLE, OCEAN_ROLE, "Premier"], nick="OCE | nickm")

        await self._nightly(store, member, Status.ROSTERED)

        assert const.DEV_LEAGUE_ROLE not in role_names(member)
        assert not await store.devleague_roles.contains(guild.id, member.id)

        await self._nightly(store, member, Status.FREE_AGENT)

        assert const.DEV_LEAGUE_ROLE in role_names(member)

    async def test_grants_once_and_never_again(self, store, guild):
        member = sync_member(guild)

        await self._nightly(store, member, Status.FREE_AGENT)
        assert const.DEV_LEAGUE_ROLE in role_names(member)

        member.roles = [role for role in member.roles if role.name != const.DEV_LEAGUE_ROLE]
        await self._nightly(store, member, Status.FREE_AGENT)

        assert const.DEV_LEAGUE_ROLE not in role_names(member)

    async def test_never_grants_to_a_member_who_opted_out(self, store, guild):
        member = sync_member(guild)
        await store.devleague_roles.mark(guild.id, member.id)

        await self._nightly(store, member, Status.FREE_AGENT)

        assert const.DEV_LEAGUE_ROLE not in role_names(member)
