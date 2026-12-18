from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from rscapi.models.franchise_rebrand import FranchiseRebrand
from rscapi.models.team_rebrand import TeamRebrand

from rsc import const
from rsc.admin.admin import GM_CHANNEL_OVERWRITE
from rsc.admin.franchise import AdminFranchiseMixIn, rebrand_length_errors
from rsc.admin.modals import FranchiseRebrandModal, GmTransferMessageModal
from rsc.db import AdminSettings
from rsc.exceptions import RscException
from rsc.views import Choice

from .confirm_fakes import Staff
from .memory_store import MemoryStore
from .sync_fakes import view_text
from .utils import command_callback, subcommands


def _create_mixin(**attrs):
    saved = AdminFranchiseMixIn.__abstractmethods__
    AdminFranchiseMixIn.__abstractmethods__ = frozenset()
    try:
        m = object.__new__(AdminFranchiseMixIn)
    finally:
        AdminFranchiseMixIn.__abstractmethods__ = saved
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


def _agm_entry(discord_id, rsc_name="SomeAGM"):
    """A `FranchiseGM` as `FranchiseList.agms` carries one."""
    a = MagicMock()
    a.discord_id = discord_id
    a.rsc_name = rsc_name
    return a


def _guild_member(discord_id):
    m = MagicMock(spec=discord.Member)
    m.id = discord_id
    m.mention = f"<@{discord_id}>"
    m.remove_roles = AsyncMock()
    return m


def _mock_guild_with(members):
    guild = MagicMock(spec=discord.Guild)
    guild.id = 395806681994493964
    guild.get_member = MagicMock(side_effect=members.get)
    return guild


def _mock_channel():
    channel = MagicMock(spec=discord.TextChannel)
    channel.set_permissions = AsyncMock()
    return channel


class TestClearFormerAgms:
    async def test_syncs_each_agm_and_removes_their_channel_access(self):
        """`transfer_franchise` drops the AGM rows server side, so the shared sync takes the AGM role off."""
        first, second = _guild_member(111), _guild_member(222)
        guild = _mock_guild_with({111: first, 222: second})
        channel = _mock_channel()
        mixin = _create_mixin(sync_member=AsyncMock())

        cleared, unresolved, failed = await mixin._clear_former_agms(
            guild, [_agm_entry(111), _agm_entry(222)], tchannel=channel, exclude=set()
        )

        assert (cleared, unresolved, failed) == ([first, second], [], [])
        assert [c.args for c in mixin.sync_member.await_args_list] == [(guild, first), (guild, second)]
        first.remove_roles.assert_not_awaited()
        assert [c.args[0] for c in channel.set_permissions.await_args_list] == [first, second]
        assert all(c.kwargs["overwrite"] is None for c in channel.set_permissions.await_args_list)

    async def test_a_failed_sync_is_reported_and_channel_access_still_goes(self):
        member = _guild_member(111)
        guild = _mock_guild_with({111: member})
        channel = _mock_channel()
        mixin = _create_mixin(sync_member=AsyncMock(side_effect=ValueError("role missing")))

        cleared, _, failed = await mixin._clear_former_agms(guild, [_agm_entry(111)], tchannel=channel, exclude=set())

        assert cleared == [member]
        assert failed == [member]
        channel.set_permissions.assert_awaited_once()

    async def test_excludes_the_incoming_gm(self):
        """The new GM may have been an AGM of this same franchise. The transfer syncs them as GM and grants
        them the GM overwrite, so clearing them here would undo that."""
        new_gm, other = _guild_member(111), _guild_member(222)
        guild = _mock_guild_with({111: new_gm, 222: other})
        channel = _mock_channel()
        mixin = _create_mixin(sync_member=AsyncMock())

        cleared, _, _ = await mixin._clear_former_agms(guild, [_agm_entry(111), _agm_entry(222)], tchannel=channel, exclude={111})

        assert cleared == [other]
        assert [c.args for c in mixin.sync_member.await_args_list] == [(guild, other)]
        assert [c.args[0] for c in channel.set_permissions.await_args_list] == [other]

    async def test_reports_agms_who_left_the_server(self):
        """Their API record is gone either way. Reporting them lets the operator
        confirm rather than silently assuming the cleanup was complete."""
        present = _guild_member(111)
        guild = _mock_guild_with({111: present})
        mixin = _create_mixin(sync_member=AsyncMock())
        gone = _agm_entry(999, rsc_name="Departed")

        cleared, unresolved, _ = await mixin._clear_former_agms(guild, [_agm_entry(111), gone], tchannel=_mock_channel(), exclude=set())

        assert cleared == [present]
        assert unresolved == [gone]

    async def test_syncs_even_without_a_transaction_channel(self):
        """A missing channel must not strand them holding the AGM role."""
        member = _guild_member(111)
        guild = _mock_guild_with({111: member})
        mixin = _create_mixin(sync_member=AsyncMock())

        cleared, _, _ = await mixin._clear_former_agms(guild, [_agm_entry(111)], tchannel=None, exclude=set())

        assert cleared == [member]
        mixin.sync_member.assert_awaited_once_with(guild, member)

    async def test_no_agms_is_a_no_op(self):
        guild = _mock_guild_with({})
        channel = _mock_channel()
        mixin = _create_mixin(sync_member=AsyncMock())

        assert await mixin._clear_former_agms(guild, [], tchannel=channel, exclude=set()) == ([], [], [])
        channel.set_permissions.assert_not_awaited()
        mixin.sync_member.assert_not_awaited()


