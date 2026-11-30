import ast
import re
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from rscapi.models.franchise_gm import FranchiseGM
from rscapi.models.franchise_list import FranchiseList

from rsc import const
from rsc.admin.sync import AdminSyncMixIn
from rsc.admin.sync_job import SyncHolder, hold_guild
from rsc.admin.views import ConfirmSyncView
from rsc.enums import Status
from rsc.exceptions import DiscordNameTooLong, RscException
from rsc.franchises.franchises import FranchiseMixIn, FranchiseStaff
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


class TestNonPlayingSyncAgmSweep:
    """`/admin sync nonplaying` reconciles AGM state against the API.

    The per-member loop can only reach members the API returns. The reverse
    sweep is what catches someone still holding the Assistant GM role who has no
    member record at all -- the role is the one piece of AGM state that nothing
    else would ever take back.
    """

    @pytest.fixture
    def interaction(self, mock_guild):
        return sync_interaction(mock_guild)

    @staticmethod
    def _member(discord_id, name="someone", held=()):
        m = MagicMock(spec=discord.Member)
        m.id = discord_id
        m.display_name = name
        m.mention = f"<@{discord_id}>"
        m.roles = list(held)
        m.guild.get_member.return_value = None
        m.edit = AsyncMock()
        return m

    @pytest.fixture
    def agm_role(self):
        role = MagicMock(spec=discord.Role)
        role.name = "Assistant GM"
        role.members = []
        return role

    @pytest.fixture
    def mixin(self, agm_franchise_map):
        mixin = _create_mixin()
        mixin.tiers = AsyncMock(return_value=[])
        mixin._get_welcome_roles = AsyncMock(return_value=[])
        mixin.franchise_staff = AsyncMock(return_value=FranchiseStaff(gms={}, agms=agm_franchise_map))
        mixin.paged_members = MagicMock(return_value=_rows())
        mixin.effective_players = MagicMock(return_value=_rows(_another_playing_member()))
        return mixin

    @pytest.fixture
    def agm_franchise_map(self):
        return {}

    async def _run(self, mixin, interaction, agm_role, dryrun=False, confirmed=True):
        with (
            patch("rsc.admin.sync.ConfirmSyncView") as view_cls,
            patch("rsc.admin.sync.utils.get_agm_role", AsyncMock(return_value=agm_role)),
        ):
            view = MagicMock()
            view.prompt = AsyncMock()
            view.wait = AsyncMock()
            view.result = confirmed
            view_cls.return_value = view
            self.view_cls = view_cls
            self.view = view

            await command_callback(AdminSyncMixIn._sync_nonplaying_cmd)(mixin, interaction, dryrun)
        if not interaction.edit_original_response.await_args:
            return None
        return interaction.edit_original_response.await_args.kwargs.get("embed")

    def _api_members(self, mixin, interaction, members):
        """`paged_members` yields one API member per discord member, none of them playing."""

        async def _yield():
            for m in members:
                api_member = MagicMock()
                api_member.discord_id = m.id
                yield api_member

        by_id = {m.id: m for m in members}
        mixin.paged_members = MagicMock(return_value=_yield())
        interaction.guild.get_member = MagicMock(side_effect=by_id.get)

    async def test_preview_lists_who_would_lose_a_prefix(self, mixin, interaction, agm_role):
        """Staff must see how many prefixes a run strips before confirming."""
        player = self._member(1, "ABC | alice")
        unprefixed = self._member(2, "bob")
        agm = self._member(3, "XYZ | carol")
        self._api_members(mixin, interaction, [player, unprefixed, agm])
        mixin.franchise_staff = AsyncMock(return_value=FranchiseStaff(gms={}, agms={3: MagicMock()}))

        with patch("rsc.admin.sync.update_nonplaying_discord", AsyncMock()):
            await self._run(mixin, interaction, agm_role)

        preview = self.view.prompt.await_args.kwargs["embed"]
        field = next(f for f in preview.fields if f.name.startswith("Losing a Prefix"))
        assert field.name == "Losing a Prefix (1)"
        assert player.mention in field.value
        assert agm.mention not in field.value
        assert "**3** of 3" in preview.description

    async def test_dryrun_changes_nobody_and_skips_the_prompt(self, mixin, interaction, agm_role):
        player = self._member(1, "ABC | alice")
        self._api_members(mixin, interaction, [player])

        await self._run(mixin, interaction, agm_role, dryrun=True)

        player.edit.assert_not_awaited()
        self.view_cls.assert_not_called()
        preview = interaction.edit_original_response.await_args.kwargs["embeds"][0]
        assert preview.footer.text == "Dry run. Nothing was changed."
        assert "Losing a Prefix (1)" in [f.name for f in preview.fields]

    async def test_declining_changes_nobody(self, mixin, interaction, agm_role):
        player = self._member(1, "ABC | alice")
        stale = self._member(111)
        agm_role.members = [stale]
        self._api_members(mixin, interaction, [player])

        with patch("rsc.admin.sync.update_nonplaying_discord", AsyncMock()) as sync:
            await self._run(mixin, interaction, agm_role, confirmed=False)

        sync.assert_not_awaited()
        stale.edit.assert_not_awaited()

    async def test_api_failure_while_planning_is_reported(self, mixin, interaction, agm_role):
        """The command has deferred, so an unhandled error would leave it thinking forever."""
        mixin.paged_members = MagicMock(side_effect=RscException("API down"))

        with patch("rsc.admin.sync.update_nonplaying_discord", AsyncMock()) as sync:
            await self._run(mixin, interaction, agm_role)

        sync.assert_not_awaited()
        self.view_cls.assert_not_called()
        interaction.edit_original_response.assert_awaited_once()

    async def test_strips_the_role_from_a_member_the_api_does_not_list(self, mixin, interaction, agm_role):
        other_role = MagicMock(spec=discord.Role)
        stale = self._member(111, held=[other_role, agm_role])
        agm_role.members = [stale]

        await self._run(mixin, interaction, agm_role)

        stale.edit.assert_awaited_once_with(roles=[other_role], reason="API has no AGM record for this member")
        assert "**Changed** 1" in summary_card(interaction)

    async def test_leaves_a_real_agm_alone(self, mixin, interaction, agm_role):
        real = self._member(111, held=[agm_role])
        agm_role.members = [real]
        mixin.franchise_staff = AsyncMock(return_value=FranchiseStaff(gms={}, agms={111: MagicMock()}))

        await self._run(mixin, interaction, agm_role)

        real.edit.assert_not_awaited()
        assert "**Changed** 0" in summary_card(interaction)

    async def test_dryrun_reports_without_removing(self, mixin, interaction, agm_role):
        """This is the first sync that can remove the role at scale, so the
        rehearsal has to show exactly what a live run would do."""
        stale = self._member(111, held=[agm_role])
        agm_role.members = [stale]

        await self._run(mixin, interaction, agm_role, dryrun=True)

        stale.edit.assert_not_awaited()
        card, changes = interaction.channel.posted
        assert "**Would change** 1" in view_text(card.views[-1])
        assert f"{stale.mention}\nRemoves Assistant GM" in view_text(changes.views[-1])

    async def test_long_sweep_is_truncated_in_the_preview(self, mixin, interaction, agm_role):
        """Discord caps a field value at 1024 characters."""
        agm_role.members = [self._member(i) for i in range(1, 26)]

        await self._run(mixin, interaction, agm_role)

        preview = self.view.prompt.await_args.kwargs["embed"]
        field = next(f for f in preview.fields if f.name.startswith("Stale AGM Roles"))
        assert field.name == "Stale AGM Roles (25)"
        assert "...and 5 more" in field.value
        assert len(field.value) <= 1024

    async def test_missing_agm_role_skips_the_sweep(self, mixin, interaction, agm_role):
        """A guild without the role configured must still finish the sync."""
        with (
            patch("rsc.admin.sync.ConfirmSyncView") as view_cls,
            patch("rsc.admin.sync.utils.get_agm_role", AsyncMock(side_effect=ValueError("no role"))),
        ):
            view = MagicMock()
            view.prompt = AsyncMock()
            view.wait = AsyncMock()
            view.result = True
            view_cls.return_value = view

            await command_callback(AdminSyncMixIn._sync_nonplaying_cmd)(mixin, interaction, False)

        assert summary_card(interaction).startswith("## Non-Playing Sync\nFinished.")

    async def test_empty_franchise_list_aborts_before_touching_anyone(self, mixin, interaction, agm_role):
        stale = self._member(111, held=[agm_role])
        agm_role.members = [stale]
        mixin.franchise_staff = AsyncMock(side_effect=RuntimeError("Refusing to build an AGM map"))

        embed = await self._run(mixin, interaction, agm_role)

        stale.edit.assert_not_awaited()
        assert "Refusing to build an AGM map" in embed.description

    async def test_does_not_double_remove_a_member_the_loop_handled(self, mixin, interaction, agm_role):
        """`update_nonplaying_discord` already strips the role for members the
        API returns. Discord's role cache lags a removal, so without this the
        sweep would spend a second call on the same member."""
        stale = self._member(111, held=[agm_role])
        agm_role.members = [stale]

        api_member = MagicMock()
        api_member.discord_id = 111

        mixin.paged_members = MagicMock(return_value=_rows(api_member))
        interaction.guild.get_member = MagicMock(return_value=stale)

        with patch("rsc.admin.sync.update_nonplaying_discord", AsyncMock()) as sync:
            await self._run(mixin, interaction, agm_role)

        sync.assert_awaited_once()
        assert sync.await_args is not None
        assert sync.await_args.kwargs["agm_franchise"] is None
        stale.edit.assert_not_awaited()

    @pytest.mark.parametrize("rows", [[], [_league_player(222, Status.DROPPED)]], ids=["no rows", "only a row that left"])
    async def test_a_read_with_no_playing_members_stops_before_anyone_is_changed(self, mixin, interaction, agm_role, rows):
        league_member, stale = self._member(111, held=[agm_role]), self._member(333, held=[agm_role])
        agm_role.members = [league_member, stale]

        api_member = MagicMock()
        api_member.discord_id = 111

        mixin.paged_members = MagicMock(return_value=_rows(api_member))
        mixin.effective_players = MagicMock(return_value=_rows(*rows))
        interaction.guild.get_member = MagicMock(return_value=league_member)

        embed = await self._run(mixin, interaction, agm_role)

        for member in (league_member, stale):
            member.edit.assert_not_awaited()
        assert embed.title == "Error"
        assert "No league players were read" in embed.description
        assert "Nobody was changed" in embed.description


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


