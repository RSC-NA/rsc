from datetime import datetime, UTC
from types import MethodType
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import discord
import pytest
from tests.memory_store import api_bot
from rscapi.models.ban_kind_enum import BanKindEnum
from rscapi.models.ban_state_enum import BanStateEnum
from rscapi.models.error_code_enum import ErrorCodeEnum
from rscapi.models.league_player import LeaguePlayer
from rscapi.models.franchise_gm import FranchiseGM
from rscapi.models.league_player_league import LeaguePlayerLeague
from rscapi.models.league_player_member import LeaguePlayerMember
from rscapi.models.league_player_status_enum import LeaguePlayerStatusEnum
from rscapi.models.member_ban import MemberBan
from rscapi.models.member_ban_result import MemberBanResult
from rscapi.models.name_change_history import NameChangeHistory
from rscapi.models.player_transaction_updates import PlayerTransactionUpdates
from rscapi.models.simple_member import SimpleMember
from rscapi.models.transaction_franchise import TransactionFranchise
from rscapi.models.transaction_response import TransactionResponse
from rscapi.models.transaction_response_type_enum import TransactionResponseTypeEnum
from rscapi.models.transaction_team import TransactionTeam

from rsc.utils import utils
from rsc.admin.members import AdminMembersMixIn
from rsc.embeds import SuccessEmbed
from rsc.enums import ACTIVE_STATUSES, INACTIVE_STATUSES, PlayerType, StaffPositions, Status, is_inactive_status
from rsc.franchises.franchises import StaffSeats
from rsc.transactions import TransactionMixIn
from rsc.views import ConfirmLayoutView

from .conftest import GUILD_ID
from .utils import api_error, command_callback, subcommands


NO_STAFF = StaffSeats(gm=None, agm=None)


def _create_mixin(**attrs):
    saved = AdminMembersMixIn.__abstractmethods__
    AdminMembersMixIn.__abstractmethods__ = frozenset()
    try:
        m = object.__new__(AdminMembersMixIn)
    finally:
        AdminMembersMixIn.__abstractmethods__ = saved
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


def _mock_interaction(guild):
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.response = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _role(position, *, id=1, arbiter=False, project_role=""):
    r = MagicMock()
    r.id = id
    r.position = position
    r.arbiter = arbiter
    r.project_role = project_role
    r.league = MagicMock()
    r.league.name = "RSC 3v3"
    return r


def _sent_embed(interaction):
    return interaction.followup.send.await_args.kwargs["embed"]


# The decorator turns the method into an app command, so reach through to the callback
CMD = command_callback(AdminMembersMixIn._member_elevated_roles_cmd)


NAMEHISTORY_CMD = command_callback(AdminMembersMixIn._member_namehistory_cmd)


def _history_entry(old_name="Old", new_name="New", date_changed=None, executor=None):
    h = MagicMock(spec=NameChangeHistory)
    h.old_name = old_name
    h.new_name = new_name
    h.date_changed = date_changed
    h.executor = executor
    return h


def _field(embed, name):
    return next(f.value for f in embed.fields if f.name == name)


class TestAdminNameHistoryCommand:
    async def test_sorts_undated_entries_without_crashing(self, mock_guild):
        """A null date_changed used to compare str against datetime and raise TypeError."""
        interaction = _mock_interaction(mock_guild)
        member = MagicMock(spec=discord.Member)
        history = [
            _history_entry("A", "B", datetime(2026, 1, 1, tzinfo=UTC)),
            _history_entry("C", "D", None),
            _history_entry("E", "F", datetime(2026, 6, 1, tzinfo=UTC)),
        ]
        mixin = _create_mixin(name_history=AsyncMock(return_value=history))

        await NAMEHISTORY_CMD(mixin, interaction, member)

        embed = _sent_embed(interaction)
        # Newest first, undated pushed to the end.
        assert _field(embed, "Old Name") == "E\nA\nC"
        assert _field(embed, "New Name") == "F\nB\nD"

    async def test_null_names_do_not_crash_join(self, mock_guild):
        """old_name/new_name are Optional in the API model; a None used to TypeError."""
        interaction = _mock_interaction(mock_guild)
        member = MagicMock(spec=discord.Member)
        mixin = _create_mixin(name_history=AsyncMock(return_value=[_history_entry(None, None, None)]))

        await NAMEHISTORY_CMD(mixin, interaction, member)

        embed = _sent_embed(interaction)
        assert _field(embed, "Old Name") == "None"
        assert _field(embed, "New Name") == "None"

    async def test_executor_renders_discord_id_only(self, mock_guild):
        """Never fall back to rsc_name -- a name is not a stable identity."""
        interaction = _mock_interaction(mock_guild)
        member = MagicMock(spec=discord.Member)
        with_id = MagicMock(discord_id=4242, rsc_name="AdminGuy")
        name_only = MagicMock(discord_id=None, rsc_name="AdminGuy")
        history = [
            _history_entry("A", "B", None, executor=with_id),
            _history_entry("C", "D", None, executor=name_only),
            _history_entry("E", "F", None, executor=None),
        ]
        mixin = _create_mixin(name_history=AsyncMock(return_value=history))

        await NAMEHISTORY_CMD(mixin, interaction, member)

        assert _field(_sent_embed(interaction), "Changed By") == "<@!4242>\nNone\nNone"