FRANCHISE = "The Ocean"
CMD_TRANSFER = command_callback(AdminFranchiseMixIn._franchise_transfer)
CMD_TRANSFER_MESSAGE = command_callback(AdminFranchiseMixIn._franchise_transfer_message)


def _transfer_interaction(guild):
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.response.is_done = MagicMock(return_value=False)
    interaction.response.send_message = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _new_gm():
    gm = _guild_member(138778232802508801)
    gm.roles = []
    gm.add_roles = AsyncMock()
    gm.edit = AsyncMock()
    return gm


def _transaction_channel():
    channel = _mock_channel()
    channel.mention = "<#555>"
    channel.send = AsyncMock()
    return channel


def _transfer_mixin(guild, channel, settings, *, old_gm_id=None, agms=(), sync_member=None):
    before = MagicMock(id=7, agms=list(agms), gm=MagicMock(discord_id=old_gm_id) if old_gm_id else None)
    after = MagicMock(prefix="OCE")
    after.name = FRANCHISE
    after.gm.rsc_name = "NewGM"
    return _create_mixin(
        bot=MagicMock(),
        store=MemoryStore(guild.id, settings),
        franchises=AsyncMock(return_value=[before]),
        transfer_franchise=AsyncMock(return_value=after),
        get_franchise_transaction_channel=AsyncMock(return_value=channel),
        sync_member=AsyncMock() if sync_member is None else sync_member,
    )


@pytest.fixture
def transfer_discord(staff: Staff):
    """Confirm the transfer prompt and stub the role lookups. Yields the patched `utils`."""
    with patch("rsc.admin.franchise.utils") as utils:
        franchise_role = MagicMock(spec=discord.Role)
        franchise_role.edit = AsyncMock()
        utils.franchise_role_from_name = AsyncMock(return_value=franchise_role)
        utils.rename_role = AsyncMock()
        for getter in ("get_gm_role", "get_free_agent_role", "get_agm_role", "get_captain_role"):
            setattr(utils, getter, AsyncMock(return_value=MagicMock(spec=discord.Role)))
        utils.get_former_gm_role = AsyncMock(return_value=MagicMock(spec=discord.Role))
        utils.franchise_role_from_disord_member = AsyncMock(return_value=None)
        utils.format_discord_prefix = AsyncMock(return_value="OCE | NewGM")
        yield utils


def _final_card(interaction) -> str:
    """The text of the card the command's message was left showing."""
    return view_text(interaction.edit_original_response.await_args.kwargs["view"])