class TestNonPlayingSyncAcrossSeasons:
    @pytest.fixture
    def interaction(self, mock_guild):
        return sync_interaction(mock_guild)

    async def _run(self, interaction, effective_players):
        member = MagicMock(spec=discord.Member)
        member.id = 111
        member.display_name = "someone"
        interaction.guild.get_member = MagicMock(return_value=member)

        api_member = MagicMock()
        api_member.discord_id = 111

        mixin = _create_mixin()
        mixin.tiers = AsyncMock(return_value=[])
        mixin._get_welcome_roles = AsyncMock(return_value=[])
        mixin.franchise_staff = AsyncMock(return_value=FranchiseStaff(gms={}, agms={}))
        mixin.paged_members = MagicMock(return_value=_rows(api_member))
        mixin.effective_players = MagicMock(return_value=effective_players)

        with (
            patch("rsc.admin.sync.ConfirmSyncView") as view_cls,
            patch("rsc.admin.sync.utils.get_agm_role", AsyncMock(side_effect=ValueError("no role"))),
            patch("rsc.admin.sync.update_nonplaying_discord", AsyncMock()) as strip,
        ):
            view = MagicMock()
            view.prompt = AsyncMock()
            view.wait = AsyncMock()
            view.result = True
            view_cls.return_value = view

            await command_callback(AdminSyncMixIn._sync_nonplaying_cmd)(mixin, interaction, False)
        return strip

    async def test_leaves_a_member_whose_only_row_is_in_the_older_season(self, interaction):
        strip = await self._run(interaction, _rows(_league_player(111, Status.ROSTERED)))

        strip.assert_not_awaited()

    async def test_strips_a_member_with_no_row(self, interaction):
        strip = await self._run(interaction, _rows(_another_playing_member()))

        strip.assert_awaited_once()

    @pytest.mark.parametrize("status", [Status.DROPPED, Status.FORMER, Status.BANNED])
    async def test_strips_a_member_whose_row_says_they_left(self, interaction, status):
        strip = await self._run(interaction, _rows(_league_player(111, status), _another_playing_member()))

        strip.assert_awaited_once()

    async def test_reports_an_api_failure_without_touching_anyone(self, interaction):
        async def failing():
            raise api_error(500, "Down")
            yield

        strip = await self._run(interaction, failing())

        strip.assert_not_awaited()
        assert "Down" in interaction.edit_original_response.await_args.kwargs["embed"].description


