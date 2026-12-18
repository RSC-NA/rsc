"""The confirm cards of `/admin sync players`, `freeagent`, `drafteligible`, `tiers` and `franchiseroles`."""

import itertools
from collections.abc import Sequence
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from rscapi.models.franchise_gm import FranchiseGM
from rscapi.models.tier import Tier

from rsc import const
from rsc.admin.sync import AdminSyncMixIn
from rsc.admin.sync_job import SyncHolder, hold_guild
from rsc.enums import Status
from rsc.franchises.franchises import FranchiseStaff
from rsc.transactions.writer import SyncKind
from rsc.views import Choice

from .sync_fakes import (
    TIERS,
    discord_requests,
    franchise_list,
    last_card,
    league_player,
    prompts,
    summary_card,
    sync_guild,
    sync_interaction,
    sync_member,
    view_text,
)
from .utils import command_callback


def _mixin(**attrs):
    saved = AdminSyncMixIn.__abstractmethods__
    AdminSyncMixIn.__abstractmethods__ = frozenset()
    try:
        mixin = object.__new__(AdminSyncMixIn)
    finally:
        AdminSyncMixIn.__abstractmethods__ = saved
    for name, value in attrs.items():
        setattr(mixin, name, value)
    return mixin


async def _rows(*rows):
    for row in rows:
        yield row


def _container(view: discord.ui.LayoutView) -> discord.ui.Container:
    (container,) = view.children
    assert isinstance(container, discord.ui.Container)
    return container


def _labels(view: discord.ui.LayoutView) -> list[str | None]:
    return [item.label for item in view.walk_children() if isinstance(item, discord.ui.Button)]


class TestPlayerSyncCounts:
    """The league is read before the prompt, once, and the job Confirm or Dry run runs is built from that read."""

    @pytest.fixture
    def member(self):
        guild = sync_guild()
        member = sync_member(guild, held=[const.LEAGUE_ROLE, const.FREE_AGENT_ROLE], nick="FA | nickm")
        guild.get_member = MagicMock(side_effect={member.id: member}.get)
        return member

    @staticmethod
    def _players():
        gone = league_player(Status.ROSTERED, name="Gone Player", discord_id=333)
        return _mixin(
            tiers=AsyncMock(return_value=TIERS),
            franchise_staff=AsyncMock(return_value=FranchiseStaff(gms={}, agms={})),
            store=MagicMock(devleague_roles=MagicMock(mark=AsyncMock(return_value=False))),
            effective_players=MagicMock(return_value=_rows(league_player(Status.ROSTERED), gone)),
        )

    async def test_the_card_counts_what_was_read_and_offers_a_dry_run(self, member):
        mixin = self._players()
        interaction = sync_interaction(member.guild, choice=Choice.CANCEL)

        await command_callback(AdminSyncMixIn._sync_players_cmd)(mixin, interaction, False)

        (prompt,) = prompts(interaction)
        assert view_text(prompt) == (
            "## League Player Sync\n-# 2 playing members read from the API\n"
            "**1** member in the server will have their roles and nickname set from the API.\n"
            "**1** is not in the server and skipped. The summary card lists them."
        )
        assert _labels(prompt) == ["Confirm", "Dry run", "Cancel"]
        assert _container(prompt).accent_colour == discord.Colour.orange()

    @pytest.mark.parametrize("choice", [Choice.CANCEL, None], ids=["cancel", "timeout"])
    async def test_cancel_or_timeout_writes_nothing(self, member, choice):
        interaction = sync_interaction(member.guild, choice=choice)

        await command_callback(AdminSyncMixIn._sync_players_cmd)(self._players(), interaction, False)

        assert discord_requests(member) == 0
        assert interaction.channel.posted == []

    async def test_confirm_runs_the_job_from_the_one_read(self, member):
        mixin = self._players()
        interaction = sync_interaction(member.guild, choice=Choice.CONFIRM)

        await command_callback(AdminSyncMixIn._sync_players_cmd)(mixin, interaction, False)

        assert discord_requests(member) > 0
        assert (mixin.effective_players.call_count, mixin.tiers.await_count, mixin.franchise_staff.await_count) == (1, 1, 1)
        assert summary_card(interaction).startswith("## League Player Sync\nFinished. Checked 1 of 1 members.")
        assert last_card(interaction).endswith("**League Player Sync Started**\nProgress and the summary card are posted in this channel.")

    async def test_dry_run_runs_the_same_job_writing_nothing_and_reads_nothing_again(self, member):
        mixin = self._players()
        interaction = sync_interaction(member.guild, choice=Choice.DRY_RUN)

        await command_callback(AdminSyncMixIn._sync_players_cmd)(mixin, interaction, False)

        assert discord_requests(member) == 0
        assert (mixin.effective_players.call_count, mixin.tiers.await_count, mixin.franchise_staff.await_count) == (1, 1, 1)
        card = summary_card(interaction)
        assert card.startswith("## League Player Sync Dry Run\nNothing was changed. Checked 1 of 1 members.")
        assert "**Would change** 1" in card

    @pytest.mark.parametrize(
        ("command", "status", "read"),
        [
            (AdminSyncMixIn._sync_freeagent_cmd, Status.FREE_AGENT, "1 free agent read from the API"),
            (AdminSyncMixIn._sync_drafteligible_cmd, Status.DRAFT_ELIGIBLE, "1 draft eligible player read from the API"),
        ],
    )
    async def test_the_status_syncs_count_their_rows_and_read_once(self, member, command, status, read):
        row = league_player(status)
        reads: list[Status] = []

        async def players_with(_guild, status):
            reads.append(status)
            if status == row.status:
                yield row

        mixin = _mixin(
            tiers=AsyncMock(return_value=TIERS),
            franchise_staff=AsyncMock(return_value=FranchiseStaff(gms={}, agms={})),
            paged_players=players_with,
        )
        interaction = sync_interaction(member.guild, choice=Choice.DRY_RUN)

        await command_callback(command)(mixin, interaction, False)

        assert read in view_text(prompts(interaction)[0])
        assert discord_requests(member) == 0
        assert len(reads) == (2 if status == Status.FREE_AGENT else 1)
        assert mixin.tiers.await_count == 1
        assert "Dry Run" in summary_card(interaction)
        assert "**Failed** 0" in summary_card(interaction)


