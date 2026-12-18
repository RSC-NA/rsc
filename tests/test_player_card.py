import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import discord
from discord import ui
from tests.memory_store import api_bot
from rsc.bot import RSCBot
from rscapi.models.platform_enum import PlatformEnum
from rscapi.models.really import Really
from rscapi.models.tracker_link import TrackerLink

from rsc.core import RSC
from rsc.const import RSC_TRACKER_URL
from rsc.embeds import YellowEmbed
from rsc.enums import Status, TrackerLinksStatus
from rsc.members.members import MemberMixIn
from rsc.members.views.player_info import (
    PLAYER_TRACKERS_TEMPLATE,
    PlayerCard,
    PlayerCardButton,
    PlayerInfoButton,
    PlayerTeamButton,
    PlayerTrackersButton,
)
from rsc.trackers.trackers import TrackerMixIn
from rsc.trackers.views import tracker_accounts_card

from .utils import command_callback

PLAYER_ID = 138778232802508801
GUILD_ID = 395806681994493964
TEAM_GROUP = "-# TEAM\n**Tier** Premier\n**Team** Singularity\n**Franchise** Hex Systems"
RATING_GROUP = "-# RATING\n**Current MMR** 1655\n**Base MMR** 1640"


def _card(**overrides) -> PlayerCard:
    fields: dict[str, Any] = {
        "name": "Monty",
        "discord_id": PLAYER_ID,
        "status": "Rostered",
        "colour": discord.Colour.orange(),
        "tier": "Premier",
        "team": "Singularity",
        "franchise": "Hex Systems",
        "logo_url": "https://cdn.example/hex.png",
        "current_mmr": 1655,
        "base_mmr": 1640,
    }
    fields.update(overrides)
    return PlayerCard(**fields)


def _container(view: ui.LayoutView) -> ui.Container:
    (container,) = view.children
    assert isinstance(container, ui.Container)
    return container


def _texts(view: ui.LayoutView) -> list[str]:
    out = []
    for child in _container(view).children:
        if isinstance(child, ui.TextDisplay):
            out.append(child.content)
        elif isinstance(child, ui.Section):
            out.extend(t.content for t in child.children if isinstance(t, ui.TextDisplay))
    return out


def _buttons(view: ui.LayoutView) -> list[ui.Item]:
    return [b for row in _container(view).children if isinstance(row, ui.ActionRow) for b in row.children]


class TestPlayerCard:
    def test_layout(self):
        view = _card().render()
        container = _container(view)
        assert container.accent_colour == discord.Colour.orange()
        section = container.children[0]
        assert isinstance(section, ui.Section)
        assert isinstance(section.accessory, ui.Thumbnail) and section.accessory.media.url == "https://cdn.example/hex.png"
        # Player and status sit beside the logo, so the Section isn't left with a blank band under the name
        assert [t.content for t in section.children if isinstance(t, ui.TextDisplay)] == [
            "## Monty",
            f"**Player** <@{PLAYER_ID}>\n**Status** Rostered",
        ]
        assert _texts(view)[2:] == [TEAM_GROUP, RATING_GROUP, f"-# Discord ID {PLAYER_ID}"]
        assert sum(isinstance(c, ui.Separator) for c in container.children) == 2

    def test_buttons_are_coloured(self):
        team, franchise, trackers = _buttons(_card().render())
        assert isinstance(team, PlayerInfoButton) and isinstance(franchise, PlayerInfoButton)
        assert (team.item.label, team.item.style) == ("Team", discord.ButtonStyle.primary)
        assert (franchise.item.label, franchise.item.style) == ("Franchise", discord.ButtonStyle.primary)
        assert isinstance(trackers, PlayerTrackersButton)
        assert (trackers.item.label, trackers.item.style) == ("Trackers", discord.ButtonStyle.success)

    def test_free_agent_without_team_or_franchise(self):
        view = _card(team=None, franchise=None, status="Free Agent").render()
        assert _texts(view)[1:3] == [f"**Player** <@{PLAYER_ID}>\n**Status** Free Agent", "-# TEAM\n**Tier** Premier"]
        (trackers,) = _buttons(view)
        assert isinstance(trackers, PlayerTrackersButton)

    def test_franchise_is_plain_escaped_text(self):
        view = _card(franchise="Under_score").render()
        assert "**Franchise** Under\\_score" in _texts(view)[2].splitlines()

    def test_no_mmr_still_shows_the_discord_id(self):
        view = _card(current_mmr=None, base_mmr=None).render()
        assert _texts(view)[-1] == f"-# Discord ID {PLAYER_ID}"

    def test_no_logo_no_section(self):
        view = _card(logo_url=None).render()
        assert isinstance(_container(view).children[0], ui.TextDisplay)

    def test_within_component_limits(self):
        assert _card().render().total_children_count <= 40