@pytest.mark.usefixtures("transfer_discord")
class TestTransferWelcomeMessage:
    """The transfer pings the new GM in the transaction channel, which staff used to post by hand."""

    async def test_pings_the_new_gm_with_the_configured_message(self, mock_guild):
        channel = _transaction_channel()
        mixin = _transfer_mixin(mock_guild, channel, AdminSettings(gm_transfer_message="Your old AGMs were removed."))
        interaction = _transfer_interaction(mock_guild)
        gm = _new_gm()

        await CMD_TRANSFER(mixin, interaction, FRANCHISE, gm)

        channel.send.assert_awaited_once()
        sent = channel.send.await_args.kwargs
        assert sent["content"] == f"{gm.mention}\n\nYour old AGMs were removed."
        # Mentions only ping from message content with user mentions allowed
        assert sent["allowed_mentions"].users is True
        assert "**Welcome Message**\nPosted in <#555>" in _final_card(interaction)

    async def test_confirm_transfers_once_from_a_prompt_that_pings_nobody(self, mock_guild, staff: Staff):
        mixin = _transfer_mixin(mock_guild, _transaction_channel(), AdminSettings())
        interaction = _transfer_interaction(mock_guild)
        gm = _new_gm()

        await CMD_TRANSFER(mixin, interaction, FRANCHISE, gm)

        assert f"**Franchise**: {FRANCHISE}\n**New GM**: {gm.mention}" in staff.prompt
        # A mention in a Components V2 card pings unless the message says not to
        assert interaction.response.send_message.await_args.kwargs["allowed_mentions"].users is False
        mixin.transfer_franchise.assert_awaited_once()
        assert "## Franchise Transferred" in _final_card(interaction)

    @pytest.mark.parametrize("choice", [Choice.CANCEL, None], ids=["cancel", "timeout"])
    async def test_cancel_or_timeout_transfers_nothing(self, mock_guild, staff: Staff, choice):
        staff.choice = choice
        channel = _transaction_channel()
        mixin = _transfer_mixin(mock_guild, channel, AdminSettings(gm_transfer_message="Welcome"))
        gm = _new_gm()

        await CMD_TRANSFER(mixin, _transfer_interaction(mock_guild), FRANCHISE, gm)

        mixin.transfer_franchise.assert_not_awaited()
        gm.add_roles.assert_not_awaited()
        channel.send.assert_not_awaited()

    async def test_gm_can_see_the_channel_before_the_post(self, mock_guild):
        channel = _transaction_channel()
        order = MagicMock()
        order.attach_mock(channel.set_permissions, "set_permissions")
        order.attach_mock(channel.send, "send")
        mixin = _transfer_mixin(mock_guild, channel, AdminSettings(gm_transfer_message="Welcome"))
        gm = _new_gm()

        await CMD_TRANSFER(mixin, _transfer_interaction(mock_guild), FRANCHISE, gm)

        calls = [name for name, args, _ in order.mock_calls if name == "send" or args[:1] == (gm,)]
        assert calls == ["set_permissions", "send"]

    async def test_unset_message_still_transfers_and_says_how_to_set_it(self, mock_guild):
        channel = _transaction_channel()
        mixin = _transfer_mixin(mock_guild, channel, AdminSettings())
        interaction = _transfer_interaction(mock_guild)

        await CMD_TRANSFER(mixin, interaction, FRANCHISE, _new_gm())

        channel.send.assert_not_awaited()
        card = _final_card(interaction)
        assert "has been transferred" in card
        assert "/admin franchise transfermessage" in card

    async def test_failed_post_is_reported_without_failing_the_transfer(self, mock_guild):
        channel = _transaction_channel()
        response = MagicMock(status=403, reason="Forbidden")
        channel.send = AsyncMock(side_effect=discord.Forbidden(response, "Missing Permissions"))
        mixin = _transfer_mixin(mock_guild, channel, AdminSettings(gm_transfer_message="Welcome"))
        interaction = _transfer_interaction(mock_guild)

        await CMD_TRANSFER(mixin, interaction, FRANCHISE, _new_gm())

        card = _final_card(interaction)
        assert "has been transferred" in card
        assert "**Welcome Message**\nCould not post in <#555>: Missing Permissions" in card


OLD_GM_ID = 205418426045063168