class TestAdminElevatedRolesCommand:
    async def test_registered_under_admin_members(self):
        cmds = subcommands(AdminMembersMixIn._members)
        assert "elevatedroles" in cmds
        assert [p.name for p in cmds["elevatedroles"].parameters] == ["member"]

    async def test_displays_each_role_as_a_field(self, mock_guild, mock_member):
        roles = [
            _role("NUMS", id=7, project_role="Numbers Cruncher"),
            _role("ADM", id=9, arbiter=True),
        ]
        mixin = _create_mixin(member_elevated_roles=AsyncMock(return_value=roles))
        interaction = _mock_interaction(mock_guild)

        await CMD(mixin, interaction, mock_member)

        embed = _sent_embed(interaction)
        assert embed.title == "Elevated Roles"
        assert "RSC 3v3" in embed.description
        assert [f.name for f in embed.fields] == ["Numbers", "Admin"]

        numbers, admin = embed.fields
        assert "**Role ID:** 7" in numbers.value
        assert "**Project Role:** Numbers Cruncher" in numbers.value
        assert "**Arbiter:** No" in numbers.value
        assert "**Arbiter:** Yes" in admin.value
        # GM/AGM are FranchiseStaff now and must not be reported here
        assert "GM" not in numbers.value

    async def test_no_roles_reports_empty(self, mock_guild, mock_member):
        mixin = _create_mixin(member_elevated_roles=AsyncMock(return_value=[]))
        interaction = _mock_interaction(mock_guild)

        await CMD(mixin, interaction, mock_member)

        embed = _sent_embed(interaction)
        assert "no elevated roles" in embed.description
        assert embed.fields == []

    async def test_unknown_position_falls_back_to_raw_value(self, mock_guild, mock_member):
        """A position the local enum has not caught up with must not crash the command."""
        mixin = _create_mixin(member_elevated_roles=AsyncMock(return_value=[_role("BOGUS")]))
        interaction = _mock_interaction(mock_guild)

        await CMD(mixin, interaction, mock_member)

        embed = _sent_embed(interaction)
        assert embed.fields[0].name == "BOGUS (unrecognized)"

    async def test_null_position_is_handled(self, mock_guild, mock_member):
        mixin = _create_mixin(member_elevated_roles=AsyncMock(return_value=[_role(None)]))
        interaction = _mock_interaction(mock_guild)

        await CMD(mixin, interaction, mock_member)

        assert _sent_embed(interaction).fields[0].name == "Unknown"

    async def test_api_error_returns_error_embed(self, mock_guild, mock_member):
        exc = api_error(500, "Error")
        mixin = _create_mixin(member_elevated_roles=AsyncMock(side_effect=exc))
        interaction = _mock_interaction(mock_guild)

        await CMD(mixin, interaction, mock_member)

        assert _sent_embed(interaction).title == "API Error"

    async def test_bypasses_permission_cache(self, mock_guild, mock_member):
        """Must hit the API directly so admins always see current truth."""
        mixin = _create_mixin(member_elevated_roles=AsyncMock(return_value=[]))
        mixin.elevated_positions = AsyncMock()
        interaction = _mock_interaction(mock_guild)

        await CMD(mixin, interaction, mock_member)

        mixin.member_elevated_roles.assert_awaited_once_with(mock_guild, mock_member.id)
        mixin.elevated_positions.assert_not_awaited()

    async def test_no_guild_is_noop(self, mock_member):
        mixin = _create_mixin(member_elevated_roles=AsyncMock())
        interaction = _mock_interaction(None)

        assert await CMD(mixin, interaction, mock_member) is None
        mixin.member_elevated_roles.assert_not_awaited()


NOTINSERVER_CMD = command_callback(AdminMembersMixIn._admin_member_notinserver_cmd)


def _league_player(name, discord_id, status, *, lp_id=1, tier="Elite", franchise="Some Franchise"):
    lp = MagicMock()
    lp.id = lp_id
    lp.status = status.value if isinstance(status, Status) else status
    lp.tier = MagicMock()
    # `name` cannot go through the MagicMock constructor -- it configures the mock
    # rather than setting the attribute.
    lp.tier.name = tier
    lp.team = MagicMock()
    lp.team.franchise = MagicMock()
    lp.team.franchise.name = franchise
    lp.player = MagicMock()
    lp.player.name = name
    lp.player.discord_id = discord_id
    return lp


def _paged_players(players):
    """Stub for `paged_players`, which is an async generator rather than a coroutine."""

    def _stub(*args, **kwargs):
        async def _gen():
            for p in players:
                yield p

        return _gen()

    return _stub


def _notinserver_mixin(players, **attrs):
    season = MagicMock()
    season.id = 42
    season.number = 21
    defaults = {
        "current_season": AsyncMock(return_value=season),
        "_ensure_chunked": AsyncMock(return_value=True),
        "total_players": AsyncMock(return_value=len(players)),
        "paged_players": _paged_players(players),
    }
    return _create_mixin(**{**defaults, **attrs})