def _tracker(platform: str, *, name: str = "Monty", platform_id: str = "76561197960409023") -> TrackerLink:
    return TrackerLink.model_construct(
        link=f"https://rocketleague.tracker.network/rocket-league/profile/{platform.lower()}/{name}/overview",
        platform=MagicMock(value=platform),
        name=name,
        platform_id=platform_id,
    )


class TestTrackerAccountsCard:
    async def test_groups_accounts_by_platform(self):
        view = await tracker_accounts_card(
            mention=f"<@{PLAYER_ID}>",
            trackers=[_tracker("EPIC", name="Mon_ty"), _tracker("STEAM"), _tracker("EPIC", name="Second")],
            avatar_url="https://cdn.example/avatar.png",
        )
        section = _container(view).children[0]
        assert isinstance(section, ui.Section) and isinstance(section.accessory, ui.Thumbnail)
        texts = _texts(view)
        assert texts[0] == f"### Tracker accounts\n-# <@{PLAYER_ID}> · 3 accounts"
        # Platforms in Platform order (Steam first), accounts in the order the API gave them
        assert texts[1].splitlines() == [
            "**Steam**",
            "- [76561197960409023](https://rocketleague.tracker.network/rocket-league/profile/steam/Monty/overview)",
            "**Epic Games**",
            "- [Mon\\_ty](https://rocketleague.tracker.network/rocket-league/profile/epic/Mon_ty/overview)",
            "- [Second](https://rocketleague.tracker.network/rocket-league/profile/epic/Second/overview)",
        ]
        (link,) = _buttons(view)
        assert isinstance(link, ui.Button) and (link.label, link.url) == ("RSC Tracker Links", RSC_TRACKER_URL)

    async def test_one_account_is_singular(self):
        view = await tracker_accounts_card(mention=f"<@{PLAYER_ID}>", trackers=[_tracker("STEAM")])
        assert _texts(view)[0].endswith("· 1 account")

    async def test_unknown_platform_goes_last(self):
        view = await tracker_accounts_card(mention=f"<@{PLAYER_ID}>", trackers=[_tracker("NEWTHING"), _tracker("STEAM")])
        lines = _texts(view)[1].splitlines()
        assert [line for line in lines if line.startswith("**")] == ["**Steam**", "**NEWTHING**"]

    async def test_empty_state(self):
        view = await tracker_accounts_card(mention=f"<@{PLAYER_ID}>", trackers=[])
        assert _texts(view) == [f"### Tracker accounts\n-# <@{PLAYER_ID}>", "No registered RL trackers."]


def _interaction(cog) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD_ID
    guild.name = "RSC"
    member = MagicMock(spec=discord.Member)
    member.display_name = "Monty"
    member.display_avatar.url = "https://cdn.example/avatar.png"
    guild.get_member.return_value = member
    cog.bot = api_bot(GUILD_ID, league=1)
    client = MagicMock(spec=RSCBot)
    client.get_cog.return_value = cog
    interaction = MagicMock(spec=discord.Interaction)
    interaction.client = client
    interaction.guild = guild
    interaction.response = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


class TestPlayerTrackersButton:
    def test_custom_id_round_trips(self):
        button = PlayerTrackersButton(PLAYER_ID)
        match = re.fullmatch(PLAYER_TRACKERS_TEMPLATE, button.item.custom_id or "")
        assert match is not None and int(match["discord_id"]) == PLAYER_ID

    async def test_click_replies_privately_without_pings(self):
        cog = create_autospec(RSC, instance=True)
        cog.trackers.return_value = [_tracker("STEAM")]
        interaction = _interaction(cog)

        await PlayerTrackersButton(PLAYER_ID).callback(interaction)

        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        cog.trackers.assert_awaited_once_with(interaction.guild, player=PLAYER_ID)
        send = interaction.followup.send.await_args
        assert send is not None
        assert send.kwargs["ephemeral"] is True
        assert send.kwargs["allowed_mentions"].users is False
        assert _texts(send.kwargs["view"])[0].startswith("### Tracker accounts")


def _league_player(*, team: str | None = "Singularity") -> MagicMock:
    league_player = MagicMock()
    league_player.status = Status.ROSTERED
    league_player.player.name = "Monty"
    league_player.tier.name = "Premier"
    if team:
        league_player.team.name = team
        league_player.team.franchise.name = "Hex Systems"
        league_player.team.franchise.id = 5
    else:
        league_player.team = None
    league_player.current_mmr = 1655
    league_player.base_mmr = 1640
    return league_player