@pytest.mark.usefixtures("transfer_discord")
class TestTransferSync:
    """The transfer hands both GMs to the shared member sync instead of editing their roles itself."""

    async def test_renames_the_franchise_role_then_syncs_the_new_gm(self, transfer_discord):
        guild = _mock_guild_with({})
        order = MagicMock()
        frole = transfer_discord.franchise_role_from_name.return_value
        order.attach_mock(transfer_discord.rename_role, "rename")
        sync = AsyncMock()
        order.attach_mock(sync, "sync")
        mixin = _transfer_mixin(guild, _transaction_channel(), AdminSettings(), sync_member=sync)
        gm = _new_gm()

        await CMD_TRANSFER(mixin, _transfer_interaction(guild), FRANCHISE, gm)

        assert [name for name, *_ in order.mock_calls] == ["rename", "sync"]
        transfer_discord.rename_role.assert_awaited_once_with(mixin.bot, frole, f"{FRANCHISE} (NewGM)")
        sync.assert_awaited_once_with(guild, gm)
        gm.add_roles.assert_not_awaited()
        gm.edit.assert_not_awaited()

    async def test_the_old_gm_gets_former_gm_then_is_synced_from_their_row(self, transfer_discord):
        old_gm = _guild_member(OLD_GM_ID)
        old_gm.roles = []
        old_gm.add_roles = AsyncMock()
        old_gm.edit = AsyncMock()
        guild = _mock_guild_with({OLD_GM_ID: old_gm})
        channel = _transaction_channel()
        mixin = _transfer_mixin(guild, channel, AdminSettings(), old_gm_id=OLD_GM_ID)
        gm = _new_gm()

        await CMD_TRANSFER(mixin, _transfer_interaction(guild), FRANCHISE, gm)

        old_gm.add_roles.assert_awaited_once_with(transfer_discord.get_former_gm_role.return_value)
        assert [c.args for c in mixin.sync_member.await_args_list] == [(guild, gm), (guild, old_gm)]
        old_gm.remove_roles.assert_not_awaited()
        old_gm.edit.assert_not_awaited()
        channel.set_permissions.assert_any_await(old_gm, overwrite=None)

    async def test_former_agms_are_synced_and_listed(self):
        agm = _guild_member(222)
        guild = _mock_guild_with({222: agm})
        channel = _transaction_channel()
        mixin = _transfer_mixin(guild, channel, AdminSettings(), agms=[_agm_entry(222)])
        interaction = _transfer_interaction(guild)

        await CMD_TRANSFER(mixin, interaction, FRANCHISE, _new_gm())

        mixin.sync_member.assert_any_await(guild, agm)
        channel.set_permissions.assert_any_await(agm, overwrite=None, reason="Franchise was transferred to a new GM")
        assert f"**AGMs Removed**\n- {agm.mention}" in _final_card(interaction)

    async def test_a_failed_sync_is_reported_and_the_gm_still_gets_the_channel_and_welcome(self):
        guild = _mock_guild_with({})
        channel = _transaction_channel()
        mixin = _transfer_mixin(
            guild, channel, AdminSettings(gm_transfer_message="Welcome"), sync_member=AsyncMock(side_effect=ValueError("no role"))
        )
        interaction = _transfer_interaction(guild)
        gm = _new_gm()

        await CMD_TRANSFER(mixin, interaction, FRANCHISE, gm)

        channel.set_permissions.assert_any_await(gm, overwrite=GM_CHANNEL_OVERWRITE)
        channel.send.assert_awaited_once()
        card = _final_card(interaction)
        assert "## Franchise Transferred" in card
        assert f"**Discord Sync**\nCould not sync {gm.mention}." in card


class TestTransferMessageCommand:
    def test_registered_under_admin_franchise(self):
        cmds = subcommands(AdminFranchiseMixIn._franchise)
        assert cmds["transfermessage"].parameters == []

    async def test_saves_the_submitted_message(self, mock_guild):
        mixin = _create_mixin(store=MemoryStore(mock_guild.id, AdminSettings(gm_transfer_message="Old")))
        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = mock_guild
        interaction.response.send_modal = AsyncMock()

        with patch("rsc.admin.franchise.GmTransferMessageModal") as modal_cls:
            modal = modal_cls.return_value
            modal.wait = AsyncMock(return_value=False)
            modal.gm_msg.value = "New"
            await CMD_TRANSFER_MESSAGE(mixin, interaction)

        assert modal_cls.call_args.args == ("Old",)
        assert mixin.store.settings.get(AdminSettings, mock_guild.id).gm_transfer_message == "New"

    async def test_timed_out_modal_keeps_the_old_message(self, mock_guild):
        mixin = _create_mixin(store=MemoryStore(mock_guild.id, AdminSettings(gm_transfer_message="Old")))
        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = mock_guild
        interaction.response.send_modal = AsyncMock()

        with patch("rsc.admin.franchise.GmTransferMessageModal") as modal_cls:
            modal_cls.return_value.wait = AsyncMock(return_value=True)
            await CMD_TRANSFER_MESSAGE(mixin, interaction)

        assert mixin.store.settings.get(AdminSettings, mock_guild.id).gm_transfer_message == "Old"

    async def test_modal_opens_with_the_current_message(self):
        """Editing one line should not mean retyping the whole message."""
        assert GmTransferMessageModal("Old").gm_msg.default == "Old"
        assert GmTransferMessageModal(None).gm_msg.default is None


