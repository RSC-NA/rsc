from collections.abc import Iterable, Sequence
from unittest.mock import AsyncMock, MagicMock

import discord
from discord import ui
from discord.utils import MISSING
from rscapi.models.franchise_gm import FranchiseGM
from rscapi.models.franchise_list import FranchiseList
from rscapi.models.league_player import LeaguePlayer
from rscapi.models.league_player_member import LeaguePlayerMember
from rscapi.models.league_player_status_enum import LeaguePlayerStatusEnum
from rscapi.models.player_franchise import PlayerFranchise
from rscapi.models.player_team import PlayerTeam
from rscapi.models.sub_status_enum import SubStatusEnum
from rscapi.models.tier import Tier

from rsc import const
from rsc.enums import Status, SubStatus
from rsc.views import Choice, ConfirmLayoutView

MEMBER_ID = 138778232802508801
OCEAN_ROLE = "The Ocean (someone)"
DESERT_ROLE = "The Desert (someoneelse)"
TIERS = [Tier(id=1, name="Premier", position=1), Tier(id=2, name="Elite", position=2)]
ROLE_NAMES = (
    const.LEAGUE_ROLE,
    const.SPECTATOR_ROLE,
    const.FORMER_PLAYER_ROLE,
    const.FREE_AGENT_ROLE,
    const.PERM_FA_ROLE,
    const.PERM_FA_WAITING_ROLE,
    const.DRAFT_ELIGIBLE,
    const.IR_ROLE,
    const.CAPTAIN_ROLE,
    const.SUBBED_OUT_ROLE,
    const.AGM_ROLE,
    const.GM_ROLE,
    "Premier",
    "PremierFA",
    "Elite",
    "EliteFA",
    OCEAN_ROLE,
    DESERT_ROLE,
)
BOT_POSITION = len(ROLE_NAMES) + 1


def sync_role(name: str, position: int) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.name = name
    role.position = position
    role.__lt__ = lambda self, other: self.position < other.position
    role.__le__ = lambda self, other: self.position <= other.position
    role.__gt__ = lambda self, other: self.position > other.position
    role.__ge__ = lambda self, other: self.position >= other.position
    return role


def sync_guild() -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = 395806681994493964
    guild.name = "RSC 3v3"
    guild.owner_id = 1
    guild.default_role = sync_role("@everyone", 0)
    guild.roles = [sync_role(name, position) for position, name in enumerate(ROLE_NAMES, start=1)]
    guild.me = MagicMock(spec=discord.Member)
    guild.me.top_role = sync_role("RSC", BOT_POSITION)
    guild.get_member = MagicMock(return_value=None)
    return guild


def forbidden() -> discord.Forbidden:
    return discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Permissions")


def sync_member(guild: MagicMock, held: Iterable[str] = (), nick: str = "nickm", *, nickname_refused: bool = False) -> MagicMock:
    held = set(held)
    member = MagicMock(spec=discord.Member)
    member.id = MEMBER_ID
    member.guild = guild
    member.display_name = nick
    member.mention = f"<@{MEMBER_ID}>"
    member.roles = [r for r in guild.roles if r.name in held]
    type(member).top_role = property(lambda self: max(self.roles, default=guild.default_role, key=lambda role: role.position))

    async def add_roles(*roles: discord.Role) -> None:
        member.roles = member.roles + [r for r in roles if r not in member.roles]

    async def remove_roles(*roles: discord.Role) -> None:
        member.roles = [r for r in member.roles if r not in roles]

    async def edit(*, nick: str = MISSING, roles: Iterable[discord.Role] = MISSING, reason: str | None = None) -> None:
        if nick is not MISSING and nickname_refused:
            raise forbidden()
        if roles is not MISSING:
            member.roles = list(roles)
        if nick is not MISSING:
            member.display_name = nick

    member.add_roles = AsyncMock(side_effect=add_roles)
    member.remove_roles = AsyncMock(side_effect=remove_roles)
    member.edit = AsyncMock(side_effect=edit)
    return member


def role_names(member: MagicMock) -> set[str]:
    return {r.name for r in member.roles}


def discord_requests(member: MagicMock) -> int:
    """Requests discord.py sends for the writes so far: one per role added or removed, one per member edit."""
    role_writes = sum(len(c.args) for c in member.add_roles.await_args_list + member.remove_roles.await_args_list)
    return role_writes + member.edit.await_count


def forget_writes(member: MagicMock) -> None:
    for write in (member.add_roles, member.remove_roles, member.edit):
        write.reset_mock()


