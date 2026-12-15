import itertools
from collections.abc import Sequence
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import discord
import pytest
from rscapi.models.franchise_gm import FranchiseGM
from rscapi.models.franchise_list import FranchiseList

from rsc.admin.admin import GM_CHANNEL_OVERWRITE
from rsc.admin.sync import AdminSyncMixIn
from rsc.admin.transaction_channels import INVALID_PREFIX
from rsc.db import AdminSettings
from rsc.embeds import EmbedLimits
from rsc.transactions.transactions import TransactionMixIn

from .memory_store import MemoryStore
from .sync_fakes import franchise_list, sync_interaction
from .utils import command_callback

CATEGORY_ID = 500
GM_ID = 77
GM_MESSAGE = "Your transaction channel is ready."
FIRST_POSITION = 7
POSITION_GAP = 3
VOICE_POSITION = FIRST_POSITION


class _Sync(AdminSyncMixIn, TransactionMixIn): ...


_Sync.__abstractmethods__ = frozenset()


class Server:
    def __init__(self, names: Sequence[str], *, forums: Sequence[str] = (), outside: Sequence[str] = ()):
        self.ids = itertools.count(1_300_000_000_000_000_000)
        self.all: list[MagicMock] = []
        self.requests: list[tuple[str, ...]] = []
        self.welcomes: list[str] = []
        self.gm_overwrites: dict[int, discord.PermissionOverwrite] = {}

        self.guild = MagicMock(spec=discord.Guild)
        self.guild.id = 1
        self.guild.default_role = MagicMock(spec=discord.Role)
        self.guild.get_member = MagicMock(return_value=None)
        type(self.guild).channels = PropertyMock(side_effect=lambda: list(self.all))
        self.guild.create_text_channel = AsyncMock(side_effect=self._create)
        self.guild._state.http.bulk_channel_update = AsyncMock(side_effect=self._move)

        self.category = MagicMock(spec=discord.CategoryChannel)
        self.category.id = CATEGORY_ID
        self.category.name = "Transactions"
        # discord.py lists a category's text channels above the rest, by position alone.
        type(self.category).channels = PropertyMock(
            side_effect=lambda: sorted(self._inside(), key=lambda c: (not isinstance(c, discord.TextChannel), c.position))
        )

        for index, name in enumerate(names):
            kind = discord.ForumChannel if name in forums else discord.TextChannel
            self._add(kind, name, FIRST_POSITION + POSITION_GAP * index)
        self.voice = self._add(discord.VoiceChannel, "Trade Calls", VOICE_POSITION)
        for name in outside:
            self._add(discord.TextChannel, name, 0, category_id=CATEGORY_ID + 1)

    def _inside(self) -> list[MagicMock]:
        return [c for c in self.all if c.category_id == CATEGORY_ID]

    def _add(self, kind: type, name: str, position: int, category_id: int = CATEGORY_ID) -> MagicMock:
        channel = MagicMock(spec=kind)
        channel.id = next(self.ids)
        channel.name = name
        channel.position = position
        channel.category_id = category_id
        channel.mention = f"<#{channel.id}>"

        async def edit(**changes):
            self.requests.append(("rename", channel.name, changes["name"], *sorted(changes.keys() - {"name", "reason"})))
            channel.name = changes["name"]

        async def delete(**_kwargs):
            self.requests.append(("delete", channel.name))
            self.all.remove(channel)

        async def send(content: str, **_kwargs):
            self.requests.append(("send", channel.name))
            self.welcomes.append(content)

        async def set_permissions(target, *, overwrite, **_kwargs):
            self.requests.append(("grant", channel.name))
            self.gm_overwrites[channel.id] = overwrite

        def permissions_for(_member):
            granted = self.gm_overwrites.get(channel.id)
            return discord.Permissions(view_channel=bool(granted and granted.view_channel))

        channel.edit = AsyncMock(side_effect=edit)
        channel.delete = AsyncMock(side_effect=delete)
        channel.send = AsyncMock(side_effect=send)
        channel.set_permissions = AsyncMock(side_effect=set_permissions)
        channel.permissions_for = MagicMock(side_effect=permissions_for)
        self.all.append(channel)
        return channel

    async def _create(self, name: str, category: MagicMock, **_kwargs) -> MagicMock:
        self.requests.append(("create", name))
        return self._add(discord.TextChannel, name, max(c.position for c in self.all) + 1, category.id)

    async def _move(self, _guild_id: int, payload: list[dict[str, int]], **_kwargs) -> None:
        self.requests.append(("move",))
        by_id = {c.id: c for c in self.all}
        for update in payload:
            by_id[update["id"]].position = update["position"]

    def seat_gm(self) -> MagicMock:
        gm = MagicMock(spec=discord.Member)
        gm.id = GM_ID
        gm.mention = f"<@{GM_ID}>"
        self.guild.get_member = MagicMock(side_effect={GM_ID: gm}.get)
        return gm

    def channel(self, name: str) -> MagicMock:
        return next(c for c in self.all if c.name == name)

    def client_order(self) -> list[str]:
        listed = [c for c in self._inside() if not isinstance(c, discord.VoiceChannel)]
        return [c.name for c in sorted(listed, key=lambda c: (c.position, c.id))]

    def listed_under(self, card: discord.Embed, title: str) -> list[str]:
        by_mention = {c.mention: c.name for c in self.all}
        lines = [line for f in card.fields if f.name in (title, f"{title} (cont.)") for line in (f.value or "").split("\n")]
        return [by_mention.get(line, line) for line in lines if line]


