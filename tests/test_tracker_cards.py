import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
from discord import ui
from rscapi.models.error_code_enum import ErrorCodeEnum
from rscapi.models.tracker_link import TrackerLink

from rsc.admin.members import AdminMembersMixIn
from rsc.enums import PlayerType
from rsc.exceptions import ApiError, TrackerLinkConflictError
from rsc.trackers.trackers import TrackerMixIn
from rsc.trackers.views import tracker_added_card, tracker_conflict_card, tracker_list_card

from .conftest import GUILD_ID
from .memory_store import api_bot
from .utils import command_callback, raw_api_exception

TARGET_ID = 600000000000000001
OWNER_ID = 287364591028374528
SECOND_OWNER_ID = 412093857261048375
PLAYER_ID = 138778232802508801
AVATAR = "https://cdn.example/avatar.png"
SITE = "https://www.rscna.com"
PROFILE = "https://rocketleague.tracker.network/rocket-league/profile"
KINGRAVEN_LINK = f"{PROFILE}/epic/TSG_KingRaven/overview"

NOV_28 = datetime(2026, 11, 28, 18, tzinfo=UTC)
NOV_30 = datetime(2026, 11, 30, 18, tzinfo=UTC)
AUG_02_2025 = datetime(2025, 8, 2, 18, tzinfo=UTC)


def _ts(when: datetime) -> str:
    return f"<t:{int(when.timestamp())}:d>"


def _row(**overrides: Any) -> dict[str, Any]:
    """One tracker as the API serialises it."""
    row: dict[str, Any] = {
        "link": KINGRAVEN_LINK,
        "member": {"rsc_name": "KingRaven", "discord_id": OWNER_ID},
        "id": 5210,
        "name": "TSG_KingRaven",
        "pulls": 24,
        "platform": "EPIC",
        "status": "PLD",
        "last_updated": NOV_28.isoformat(),
        "last_attempt_at": None,
        "failure_streak": 0,
        "last_failure_at": None,
        "last_failure_reason": "",
        "member_name": "KingRaven",
        "platform_id": "f3a9c2",
        "rscid": "RSC004512",
    }
    return row | overrides


def _tracker(**overrides: Any) -> TrackerLink:
    tracker = TrackerLink.from_dict(_row(**overrides))
    assert tracker
    return tracker


def _conflict(*rows: dict[str, Any], link: str = KINGRAVEN_LINK) -> TrackerLinkConflictError:
    message = "Multiple trackers exist for this link." if len(rows) > 1 else "Tracker link already belongs to another player."
    body = {
        "message": message,
        "code": "tracker_link_conflict",
        "type": "TrackerLinkConflictError",
        "status_code": 400,
        "extra": {"link": link, "trackers": list(rows)},
    }
    exc = ApiError.from_exception(raw_api_exception(400, json.dumps(body)))
    assert isinstance(exc, TrackerLinkConflictError)
    return exc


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


class TestTrackerLinkConflictError:
    def test_the_api_envelope_parses_into_trackers(self):
        exc = _conflict(
            _row(
                link=f"{PROFILE}/steam/76561198000000011/overview",
                member={"rsc_name": "Owner", "discord_id": 11},
                id=15,
                name="owner",
                pulls=1,
                platform="STEAM",
                status="NEW",
                last_updated="2026-11-01T12:00:00Z",
                platform_id="76561198000000011",
                rscid="RSC000011",
            ),
            link=f"{PROFILE}/steam/76561198000000011/overview",
        )

        assert exc.code is ErrorCodeEnum.TRACKER_LINK_CONFLICT
        assert exc.status == 400
        assert exc.link == f"{PROFILE}/steam/76561198000000011/overview"
        (tracker,) = exc.trackers
        assert tracker.id == 15
        assert tracker.member and (tracker.member.rsc_name, tracker.member.discord_id) == ("Owner", 11)
        assert tracker.rscid == "RSC000011"
        assert tracker.last_updated == datetime(2026, 11, 1, 12, tzinfo=UTC)

    def test_an_unowned_tracker_has_no_member(self):
        (tracker,) = _conflict(_row(member=None)).trackers
        assert tracker.member is None

    def test_duplicates_keep_every_tracker(self):
        exc = _conflict(_row(), _row(id=3377, member={"rsc_name": "RavenRL", "discord_id": SECOND_OWNER_ID}))
        assert [t.id for t in exc.trackers] == [5210, 3377]

    def test_a_row_that_does_not_parse_is_dropped(self):
        exc = _conflict(_row(), {"id": "not a tracker"})
        assert [t.id for t in exc.trackers] == [5210]