def league_player(
    status: Status, name: str = "nickm", sub_status: SubStatus = SubStatus.NOT, *, season: int = 28, discord_id: int = MEMBER_ID
) -> LeaguePlayer:
    franchise = PlayerFranchise(id=1, name="The Ocean", prefix="OCE", gm=FranchiseGM(rsc_name="someone", discord_id=7))
    return LeaguePlayer.model_construct(
        season=season,
        status=LeaguePlayerStatusEnum(status.value),
        captain=False,
        tier=TIERS[0],
        team=PlayerTeam(id=1, team_season_id=1, name="Waves", franchise=franchise),
        player=LeaguePlayerMember(name=name, rsc_id="RSC000001", discord_id=discord_id),
        sub_status=SubStatusEnum(sub_status),
    )


def franchise_list(name: str, prefix: str, gm: FranchiseGM | None, agms: Sequence[FranchiseGM] = ()) -> FranchiseList:
    return FranchiseList(id=1, name=name, prefix=prefix, gm=gm, agms=list(agms), league=1, tiers=[], active=True, teams=[], logo=None)


def gm_franchise() -> FranchiseList:
    return franchise_list("The Ocean", "OCE", FranchiseGM(rsc_name="someone", discord_id=MEMBER_ID))


def agm_franchise() -> FranchiseList:
    return franchise_list(
        "The Ocean", "OCE", FranchiseGM(rsc_name="someone", discord_id=7), [FranchiseGM(rsc_name="nickm", discord_id=MEMBER_ID)]
    )


STAFF_ID = 42


def sync_channel(guild: MagicMock | None = None) -> MagicMock:
    """A text channel the bot can post in.

    `channel.posted` holds each message, `message.views` each view it showed and `message.files` its attachments.
    """
    channel = MagicMock(spec=discord.TextChannel)
    channel.posted = []

    async def send(*, view: ui.LayoutView, files: Sequence[discord.File] = (), **_kwargs) -> MagicMock:
        message = MagicMock(spec=discord.Message)
        message.channel = channel
        message.guild = guild
        message.views = [view]
        message.files = list(files)

        async def edit(*, view: ui.LayoutView, **_kwargs) -> None:
            message.views.append(view)

        message.edit = AsyncMock(side_effect=edit)
        channel.posted.append(message)
        return message

    channel.send = AsyncMock(side_effect=send)
    return channel


def _click(cards: list[ui.LayoutView]) -> MagicMock:
    """A button press on the command's card. Its answer replaces the card."""
    click = MagicMock(spec=discord.Interaction)

    async def edit_message(*, view: ui.LayoutView, **_kwargs) -> None:
        cards.append(view)

    click.response.edit_message = AsyncMock(side_effect=edit_message)
    return click


async def press(view: ConfirmLayoutView, choice: Choice | None, cards: list[ui.LayoutView]) -> MagicMock | None:
    """Press the button for `choice`, or with None let the prompt time out. Returns the click."""
    if choice is None:
        view.stop()
        await view.on_timeout()
        return None
    (button,) = [b for b in view.walk_children() if isinstance(b, ui.Button) and getattr(b, "choice", None) is choice]
    click = _click(cards)
    await button.callback(click)
    return click


def sync_interaction(guild: MagicMock, *, user_id: int = STAFF_ID, choice: Choice | None = Choice.CONFIRM) -> MagicMock:
    """A slash command interaction from a staff member, in a channel the bot can post in.

    `interaction.cards` holds every view its message showed, in order. A confirm prompt is
    answered at once with `choice`, and each click is kept in `interaction.clicks`.
    """
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.user = MagicMock(spec=discord.Member)
    interaction.user.id = user_id
    interaction.user.mention = f"<@{user_id}>"
    interaction.cards = []
    interaction.clicks = []

    async def show(*, view: ui.LayoutView, **_kwargs) -> None:
        interaction.cards.append(view)
        if isinstance(view, ConfirmLayoutView):
            interaction.clicks.append(await press(view, choice, interaction.cards))

    interaction.response.is_done = MagicMock(return_value=True)
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock(side_effect=show)
    interaction.edit_original_response = AsyncMock(side_effect=show)
    interaction.followup.send = AsyncMock(side_effect=show)
    interaction.channel = sync_channel(guild)
    return interaction


def prompts(interaction: MagicMock) -> list[ConfirmLayoutView]:
    return [card for card in interaction.cards if isinstance(card, ConfirmLayoutView)]


def last_card(interaction: MagicMock) -> str:
    """The text of the card the command's message was left showing."""
    return view_text(interaction.cards[-1])


def view_text(view: ui.LayoutView) -> str:
    return "\n".join(item.content for item in view.walk_children() if isinstance(item, ui.TextDisplay))


def summary_card(interaction: MagicMock) -> str:
    """The text of the summary card a sync left in the channel."""
    return view_text(interaction.channel.posted[0].views[-1])