def _franchise(name: str) -> FranchiseList:
    return franchise_list(name, "XX", FranchiseGM(rsc_name="someone", discord_id=GM_ID))


async def _sync(
    server: Server, franchises: Sequence[str], *, delete_stale: bool = False, gm_message: str | None = GM_MESSAGE
) -> discord.Embed:
    server.requests.clear()
    mixin = object.__new__(_Sync)
    mixin.store = MemoryStore(server.guild.id, AdminSettings(gm_transfer_message=gm_message))
    mixin.franchises = AsyncMock(return_value=[_franchise(name) for name in franchises])
    mixin._trans_role = AsyncMock(return_value=None)
    interaction = sync_interaction(server.guild)

    with patch("rsc.admin.sync.ConfirmSyncView") as confirm:
        confirm.return_value.prompt = AsyncMock()
        confirm.return_value.wait = AsyncMock()
        confirm.return_value.result = True
        await command_callback(AdminSyncMixIn._validate_transaction_channels)(mixin, interaction, server.category, delete_stale)

    return interaction.edit_original_response.await_args.kwargs["embed"]


def _field_names(card: discord.Embed) -> set[str | None]:
    return {f.name for f in card.fields}


class TestSorting:
    async def test_a_new_channel_is_slotted_in_alphabetically(self):
        server = Server(["dune-hawks-transactions", "amber-foxes-transactions", "cedar-wolves-transactions"])

        card = await _sync(server, ["Amber Foxes", "Birch Owls", "Cedar Wolves", "Dune Hawks"])

        assert server.client_order() == [
            "amber-foxes-transactions",
            "birch-owls-transactions",
            "cedar-wolves-transactions",
            "dune-hawks-transactions",
        ]
        assert server.listed_under(card, "Found") == ["amber-foxes-transactions", "cedar-wolves-transactions", "dune-hawks-transactions"]
        assert server.listed_under(card, "Created") == ["birch-owls-transactions"]
        assert "Sorted the category" in (card.description or "")

    async def test_the_whole_category_is_sorted_with_one_request(self):
        server = Server(["dune-hawks-transactions", "cedar-wolves-transactions", "amber-foxes-transactions"])

        await _sync(server, ["Amber Foxes", "Birch Owls", "Cedar Wolves", "Dune Hawks"])

        assert server.requests == [("create", "birch-owls-transactions"), ("move",)]

    async def test_a_category_already_in_order_is_not_moved(self):
        server = Server(["amber-foxes-transactions", "birch-owls-transactions"])

        card = await _sync(server, ["Amber Foxes", "Birch Owls", "Cedar Wolves"])

        assert server.requests == [("create", "cedar-wolves-transactions")]
        assert server.client_order() == ["amber-foxes-transactions", "birch-owls-transactions", "cedar-wolves-transactions"]
        assert "Sorted the category" not in (card.description or "")

    async def test_other_channels_keep_their_place(self):
        server = Server(
            ["rules", "dune-hawks-transactions", "trade-talk-transactions", "amber-foxes-transactions", "archive-notes"],
            forums=["trade-talk-transactions"],
        )

        await _sync(server, ["Amber Foxes", "Birch Owls", "Dune Hawks"])

        assert server.client_order() == [
            "rules",
            "amber-foxes-transactions",
            "trade-talk-transactions",
            "birch-owls-transactions",
            "dune-hawks-transactions",
            "archive-notes",
        ]
        assert server.voice.position == VOICE_POSITION

    async def test_delete_stale_leaves_a_forum_in_the_category(self):
        server = Server(["amber-foxes-transactions", "trade-talk-transactions"], forums=["trade-talk-transactions"])

        await _sync(server, ["Amber Foxes"], delete_stale=True)

        assert server.client_order() == ["amber-foxes-transactions", "trade-talk-transactions"]

    async def test_a_franchise_whose_name_starts_with_the_mark_keeps_its_channel(self):
        server = Server(["zinc-otters-transactions", "invalid-inputs-transactions"])

        card = await _sync(server, ["Invalid Inputs", "Zinc Otters"])

        assert server.client_order() == ["invalid-inputs-transactions", "zinc-otters-transactions"]
        assert server.listed_under(card, "Found") == ["invalid-inputs-transactions", "zinc-otters-transactions"]


