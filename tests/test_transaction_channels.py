import itertools
from collections.abc import Callable, Sequence
from unittest.mock import AsyncMock, MagicMock, PropertyMock

import discord
import pytest
from rscapi.models.franchise_gm import FranchiseGM
from rscapi.models.franchise_list import FranchiseList

from rsc.admin.admin import GM_CHANNEL_OVERWRITE
from rsc.admin.sync import AdminSyncMixIn
from rsc.admin.sync_job import NO_PINGS, SyncHolder, hold_guild
from rsc.admin.transaction_channels import INVALID_PREFIX
from rsc.db import AdminSettings
from rsc.transactions.transactions import TransactionMixIn
from rsc.transactions.writer import SyncKind
from rsc.views import Choice

from .memory_store import MemoryStore
from .sync_fakes import franchise_list, last_card, prompts, sync_interaction, view_text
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

    def listed_under(self, card: str, title: str) -> list[str]:
        """The channels a card lists under `title`, by name."""
        by_mention = {c.mention: c.name for c in self.all}
        for part in card.split("\n**"):
            heading, *lines = part.removeprefix("**").split("\n")
            if heading.startswith(f"{title} ("):
                listed = [line for line in lines if not line.startswith(("-# ", "...and"))]
                return [by_mention.get(line, line.strip("`").removeprefix("#")) for line in listed]
        return []


def _franchise(name: str) -> FranchiseList:
    return franchise_list(name, "XX", FranchiseGM(rsc_name="someone", discord_id=GM_ID))


async def _run(
    server: Server,
    franchises: Sequence[str],
    *,
    delete_stale: bool = False,
    gm_message: str | None = GM_MESSAGE,
    choice: Choice | None = Choice.CONFIRM,
    before_click: Callable[[], None] | None = None,
) -> MagicMock:
    """Run the command, answering its prompt with `choice`. `before_click` changes the server while the preview is up."""
    server.requests.clear()
    mixin = object.__new__(_Sync)
    mixin.store = MemoryStore(server.guild.id, AdminSettings(gm_transfer_message=gm_message))
    mixin.franchises = AsyncMock(return_value=[_franchise(name) for name in franchises])
    mixin._trans_role = AsyncMock(return_value=None)
    interaction = sync_interaction(server.guild, choice=choice)
    interaction.mixin = mixin
    if before_click is not None:
        show = interaction.followup.send.side_effect

        async def change_then_show(**kwargs):
            before_click()
            await show(**kwargs)

        interaction.followup.send.side_effect = change_then_show

    await command_callback(AdminSyncMixIn._validate_transaction_channels)(mixin, interaction, server.category, delete_stale)
    return interaction


async def _sync(server: Server, franchises: Sequence[str], *, delete_stale: bool = False, gm_message: str | None = GM_MESSAGE) -> str:
    """Run and confirm the command. The text of the card it ends on."""
    return last_card(await _run(server, franchises, delete_stale=delete_stale, gm_message=gm_message))


def _container(view: discord.ui.LayoutView) -> discord.ui.Container:
    (container,) = view.children
    assert isinstance(container, discord.ui.Container)
    return container


def _buttons(view: discord.ui.LayoutView) -> list[discord.ui.Button]:
    return [item for item in view.walk_children() if isinstance(item, discord.ui.Button)]