class TestTrackerConflictCard:
    async def test_one_owner(self):
        view = await tracker_conflict_card(_conflict(_row()), outcome=f"Not added to <@{TARGET_ID}>.", site=SITE, league_id=1)

        assert _container(view).accent_colour == discord.Colour.red()
        assert _texts(view) == [
            (
                "## Tracker already linked\n"
                f"Not added to <@{TARGET_ID}>. This link is already on another player's tracker.\n"
                f"-# Link [epic/TSG\\_KingRaven]({KINGRAVEN_LINK})"
            ),
            (
                f"### Linked to [KingRaven]({SITE}/player/4512/?league=1)\n"
                f"<@{OWNER_ID}>\n"
                f"-# Discord ID {OWNER_ID} · RSC004512\n"
                f"**Epic Games** · [TSG\\_KingRaven]({KINGRAVEN_LINK})\n"
                f"-# ID 5210 · Pulled {_ts(NOV_28)} · 24 pulls"
            ),
            "-# To move it, run `/trackers unlink` on the current owner, then `/trackers link` with tracker ID 5210.",
        ]
        assert sum(isinstance(c, ui.Separator) for c in _container(view).children) == 2

    async def test_two_owners(self):
        conflict = _conflict(
            _row(),
            _row(
                id=3377,
                member={"rsc_name": "RavenRL", "discord_id": SECOND_OWNER_ID},
                rscid="RSC003891",
                status="STL",
                pulls=3,
                last_updated=AUG_02_2025.isoformat(),
            ),
        )

        view = await tracker_conflict_card(conflict, outcome=f"Not added to <@{TARGET_ID}>.", site=SITE, league_id=1)

        intro, first, second, advice = _texts(view)
        assert intro.splitlines()[1] == f"Not added to <@{TARGET_ID}>. This link is already on 2 other trackers."
        assert first.startswith(f"### Linked to [KingRaven]({SITE}/player/4512/?league=1)\n<@{OWNER_ID}>")
        assert second == (
            f"### Linked to [RavenRL]({SITE}/player/3891/?league=1)\n"
            f"<@{SECOND_OWNER_ID}>\n"
            f"-# Discord ID {SECOND_OWNER_ID} · RSC003891\n"
            f"**Epic Games** · [TSG\\_KingRaven]({KINGRAVEN_LINK})\n"
            f"-# ID 3377 · **Stale** · last pulled {_ts(AUG_02_2025)} · 3 pulls"
        )
        assert advice == (
            "-# The same link is on 2 trackers. Move the right one with `/trackers unlink` and `/trackers link`, "
            "then merge or delete the other with `/trackers merge` or `/trackers delete`."
        )

    async def test_one_owner_with_two_trackers_is_one_block(self):
        conflict = _conflict(_row(), _row(id=5211, status="NEW", pulls=0))

        view = await tracker_conflict_card(conflict, outcome="Not added.", site=SITE, league_id=1)

        _intro, block, _advice = _texts(view)
        assert block.count("### Linked to") == 1
        assert block.endswith(
            f"-# ID 5210 · Pulled {_ts(NOV_28)} · 24 pulls\n"
            f"**Epic Games** · [TSG\\_KingRaven]({KINGRAVEN_LINK})\n"
            "-# ID 5211 · **New** · never pulled"
        )

    async def test_unowned(self):
        conflict = _conflict(_row(member=None, rscid=None, member_name=None, status="NEW", pulls=0))

        view = await tracker_conflict_card(conflict, outcome=f"Not added to <@{TARGET_ID}>.", site=SITE, league_id=1)

        intro, block, advice = _texts(view)
        assert intro.splitlines()[1] == f"Not added to <@{TARGET_ID}>. This link is already on an unowned tracker."
        assert block == f"### Unowned tracker\n**Epic Games** · [TSG\\_KingRaven]({KINGRAVEN_LINK})\n-# ID 5210 · **New** · never pulled"
        assert advice == "-# To give it to them, run `/trackers link` with tracker ID 5210."

    async def test_no_website_names_the_owner_in_bold(self):
        view = await tracker_conflict_card(_conflict(_row()), outcome="Not added.", site=None, league_id=None)
        assert _texts(view)[1].startswith("### Linked to **KingRaven**\n")

    async def test_a_link_that_is_not_a_profile_shows_as_is(self):
        view = await tracker_conflict_card(_conflict(_row(), link="https://example.com/x"), outcome="Not added.", site=SITE, league_id=1)
        assert _texts(view)[0].endswith("\n-# Link https://example.com/x")