class TestPlayerCardButton:
    async def test_custom_id_round_trips(self):
        button = PlayerCardButton(PLAYER_ID)
        assert (button.item.label, button.item.style) == ("Player Info", discord.ButtonStyle.primary)
        match = re.fullmatch(PlayerCardButton.__discord_ui_compiled_template__, button.item.custom_id or "")
        assert match is not None
        restored = await PlayerCardButton.from_custom_id(MagicMock(), button.item, match)
        assert restored.discord_id == PLAYER_ID

    async def test_click_sends_the_player_card_privately_without_pings(self):
        cog = create_autospec(RSC, instance=True)
        cog.players.return_value = [_league_player()]
        cog.franchise_logo.return_value = None

        async def build_player_card(*args):
            return await MemberMixIn.build_player_card(cog, *args)

        cog.build_player_card.side_effect = build_player_card
        interaction = _interaction(cog)

        with patch("rsc.members.members.utils.tier_color_by_name", AsyncMock(return_value=discord.Colour.orange())):
            await PlayerCardButton(PLAYER_ID).callback(interaction)

        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        cog.players.assert_awaited_once_with(interaction.guild, discord_id=PLAYER_ID, limit=1)
        send = interaction.followup.send.await_args
        assert send is not None
        assert send.kwargs["ephemeral"] is True
        assert send.kwargs["allowed_mentions"].users is False
        view = send.kwargs["view"]
        assert _texts(view)[:3] == ["## Monty", f"**Player** <@{PLAYER_ID}>\n**Status** Rostered", TEAM_GROUP]
        # No franchise logo, so the cached member's avatar stands in
        section = _container(view).children[0]
        assert isinstance(section, ui.Section) and isinstance(section.accessory, ui.Thumbnail)
        assert section.accessory.media.url == "https://cdn.example/avatar.png"

    async def test_click_for_someone_not_in_the_league_sends_a_notice(self):
        cog = create_autospec(RSC, instance=True)
        cog.players.return_value = []
        interaction = _interaction(cog)

        await PlayerCardButton(PLAYER_ID).callback(interaction)

        send = interaction.followup.send.await_args
        assert send is not None
        assert send.kwargs["ephemeral"] is True
        embed = send.kwargs["embed"]
        assert isinstance(embed, YellowEmbed)
        assert embed.description == f"<@{PLAYER_ID}> is not currently playing in the league."
        cog.build_player_card.assert_not_awaited()

    async def test_click_for_a_player_without_status_sends_a_notice(self):
        cog = create_autospec(RSC, instance=True)
        player = _league_player()
        player.status = None
        cog.players.return_value = [player]
        interaction = _interaction(cog)

        await PlayerCardButton(PLAYER_ID).callback(interaction)

        send = interaction.followup.send.await_args
        assert send is not None
        assert send.kwargs["embed"].description == f"<@{PLAYER_ID}> has unknown or no league status. Please submit a modmail."


def _mixin(cls, **attrs):
    saved = cls.__abstractmethods__
    cls.__abstractmethods__ = frozenset()
    try:
        m = object.__new__(cls)
    finally:
        cls.__abstractmethods__ = saved
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


def _command_interaction(guild) -> MagicMock:
    interaction = MagicMock()
    interaction.guild = guild
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    return interaction


class TestPlayerInfoCommand:
    async def test_sends_the_card_without_pings(self, mock_guild, mock_member):
        mixin = _mixin(
            MemberMixIn,
            players=AsyncMock(return_value=[_league_player()]),
            franchise_logo=AsyncMock(return_value="https://cdn.example/hex.png"),
        )
        interaction = _command_interaction(mock_guild)
        mock_member.display_avatar = MagicMock(url="https://cdn.example/avatar.png")

        with patch("rsc.members.members.utils.tier_color_by_name", AsyncMock(return_value=discord.Colour.orange())):
            await command_callback(MemberMixIn._playerinfo_cmd)(mixin, interaction, mock_member)

        send = interaction.followup.send.await_args
        assert send is not None
        assert send.kwargs["allowed_mentions"].users is False
        texts = _texts(send.kwargs["view"])
        assert texts[2:] == [TEAM_GROUP, RATING_GROUP, f"-# Discord ID {mock_member.id}"]


class TestAccountsCommand:
    async def test_sends_the_card_publicly_without_pings(self, mock_guild, mock_member):
        mixin = _mixin(TrackerMixIn, trackers=AsyncMock(return_value=[_tracker("STEAM")]))
        interaction = _command_interaction(mock_guild)
        mock_member.display_avatar = MagicMock(url="https://cdn.example/avatar.png")

        await command_callback(TrackerMixIn._accounts)(mixin, interaction, mock_member)

        send = interaction.followup.send.await_args
        assert send is not None
        assert send.kwargs["ephemeral"] is False
        assert send.kwargs["allowed_mentions"].users is False
        assert _texts(send.kwargs["view"])[0] == f"### Tracker accounts\n-# {mock_member.mention} · 1 account"