def _notinserver_interaction(guild):
    interaction = _mock_interaction(guild)
    interaction.edit_original_response = AsyncMock()
    return interaction


def _report_embed(interaction):
    """The summary embed. Unlike `_sent_embed`, the last send here is a code block."""
    for call in interaction.followup.send.await_args_list:
        if "embed" in call.kwargs:
            return call.kwargs["embed"]
    raise AssertionError("no embed was sent")


def _reported_ids(interaction):
    """Discord IDs in the bulkretire code block, or [] if no report was sent."""
    for call in interaction.followup.send.await_args_list:
        content = call.kwargs.get("content") or ""
        if "bulkretire" in content:
            return [line for line in content.splitlines() if line.isdigit()]
    return []


@pytest.fixture(autouse=True)
def _safe_defer():
    # The command bails when `safe_defer` is falsy, and a bare MagicMock cannot be awaited.
    with patch("rsc.admin.members.utils.safe_defer", AsyncMock(return_value=True)) as m:
        yield m


class TestActiveStatuses:
    def test_excludes_only_former_banned_dropped(self):
        assert {Status.FORMER, Status.BANNED, Status.DROPPED} == INACTIVE_STATUSES

    def test_active_is_every_other_status(self):
        assert frozenset(Status) - INACTIVE_STATUSES == ACTIVE_STATUSES
        assert Status.DRAFT_ELIGIBLE in ACTIVE_STATUSES
        assert Status.PERM_FA in ACTIVE_STATUSES
        assert Status.FORMER not in ACTIVE_STATUSES

    @pytest.mark.parametrize("status", [*sorted(INACTIVE_STATUSES), *sorted(s.value for s in INACTIVE_STATUSES), LeaguePlayerStatusEnum.DR])
    def test_is_inactive_status_accepts_any_status_flavour(self, status):
        """The API hands back its own enum, our mirror, or a bare string depending on the call."""
        assert is_inactive_status(status)

    @pytest.mark.parametrize("status", [Status.ROSTERED, Status.FREE_AGENT, "RO", None, "", "??"])
    def test_is_inactive_status_rejects_active_and_unknown(self, status):
        """An unknown status must never read as retired."""
        assert not is_inactive_status(status)


class TestAdminNotInServerCommand:
    async def test_registered_under_admin_members(self):
        cmds = subcommands(AdminMembersMixIn._members)
        assert "notinserver" in cmds
        assert [p.name for p in cmds["notinserver"].parameters] == ["status"]

    async def test_inactive_statuses_are_skipped(self, mock_guild):
        """Former/Banned/Dropped players are noise even though they are not in the server."""
        players = [_league_player(s.name, 100 + i, s) for i, s in enumerate(sorted(INACTIVE_STATUSES))]
        mixin = _notinserver_mixin(players)
        interaction = _notinserver_interaction(mock_guild)
        mock_guild.fetch_member = AsyncMock()

        await NOTINSERVER_CMD(mixin, interaction)

        mock_guild.fetch_member.assert_not_awaited()
        assert _report_embed(interaction).fields[0].value == "0"

    async def test_player_in_server_is_not_reported(self, mock_guild, mock_member):
        mixin = _notinserver_mixin([_league_player("Present", 111, Status.ROSTERED)])
        interaction = _notinserver_interaction(mock_guild)
        mock_guild.get_member = MagicMock(return_value=mock_member)
        mock_guild.fetch_member = AsyncMock()

        await NOTINSERVER_CMD(mixin, interaction)

        mock_guild.fetch_member.assert_not_awaited()
        assert _reported_ids(interaction) == []

    async def test_player_absent_from_discord_is_reported(self, mock_guild):
        mixin = _notinserver_mixin([_league_player("Gone", 222, Status.ROSTERED)])
        interaction = _notinserver_interaction(mock_guild)
        mock_guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Unknown Member"))

        await NOTINSERVER_CMD(mixin, interaction)

        embed = _report_embed(interaction)
        assert embed.title == "League Players Not In Server"
        assert embed.fields[0].name == "Not In Server"
        assert embed.fields[0].value == "1"
        assert "No players were retired" in embed.footer.text
        assert _reported_ids(interaction) == ["222"]

    async def test_cache_miss_confirmed_by_fetch_is_not_reported(self, mock_guild, mock_member):
        """The false positive guard: a cold cache entry must not retire a present player."""
        mixin = _notinserver_mixin([_league_player("Uncached", 333, Status.FREE_AGENT)])
        interaction = _notinserver_interaction(mock_guild)
        mock_guild.fetch_member = AsyncMock(return_value=mock_member)

        await NOTINSERVER_CMD(mixin, interaction)

        mock_guild.fetch_member.assert_awaited_once_with(333)
        assert _report_embed(interaction).fields[0].value == "0"
        assert _reported_ids(interaction) == []

    async def test_missing_discord_id_is_bucketed_not_spammed(self, mock_guild):
        mixin = _notinserver_mixin([_league_player("NoId", None, Status.ROSTERED, lp_id=77)])
        interaction = _notinserver_interaction(mock_guild)
        mock_guild.fetch_member = AsyncMock()

        await NOTINSERVER_CMD(mixin, interaction)

        # One embed, no per-player error followup.
        assert interaction.followup.send.await_count == 1
        embed = _report_embed(interaction)
        assert embed.fields[1].name == "No Discord ID"
        assert embed.fields[1].value == "1"
        assert "NoId (league player 77)" in next(f.value for f in embed.fields if f.name == "Missing Discord ID")

    async def test_explicit_status_override_reports_that_status(self, mock_guild):
        players = [
            _league_player("Former", 444, Status.FORMER),
            _league_player("Rostered", 555, Status.ROSTERED),
        ]
        mixin = _notinserver_mixin(players)
        interaction = _notinserver_interaction(mock_guild)
        mock_guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Unknown Member"))

        await NOTINSERVER_CMD(mixin, interaction, Status.FORMER)

        assert _reported_ids(interaction) == ["444"]
        assert "**Former Player** status" in _report_embed(interaction).description

    async def test_no_current_season_aborts(self, mock_guild):
        mixin = _notinserver_mixin([], current_season=AsyncMock(return_value=None))
        interaction = _notinserver_interaction(mock_guild)

        await NOTINSERVER_CMD(mixin, interaction)

        assert _report_embed(interaction).title == "Error"
        mixin.total_players.assert_not_awaited()

    async def test_unchunked_guild_aborts(self, mock_guild):
        mixin = _notinserver_mixin([], _ensure_chunked=AsyncMock(return_value=False))
        interaction = _notinserver_interaction(mock_guild)

        await NOTINSERVER_CMD(mixin, interaction)

        embed = _report_embed(interaction)
        assert embed.title == "Error"
        assert "not be trustworthy" in embed.description
        mixin.total_players.assert_not_awaited()

    async def test_api_error_returns_error_embed(self, mock_guild):
        exc = api_error(500, "Error")
        mixin = _notinserver_mixin([], total_players=AsyncMock(side_effect=exc))
        interaction = _notinserver_interaction(mock_guild)

        await NOTINSERVER_CMD(mixin, interaction)

        assert _report_embed(interaction).title == "API Error"

    async def test_scopes_query_to_current_season_id(self, mock_guild):
        """`season` takes an id. Passing a season *number* silently returns nothing."""
        mixin = _notinserver_mixin([])
        mixin.paged_players = MagicMock(side_effect=_paged_players([]))
        interaction = _notinserver_interaction(mock_guild)

        await NOTINSERVER_CMD(mixin, interaction)

        assert mixin.paged_players.call_args.kwargs["season"] == 42
        assert "season_number" not in mixin.paged_players.call_args.kwargs
        mixin.total_players.assert_awaited_once_with(mock_guild, season=42)

    async def test_no_guild_is_noop(self):
        mixin = _notinserver_mixin([])
        interaction = _notinserver_interaction(None)

        assert await NOTINSERVER_CMD(mixin, interaction) is None
        mixin.current_season.assert_not_awaited()