class Server:
    """A server with the base roles, a score reporting category and a tier chat category."""

    def __init__(self):
        self.ids = itertools.count(1_400_000_000_000_000_000)
        self.requests: list[tuple[str, str]] = []
        self.guild = MagicMock(spec=discord.Guild)
        self.guild.id = 1
        self.guild.features = []
        self.guild.default_role = self._role("@everyone")
        self.guild.roles = [self._role(name) for name in (const.LEAGUE_ROLE, const.GM_ROLE, const.AGM_ROLE)]
        self.guild.get_member = MagicMock(return_value=None)
        self.guild.create_role = AsyncMock(side_effect=self._create_role)
        self.guild.create_text_channel = AsyncMock(side_effect=self._create_channel)
        self.score = self._category("Score Reporting")
        self.chat = self._category("Tier Chats")

    def _role(self, name: str, colour: int = 0) -> MagicMock:
        role = MagicMock(spec=discord.Role)
        role.id = next(self.ids)
        role.name = name
        role.colour = discord.Colour(colour)
        role.mention = f"<@&{role.id}>"

        async def edit(**changes):
            self.requests.append(("edit role", role.name))
            if "colour" in changes:
                role.colour = discord.Colour(changes["colour"])
            role.name = changes.get("name", role.name)

        role.edit = AsyncMock(side_effect=edit)
        return role

    def _category(self, name: str) -> MagicMock:
        category = MagicMock(spec=discord.CategoryChannel)
        category.id = next(self.ids)
        category.name = name
        category.channels = []
        return category

    async def _create_role(self, *, name: str, color: discord.Colour | int = 0, **_kwargs) -> MagicMock:
        self.requests.append(("create role", name))
        role = self._role(name, color.value if isinstance(color, discord.Colour) else color)
        self.guild.roles.append(role)
        return role

    async def _create_channel(self, *, name: str, category: MagicMock, overwrites, **_kwargs) -> MagicMock:
        self.requests.append(("create channel", name))
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = next(self.ids)
        channel.name = name
        channel.mention = f"<#{channel.id}>"
        # Discord hands back what it stores: the allow and deny bits, keyed by target.
        channel.overwrites = {target: discord.PermissionOverwrite.from_pair(*o.pair()) for target, o in overwrites.items()}

        async def edit(*, overwrites, **_kwargs):
            self.requests.append(("edit channel", channel.name))
            channel.overwrites = dict(overwrites)

        channel.edit = AsyncMock(side_effect=edit)
        category.channels.append(channel)
        return channel

    def role(self, name: str) -> MagicMock:
        return next(r for r in self.guild.roles if r.name == name)

    def channel(self, name: str) -> MagicMock:
        return next(c for c in [*self.score.channels, *self.chat.channels] if c.name == name)