class TestTrackerAddedCard:
    async def test_names_the_player_and_the_new_tracker(self):
        tracker = _tracker(id=5211, status="NEW", pulls=0)

        view = await tracker_added_card(player_id=TARGET_ID, tracker=tracker)

        assert _container(view).accent_colour == discord.Colour.green()
        assert _texts(view) == [
            f"## Tracker added\nAdded to <@{TARGET_ID}>.",
            f"**Epic Games** · [TSG\\_KingRaven]({KINGRAVEN_LINK})\n-# ID 5211 · **New** · never pulled",
        ]


def _jaxon(tid: int, platform: str, name: str, status: str, when: datetime | None, pulls: int) -> TrackerLink:
    slug = {"STEAM": "steam", "PS": "psn", "XBOX": "xbl", "EPIC": "epic", "SWTCH": "switch"}[platform]
    return _tracker(
        id=tid,
        link=f"{PROFILE}/{slug}/{name.replace(' ', '%20')}/overview",
        member={"rsc_name": "Jaxon", "discord_id": PLAYER_ID},
        name=name,
        platform=platform,
        platform_id=name,
        status=status,
        last_updated=(when or NOV_28).isoformat(),
        pulls=pulls,
    )


SEP_14 = datetime(2026, 9, 14, 18, tzinfo=UTC)
MAR_02 = datetime(2026, 3, 2, 18, tzinfo=UTC)
DEC_19_2025 = datetime(2025, 12, 19, 18, tzinfo=UTC)
NOV_29 = datetime(2026, 11, 29, 18, tzinfo=UTC)

# The mockup's twelve, in the order the API might send them
JAXON = [
    _jaxon(4801, "STEAM", "76561198012345678", "PLD", NOV_30, 44),
    _jaxon(4802, "STEAM", "76561198099887766", "STL", MAR_02, 7),
    _jaxon(4803, "STEAM", "76561199123456789", "PLD", NOV_30, 21),
    _jaxon(4804, "EPIC", "JaxonRL", "PLD", NOV_30, 38),
    _jaxon(4805, "EPIC", "jaxon.alt", "PLD", NOV_29, 6),
    _jaxon(4806, "EPIC", "Jaxon_Smurf2", "FLD", SEP_14, 2),
    _jaxon(4807, "EPIC", "TTV_JaxonPlays", "PLD", NOV_30, 15),
    _jaxon(4808, "PS", "JaxonPS_", "PLD", NOV_28, 11),
    _jaxon(4809, "PS", "xXJaxonXx-99", "STL", DEC_19_2025, 3),
    _jaxon(4810, "XBOX", "Jaxon RL", "PLD", NOV_28, 9),
    _jaxon(4811, "XBOX", "JaxonTheGoalie", "INV", None, 0),
    _jaxon(4812, "SWTCH", "Jaxon", "NEW", None, 0),
]