class TestStaffPositionsFullName:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("TM", "Transactions"),
            ("TMH", "Transactions Head"),
            ("FRAN", "Franchise Manager"),
            ("NH", "Numbers Head"),
            ("NUMS", "Numbers"),
            ("MMR", "MMR Puller"),
            ("ADM", "Admin"),
        ],
    )
    def test_full_name_matches_api_description(self, value, expected):
        assert StaffPositions(value).full_name == expected

    def test_every_position_has_a_readable_name(self):
        """No position may render as a bare enum member name (e.g. 'NUMBERS_HEAD')."""
        for p in StaffPositions:
            assert p.full_name, f"{p.name} has no full_name"
            assert "_" not in p.full_name, f"{p.name} renders unformatted: {p.full_name}"


BAN_CMD = command_callback(AdminMembersMixIn._member_ban_cmd)
UNBAN_CMD = command_callback(AdminMembersMixIn._member_unban_cmd)
BANS_CMD = command_callback(AdminMembersMixIn._member_bans_cmd)

EASTERN = ZoneInfo("America/New_York")
ADMIN_ID = 999
PLAYER_ID = 111
GM_ID = 555
THREES = LeaguePlayerLeague(id=1, name="RSC 3v3", guild_id=GUILD_ID)
TWOS = LeaguePlayerLeague(id=2, name="RSC 2v2", guild_id=2)


def _player() -> MagicMock:
    player = MagicMock(spec=discord.User)
    player.id = PLAYER_ID
    player.mention = f"<@{PLAYER_ID}>"
    return player


def _ban(**fields) -> MemberBan:
    return MemberBan.model_validate(
        {
            "id": 1,
            "member": SimpleMember(rsc_name="Nimbus", rsc_id="RSC000201", discord_id=PLAYER_ID),
            "kind": BanKindEnum.LG,
            "note": "",
            "banned_at": datetime(2026, 6, 1, tzinfo=UTC),
            "expires_at": None,
            "banned_by": None,
            "lifted_at": None,
            "lifted_by": None,
            "lift_note": "",
            "state": BanStateEnum.ACTIVE,
            **fields,
        }
    )