TIER_COLOUR = 0x8E44AD


def _tiers(*names: str) -> list[Tier]:
    return [Tier(id=n, name=name, position=n, color=TIER_COLOUR) for n, name in enumerate(names, 1)]


async def _sync_tiers(server: Server, tiers: Sequence[Tier], *, choice: Choice | None = Choice.CONFIRM) -> MagicMock:
    server.requests.clear()
    interaction = sync_interaction(server.guild, choice=choice)
    mixin = _mixin(tiers=AsyncMock(return_value=list(tiers)))
    await command_callback(AdminSyncMixIn._validate_tier_roles)(mixin, interaction, server.chat, server.score)
    return interaction


class TestTierSync:
    async def test_a_new_tier_is_previewed_then_created(self):
        server = Server()

        interaction = await _sync_tiers(server, _tiers("Premier"))

        text = view_text(prompts(interaction)[0])
        assert text.startswith("## Tier Sync\n-# 1 tier in the API")
        assert "**Roles to create (2)**\n`Premier` · `PremierFA`" in text
        assert "**Channels to create (2)**\n`#premier-score-reporting` in Score Reporting\n`#premier-chat` in Tier Chats" in text
        assert server.requests == [
            ("create role", "Premier"),
            ("create role", "PremierFA"),
            ("create channel", "premier-score-reporting"),
            ("create channel", "premier-chat"),
        ]
        assert last_card(interaction).startswith("## Tier Sync\n-# Done in")

    async def test_a_rerun_with_everything_in_place_sends_nothing_and_asks_nothing(self):
        server = Server()
        await _sync_tiers(server, _tiers("Premier", "Elite"))

        interaction = await _sync_tiers(server, _tiers("Premier", "Elite"))

        assert server.requests == []
        assert prompts(interaction) == []
        (card,) = interaction.cards
        assert view_text(card) == (
            "## Tier Sync\nAll 2 tiers already match the API: roles, colours, channels and permissions. Nothing to confirm."
        )
        assert _container(card).accent_colour == discord.Colour.blue()

    async def test_only_what_differs_is_written(self):
        server = Server()
        await _sync_tiers(server, _tiers("Premier", "Elite"))
        premier = server.role("Premier")
        premier.colour = discord.Colour(0x9B59B6)
        chat = server.channel("elite-chat")
        chat.overwrites = {server.guild.default_role: discord.PermissionOverwrite(view_channel=True)}

        interaction = await _sync_tiers(server, _tiers("Premier", "Elite"))

        text = view_text(prompts(interaction)[0])
        assert f"**Role colour to change (1)**\n{premier.mention} · `#9B59B6` → `#8E44AD`" in text
        assert f"**Permissions to reset (1)**\n{chat.mention}\n-# Their overwrites differ from the standard set" in text
        assert "Roles to create" not in text
        assert server.requests == [("edit role", "Premier"), ("edit channel", "elite-chat")]
        assert premier.colour.value == TIER_COLOUR
        result = last_card(interaction)
        assert result.startswith("## Tier Sync\n-# Done in 0 seconds · 2 tiers changed")
        assert f"**Role colours changed (1)**\n{premier.mention} · `#8E44AD`" in result
        assert f"**Permissions reset (1)**\n{chat.mention}" in result

    @pytest.mark.parametrize("choice", [Choice.CANCEL, None], ids=["cancel", "timeout"])
    async def test_cancel_or_timeout_writes_nothing(self, choice):
        server = Server()

        await _sync_tiers(server, _tiers("Premier"), choice=choice)

        assert server.requests == []

    async def test_a_tier_with_no_name_is_refused(self):
        server = Server()

        interaction = await _sync_tiers(server, [Tier(id=1, name="", position=1)])

        assert server.requests == []
        assert last_card(interaction) == "## Error\nAPI returned malformed tier data. One or more tiers have no name."

    async def test_refused_while_another_sync_holds_the_server(self):
        server = Server()

        with hold_guild(server.guild.id, SyncHolder(SyncKind.TRANSACTION_CHANNELS, "<@7>")):
            interaction = await _sync_tiers(server, _tiers("Premier"))

        assert server.requests == []
        assert prompts(interaction) == []
        assert last_card(interaction).startswith("## Sync Already Running\nA transaction channel sync started by <@7>")