class TestStaleChannels:
    async def test_a_stale_channel_is_renamed_and_kept_below_the_active_ones(self):
        server = Server(["old-pines-transactions", "zinc-otters-transactions", "lost-rivers-transactions", "amber-foxes-transactions"])

        card = await _sync(server, ["Amber Foxes", "Zinc Otters"])

        assert server.client_order() == [
            "amber-foxes-transactions",
            "zinc-otters-transactions",
            "invalid-lost-rivers-transactions",
            "invalid-old-pines-transactions",
        ]
        assert server.listed_under(card, "Marked invalid") == ["invalid-lost-rivers-transactions", "invalid-old-pines-transactions"]
        assert "archive" in (card.description or "")
        assert "Deleted" not in _field_names(card)

    async def test_marking_changes_only_the_name(self):
        server = Server(["amber-foxes-transactions", "old-pines-transactions"])

        await _sync(server, ["Amber Foxes"])

        assert server.requests == [("rename", "old-pines-transactions", "invalid-old-pines-transactions")]

    async def test_a_second_run_changes_nothing_and_reports_the_same_channels(self):
        server = Server(["old-pines-transactions", "dune-hawks-transactions", "lost-rivers-transactions"])
        franchises = ["Amber Foxes", "Dune Hawks"]
        first = await _sync(server, franchises)
        after_first = server.client_order()

        second = await _sync(server, franchises)

        assert server.requests == []
        assert server.client_order() == after_first
        assert server.listed_under(second, "Already marked invalid") == server.listed_under(first, "Marked invalid")
        assert server.listed_under(second, "Found") == ["amber-foxes-transactions", "dune-hawks-transactions"]
        assert _field_names(second) == {"Found", "Already marked invalid", "GM Not In Server"}
        assert "archive" in (second.description or "")

    async def test_a_channel_that_is_no_franchise_channel_is_not_marked(self):
        server = Server(["amber-foxes-transactions", "rules", "old-pines-transactions-archive", "transactions"])

        card = await _sync(server, ["Amber Foxes"])

        assert server.requests == []
        assert _field_names(card) == {"Found", "GM Not In Server"}

    async def test_a_returning_franchise_gets_its_marked_channel_back(self):
        server = Server(["amber-foxes-transactions", "cedar-wolves-transactions", "invalid-birch-owls-transactions"])

        card = await _sync(server, ["Amber Foxes", "Birch Owls", "Cedar Wolves"])

        assert server.requests == [("rename", "invalid-birch-owls-transactions", "birch-owls-transactions"), ("move",)]
        assert server.client_order() == ["amber-foxes-transactions", "birch-owls-transactions", "cedar-wolves-transactions"]
        assert server.listed_under(card, "Restored") == ["birch-owls-transactions"]
        assert "Created" not in _field_names(card)

    async def test_a_marked_channel_stays_marked_when_the_franchise_has_a_channel(self):
        server = Server(["birch-owls-transactions", "invalid-birch-owls-transactions"])

        card = await _sync(server, ["Birch Owls"])

        assert server.requests == []
        assert server.listed_under(card, "Already marked invalid") == ["invalid-birch-owls-transactions"]