def _ban_release(team: str = "Waves", franchise: str = "Hex", league: LeaguePlayerLeague = THREES) -> TransactionResponse:
    """The API's record of a ban releasing the player from `team`, shaped as rscapi 2.6.0 returns it."""
    released = LeaguePlayer.model_construct(
        league=league,
        player=LeaguePlayerMember(name="Nimbus", rsc_id="RSC000201", discord_id=PLAYER_ID),
        status=LeaguePlayerStatusEnum.BN,
    )
    return TransactionResponse.model_construct(
        id=7,
        type=TransactionResponseTypeEnum.BAN,
        notes="Released: league ban",
        player_updates=[
            PlayerTransactionUpdates.model_construct(
                player=released, old_team=TransactionTeam(id=31, team_season_id=None, name=team, tier="Premier"), new_team=None
            )
        ],
        first_franchise=TransactionFranchise.model_construct(name=franchise, gm=FranchiseGM(rsc_name="Gm", discord_id=GM_ID), prefix="HX"),
    )


def _banned(*releases: TransactionResponse, expires_at: datetime | None = None) -> MemberBanResult:
    return MemberBanResult(ban=_ban(note="Smurfing", expires_at=expires_at), transactions=list(releases))


def _ban_mixin(**attrs):
    """The ban command's cog in the 3v3 server, with the real transaction card builder and announcer posting to `transactions_channel`."""
    transactions_channel = MagicMock(spec=discord.TextChannel)
    transactions_channel.send = AsyncMock()
    defaults = {
        "bot": api_bot(GUILD_ID, url=None, league=THREES.id),
        "timezone": AsyncMock(return_value=EASTERN),
        "ban_member": AsyncMock(return_value=_banned()),
        "unban_member": AsyncMock(return_value=_ban(state=BanStateEnum.LIFTED)),
        "member_bans": AsyncMock(return_value=[]),
        "_best_effort_sync_member": AsyncMock(),
        "_trans_channel": AsyncMock(return_value=transactions_channel),
        "transactions_channel": transactions_channel,
    }
    mixin = _create_mixin(**{**defaults, **attrs})
    for name in ("build_transaction_card", "announce_transaction", "league_player_from_transaction"):
        setattr(mixin, name, MethodType(getattr(TransactionMixIn, name), mixin))
    return mixin


def _posted_texts(send: AsyncMock) -> list[list[str]]:
    """The text of each message sent to a channel, one list of TextDisplay contents per message."""
    return [_texts(call.kwargs["view"]) for call in send.await_args_list]


def _http_error(text: str) -> discord.HTTPException:
    response = MagicMock(status=403, reason="Forbidden")
    return discord.HTTPException(response, text)


class BanAdmin:
    """Plays the admin: answers the ban confirm with `click` and keeps every message shown, in order."""

    def __init__(self, guild, *, click: str | None = "Ban"):
        self.click = click
        self.shown: list[tuple[discord.ui.LayoutView, bool | None]] = []
        self.interaction = _mock_interaction(guild)
        self.interaction.user = MagicMock(spec=discord.Member)
        self.interaction.user.id = ADMIN_ID
        self.interaction.response.is_done = MagicMock(return_value=False)
        self.interaction.response.send_message = AsyncMock(side_effect=self._shown)
        self.interaction.followup.send = AsyncMock(side_effect=self._shown)
        self.interaction.edit_original_response = AsyncMock(side_effect=self._shown)
        self.click_reply = MagicMock(spec=discord.Interaction)
        self.click_reply.user = self.interaction.user
        self.click_reply.response = MagicMock()
        self.click_reply.response.edit_message = AsyncMock()

    async def _shown(self, *args, view, ephemeral=None, **kwargs):
        self.shown.append((view, ephemeral))
        if isinstance(view, ConfirmLayoutView):
            self.interaction.response.is_done.return_value = True
            if self.click is None:
                view.stop()
                return
            button = next(b for b in view.walk_children() if isinstance(b, discord.ui.Button) and b.label == self.click)
            await button.callback(self.click_reply)

    @property
    def confirm(self) -> ConfirmLayoutView:
        [view] = [v for v, _ in self.shown if isinstance(v, ConfirmLayoutView)]
        return view

    @property
    def last(self) -> discord.ui.LayoutView:
        return self.shown[-1][0]


def _texts(view: discord.ui.LayoutView) -> list[str]:
    return [c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay)]


def _accent(view: discord.ui.LayoutView) -> discord.Colour | int | None:
    [container] = view.children
    assert isinstance(container, discord.ui.Container)
    return container.accent_colour