def _headings(card: str) -> set[str]:
    return {line.split(" (")[0].strip("*") for line in card.split("\n") if line.startswith("**") and line.endswith(")**")}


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
        assert server.listed_under(card, "Created") == ["birch-owls-transactions"]
        assert "Sorted the category. 3 channels were left alone." in card

    async def test_the_whole_category_is_sorted_with_one_request(self):
        server = Server(["dune-hawks-transactions", "cedar-wolves-transactions", "amber-foxes-transactions"])

        await _sync(server, ["Amber Foxes", "Birch Owls", "Cedar Wolves", "Dune Hawks"])

        assert server.requests == [("create", "birch-owls-transactions"), ("move",)]

    async def test_a_category_already_in_order_is_not_moved(self):
        server = Server(["amber-foxes-transactions", "birch-owls-transactions"])

        interaction = await _run(server, ["Amber Foxes", "Birch Owls", "Cedar Wolves"])

        assert server.requests == [("create", "cedar-wolves-transactions")]
        assert server.client_order() == ["amber-foxes-transactions", "birch-owls-transactions", "cedar-wolves-transactions"]
        assert "**Order**" not in view_text(prompts(interaction)[0])
        assert "Sorted the category" not in last_card(interaction)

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
        assert server.requests == [("move",)]
        assert "Renamed" not in _headings(card)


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
        assert server.listed_under(card, "Renamed") == ["invalid-lost-rivers-transactions", "invalid-old-pines-transactions"]
        assert "archive category" in card
        assert "Deleted" not in _headings(card)

    async def test_marking_changes_only_the_name(self):
        server = Server(["amber-foxes-transactions", "old-pines-transactions"])

        await _sync(server, ["Amber Foxes"])

        assert server.requests == [("rename", "old-pines-transactions", "invalid-old-pines-transactions")]

    async def test_a_second_run_changes_nothing_and_asks_nothing(self):
        server = Server(["old-pines-transactions", "dune-hawks-transactions", "lost-rivers-transactions"])
        franchises = ["Amber Foxes", "Dune Hawks"]
        await _sync(server, franchises)
        after_first = server.client_order()

        second = await _run(server, franchises)

        assert server.requests == []
        assert server.client_order() == after_first
        assert prompts(second) == []
        (card,) = second.cards
        assert _container(card).accent_colour == discord.Colour.blue()
        text = view_text(card)
        assert "All 4 channels already match the API and the category is in order. Nothing to confirm." in text
        assert server.listed_under(text, "GM not in server") == ["amber-foxes-transactions", "dune-hawks-transactions"]

    async def test_a_channel_that_is_no_franchise_channel_is_not_marked(self):
        server = Server(["amber-foxes-transactions", "rules", "old-pines-transactions-archive", "transactions"])

        interaction = await _run(server, ["Amber Foxes"])

        assert server.requests == []
        assert prompts(interaction) == []

    async def test_a_returning_franchise_gets_its_marked_channel_back(self):
        server = Server(["amber-foxes-transactions", "cedar-wolves-transactions", "invalid-birch-owls-transactions"])

        card = await _sync(server, ["Amber Foxes", "Birch Owls", "Cedar Wolves"])

        assert server.requests == [("rename", "invalid-birch-owls-transactions", "birch-owls-transactions"), ("move",)]
        assert server.client_order() == ["amber-foxes-transactions", "birch-owls-transactions", "cedar-wolves-transactions"]
        assert server.listed_under(card, "Renamed") == ["birch-owls-transactions"]
        assert "Created" not in _headings(card)

    async def test_a_marked_channel_stays_marked_when_the_franchise_has_a_channel(self):
        server = Server(["birch-owls-transactions", "invalid-birch-owls-transactions"])

        interaction = await _run(server, ["Birch Owls"])

        assert server.requests == []
        assert prompts(interaction) == []


class TestDeleteStale:
    async def test_stale_channels_are_deleted_instead_of_marked(self):
        server = Server(["old-pines-transactions", "amber-foxes-transactions", "invalid-lost-rivers-transactions"])

        card = await _sync(server, ["Amber Foxes"], delete_stale=True)

        assert server.requests == [("delete", "old-pines-transactions"), ("delete", "invalid-lost-rivers-transactions")]
        assert server.client_order() == ["amber-foxes-transactions"]
        assert server.listed_under(card, "Deleted") == ["old-pines-transactions", "invalid-lost-rivers-transactions"]
        assert _headings(card) == {"Deleted", "GM not in server"}

    async def test_a_returning_franchise_keeps_its_marked_channel(self):
        server = Server(["invalid-birch-owls-transactions"])

        await _sync(server, ["Birch Owls"], delete_stale=True)

        assert server.client_order() == ["birch-owls-transactions"]