class TestFranchiseRebrand:
    def _run(self, guild, monkeypatch):
        tier = MagicMock(id=1)
        tier.name = "Premier"
        fdata = MagicMock(id=7, tiers=[tier], prefix=None)
        fdata.name = "Old Name"
        fdata.gm.rsc_name = "OldGM"
        frole = MagicMock(spec=discord.Role, members=[])
        frole.edit = AsyncMock()
        monkeypatch.setattr("rsc.admin.franchise.utils.franchise_role_from_name", AsyncMock(return_value=frole))
        monkeypatch.setattr("rsc.admin.franchise.utils.rename_role", AsyncMock())

        modal = MagicMock(spec=FranchiseRebrandModal)
        modal.wait = AsyncMock(return_value=False)
        modal.name, modal.prefix, modal.teams = "New Name", "NN", ["New Team"]
        modal.interaction = MagicMock(spec=discord.Interaction)
        modal.interaction.response.is_done = MagicMock(return_value=False)
        modal.interaction.response.send_message = AsyncMock()
        modal.interaction.edit_original_response = AsyncMock()
        monkeypatch.setattr("rsc.admin.franchise.FranchiseRebrandModal", MagicMock(return_value=modal))

        mixin = _create_mixin(
            bot=MagicMock(),
            franchises=AsyncMock(return_value=[fdata]),
            tiers=AsyncMock(return_value=[MagicMock(id=1, position=1)]),
            rebrand_franchise=AsyncMock(return_value=MagicMock(prefix="NN")),
            teams=AsyncMock(),
            get_franchise_transaction_channel=AsyncMock(return_value=None),
            _franchise_cache={guild.id: ["Old Name"]},
        )
        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = guild
        interaction.response.send_modal = AsyncMock()
        interaction.followup.send = AsyncMock()
        return mixin, modal.interaction, command_callback(AdminFranchiseMixIn._franchise_rebrand)(mixin, interaction, "Old Name")

    async def test_confirm_rebrands_once(self, mock_guild, monkeypatch, staff: Staff):
        mixin, modal_interaction, run = self._run(mock_guild, monkeypatch)

        await run

        assert "**Name**: New Name\n**Prefix**: NN\n\n**Teams**\n- Premier: New Team" in staff.prompt
        mixin.rebrand_franchise.assert_awaited_once()
        assert "## Franchise Rebranded" in _final_card(modal_interaction)

    @pytest.mark.parametrize("choice", [Choice.CANCEL, None], ids=["cancel", "timeout"])
    async def test_cancel_or_timeout_rebrands_nothing(self, mock_guild, monkeypatch, staff: Staff, choice):
        staff.choice = choice
        mixin, _, run = self._run(mock_guild, monkeypatch)

        await run

        mixin.rebrand_franchise.assert_not_awaited()


class TestRebrandLengthErrors:
    """`/admin franchise rebrand` must reject over-long fields itself.

    The generated models validate these with pydantic, which raises while the
    request is still being assembled. No handler exists for a ValidationError on
    an app command, and by that point the command has already swapped in its
    loading embed -- so the interaction would simply hang.
    """

    def test_accepts_values_at_the_limit(self):
        prefix = "A" * const.FRANCHISE_PREFIX_MAX_LENGTH
        teams = ["B" * const.TEAM_NAME_MAX_LENGTH, "Short"]
        assert rebrand_length_errors(prefix, teams) == []

    def test_flags_an_over_long_team_name(self):
        errors = rebrand_length_errors("ABC", ["A" * (const.TEAM_NAME_MAX_LENGTH + 1)])
        assert len(errors) == 1
        assert "Team name" in errors[0]

    def test_flags_an_over_long_prefix(self):
        errors = rebrand_length_errors("A" * (const.FRANCHISE_PREFIX_MAX_LENGTH + 1), ["Fine"])
        assert len(errors) == 1
        assert "Prefix" in errors[0]

    def test_reports_every_offender_at_once(self):
        """One round trip through the modal per bad name would be miserable."""
        long_name = "A" * (const.TEAM_NAME_MAX_LENGTH + 1)
        errors = rebrand_length_errors("TOOLONG", [long_name, "Fine", long_name])
        assert len(errors) == 3

    def test_empty_team_list_is_not_an_error(self):
        assert rebrand_length_errors("ABC", []) == []


class TestRebrandLimitsMatchTheApi:
    """The constants are a local mirror of the client models. If rscapi tightens
    or relaxes a limit, the guard above silently stops matching the server."""

    @staticmethod
    def _max_length(model, field):
        return next(m.max_length for m in model.model_fields[field].metadata if hasattr(m, "max_length"))

    def test_team_name_limit_matches_team_rebrand(self):
        assert self._max_length(TeamRebrand, "name") == const.TEAM_NAME_MAX_LENGTH

    def test_prefix_limit_matches_franchise_rebrand(self):
        assert self._max_length(FranchiseRebrand, "prefix") == const.FRANCHISE_PREFIX_MAX_LENGTH