class TestAdminBanCommands:
    def test_registered_under_admin_members(self):
        cmds = subcommands(AdminMembersMixIn._members)
        assert [p.name for p in cmds["ban"].parameters] == ["player", "note", "expires"]
        assert [p.name for p in cmds["unban"].parameters] == ["player", "note"]
        assert [p.name for p in cmds["bans"].parameters] == ["player"]
        assert [p.required for p in cmds["ban"].parameters] == [True, True, False]

    async def test_ban_sends_the_note_admin_and_end_date_at_midnight_guild_time(self, mock_guild):
        mixin = _ban_mixin()
        admin = BanAdmin(mock_guild)

        await BAN_CMD(mixin, admin.interaction, _player(), "Smurfing", datetime.fromisoformat("2099-01-05"))

        mixin.ban_member.assert_awaited_once_with(
            mock_guild, PLAYER_ID, note="Smurfing", expires_at=datetime(2099, 1, 5, tzinfo=EASTERN), executor=ADMIN_ID
        )

    async def test_confirm_warns_what_the_ban_does_and_does_not_undo(self, mock_guild):
        admin = BanAdmin(mock_guild)

        await BAN_CMD(_ban_mixin(), admin.interaction, _player(), "Smurfing")

        prompt = "\n".join(_texts(admin.confirm))
        assert "**Ends:** Permanent" in prompt
        assert "All their current and upcoming league player rows become Banned" in prompt
        assert "any team they are on releases them" in prompt
        assert "Releases in this league are announced in this server's transactions channel like a cut" in prompt
        assert "An unban restores neither their statuses nor their roster spot" in prompt
        ban_button = next(b for b in admin.confirm.walk_children() if isinstance(b, discord.ui.Button) and b.label == "Ban")
        assert ban_button.style == discord.ButtonStyle.danger
        assert all(ephemeral for _, ephemeral in admin.shown if ephemeral is not None)

    async def test_success_lists_released_rows_and_syncs_a_member_in_the_server(self, mock_guild, mock_member):
        ends = datetime(2099, 1, 5, 5, tzinfo=UTC)
        mixin = _ban_mixin(ban_member=AsyncMock(return_value=_banned(_ban_release(), expires_at=ends)))
        mock_guild.get_member = MagicMock(side_effect=lambda i: mock_member if i == PLAYER_ID else None)
        admin = BanAdmin(mock_guild)

        await BAN_CMD(mixin, admin.interaction, _player(), "Smurfing", datetime.fromisoformat("2099-01-05"))

        title, body = _texts(admin.last)
        assert title == "## Member Banned"
        assert f"**Ends:** <t:{int(ends.timestamp())}:D>" in body
        assert "**Note:** Smurfing" in body
        assert "**Released**\n- RSC 3v3 · Premier · Waves · Hex" in body
        assert "Announcement failed" not in body
        assert _accent(admin.last) == discord.Colour.green()
        mixin._best_effort_sync_member.assert_awaited_once_with(mock_guild, mock_member)

    async def test_each_release_is_announced_as_a_plain_released_card(self, mock_guild):
        mixin = _ban_mixin(ban_member=AsyncMock(return_value=_banned(_ban_release())))

        await BAN_CMD(mixin, BanAdmin(mock_guild).interaction, _player(), "Smurfing")

        send = mixin.transactions_channel.send
        [card] = _posted_texts(send)
        assert card[:3] == ["-# RELEASED · Premier", "## Nimbus", "leaves **Waves** · Hex"]
        assert f"**Player** <@{PLAYER_ID}> · **GM** <@{GM_ID}>" in card
        assert "Released.png" in [f.filename for f in send.await_args.kwargs["files"]]
        assert "ban" not in "\n".join(card).lower()

    async def test_a_failed_announcement_does_not_stop_the_others_or_the_result(self, mock_guild, mock_member):
        releases = _banned(_ban_release(team="Waves"), _ban_release(team="Tides", franchise="Surf"))
        mixin = _ban_mixin(ban_member=AsyncMock(return_value=releases))
        mixin.transactions_channel.send.side_effect = [_http_error("Missing Permissions"), None]
        mock_guild.get_member = MagicMock(return_value=mock_member)
        admin = BanAdmin(mock_guild)

        await BAN_CMD(mixin, admin.interaction, _player(), "Smurfing")

        [_failed, posted] = _posted_texts(mixin.transactions_channel.send)
        assert posted[2] == "leaves **Tides** · Surf"
        title, body = _texts(admin.last)
        assert title == "## Member Banned"
        assert "- RSC 3v3 · Premier · Waves · Hex\n- RSC 3v3 · Premier · Tides · Surf" in body
        assert "Announcement failed for Waves: 403 Forbidden (error code: 0): Missing Permissions" in body
        assert "Announcement failed for Tides" not in body
        mixin._best_effort_sync_member.assert_awaited_once_with(mock_guild, mock_member)

    async def test_only_this_leagues_release_is_announced_but_every_release_is_listed(self, mock_guild):
        releases = _banned(_ban_release(team="Waves"), _ban_release(team="Duos", franchise="Pair", league=TWOS))
        mixin = _ban_mixin(ban_member=AsyncMock(return_value=releases))
        admin = BanAdmin(mock_guild)

        await BAN_CMD(mixin, admin.interaction, _player(), "Smurfing")

        [card] = _posted_texts(mixin.transactions_channel.send)
        assert card[2] == "leaves **Waves** · Hex"
        body = _texts(admin.last)[1]
        assert "**Released**\n- RSC 3v3 · Premier · Waves · Hex\n- RSC 2v2 · Premier · Duos · Pair" in body
        assert "Announcement failed" not in body

    async def test_a_release_without_the_players_update_is_listed_but_not_announced(self, mock_guild):
        release = _ban_release()
        release.player_updates = []
        mixin = _ban_mixin(ban_member=AsyncMock(return_value=_banned(release)))
        admin = BanAdmin(mock_guild)

        await BAN_CMD(mixin, admin.interaction, _player(), "Smurfing")

        mixin.transactions_channel.send.assert_not_awaited()
        title, body = _texts(admin.last)
        assert title == "## Member Banned"
        assert body.endswith("**Released**\n- Hex")
        assert "Announcement failed" not in body

    async def test_ban_with_no_releases_shows_no_released_section_and_announces_nothing(self, mock_guild):
        mixin = _ban_mixin()
        admin = BanAdmin(mock_guild)

        await BAN_CMD(mixin, admin.interaction, _player(), "Smurfing")

        assert "Released" not in _texts(admin.last)[1]
        mixin.transactions_channel.send.assert_not_awaited()

    async def test_member_who_left_the_server_is_banned_without_a_sync(self, mock_guild):
        mixin = _ban_mixin(ban_member=AsyncMock(return_value=_banned(_ban_release())))
        admin = BanAdmin(mock_guild)

        await BAN_CMD(mixin, admin.interaction, _player(), "Smurfing")

        mixin.ban_member.assert_awaited_once()
        mixin._best_effort_sync_member.assert_not_awaited()
        mixin.transactions_channel.send.assert_awaited_once()

    async def test_cancel_bans_no_one(self, mock_guild):
        mixin = _ban_mixin()
        admin = BanAdmin(mock_guild, click="Cancel")

        await BAN_CMD(mixin, admin.interaction, _player(), "Smurfing")

        mixin.ban_member.assert_not_awaited()
        cancelled = admin.click_reply.response.edit_message.await_args.kwargs["view"]
        assert _accent(cancelled) == discord.Colour.red()

    async def test_timeout_bans_no_one(self, mock_guild):
        mixin = _ban_mixin()

        await BAN_CMD(mixin, BanAdmin(mock_guild, click=None).interaction, _player(), "Smurfing")

        mixin.ban_member.assert_not_awaited()

    async def test_past_end_date_is_refused_before_the_confirm(self, mock_guild):
        mixin = _ban_mixin()
        admin = BanAdmin(mock_guild)

        await BAN_CMD(mixin, admin.interaction, _player(), "Smurfing", datetime.fromisoformat("2020-01-01"))

        [(view, ephemeral)] = admin.shown
        assert _texts(view) == ["## Ban Not Saved", "The end date must be in the future."]
        assert _accent(view) == discord.Colour.red()
        assert ephemeral is True
        mixin.ban_member.assert_not_awaited()

    async def test_already_banned_shows_the_conflict(self, mock_guild):
        exc = api_error(409, "This member is already banned.", code=ErrorCodeEnum.MEMBER_ALREADY_BANNED)
        mixin = _ban_mixin(ban_member=AsyncMock(side_effect=exc))
        admin = BanAdmin(mock_guild)

        await BAN_CMD(mixin, admin.interaction, _player(), "Smurfing")

        assert _texts(admin.last) == ["## Ban Failed", "This member is already banned."]
        assert _accent(admin.last) == discord.Colour.red()
        mixin._best_effort_sync_member.assert_not_awaited()

    async def test_unban_says_they_can_sign_up_again_and_syncs(self, mock_guild, mock_member):
        mixin = _ban_mixin()
        mock_guild.get_member = MagicMock(return_value=mock_member)
        admin = BanAdmin(mock_guild)

        await UNBAN_CMD(mixin, admin.interaction, _player(), "Appeal accepted")

        mixin.unban_member.assert_awaited_once_with(mock_guild, PLAYER_ID, note="Appeal accepted", executor=ADMIN_ID)
        [(view, ephemeral)] = admin.shown
        assert _texts(view) == ["## Member Unbanned", f"<@{PLAYER_ID}> is no longer banned and can sign up again."]
        assert _accent(view) == discord.Colour.green()
        assert ephemeral is True
        mixin._best_effort_sync_member.assert_awaited_once_with(mock_guild, mock_member)

    async def test_unban_of_someone_not_banned_shows_the_conflict(self, mock_guild):
        exc = api_error(409, "This member is not banned.", code=ErrorCodeEnum.MEMBER_NOT_BANNED)
        mixin = _ban_mixin(unban_member=AsyncMock(side_effect=exc))
        admin = BanAdmin(mock_guild)

        await UNBAN_CMD(mixin, admin.interaction, _player())

        [(view, ephemeral)] = admin.shown
        assert _texts(view) == ["## Unban Failed", "This member is not banned."]
        assert _accent(view) == discord.Colour.red()
        assert ephemeral is True
        mixin._best_effort_sync_member.assert_not_awaited()

    async def test_history_shows_each_ban_newest_first_with_lift_details(self, mock_guild):
        banned_at = datetime(2026, 6, 1, tzinfo=UTC)
        lifted_at = datetime(2026, 7, 1, tzinfo=UTC)
        bans = [
            _ban(
                state=BanStateEnum.ACTIVE,
                note="Second offence",
                banned_at=banned_at,
                banned_by=SimpleMember(rsc_id="RSC000001", discord_id=ADMIN_ID),
            ),
            _ban(
                state=BanStateEnum.LIFTED,
                note="First offence",
                banned_at=banned_at,
                expires_at=datetime(2026, 9, 1, tzinfo=UTC),
                banned_by=SimpleMember(rsc_name="WebAdmin", rsc_id="RSC000002"),
                lifted_at=lifted_at,
                lifted_by=SimpleMember(rsc_id="RSC000001", discord_id=ADMIN_ID),
                lift_note="Appeal accepted",
            ),
        ]
        admin = BanAdmin(mock_guild)

        await BANS_CMD(_ban_mixin(member_bans=AsyncMock(return_value=bans)), admin.interaction, _player())

        [(view, ephemeral)] = admin.shown
        _title, _who, newest, oldest = _texts(view)
        assert newest.startswith(f"**Active** · banned <t:{int(banned_at.timestamp())}:D> by <@{ADMIN_ID}>")
        assert "**Ends:** Permanent" in newest
        assert "**Note:** Second offence" in newest
        assert "Lifted" not in newest
        assert oldest.startswith("**Lifted** · banned")
        assert "by WebAdmin" in oldest
        assert f"**Lifted:** <t:{int(lifted_at.timestamp())}:D> by <@{ADMIN_ID}>" in oldest
        assert "**Lift Note:** Appeal accepted" in oldest
        assert ephemeral is True

    async def test_history_of_a_member_never_banned_says_so(self, mock_guild):
        admin = BanAdmin(mock_guild)

        await BANS_CMD(_ban_mixin(), admin.interaction, _player())

        [(view, ephemeral)] = admin.shown
        assert _texts(view) == ["## Ban History", f"<@{PLAYER_ID}> has never been banned."]
        assert ephemeral is True