class TestExistingChannels:
    async def test_a_channel_outside_the_category_counts_as_found(self):
        server = Server(["amber-foxes-transactions"], outside=["birch-owls-transactions"])

        interaction = await _run(server, ["Amber Foxes", "Birch Owls"])

        assert server.requests == []
        assert "All 2 channels already match the API" in last_card(interaction)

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
        assert server.listed_under(card, "GM access added") == [f"<@{GM_ID}> · Posted in {channel.mention}"]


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

        interaction = await _run(server, ["Amber Foxes"])

        assert server.requests == []
        assert len(server.welcomes) == 1
        assert prompts(interaction) == []

    async def test_a_gm_missing_from_the_server_is_reported(self):
        server = Server(["amber-foxes-transactions"])

        card = last_card(await _run(server, ["Amber Foxes"]))

        assert server.requests == []
        assert server.listed_under(card, "GM not in server") == ["amber-foxes-transactions"]

    async def test_without_a_gm_message_the_gm_still_gets_access_and_staff_are_told(self):
        server = Server(["amber-foxes-transactions"])
        server.seat_gm()

        card = await _sync(server, ["Amber Foxes"], gm_message=None)

        assert server.requests == [("grant", "amber-foxes-transactions")]
        assert server.welcomes == []
        assert server.listed_under(card, "GM access added") == [
            f"<@{GM_ID}> · Not posted. Set one with `/admin franchise transfermessage`."
        ]


class TestPreview:
    """The card staff confirm lists what the run will do, and the run does that and nothing else."""

    async def test_the_preview_lists_the_plan_and_nothing_is_changed_before_the_click(self):
        server = Server(["dune-hawks-transactions", "old-pines-transactions", "invalid-birch-owls-transactions"])
        server.seat_gm()
        seen: list[list[tuple[str, ...]]] = []

        interaction = await _run(
            server, ["Amber Foxes", "Birch Owls", "Dune Hawks"], before_click=lambda: seen.append(list(server.requests))
        )

        assert seen == [[]]
        preview = prompts(interaction)[0]
        text = view_text(preview)
        dune, pines, birch = (
            server.channel(n) for n in ("dune-hawks-transactions", "invalid-old-pines-transactions", "birch-owls-transactions")
        )
        assert text.startswith("## Transaction Channel Sync\n-# Category Transactions · 3 active franchises")
        assert "**Create (1)**\n`#amber-foxes-transactions`" in text
        assert f"**Rename (2)**\n{birch.mention} → `birch-owls-transactions`\n-# Franchise is active again" in text
        assert f"{pines.mention} → `invalid-old-pines-transactions`\n-# No active franchise. Messages are kept." in text
        assert (
            f"**GM access to add (3)**\n<@{GM_ID}> · `#amber-foxes-transactions`\n<@{GM_ID}> · `#birch-owls-transactions`\n"
            f"<@{GM_ID}> · {dune.mention}"
        ) in text
        assert "**Order**\nThe category will be re-sorted." in text
        assert "left alone" not in text
        confirm, cancel = _buttons(preview)
        assert (confirm.label, confirm.style, cancel.label) == ("Confirm", discord.ButtonStyle.success, "Cancel")
        assert _container(preview).accent_colour == discord.Colour.orange()

    async def test_the_click_is_answered_once_with_the_working_card(self):
        server = Server(["old-pines-transactions"])

        interaction = await _run(server, ["Amber Foxes"])

        (click,) = interaction.clicks
        click.response.edit_message.assert_awaited_once()
        working = click.response.edit_message.await_args.kwargs["view"]
        assert view_text(working).startswith("## Syncing Transaction Channels\nRunning the plan you confirmed.")
        assert _container(working).accent_colour == discord.Colour.yellow()

    async def test_a_plan_that_deletes_says_so_on_a_red_button(self):
        server = Server(["old-pines-transactions", "lost-rivers-transactions", "amber-foxes-transactions"])

        interaction = await _run(server, ["Amber Foxes"], delete_stale=True, choice=Choice.CANCEL)

        preview = prompts(interaction)[0]
        old, lost = server.channel("old-pines-transactions"), server.channel("lost-rivers-transactions")
        assert f"**Delete (2)**\n{old.mention}\n{lost.mention}\n-# No active franchise matches these." in view_text(preview)
        confirm, _ = _buttons(preview)
        assert (confirm.label, confirm.style) == ("Delete 2 and sync", discord.ButtonStyle.danger)
        assert _container(preview).accent_colour == discord.Colour.red()

    @pytest.mark.parametrize("choice", [Choice.CANCEL, None], ids=["cancel", "timeout"])
    async def test_cancel_or_timeout_changes_nothing(self, choice):
        server = Server(["old-pines-transactions", "amber-foxes-transactions"])

        interaction = await _run(server, ["Amber Foxes", "Birch Owls"], delete_stale=True, choice=choice)

        assert server.requests == []
        assert last_card(interaction).startswith("## Sync Cancelled" if choice else "## Time Out")

    async def test_the_franchise_list_is_read_once(self):
        server = Server(["old-pines-transactions"])

        interaction = await _run(server, ["Amber Foxes"])

        assert interaction.mixin.franchises.await_count == 1
        assert last_card(interaction).startswith("## Transaction Channel Sync\n-# Done in")

    @pytest.mark.parametrize(
        "change",
        [
            lambda server: setattr(server.channel("old-pines-transactions"), "name", "old-pines-chat"),
            lambda server: server._add(discord.TextChannel, "new-hawks-transactions", 99),
            lambda server: server.all.remove(server.channel("old-pines-transactions")),
            lambda server: setattr(server.channel("amber-foxes-transactions"), "position", 1),
        ],
        ids=["renamed", "added", "removed", "moved"],
    )
    async def test_a_category_that_changed_after_the_preview_is_left_alone(self, change):
        server = Server(["amber-foxes-transactions", "old-pines-transactions"])

        interaction = await _run(server, ["Amber Foxes", "Birch Owls"], before_click=lambda: change(server))

        assert server.requests == []
        card = interaction.cards[-1]
        assert view_text(card) == (
            "## Category Changed\nChannels in Transactions were added, removed or renamed after you saw the preview. "
            "Nothing was changed. Run the command again to see a new plan."
        )
        assert _container(card).accent_colour == discord.Colour.red()

    async def test_a_second_sync_is_refused_while_another_holds_the_server(self):
        server = Server(["old-pines-transactions"])

        with hold_guild(server.guild.id, SyncHolder(SyncKind.FRANCHISE_ROLES, "<@7>")):
            interaction = await _run(server, ["Amber Foxes"])

        assert server.requests == []
        assert prompts(interaction) == []
        text = last_card(interaction)
        assert text.startswith("## Sync Already Running\nA franchise role sync started by <@7>")
        assert text.endswith("is still running. Try again when it ends.")

    async def test_every_card_is_sent_without_pings(self):
        server = Server(["amber-foxes-transactions"])
        server.seat_gm()

        interaction = await _run(server, ["Amber Foxes"])

        sends = interaction.followup.send.await_args_list + interaction.edit_original_response.await_args_list
        assert sends
        assert all(call.kwargs["allowed_mentions"] is NO_PINGS for call in sends)