class TestTeamCacheUpdates:
    """`/admin franchise addteam` and `delteam` patch the autocomplete cache in
    place. Deleting a team appended the name instead of removing it, so every
    deletion left a second copy of the team in autocomplete."""

    GUILD_ID = 395806681994493964

    @pytest.fixture
    def guild(self):
        guild = MagicMock(spec=discord.Guild)
        guild.id = self.GUILD_ID
        return guild

    @pytest.fixture
    def interaction(self, guild):
        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = guild
        interaction.response = MagicMock()
        interaction.response.defer = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()
        return interaction

    def _team(self, id=1, name="Dik-diks", tier="Premier", franchise="Dik-Diks"):
        t = MagicMock()
        t.id = id
        t.name = name
        t.tier = MagicMock()
        t.tier.name = tier
        t.franchise = MagicMock()
        t.franchise.name = franchise
        return t

    async def test_delete_removes_the_team_from_the_cache(self, interaction, guild):
        fteam = self._team()
        mixin = _create_mixin(
            _team_cache={guild.id: ["Alpha", "Dik-diks"]},
            teams=AsyncMock(return_value=[fteam]),
            delete_team=AsyncMock(),
        )

        await command_callback(AdminFranchiseMixIn._franchise_rmteam_cmd)(mixin, interaction, "Dik-Diks", "premier", "Dik-diks")

        mixin.delete_team.assert_awaited_once_with(guild, team_id=fteam.id)
        assert mixin._team_cache[guild.id] == ["Alpha"]

    async def test_delete_uses_the_name_the_api_returned(self, interaction, guild):
        """The team argument is free text unless it came from autocomplete."""
        mixin = _create_mixin(
            _team_cache={guild.id: ["Dik-diks"]},
            teams=AsyncMock(return_value=[self._team(name="Dik-diks")]),
            delete_team=AsyncMock(),
        )

        await command_callback(AdminFranchiseMixIn._franchise_rmteam_cmd)(mixin, interaction, "Dik-Diks", "premier", "dik")

        assert mixin._team_cache[guild.id] == []

    async def test_delete_leaves_the_cache_alone_when_the_api_fails(self, interaction, guild):
        mixin = _create_mixin(
            _team_cache={guild.id: ["Dik-diks"]},
            teams=AsyncMock(return_value=[self._team()]),
            delete_team=AsyncMock(side_effect=RscException(message="boom")),
        )

        await command_callback(AdminFranchiseMixIn._franchise_rmteam_cmd)(mixin, interaction, "Dik-Diks", "premier", "Dik-diks")

        assert mixin._team_cache[guild.id] == ["Dik-diks"]

    async def test_add_caches_the_name_the_api_stored(self, interaction, guild):
        """The typed name may differ from the stored one, which would leave two
        entries for the same team."""
        mixin = _create_mixin(
            _team_cache={guild.id: ["Alpha"]},
            create_team=AsyncMock(return_value=self._team(name="Dik-diks")),
        )

        await command_callback(AdminFranchiseMixIn._franchise_addteam_cmd)(mixin, interaction, "Dik-Diks", "premier", "DIK-DIKS")

        assert mixin._team_cache[guild.id] == ["Alpha", "Dik-diks"]

    async def test_add_does_not_repeat_a_cached_team(self, interaction, guild):
        mixin = _create_mixin(
            _team_cache={guild.id: ["Dik-diks"]},
            create_team=AsyncMock(return_value=self._team(name="Dik-diks")),
        )

        await command_callback(AdminFranchiseMixIn._franchise_addteam_cmd)(mixin, interaction, "Dik-Diks", "premier", "Dik-diks")

        assert mixin._team_cache[guild.id] == ["Dik-diks"]


class TestFranchiseDelete:
    async def test_says_the_api_cannot_delete_franchises(self):
        interaction = MagicMock(spec=discord.Interaction)
        interaction.response.send_message = AsyncMock()
        mixin = _create_mixin(franchises=AsyncMock())

        await command_callback(AdminFranchiseMixIn._franchise_delete)(mixin, interaction, franchise="Hex Systems")

        assert interaction.response.send_message.await_args is not None
        kwargs = interaction.response.send_message.await_args.kwargs
        assert kwargs["embed"].title == "Not Implemented"
        assert kwargs["embed"].description == "Deleting a franchise has not been implemented in the RSC API."
        assert kwargs["ephemeral"] is True
        # Nothing is looked up or confirmed for a command that can't do anything
        mixin.franchises.assert_not_awaited()

    async def test_runs_the_kept_flow_once_supported(self, monkeypatch):
        monkeypatch.setattr("rsc.admin.franchise.FRANCHISE_DELETE_SUPPORTED", True)
        interaction = MagicMock(spec=discord.Interaction)
        mixin = _create_mixin(_process_franchise_delete=AsyncMock())

        await command_callback(AdminFranchiseMixIn._franchise_delete)(mixin, interaction, franchise="Hex Systems")

        mixin._process_franchise_delete.assert_awaited_once_with(interaction, "Hex Systems")