class TestAdminSignupDevLeagueRole:
    """`/admin members signup` records a Dev League grant only when the new row's status gives the role."""

    @staticmethod
    async def _signup(store, guild, member, status, staff=NO_STAFF):
        row = LeaguePlayer.model_construct(status=LeaguePlayerStatusEnum(status.value))
        mixin = _create_mixin(store=store, signup=AsyncMock(return_value=row), staff_of=AsyncMock(return_value=staff))
        interaction = _mock_interaction(guild)
        interaction.user = MagicMock(spec=discord.Member)
        update = AsyncMock()
        with patch("rsc.admin.members.update_league_player_discord", update):
            await command_callback(AdminMembersMixIn._admin_member_signup_cmd)(mixin, interaction, PlayerType.NEW, member)
        (synced,) = update.await_args_list
        return synced.kwargs

    async def test_a_draft_eligible_sign_up_is_granted_once(self, store, mock_guild, mock_member):
        assert (await self._signup(store, mock_guild, mock_member, Status.DRAFT_ELIGIBLE))["devleague"] is True
        assert (await self._signup(store, mock_guild, mock_member, Status.DRAFT_ELIGIBLE))["devleague"] is False

    async def test_a_permfa_in_waiting_sign_up_records_no_grant(self, store, mock_guild, mock_member):
        assert (await self._signup(store, mock_guild, mock_member, Status.PERMFA_W))["devleague"] is False
        assert not await store.devleague_roles.contains(mock_guild.id, mock_member.id)

    async def test_a_gm_who_signs_up_is_synced_as_the_gm_of_their_franchise(self, store, mock_guild, mock_member):
        franchise = MagicMock()
        synced = await self._signup(store, mock_guild, mock_member, Status.DRAFT_ELIGIBLE, StaffSeats(gm=franchise, agm=None))
        assert synced["gm_franchise"] is franchise