class TestCardLimits:
    """A Components V2 message holds 40 components and 4,000 characters of text."""

    @staticmethod
    def _long_name(i: int) -> str:
        return f"the-long-lost-franchise-of-season-{i:02}-transactions"

    @staticmethod
    def _assert_fits(card: discord.ui.LayoutView):
        assert len(view_text(card)) <= 4000
        assert sum(1 for _ in card.walk_children()) <= 40

    @pytest.mark.parametrize("delete_stale", [False, True])
    async def test_a_long_list_is_cut_with_a_count_of_the_rest(self, delete_stale):
        stale = [self._long_name(i) for i in range(45)]
        server = Server(stale)

        interaction = await _run(server, ["Amber Foxes"], delete_stale=delete_stale)

        preview, result = prompts(interaction)[0], interaction.cards[-1]
        for card in (preview, result):
            self._assert_fits(card)
        heading = "Deleted" if delete_stale else "Renamed"
        listed = server.listed_under(view_text(result), heading)
        assert len(listed) == 20
        assert f"**{heading} (45)**" in view_text(result)
        assert "...and 25 more" in view_text(result)

    @pytest.mark.parametrize("padding", range(0, 200, 25))
    async def test_a_full_card_stays_within_discords_limits(self, padding):
        stale = [f"{'a-very-long-franchise-name-' * 3}{i:02}-transactions" for i in range(70)]
        stale[0] = "x" * padding + stale[0]
        franchises = [f"Franchise {i:02} {'Long Name ' * 4}" for i in range(30)]

        interaction = await _run(Server(stale), franchises)

        for card in (prompts(interaction)[0], interaction.cards[-1]):
            self._assert_fits(card)