class TestProcessFranchiseDelete:
    """The kept delete flow hands every affected member to the shared sync before the franchise role goes."""

    async def test_syncs_each_player_and_the_old_gm_before_deleting_the_franchise_role(self, monkeypatch, staff: Staff):
        player, old_gm = _guild_member(111), _guild_member(222)
        for m in (player, old_gm):
            m.add_roles = AsyncMock()
            m.edit = AsyncMock()
            m.roles = []
        guild = _mock_guild_with({111: player, 222: old_gm})
        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = guild
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        interaction.edit_original_response = AsyncMock()

        frole = MagicMock(spec=discord.Role)
        frole.delete = AsyncMock()
        former_gm = MagicMock(spec=discord.Role)
        monkeypatch.setattr("rsc.admin.franchise.utils.franchise_role_from_name", AsyncMock(return_value=frole))
        monkeypatch.setattr("rsc.admin.franchise.utils.get_former_gm_role", AsyncMock(return_value=former_gm))

        team = MagicMock(tier="Elite", players=[MagicMock(discord_id=111)])
        team.name = "Hex Bolts"
        fdata = MagicMock(id=7, gm=MagicMock(discord_id=222), teams=[team])
        fdata.name = "Hex Systems"
        order = MagicMock()
        sync = AsyncMock()
        order.attach_mock(sync, "sync")
        order.attach_mock(frole.delete, "delete_role")
        mixin = _create_mixin(
            franchises=AsyncMock(return_value=[MagicMock(id=7)]),
            franchise_by_id=AsyncMock(return_value=fdata),
            delete_franchise=AsyncMock(),
            _franchise_cache={},
            _team_cache={},
            _trans_channel=AsyncMock(return_value=None),
            sync_member=sync,
        )

        await mixin._process_franchise_delete(interaction, "Hex Systems")

        old_gm.add_roles.assert_awaited_once_with(former_gm)
        assert sorted(c.args[1].id for c in sync.await_args_list) == [111, 222]
        assert [name for name, *_ in order.mock_calls] == ["sync", "sync", "delete_role"]
        player.add_roles.assert_not_awaited()
        player.edit.assert_not_awaited()
        old_gm.remove_roles.assert_not_awaited()
        old_gm.edit.assert_not_awaited()