class TestNonPlayingSyncGeneralManager:
    @pytest.fixture
    def guild(self):
        guild = sync_guild()
        next(r for r in guild.roles if r.name == const.AGM_ROLE).members = []
        return guild

    @staticmethod
    def _ocean(gm_id):
        return FranchiseList(name="The Ocean", prefix="OCE", gm=FranchiseGM(rsc_name="someone", discord_id=gm_id))

    async def _run(self, guild, members, franchise, rows=(), *, dryrun=False):
        guild.get_member = MagicMock(side_effect={m.id: m for m in members}.get)
        mixin = object.__new__(_SyncOverTheFranchiseList)
        mixin.tiers = AsyncMock(return_value=TIERS)
        mixin._get_welcome_roles = AsyncMock(return_value=[])
        mixin.franchises = AsyncMock(return_value=[franchise])
        mixin.paged_members = MagicMock(return_value=_rows(*(MagicMock(discord_id=m.id) for m in members)))
        mixin.effective_players = MagicMock(return_value=_rows(*rows, _another_playing_member()))
        interaction = sync_interaction(guild)

        with patch("rsc.admin.sync.ConfirmSyncView") as confirm:
            confirm.return_value.prompt = AsyncMock()
            confirm.return_value.wait = AsyncMock()
            confirm.return_value.result = True
            await command_callback(AdminSyncMixIn._sync_nonplaying_cmd)(mixin, interaction, dryrun)
        return interaction, mixin

    @pytest.mark.parametrize(
        "rows",
        [[], *([_league_player(MEMBER_ID, status)] for status in (Status.DROPPED, Status.FORMER, Status.BANNED))],
        ids=["no row", "dropped", "former", "banned"],
    )
    async def test_a_general_manager_who_is_not_playing_keeps_the_franchise_role_and_prefix(self, guild, rows):
        gm = sync_member(guild, held=[const.LEAGUE_ROLE, const.GM_ROLE, OCEAN_ROLE], nick="OCE | someone")

        await self._run(guild, [gm], self._ocean(gm.id), rows)

        assert role_names(gm) == {const.LEAGUE_ROLE, const.GM_ROLE, OCEAN_ROLE}
        assert gm.display_name == "OCE | someone"

    async def test_a_general_manager_who_lost_the_franchise_role_and_prefix_gets_them_back(self, guild):
        gm = sync_member(guild, held=[const.GM_ROLE, const.FORMER_PLAYER_ROLE], nick="someone")

        await self._run(guild, [gm], self._ocean(gm.id))

        assert role_names(gm) == {const.LEAGUE_ROLE, const.GM_ROLE, OCEAN_ROLE}
        assert gm.display_name == "OCE | someone"

    async def test_a_franchise_without_its_role_is_reported_and_the_run_goes_on(self, guild):
        gm = sync_member(guild, held=[const.LEAGUE_ROLE, const.GM_ROLE, OCEAN_ROLE], nick="OCE | someone")
        other = sync_member(guild, held=[const.LEAGUE_ROLE, DESERT_ROLE], nick="DES | other")
        other.id = MEMBER_ID + 1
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

        interaction, _ = await self._run(guild, [gm], self._ocean(gm.id), dryrun=True)

        assert discord_requests(gm) == 0
        preview = interaction.edit_original_response.await_args.kwargs["embeds"][0]
        assert preview.footer.text == "Dry run. Nothing was changed."
        assert "**1** of 1" in preview.description

    async def test_the_preview_does_not_list_a_general_manager_as_losing_a_prefix(self, guild):
        """A non-playing GM is synced as a GM, which sets the franchise prefix."""
        gm = sync_member(guild, held=[const.LEAGUE_ROLE, const.GM_ROLE, OCEAN_ROLE], nick="OCE | someone")

        interaction, _ = await self._run(guild, [gm], self._ocean(gm.id), dryrun=True)

        preview = interaction.edit_original_response.await_args.kwargs["embeds"][0]
        assert not [f for f in preview.fields if f.name.startswith("Losing a Prefix")]

    async def test_a_general_manager_who_is_playing_is_not_touched(self, guild):
        gm = sync_member(guild, held=[const.LEAGUE_ROLE, const.GM_ROLE, OCEAN_ROLE, "Premier"], nick="OCE | someone")

        await self._run(guild, [gm], self._ocean(gm.id), [_league_player(MEMBER_ID, Status.ROSTERED)])

        assert discord_requests(gm) == 0

    async def test_an_assistant_gm_who_is_not_playing_keeps_the_franchise_role_and_prefix(self, guild):
        agm = sync_member(guild, held=[const.LEAGUE_ROLE, const.AGM_ROLE, OCEAN_ROLE, "Premier"], nick="OCE | nickm")

        await self._run(guild, [agm], agm_franchise())

        assert role_names(agm) == {const.LEAGUE_ROLE, const.AGM_ROLE, OCEAN_ROLE}
        assert agm.display_name == "OCE | nickm"

    async def test_a_member_who_is_not_playing_and_holds_no_franchise_post_is_stripped(self, guild):
        member = sync_member(guild, held=[const.LEAGUE_ROLE, OCEAN_ROLE, "Premier"], nick="OCE | nickm")

        await self._run(guild, [member], self._ocean(gm_id=7))

        assert role_names(member) == {const.FORMER_PLAYER_ROLE}
        assert member.display_name == "nickm"

    async def test_the_run_reads_the_franchise_list_once(self, guild):
        gm = sync_member(guild, held=[const.LEAGUE_ROLE, const.GM_ROLE, OCEAN_ROLE], nick="OCE | someone")
        other = sync_member(guild, held=[const.LEAGUE_ROLE, DESERT_ROLE], nick="DES | other")
        other.id = MEMBER_ID + 1

        _, mixin = await self._run(guild, [gm, other], self._ocean(gm.id))

        assert mixin.franchises.await_count == 1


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
        mixin.should_get_devleague_role = AsyncMock(return_value=False)
        mixin.effective_players = MagicMock(return_value=_rows(*rows))

        forbidden = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Permissions")
        sync = AsyncMock(side_effect=[forbidden, None])

        with patch("rsc.admin.sync.update_league_player_discord", sync), caplog.at_level("INFO", logger="red.rsc"):
            await AdminSyncMixIn.sync_discord_roles.coro(mixin)

        assert sync.await_count == 2
        assert sync.await_args_list[1].kwargs["player"] is other

        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "above the bot" in warnings[0]
        assert "111" in warnings[0]
        assert len([r for r in caplog.records if "Sync summary. kind=nightly" in r.getMessage()]) == 1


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
            should_get_devleague_role=AsyncMock(return_value=False),
            _get_welcome_roles=AsyncMock(return_value=[]),
            effective_player=AsyncMock(return_value=row),
            effective_players=MagicMock(return_value=_rows(_another_playing_member() if kind == "nonplaying" else row)),
            paged_players=players_with,
            paged_members=MagicMock(return_value=_rows(MagicMock(discord_id=member.id))),
        )

    async def _sync(self, kind, member, mixin=None, *, dryrun=False, staff_wait=None):
        guild = member.guild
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
    def _summaries(caplog):
        return [r.getMessage() for r in caplog.records if "Sync summary." in r.getMessage()]

    @staticmethod
    def _requests(line):
        found = re.search(r"requests=(\{.*?\})", line)
        assert found is not None
        return sum(ast.literal_eval(found.group(1)).values())

    @pytest.mark.parametrize("kind", ["nightly", "players", "nonplaying", "member", "freeagent", "drafteligible"])
    async def test_each_sync_logs_one_line_with_what_it_sent(self, kind, member, caplog):
        with caplog.at_level("INFO", logger="red.rsc.transactions.writer"):
            await self._sync(kind, member)

        (line,) = self._summaries(caplog)
        assert f"Sync summary. kind={kind} visited=1 changed=1 " in line
        assert "failed=0" in line
        assert discord_requests(member) > 0
        assert self._requests(line) == discord_requests(member)

    async def test_a_dry_run_visits_members_and_sends_nothing(self, member, caplog):
        with caplog.at_level("INFO", logger="red.rsc.transactions.writer"):
            await self._sync("players", member, dryrun=True)

        (line,) = self._summaries(caplog)
        assert "kind=players visited=1 changed=0 requests={} failed=0" in line

    async def test_a_refused_member_is_counted_as_failed(self, member, caplog):
        member.edit.side_effect = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Permissions")

        with caplog.at_level("INFO", logger="red.rsc.transactions.writer"):
            await self._sync("nightly", member)

        (line,) = self._summaries(caplog)
        assert "kind=nightly visited=1 changed=1" in line
        assert "failed=1" in line

    async def test_the_line_is_logged_when_the_command_raises(self, member, caplog):
        async def rows_then_a_dropped_connection(_guild):
            yield league_player(Status.ROSTERED)
            raise ConnectionResetError

        mixin = self._mixin("players", member)
        mixin.effective_players = rows_then_a_dropped_connection

        with caplog.at_level("INFO", logger="red.rsc.transactions.writer"), pytest.raises(ConnectionResetError):
            await self._sync("players", member, mixin)

        (line,) = self._summaries(caplog)
        assert "kind=players visited=0 changed=0" in line

    async def test_the_stale_agm_sweep_is_counted(self, guild, member, caplog):
        stale = sync_member(guild, held=[const.AGM_ROLE])
        stale.id = member.id + 1
        next(r for r in guild.roles if r.name == const.AGM_ROLE).members = [stale]
        mixin = self._mixin("nonplaying", member)
        mixin.paged_members = MagicMock(return_value=_rows())

        with caplog.at_level("INFO", logger="red.rsc.transactions.writer"):
            await self._sync("nonplaying", member, mixin)

        (line,) = self._summaries(caplog)
        assert "kind=nonplaying visited=1 changed=1 requests={'edit': 1} failed=0" in line
        assert role_names(stale) == set()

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

        with caplog.at_level("INFO", logger="red.rsc.transactions.writer"):
            await self._sync("players", member, mixin, staff_wait=takes(60.0))

        (line,) = self._summaries(caplog)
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
            caplog.at_level("INFO", logger="red.rsc.transactions.writer"),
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