class TestTrackerListCard:
    async def test_twelve_trackers_group_by_status_with_problems_first(self):
        view = await tracker_list_card(player_id=PLAYER_ID, trackers=JAXON, avatar_url=AVATAR)

        container = _container(view)
        assert container.accent_colour == discord.Colour.blue()
        section = container.children[0]
        assert isinstance(section, ui.Section) and isinstance(section.accessory, ui.Thumbnail)
        assert section.accessory.media.url == AVATAR
        assert not any(isinstance(c, ui.ActionRow) for c in container.children)
        assert _texts(view) == [
            f"### Trackers\n<@{PLAYER_ID}>\n-# 12 accounts",
            (
                f"**Failed** · 1\n[Jaxon\\_Smurf2]({PROFILE}/epic/Jaxon_Smurf2/overview)\n"
                f"-# ID 4806 · Epic Games · last pulled {_ts(SEP_14)} · 2 pulls"
            ),
            f"**Invalid** · 1\n[JaxonTheGoalie]({PROFILE}/xbl/JaxonTheGoalie/overview)\n-# ID 4811 · Xbox · never pulled",
            (
                "**Stale** · 2\n"
                f"[76561198099887766]({PROFILE}/steam/76561198099887766/overview)\n"
                f"-# ID 4802 · Steam · last pulled {_ts(MAR_02)} · 7 pulls\n"
                f"[xXJaxonXx-99]({PROFILE}/psn/xXJaxonXx-99/overview)\n"
                f"-# ID 4809 · PlayStation · last pulled {_ts(DEC_19_2025)} · 3 pulls"
            ),
            f"**New** · 1\n[Jaxon]({PROFILE}/switch/Jaxon/overview)\n-# ID 4812 · Nintendo Switch · never pulled",
            (
                "**Pulled** · 7\n"
                f"[76561198012345678]({PROFILE}/steam/76561198012345678/overview)\n"
                f"-# ID 4801 · Steam · last pulled {_ts(NOV_30)} · 44 pulls\n"
                f"[76561199123456789]({PROFILE}/steam/76561199123456789/overview)\n"
                f"-# ID 4803 · Steam · last pulled {_ts(NOV_30)} · 21 pulls\n"
                f"[JaxonPS\\_]({PROFILE}/psn/JaxonPS_/overview)\n"
                f"-# ID 4808 · PlayStation · last pulled {_ts(NOV_28)} · 11 pulls\n"
                f"[Jaxon RL]({PROFILE}/xbl/Jaxon%20RL/overview)\n"
                f"-# ID 4810 · Xbox · last pulled {_ts(NOV_28)} · 9 pulls\n"
                f"[jaxon.alt]({PROFILE}/epic/jaxon.alt/overview)\n"
                f"-# ID 4805 · Epic Games · last pulled {_ts(NOV_29)} · 6 pulls\n"
                f"[JaxonRL]({PROFILE}/epic/JaxonRL/overview)\n"
                f"-# ID 4804 · Epic Games · last pulled {_ts(NOV_30)} · 38 pulls\n"
                f"[TTV\\_JaxonPlays]({PROFILE}/epic/TTV_JaxonPlays/overview)\n"
                f"-# ID 4807 · Epic Games · last pulled {_ts(NOV_30)} · 15 pulls"
            ),
        ]

    async def test_five_pulled_trackers_are_one_group(self):
        five = [t for t in JAXON if t.id in {4801, 4803, 4804, 4808, 4810}]

        view = await tracker_list_card(player_id=PLAYER_ID, trackers=five, avatar_url=AVATAR)

        header, pulled = _texts(view)
        assert header.endswith("\n-# 5 accounts")
        assert pulled.startswith("**Pulled** · 5\n")
        assert pulled.count("\n-# ID ") == 5

    async def test_one_pull_and_one_account_are_singular(self):
        view = await tracker_list_card(player_id=PLAYER_ID, trackers=[_jaxon(1, "EPIC", "Solo", "PLD", NOV_30, 1)], avatar_url=AVATAR)
        header, pulled = _texts(view)
        assert header.endswith("\n-# 1 account")
        assert pulled.endswith(f"-# ID 1 · Epic Games · last pulled {_ts(NOV_30)} · 1 pull")

    async def test_empty(self):
        view = await tracker_list_card(player_id=PLAYER_ID, trackers=[], avatar_url=AVATAR)
        assert _texts(view) == [f"### Trackers\n<@{PLAYER_ID}>\n-# No trackers on record"]

    async def test_stops_at_twenty_and_counts_the_rest(self):
        failed = [_jaxon(100 + i, "EPIC", f"Failed{i:02}", "FLD", SEP_14, 1) for i in range(3)]
        pulled = [_jaxon(200 + i, "EPIC", f"Pulled{i:02}", "PLD", NOV_30, 1) for i in range(22)]

        view = await tracker_list_card(player_id=PLAYER_ID, trackers=pulled + failed, avatar_url=AVATAR)

        header, failed_text, pulled_text = _texts(view)
        assert header.endswith("\n-# 25 accounts")
        assert failed_text.startswith("**Failed** · 3\n")
        assert failed_text.count("\n-# ID ") == 3
        assert pulled_text.startswith("**Pulled** · 22\n")
        assert pulled_text.count("\n-# ID ") == 17
        assert pulled_text.endswith("\n-# And 5 more")

    async def test_long_names_stay_inside_the_message_text_limit(self):
        trackers = [_jaxon(300 + i, "EPIC", f"{'x' * 30}{i:02}", "PLD", NOV_30, 10) for i in range(20)]

        view = await tracker_list_card(player_id=PLAYER_ID, trackers=trackers, avatar_url=AVATAR)

        texts = _texts(view)
        assert sum(len(t) for t in texts) <= 4000
        assert texts[-1].endswith(" more")