class TestDeleteStale:
    async def test_stale_channels_are_deleted_instead_of_marked(self):
        server = Server(["old-pines-transactions", "amber-foxes-transactions", "invalid-lost-rivers-transactions"])

        card = await _sync(server, ["Amber Foxes"], delete_stale=True)

        assert server.requests == [("delete", "old-pines-transactions"), ("delete", "invalid-lost-rivers-transactions")]
        assert server.client_order() == ["amber-foxes-transactions"]
        assert server.listed_under(card, "Deleted") == ["old-pines-transactions", "invalid-lost-rivers-transactions"]
        assert _field_names(card) == {"Found", "Deleted", "GM Not In Server"}

    async def test_a_returning_franchise_keeps_its_marked_channel(self):
        server = Server(["invalid-birch-owls-transactions"])

        await _sync(server, ["Birch Owls"], delete_stale=True)

        assert server.client_order() == ["birch-owls-transactions"]


class TestExistingChannels:
    async def test_a_channel_outside_the_category_counts_as_found(self):
        server = Server(["amber-foxes-transactions"], outside=["birch-owls-transactions"])

        card = await _sync(server, ["Amber Foxes", "Birch Owls"])

        assert server.requests == []
        assert server.listed_under(card, "Found") == ["amber-foxes-transactions", "birch-owls-transactions"]

    async def test_a_new_channel_is_private_to_its_gm_and_welcomes_them(self):
        server = Server([])
        server.seat_gm()

        card = await _sync(server, ["Amber Foxes"])

        overwrites = server.guild.create_text_channel.await_args.kwargs["overwrites"]
        assert overwrites[server.guild.default_role].view_channel is False
        channel = server.channel("amber-foxes-transactions")
        assert server.gm_overwrites[channel.id] == GM_CHANNEL_OVERWRITE
        assert server.requests == [("create", channel.name), ("grant", channel.name), ("send", channel.name)]
        assert server.welcomes == [f"<@{GM_ID}>\n\n{GM_MESSAGE}"]
        assert server.listed_under(card, "GM Access Added") == [f"<@{GM_ID}> · Posted in {channel.mention}"]