class TestAdminChangeNameOfAGM:
    """`/admin members changename` on a GM renames their franchise role before the role sync looks it up by the new name."""

    async def test_an_unsigned_gm_rename_syncs_against_the_renamed_franchise_role(self, mock_guild):
        frole = MagicMock(spec=discord.Role)
        frole.name = "Pawverse (Makaveli)"

        async def _rename(*, name, reason=None):
            frole.name = name

        frole.edit = AsyncMock(side_effect=_rename)
        frole.guild.get_role = MagicMock(return_value=frole)
        mock_guild.roles = [frole]

        member = MagicMock(spec=discord.Member)
        member.id = 310146268766928897
        member.roles = [frole]

        franchise = MagicMock()
        franchise.name = "Pawverse"
        franchise.gm = MagicMock()
        franchise.gm.rsc_name = "logixaal"

        mixin = _create_mixin(
            bot=MagicMock(wait_for=AsyncMock()),
            change_member_name=AsyncMock(),
            players=AsyncMock(return_value=[_league_player("logixaal", member.id, Status.UNSIGNED_GM)]),
            tiers=AsyncMock(return_value=[]),
            staff_of=AsyncMock(return_value=StaffSeats(gm=franchise, agm=None)),
        )
        interaction = _mock_interaction(mock_guild)
        interaction.user = MagicMock(spec=discord.Member)

        async def _sync(*, guild, gm_franchise, **_):
            await utils.franchise_role_from_model(guild, franchise=gm_franchise)

        with patch("rsc.admin.members.update_league_player_discord", AsyncMock(side_effect=_sync)):
            await command_callback(AdminMembersMixIn._member_changename)(mixin, interaction, member, "logixaal")

        [embed] = [c.kwargs["embed"] for c in interaction.followup.send.await_args_list]
        assert isinstance(embed, SuccessEmbed), embed.description
        assert frole.name == "Pawverse (logixaal)"