class TestFranchiseRoleSync:
    @staticmethod
    async def _run(server: Server, franchises, *, choice: Choice | None = Choice.CONFIRM) -> MagicMock:
        server.requests.clear()
        interaction = sync_interaction(server.guild, choice=choice)
        await command_callback(AdminSyncMixIn._validate_franchise_roles)(_mixin(franchises=AsyncMock(return_value=franchises)), interaction)
        return interaction

    @staticmethod
    def _franchise(name: str, gm: str, gm_id: int = 7):
        return franchise_list(name, "XX", FranchiseGM(rsc_name=gm, discord_id=gm_id))

    async def test_the_preview_names_each_change_and_why(self):
        server = Server()
        wolves = server._role("Wolves (Bramble)")
        comets = server._role("Comets (tidewater)")
        oceans = server._role("The Ocean (someone)")
        server.guild.roles += [wolves, comets, oceans]
        tide = MagicMock(spec=discord.Member, roles=[comets])
        server.guild.get_member = MagicMock(side_effect={8: tide}.get)
        franchises = [
            self._franchise("Wolves", "mossy"),
            self._franchise("Comets", "Tidewater", gm_id=8),
            self._franchise("Phoenix", "Kestrel"),
            self._franchise("The Ocean", "someone"),
        ]

        interaction = await self._run(server, franchises)

        assert view_text(prompts(interaction)[0]) == (
            "## Franchise Role Sync\n-# 4 active franchises\n"
            "**Create (1)**\n`Phoenix (Kestrel)`\n"
            f"**Rename (2)**\n{comets.mention} → `Comets (Tidewater)`\n-# GM name changed\n"
            f"{wolves.mention} → `Wolves (mossy)`\n-# GM changed\n"
            "-# 1 role already matches and is left alone."
        )
        assert server.requests == [
            ("create role", "Phoenix (Kestrel)"),
            ("edit role", "Comets (tidewater)"),
            ("edit role", "Wolves (Bramble)"),
        ]
        result = last_card(interaction)
        assert f"**Renamed (2)**\n{comets.mention}\n{wolves.mention}" in result
        assert "-# 1 role was left alone." in result

    async def test_nothing_to_change_asks_nothing(self):
        server = Server()
        server.guild.roles.append(server._role("Wolves (mossy)"))

        interaction = await self._run(server, [self._franchise("Wolves", "mossy")])

        assert server.requests == []
        assert prompts(interaction) == []
        assert last_card(interaction) == "## Franchise Role Sync\nThe franchise role already matches the API. Nothing to confirm."

    async def test_cancel_writes_nothing(self):
        server = Server()

        await self._run(server, [self._franchise("Phoenix", "Kestrel")], choice=Choice.CANCEL)

        assert server.requests == []

    async def test_refused_while_another_sync_holds_the_server(self):
        server = Server()

        with hold_guild(server.guild.id, SyncHolder(SyncKind.PLAYERS, "<@7>")):
            interaction = await self._run(server, [self._franchise("Phoenix", "Kestrel")])

        assert server.requests == []
        assert prompts(interaction) == []
        assert last_card(interaction).startswith("## Sync Already Running\nA league player sync started by <@7>")