class TestGmAccess:
    async def test_an_existing_channel_the_gm_cannot_see_is_opened_to_them_then_they_are_welcomed(self):
        server = Server(["amber-foxes-transactions"])
        server.seat_gm()

        await _sync(server, ["Amber Foxes"])

        assert server.requests == [("grant", "amber-foxes-transactions"), ("send", "amber-foxes-transactions")]
        assert server.welcomes == [f"<@{GM_ID}>\n\n{GM_MESSAGE}"]

    async def test_a_restored_channel_is_opened_to_the_new_gm(self):
        server = Server([f"{INVALID_PREFIX}amber-foxes-transactions"])
        server.seat_gm()

        await _sync(server, ["Amber Foxes"])

        channel = server.channel("amber-foxes-transactions")
        assert server.gm_overwrites[channel.id] == GM_CHANNEL_OVERWRITE
        assert server.welcomes == [f"<@{GM_ID}>\n\n{GM_MESSAGE}"]

    async def test_a_channel_outside_the_category_is_opened_to_its_gm(self):
        server = Server([], outside=["amber-foxes-transactions"])
        server.seat_gm()

        await _sync(server, ["Amber Foxes"])

        assert server.requests == [("grant", "amber-foxes-transactions"), ("send", "amber-foxes-transactions")]

    async def test_a_gm_who_can_already_see_their_channel_is_not_pinged_again(self):
        server = Server([])
        server.seat_gm()
        await _sync(server, ["Amber Foxes"])

        card = await _sync(server, ["Amber Foxes"])

        assert server.requests == []
        assert len(server.welcomes) == 1
        assert "GM Access Added" not in _field_names(card)

    async def test_a_gm_missing_from_the_server_is_reported(self):
        server = Server(["amber-foxes-transactions"])

        card = await _sync(server, ["Amber Foxes"])

        assert server.requests == []
        assert server.listed_under(card, "GM Not In Server") == ["amber-foxes-transactions"]

    async def test_without_a_gm_message_the_gm_still_gets_access_and_staff_are_told(self):
        server = Server(["amber-foxes-transactions"])
        server.seat_gm()

        card = await _sync(server, ["Amber Foxes"], gm_message=None)

        assert server.requests == [("grant", "amber-foxes-transactions")]
        assert server.welcomes == []
        assert server.listed_under(card, "GM Access Added") == [
            f"<@{GM_ID}> · Not posted. Set one with `/admin franchise transfermessage`."
        ]


class TestCardLimits:
    @staticmethod
    def _long_name(i: int) -> str:
        return f"the-long-lost-franchise-of-season-{i:02}-transactions"

    def _assert_fits(self, card: discord.Embed):
        assert all(len(f.value or "") <= EmbedLimits.Field.Value for f in card.fields)
        assert len(card) <= EmbedLimits.Total
        assert card.footer.text is None

    @pytest.mark.parametrize("delete_stale", [False, True])
    async def test_every_stale_channel_is_listed_when_one_field_cannot_hold_them(self, delete_stale):
        stale = [self._long_name(i) for i in range(45)]
        server = Server(stale)

        card = await _sync(server, ["Amber Foxes"], delete_stale=delete_stale)

        self._assert_fits(card)
        if delete_stale:
            assert server.listed_under(card, "Deleted") == stale
        else:
            assert server.listed_under(card, "Marked invalid") == [INVALID_PREFIX + name for name in stale]

    async def test_every_found_channel_is_listed_when_one_field_cannot_hold_them(self):
        franchises = [f"Franchise {i:02}" for i in range(48)]
        channels = [f"franchise-{i:02}-transactions" for i in range(48)]
        server = Server(channels)

        card = await _sync(server, franchises)

        self._assert_fits(card)
        assert server.listed_under(card, "Found") == channels

    async def test_a_card_too_full_for_every_channel_says_so(self):
        stale = [f"{'a-very-long-franchise-name-' * 3}{i:02}-transactions" for i in range(70)]
        server = Server(stale)

        card = await _sync(server, ["Amber Foxes"], delete_stale=True)

        assert all(len(f.value or "") <= EmbedLimits.Field.Value for f in card.fields)
        assert len(card) <= EmbedLimits.Total
        assert len(server.listed_under(card, "Deleted")) < len(stale)
        assert card.footer.text == "Some channels did not fit on this card."

    @pytest.mark.parametrize("padding", range(0, 100, 5))
    async def test_a_full_card_stays_within_discords_total(self, padding):
        stale = [f"{'a-very-long-franchise-name-' * 3}{i:02}-transactions" for i in range(70)]
        stale[0] = "x" * padding + stale[0]

        card = await _sync(Server(stale), ["Amber Foxes"], delete_stale=True)

        assert len(card) <= EmbedLimits.Total