def _tracker_link(member: Really | None) -> TrackerLink:
    return TrackerLink.model_construct(
        link="https://rocketleague.tracker.network/rocket-league/profile/steam/76561197960409023/overview",
        member=member,
        name="Mon_ty",
        platform=PlatformEnum.STEAM,
        platform_id="76561197960409023",
        status=TrackerLinksStatus.PULLED,
        last_updated=None,
    )


class TestPlayerTeamButton:
    async def test_custom_id_round_trips(self):
        button = PlayerTeamButton(PLAYER_ID)
        assert (button.item.label, button.item.style) == ("Team", discord.ButtonStyle.primary)
        match = re.fullmatch(PlayerTeamButton.__discord_ui_compiled_template__, button.item.custom_id or "")
        assert match is not None
        restored = await PlayerTeamButton.from_custom_id(MagicMock(), button.item, match)
        assert restored.discord_id == PLAYER_ID

    async def test_click_finds_the_team_and_sends_its_roster_privately(self):
        cog = create_autospec(RSC, instance=True)
        roster = [_league_player()]
        cog.players.side_effect = [[_league_player()], roster]
        cog.build_roster_card.return_value = card = ui.LayoutView()
        interaction = _interaction(cog)

        await PlayerTeamButton(PLAYER_ID).callback(interaction)

        assert [c.kwargs for c in cog.players.await_args_list] == [
            {"discord_id": PLAYER_ID, "limit": 1},
            {"team_name": "Singularity", "limit": 10},
        ]
        cog.build_roster_card.assert_awaited_once_with(interaction.guild, roster)
        send = interaction.followup.send.await_args
        assert send is not None
        assert (send.kwargs["view"], send.kwargs["ephemeral"]) == (card, True)

    async def test_click_for_a_player_without_a_team_sends_a_notice(self):
        cog = create_autospec(RSC, instance=True)
        cog.players.return_value = [_league_player(team=None)]
        interaction = _interaction(cog)

        await PlayerTeamButton(PLAYER_ID).callback(interaction)

        send = interaction.followup.send.await_args
        assert send is not None
        assert send.kwargs["ephemeral"] is True
        assert send.kwargs["embed"].description == f"<@{PLAYER_ID}> is not on a team."
        cog.build_roster_card.assert_not_awaited()


class TestTrackersByIdCommand:
    async def _run(self, mock_guild, tracker: TrackerLink, **attrs) -> Any:
        mixin = _mixin(TrackerMixIn, fetch_tracker_by_id=AsyncMock(return_value=tracker), **attrs)
        interaction = _command_interaction(mock_guild)
        interaction.user = MagicMock(spec=discord.Member)
        interaction.user.guild_permissions.manage_guild = True
        await command_callback(TrackerMixIn._trackers_byid_cmd)(mixin, interaction, 42)
        send = interaction.followup.send.await_args
        assert send is not None
        return send

    async def test_header_mentions_the_owner_and_keeps_name_and_id(self, mock_guild):
        tracker = _tracker_link(Really(rsc_name="Mon_ty", discord_id=PLAYER_ID))
        players = AsyncMock()
        send = await self._run(mock_guild, tracker, players=players)

        lines = send.kwargs["embed"].description.splitlines()
        assert lines[:2] == [f"**Player:** <@{PLAYER_ID}> · Mon\\_ty", f"**Discord ID:** {PLAYER_ID}"]
        assert "- **Platform:** STEAM" in lines
        name_line = lines.index("- **Platform Name:** Mon\\_ty")
        assert lines[name_line + 1] == "- **Platform ID:** 76561197960409023"
        assert send.kwargs["allowed_mentions"].users is False
        buttons = send.kwargs["view"].children
        assert [type(b) for b in buttons] == [PlayerCardButton, PlayerTeamButton, PlayerTrackersButton]
        assert all(b.discord_id == PLAYER_ID for b in buttons)
        # The team is looked up when Team is clicked, not on every byid
        players.assert_not_awaited()

    async def test_unlinked_tracker_has_no_buttons(self, mock_guild):
        send = await self._run(mock_guild, _tracker_link(None))

        lines = send.kwargs["embed"].description.splitlines()
        assert lines[:2] == ["**Player:** N/A", "**Discord ID:** N/A"]
        assert "view" not in send.kwargs