class TestFranchiseCreate:
    @pytest.fixture
    def gm(self):
        gm = _guild_member(111)
        gm.add_roles = AsyncMock()
        gm.edit = AsyncMock()
        gm.display_name = "Nick"
        return gm

    @pytest.fixture
    def gm_role(self):
        role = MagicMock(spec=discord.Role)
        role.name = const.GM_ROLE
        return role

    def _guild(self, *roles, text_channels=()):
        guild = MagicMock(spec=discord.Guild)
        guild.id = 395806681994493964
        guild.roles = list(roles)
        guild.create_role = AsyncMock()
        guild.text_channels = list(text_channels)
        guild.create_text_channel = AsyncMock(side_effect=lambda name, **_kwargs: self._channel(name, None, guild.events))
        guild.events = []
        return guild

    @staticmethod
    def _channel(name, category, events):
        channel = MagicMock(spec=discord.TextChannel)
        channel.name = name
        channel.category = category
        channel.mention = f"#{name}"
        channel.permissions_for = MagicMock(return_value=discord.Permissions.none())
        channel.set_permissions = AsyncMock(side_effect=lambda member, **kwargs: events.append(("grant", member, kwargs["overwrite"])))
        channel.send = AsyncMock(side_effect=lambda content, **_kwargs: events.append(("send", content)))
        return channel

    def _interaction(self, guild):
        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = guild
        interaction.response.is_done = MagicMock(return_value=False)
        interaction.response.send_message = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        return interaction

    @pytest.fixture(autouse=True)
    def _staff(self, staff: Staff):
        return staff

    async def run(self, guild, gm, monkeypatch, *, existing_channel=None, sync_member=None):
        monkeypatch.setattr("rsc.admin.franchise.utils.remove_prefix", AsyncMock(return_value="Nick"))
        franchise = MagicMock()
        franchise.gm.rsc_name = "Nick"
        mixin = _create_mixin(
            create_franchise=AsyncMock(return_value=franchise),
            get_franchise_transaction_channel=AsyncMock(return_value=existing_channel),
            get_franchise_transaction_channel_name=AsyncMock(return_value="hex-systems-transactions"),
            _trans_role=AsyncMock(return_value=None),
            store=MemoryStore(guild.id, AdminSettings(gm_transfer_message="Welcome aboard.")),
            sync_member=AsyncMock() if sync_member is None else sync_member,
        )
        interaction = self._interaction(guild)

        await command_callback(AdminFranchiseMixIn._franchise_create)(mixin, interaction, name="Hex Systems", prefix="HX", gm=gm)
        return interaction

    async def test_reuses_an_existing_franchise_role(self, gm, gm_role, monkeypatch):
        frole = MagicMock(spec=discord.Role)
        frole.name = "Hex Systems (Nick)"
        guild = self._guild(gm_role, frole)

        sync = AsyncMock()

        interaction = await self.run(guild, gm, monkeypatch, sync_member=sync)

        guild.create_role.assert_not_awaited()
        sync.assert_awaited_once_with(guild, gm)
        gm.add_roles.assert_not_awaited()
        gm.edit.assert_not_awaited()
        assert "## Franchise Created" in _final_card(interaction)

    @pytest.mark.parametrize("choice", [Choice.CANCEL, None], ids=["cancel", "timeout"])
    async def test_cancel_or_timeout_creates_nothing(self, gm, gm_role, monkeypatch, staff: Staff, choice):
        staff.choice = choice
        guild = self._guild(gm_role)
        sync = AsyncMock()

        await self.run(guild, gm, monkeypatch, sync_member=sync)

        guild.create_role.assert_not_awaited()
        guild.create_text_channel.assert_not_awaited()
        sync.assert_not_awaited()

    async def test_creates_the_franchise_role_when_missing(self, gm, gm_role, monkeypatch):
        guild = self._guild(gm_role)
        new_role = MagicMock(spec=discord.Role)
        guild.create_role.return_value = new_role

        order = MagicMock()
        order.attach_mock(guild.create_role, "create_role")
        sync = AsyncMock()
        order.attach_mock(sync, "sync")

        await self.run(guild, gm, monkeypatch, sync_member=sync)

        assert [name for name, *_ in order.mock_calls] == ["create_role", "sync"]
        sync.assert_awaited_once_with(guild, gm)

    async def test_a_failed_sync_is_reported_and_the_transaction_channel_still_opens(self, gm, gm_role, monkeypatch):
        guild = self._guild(gm_role)
        existing = self._channel("hex-systems-transactions", MagicMock(spec=discord.CategoryChannel), guild.events)

        interaction = await self.run(
            guild, gm, monkeypatch, existing_channel=existing, sync_member=AsyncMock(side_effect=ValueError("no role"))
        )

        card = _final_card(interaction)
        assert "## Franchise Created" in card
        assert f"**Discord Sync**\nCould not sync {gm.mention}." in card
        assert guild.events == [("grant", gm, GM_CHANNEL_OVERWRITE), ("send", f"{gm.mention}\n\nWelcome aboard.")]

    async def test_creates_the_transaction_channel_beside_the_others_then_lets_the_gm_in_and_welcomes_them(self, gm, gm_role, monkeypatch):
        transactions = MagicMock(spec=discord.CategoryChannel)
        lounge = MagicMock(spec=discord.CategoryChannel)
        guild = self._guild(gm_role)
        guild.text_channels = [
            self._channel("amber-foxes-transactions", transactions, guild.events),
            self._channel("birch-owls-transactions", transactions, guild.events),
            self._channel("trade-transactions", lounge, guild.events),
            self._channel("invalid-old-pines-transactions", lounge, guild.events),
            self._channel("invalid-lost-rivers-transactions", lounge, guild.events),
        ]

        interaction = await self.run(guild, gm, monkeypatch)

        create = guild.create_text_channel.await_args.kwargs
        assert create["name"] == "hex-systems-transactions"
        assert create["category"] is transactions
        assert create["overwrites"][guild.default_role].view_channel is False
        assert guild.events == [("grant", gm, GM_CHANNEL_OVERWRITE), ("send", f"{gm.mention}\n\nWelcome aboard.")]
        assert "**Transaction Channel**\n#hex-systems-transactions\nPosted in #hex-systems-transactions" in _final_card(interaction)

    async def test_an_existing_transaction_channel_is_reused_and_opened_to_the_gm(self, gm, gm_role, monkeypatch):
        guild = self._guild(gm_role)
        existing = self._channel("hex-systems-transactions", MagicMock(spec=discord.CategoryChannel), guild.events)

        await self.run(guild, gm, monkeypatch, existing_channel=existing)

        guild.create_text_channel.assert_not_awaited()
        assert guild.events == [("grant", gm, GM_CHANNEL_OVERWRITE), ("send", f"{gm.mention}\n\nWelcome aboard.")]

    async def test_without_other_transaction_channels_the_franchise_is_still_created_and_staff_are_told(self, gm, gm_role, monkeypatch):
        guild = self._guild(gm_role)

        interaction = await self.run(guild, gm, monkeypatch)

        guild.create_text_channel.assert_not_awaited()
        assert guild.events == []
        card = _final_card(interaction)
        assert "## Franchise Created" in card
        assert "/admin sync transactionchannels" in card