def _interaction(guild) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.guild_id = GUILD_ID
    interaction.user = MagicMock(spec=discord.Member)
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _sent_view(interaction: MagicMock) -> tuple[ui.LayoutView, dict[str, Any]]:
    kwargs = interaction.followup.send.await_args.kwargs
    assert isinstance(kwargs["allowed_mentions"], discord.AllowedMentions)
    assert kwargs["allowed_mentions"].users is False
    return kwargs["view"], kwargs


def _mixin(cls, **attrs):
    saved = cls.__abstractmethods__
    cls.__abstractmethods__ = frozenset()
    try:
        m = object.__new__(cls)
    finally:
        cls.__abstractmethods__ = saved
    m.bot = api_bot(GUILD_ID, league=1)
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


def _member(member_id: int) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.display_name = "Lucas"
    return member


class TestCommandsSendTheConflictCard:
    async def test_trackers_add(self, mock_guild):
        mixin = _mixin(TrackerMixIn, add_tracker=AsyncMock(side_effect=_conflict(_row())))
        interaction = _interaction(mock_guild)

        await command_callback(TrackerMixIn._trackers_add_cmd)(mixin, interaction, _member(TARGET_ID), KINGRAVEN_LINK)

        view, _ = _sent_view(interaction)
        intro, owner, _advice = _texts(view)
        assert intro.splitlines()[1] == f"Not added to <@{TARGET_ID}>. This link is already on another player's tracker."
        assert owner.startswith("### Linked to [KingRaven](https://api.example.test/player/4512/?league=1)")

    async def test_trackers_add_success(self, mock_guild):
        added = _tracker(id=5211, member=None, status="NEW", pulls=0)
        mixin = _mixin(TrackerMixIn, add_tracker=AsyncMock(return_value=added))
        interaction = _interaction(mock_guild)

        await command_callback(TrackerMixIn._trackers_add_cmd)(mixin, interaction, _member(TARGET_ID), KINGRAVEN_LINK)

        view, _ = _sent_view(interaction)
        assert _texts(view)[0] == f"## Tracker added\nAdded to <@{TARGET_ID}>."

    async def test_changename_says_the_name_did_not_change(self, mock_guild):
        rename = AsyncMock()
        mixin = _mixin(AdminMembersMixIn, add_tracker=AsyncMock(side_effect=_conflict(_row())), change_member_name=rename)
        interaction = _interaction(mock_guild)

        await command_callback(AdminMembersMixIn._member_changename)(mixin, interaction, _member(TARGET_ID), "Lucas", KINGRAVEN_LINK)

        view, _ = _sent_view(interaction)
        assert _texts(view)[0].splitlines()[1].startswith(f"Not added to <@{TARGET_ID}>, and their name was not changed.")
        rename.assert_not_awaited()

    async def test_admin_signup_says_the_player_was_not_signed_up(self, mock_guild):
        mixin = _mixin(AdminMembersMixIn, signup=AsyncMock(side_effect=_conflict(_row())))
        interaction = _interaction(mock_guild)

        await command_callback(AdminMembersMixIn._admin_member_signup_cmd)(
            mixin, interaction, PlayerType.NEW, _member(TARGET_ID), None, KINGRAVEN_LINK
        )

        view, kwargs = _sent_view(interaction)
        assert _texts(view)[0].splitlines()[1].startswith(f"<@{TARGET_ID}> was not signed up.")
        assert kwargs["ephemeral"] is True
