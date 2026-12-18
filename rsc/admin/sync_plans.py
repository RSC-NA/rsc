"""What a structural sync will change, worked out from the server before staff confirm, and the cards that show it.

Each plan is built from the API read and the bot's cache, with no Discord requests. The preview
card and the result card are both drawn from the plan, so they cannot disagree about what was
shown and what was done.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import discord
from discord import ui
from rscapi.models.franchise_list import FranchiseList

from rsc.admin.transaction_channels import ACTIVE_FATES, ChannelPlan, Fate, Planned
from rsc.utils import utils

TEXT_LIMIT = 4000
# Text kept free for the lines a card adds after its lists, such as the count of what is left alone.
TAIL_RESERVE = 300
LIST_LIMIT = 20

Fingerprint = tuple[tuple[int, str, int], ...]


class SyncRefusedError(Exception):
    """The API data or the server is not in a state a sync can work from. Nothing was changed."""


def plural(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


def all_match(count: int, one: str, many: str) -> str:
    return f"The {one} already matches the API" if count == 1 else f"All {count:,} {many} already match the API"


def duration(seconds: float) -> str:
    return plural(round(seconds), "second", "seconds")


def _fit(lines: Sequence[str], room: int, limit: int) -> list[str]:
    shown: list[str] = []
    for line in lines[:limit]:
        room -= len(line) + 1
        if room < 0:
            break
        shown.append(line)
    if hidden := len(lines) - len(shown):
        shown.append(f"...and {hidden:,} more")
    return shown


class PlanCard:
    """One Components V2 card: a title and subtitle, then sections of capped lists.

    A section's list stops at `LIST_LIMIT` lines, or sooner when the card nears Discord's
    4,000 characters of text, and ends with "...and N more". `items()` builds fresh components
    on each call, so one card can be shown in more than one message.
    """

    def __init__(self, title: str, subtitle: str = ""):
        # Each part is a text display, or None for a separator.
        self.parts: list[str | None] = []
        self.room = TEXT_LIMIT - TAIL_RESERVE
        self.text(f"## {title}\n-# {subtitle}" if subtitle else f"## {title}")

    def text(self, content: str) -> None:
        self.room -= len(content)
        self.parts.append(content)

    def separator(self) -> None:
        self.parts.append(None)

    def section(self, heading: str, lines: Sequence[str], *, note: str = "", count: int | None = None) -> None:
        if not lines:
            return
        head = f"**{heading} ({count if count is not None else len(lines):,})**"
        tail = f"\n-# {note}" if note else ""
        more = len("\n...and 99,999 more")
        self.text("\n".join([head, *_fit(lines, self.room - len(head) - len(tail) - more, LIST_LIMIT)]) + tail)

    def items(self) -> list[ui.Item[Any]]:
        return [ui.TextDisplay(part) if part is not None else ui.Separator(spacing=discord.SeparatorSpacing.small) for part in self.parts]

    def view(self, colour: discord.Colour) -> ui.LayoutView:
        view = ui.LayoutView(timeout=None)
        view.add_item(ui.Container(*self.items(), accent_colour=colour))
        return view


# Transaction channels

RENAME_NOTES = {
    Fate.RESTORED: "Franchise is active again",
    Fate.MARKED: "No active franchise. Messages are kept.",
}


def listed_channels(category: discord.CategoryChannel) -> list[discord.TextChannel | discord.ForumChannel]:
    """The category's text list, top to bottom. Voice and stage channels are ordered apart from these, below them."""
    return sorted(
        (c for c in category.channels if isinstance(c, discord.TextChannel | discord.ForumChannel)),
        key=lambda c: (c.position, c.id),
    )


def fingerprint(channels: Sequence[discord.abc.GuildChannel]) -> Fingerprint:
    return tuple((c.id, c.name, c.position) for c in channels)


def will_sort(listing: Sequence[Planned], positions: Mapping[int, int]) -> bool:
    """Whether the category needs sorting once the plan runs. A new channel lands below the others, newest last."""
    keys = [(positions[e.id], e.id) if e.id is not None else (math.inf, n) for n, e in enumerate(listing)]
    return sorted(keys) != keys


@dataclass(frozen=True)
class GmAccess:
    """A GM the sync lets into their franchise's channel. `channel.id` is None for a channel the sync creates."""

    gm: discord.Member
    channel: Planned


@dataclass(frozen=True)
class TransactionChannelPlan:
    """Everything `/admin sync transactionchannels` will do, from one franchise read.

    `fingerprint` is the category's text list when the plan was made. A confirm whose category
    no longer matches it is refused.
    """

    category: discord.CategoryChannel
    franchises: int
    channels: ChannelPlan
    moved: bool
    gm_access: tuple[GmAccess, ...]
    gm_missing: tuple[Planned, ...]
    elsewhere: tuple[discord.TextChannel, ...]
    fingerprint: Fingerprint

    @property
    def created(self) -> list[Planned]:
        return [e for e in self.channels.listing if e.fate is Fate.CREATED]

    @property
    def renamed(self) -> list[Planned]:
        return [e for e in self.channels.listing if e.fate in RENAME_NOTES]

    @property
    def unchanged(self) -> int:
        """Franchise channels the sync neither renames nor opens to a GM."""
        opened = {a.channel.id for a in self.gm_access}
        kept = [e.id for e in self.channels.listing if e.fate in (Fate.FOUND, Fate.ALREADY_MARKED)]
        return sum(i not in opened for i in [*kept, *(c.id for c in self.elsewhere)])

    def changes_nothing(self) -> bool:
        return not (self.channels.deleted or self.created or self.renamed or self.moved or self.gm_access)


@dataclass(frozen=True)
class Done:
    """What a confirmed sync did. `made` maps the name of each thing it created to its mention."""

    elapsed_s: float
    made: Mapping[str, str]
    sorted: bool = False
    # How each GM's welcome went, by the name of the channel they were let into.
    welcomes: Mapping[str, str] = field(default_factory=dict)


TRANSACTION_TITLE = "Transaction Channel Sync"


def transaction_channel_card(plan: TransactionChannelPlan, done: Done | None = None) -> PlanCard:
    """The preview before Confirm, or with `done` the result after it."""

    def channel(entry: Planned) -> str:
        if done is not None:
            return done.made.get(entry.name) or (f"<#{entry.id}>" if entry.id is not None else f"`#{entry.name}`")
        return f"<#{entry.id}>" if entry.id is not None and entry.fate not in RENAME_NOTES else f"`#{entry.name}`"

    franchises = plural(plan.franchises, "active franchise", "active franchises")
    if done is None:
        card = PlanCard(TRANSACTION_TITLE, f"Category {plan.category.name} · {franchises}")
    else:
        card = PlanCard(TRANSACTION_TITLE, f"Done in {duration(done.elapsed_s)} · {franchises}")
    card.separator()

    if done is None:
        card.section(
            "Delete",
            [f"<#{gone.id}>" for gone in plan.channels.deleted],
            note="No active franchise matches these. Deleting a channel removes its messages for good.",
        )
        card.section("Create", [channel(e) for e in plan.created])
        card.section("Rename", [f"<#{e.id}> → `{e.name}`\n-# {RENAME_NOTES[e.fate]}" for e in plan.renamed])
        card.section("GM access to add", [f"{a.gm.mention} · {channel(a.channel)}" for a in plan.gm_access])
    else:
        card.section("Deleted", [f"`#{gone.name}`" for gone in plan.channels.deleted])
        card.section("Created", [channel(e) for e in plan.created])
        marked = any(e.fate is Fate.MARKED for e in plan.renamed)
        card.section(
            "Renamed",
            [channel(e) for e in plan.renamed],
            note="Channels marked `invalid-` match no active franchise. They keep their messages, and can be moved to an archive category."
            if marked
            else "",
        )
        card.section(
            "GM access added",
            [f"{a.gm.mention} · {done.welcomes[a.channel.name]}" for a in plan.gm_access if a.channel.name in done.welcomes],
        )
    card.section("GM not in server", [channel(e) for e in plan.gm_missing])

    unchanged = plural(plan.unchanged, "channel", "channels")
    if done is None:
        if plan.moved:
            card.text("**Order**\nThe category will be re-sorted. Active franchises A to Z, then channels marked invalid.")
        if plan.unchanged:
            card.text(f"-# {unchanged} {'already matches and is' if plan.unchanged == 1 else 'already match and are'} left alone.")
        return card
    left = [f"{unchanged} {'was' if plan.unchanged == 1 else 'were'} left alone."] if plan.unchanged else []
    if done.sorted:
        left.insert(0, "Sorted the category.")
    if left:
        card.text(f"-# {' '.join(left)}")
    return card


def transaction_channels_unchanged_card(plan: TransactionChannelPlan) -> PlanCard:
    card = PlanCard(TRANSACTION_TITLE)
    card.text(f"{all_match(plan.unchanged, 'channel', 'channels')} and the category is in order. Nothing to confirm.")
    card.section("GM not in server", [f"<#{e.id}>" if e.id is not None else f"`#{e.name}`" for e in plan.gm_missing])
    return card


def gm_access_needed(
    guild: discord.Guild,
    entries: Sequence[tuple[Planned, discord.TextChannel | None, int | None]],
) -> tuple[list[GmAccess], list[Planned]]:
    """Which GMs to let into which channel, and which channels' GMs are not in the server.

    Each entry is a franchise channel as the sync leaves it, the channel if it exists, and the
    franchise GM's Discord ID. A GM who can already see the channel, through any role or
    overwrite, needs nothing: `_grant_gm_access` makes the same test before it writes.
    """
    access: list[GmAccess] = []
    missing: list[Planned] = []
    for entry, existing, gm_id in entries:
        gm = guild.get_member(gm_id) if gm_id else None
        if gm is None:
            missing.append(entry)
        elif existing is None or not existing.permissions_for(gm).view_channel:
            access.append(GmAccess(gm, entry))
    return access, missing


def active_entries(plan: ChannelPlan) -> list[Planned]:
    return [e for e in plan.listing if e.fate in ACTIVE_FATES]


# Franchise roles


@dataclass(frozen=True)
class NewRole:
    name: str
    logo: str | None


@dataclass(frozen=True)
class RoleRename:
    role: discord.Role
    name: str
    reason: str


@dataclass(frozen=True)
class FranchiseRolePlan:
    franchises: int
    create: tuple[NewRole, ...]
    rename: tuple[RoleRename, ...]
    unchanged: int

    def changes_nothing(self) -> bool:
        return not (self.create or self.rename)


async def plan_franchise_roles(guild: discord.Guild, franchises: Sequence[FranchiseList]) -> FranchiseRolePlan:
    """Each franchise's role is named `Franchise (GM)`. Find the roles to create and the ones whose name is out of date."""
    create: list[NewRole] = []
    rename: list[RoleRename] = []
    unchanged = 0
    for f in franchises:
        if not (f.name and f.gm):
            raise SyncRefusedError(f"API returned no franchise name or GM name for ID: {f.id}")
        name = f"{f.name} ({f.gm.rsc_name})"
        role = await utils.franchise_role_from_name(guild, f.name)
        if role is None:
            create.append(NewRole(name, f.logo))
        elif role.name != name:
            rename.append(RoleRename(role, name, _rename_reason(guild, role, f.name, f.gm.discord_id)))
        else:
            unchanged += 1
    return FranchiseRolePlan(
        len(franchises),
        tuple(sorted(create, key=lambda r: r.name)),
        tuple(sorted(rename, key=lambda r: r.name)),
        unchanged,
    )


def _rename_reason(guild: discord.Guild, role: discord.Role, franchise: str, gm_id: int | None) -> str:
    if not role.name.startswith(f"{franchise} ("):
        return "Franchise name changed"
    gm = guild.get_member(gm_id) if gm_id else None
    return "GM name changed" if gm is not None and role in gm.roles else "GM changed"


FRANCHISE_ROLE_TITLE = "Franchise Role Sync"


def franchise_role_card(plan: FranchiseRolePlan, done: Done | None = None) -> PlanCard:
    franchises = plural(plan.franchises, "active franchise", "active franchises")
    if done is None:
        card = PlanCard(FRANCHISE_ROLE_TITLE, franchises)
        card.separator()
        card.section("Create", [f"`{r.name}`" for r in plan.create])
        card.section("Rename", [f"{r.role.mention} → `{r.name}`\n-# {r.reason}" for r in plan.rename])
        are = "already matches and is" if plan.unchanged == 1 else "already match and are"
        card.text(f"-# {plural(plan.unchanged, 'role', 'roles')} {are} left alone.")
        return card
    card = PlanCard(FRANCHISE_ROLE_TITLE, f"Done in {duration(done.elapsed_s)} · {franchises}")
    card.separator()
    card.section("Created", [done.made.get(r.name, f"`{r.name}`") for r in plan.create])
    card.section("Renamed", [r.role.mention for r in plan.rename])
    card.text(f"-# {plural(plan.unchanged, 'role', 'roles')} {'was' if plan.unchanged == 1 else 'were'} left alone.")
    return card


def franchise_roles_unchanged_card(plan: FranchiseRolePlan) -> PlanCard:
    card = PlanCard(FRANCHISE_ROLE_TITLE)
    card.text(f"{all_match(plan.unchanged, 'franchise role', 'franchise roles')}. Nothing to confirm.")
    return card


# Tiers

Overwrites = dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite]

_STAFF = discord.PermissionOverwrite(
    view_channel=True, send_messages=True, read_messages=True, read_message_history=True, add_reactions=True
)


def score_overwrites(
    guild: discord.Guild, league: discord.Role, tier: discord.Role, fa: discord.Role, gm: discord.Role, agm: discord.Role
) -> Overwrites:
    player = discord.PermissionOverwrite(
        view_channel=True, read_messages=True, send_messages=True, add_reactions=False, read_message_history=True
    )
    return {
        guild.default_role: discord.PermissionOverwrite(view_channel=False, send_messages=False, add_reactions=False),
        league: discord.PermissionOverwrite(
            view_channel=True, read_messages=True, send_messages=False, add_reactions=False, read_message_history=True
        ),
        tier: player,
        fa: player,
        gm: _STAFF,
        agm: _STAFF,
    }


def chat_overwrites(guild: discord.Guild, tier: discord.Role, fa: discord.Role, gm: discord.Role) -> Overwrites:
    player = discord.PermissionOverwrite(
        view_channel=True, read_messages=True, send_messages=True, add_reactions=True, read_message_history=True
    )
    return {
        guild.default_role: discord.PermissionOverwrite(view_channel=False, send_messages=False),
        tier: player,
        fa: player,
        gm: _STAFF,
    }


def same_overwrites(held: Mapping[Any, discord.PermissionOverwrite], wanted: Overwrites) -> bool:
    """Compared by target and by the allow and deny bits Discord stores, so an alias such as `read_messages` matches."""
    return {target.id: o.pair() for target, o in held.items()} == {target.id: o.pair() for target, o in wanted.items()}


@dataclass(frozen=True)
class TierRole:
    """A tier or tier FA role. `role` is None for one to create. `colour` is the API's, `held` the role's when planned."""

    name: str
    role: discord.Role | None
    colour: int | None
    held: int = 0

    @property
    def new_colour(self) -> int | None:
        """The API's colour, when the role exists and shows another. A tier with no colour, or colour 0, keeps the role's."""
        if self.role is not None and self.colour and self.held != self.colour:
            return self.colour
        return None

    def changes_nothing(self) -> bool:
        return self.role is not None and self.new_colour is None


@dataclass(frozen=True)
class TierChannel:
    """A tier's score reporting or chat channel. `channel` is None for one to create.

    `reset` is set for an existing text channel whose overwrites are not the standard set.
    """

    name: str
    category: discord.CategoryChannel
    channel: discord.abc.GuildChannel | None
    reset: bool

    def changes_nothing(self) -> bool:
        return self.channel is not None and not self.reset


@dataclass(frozen=True)
class TierSteps:
    """One tier's roles, and its channel in each category the command was given."""

    name: str
    role: TierRole
    fa_role: TierRole
    score: TierChannel | None
    chat: TierChannel | None

    @property
    def channels(self) -> list[TierChannel]:
        return [c for c in (self.score, self.chat) if c is not None]

    def changes_nothing(self) -> bool:
        return self.role.changes_nothing() and self.fa_role.changes_nothing() and all(c.changes_nothing() for c in self.channels)


@dataclass(frozen=True)
class StaffRoles:
    league: discord.Role
    gm: discord.Role
    agm: discord.Role


@dataclass(frozen=True)
class TierPlan:
    tiers: tuple[TierSteps, ...]

    @property
    def roles(self) -> list[TierRole]:
        return [r for t in self.tiers for r in (t.role, t.fa_role)]

    @property
    def channels(self) -> list[TierChannel]:
        return [c for t in self.tiers for c in t.channels]

    @property
    def unchanged(self) -> int:
        return sum(t.changes_nothing() for t in self.tiers)

    def changes_nothing(self) -> bool:
        return self.unchanged == len(self.tiers)


def plan_tiers(
    guild: discord.Guild,
    tiers: Sequence[tuple[str, int | None]],
    staff: StaffRoles,
    *,
    score_category: discord.CategoryChannel | None,
    chat_category: discord.CategoryChannel | None,
) -> TierPlan:
    """Each tier needs its role and FA role, and a score reporting and chat channel in each category given.

    A channel's overwrites are compared with the standard set, so a re-run that finds them all in
    place sends nothing.
    """
    steps: list[TierSteps] = []
    for name, colour in tiers:
        tier_role = discord.utils.get(guild.roles, name=name)
        fa_role = discord.utils.get(guild.roles, name=f"{name}FA")
        # A channel of a tier whose roles do not exist yet cannot hold their overwrites.
        score: Overwrites | None = None
        chat: Overwrites | None = None
        if tier_role and fa_role:
            score = score_overwrites(guild, staff.league, tier_role, fa_role, staff.gm, staff.agm)
            chat = chat_overwrites(guild, tier_role, fa_role, staff.gm)

        steps.append(
            TierSteps(
                name,
                TierRole(name, tier_role, colour, tier_role.colour.value if tier_role else 0),
                TierRole(f"{name}FA", fa_role, colour, fa_role.colour.value if fa_role else 0),
                _tier_channel(score_category, f"{name}-score-reporting".lower(), score),
                _tier_channel(chat_category, f"{name}-chat".lower(), chat),
            )
        )
    return TierPlan(tuple(steps))


def _tier_channel(category: discord.CategoryChannel | None, name: str, standard: Overwrites | None) -> TierChannel | None:
    if category is None:
        return None
    existing = discord.utils.get(category.channels, name=name)
    reset = isinstance(existing, discord.TextChannel) and (standard is None or not same_overwrites(existing.overwrites, standard))
    return TierChannel(name, category, existing, reset)


TIER_TITLE = "Tier Sync"


def _hex(colour: int) -> str:
    return f"`#{colour:06X}`"


def tier_card(plan: TierPlan, done: Done | None = None) -> PlanCard:
    tiers = plural(len(plan.tiers), "tier", "tiers")
    created_roles = [
        " · ".join(done.made.get(r.name, f"`{r.name}`") if done else f"`{r.name}`" for r in (t.role, t.fa_role) if r.role is None)
        for t in plan.tiers
        if t.role.role is None or t.fa_role.role is None
    ]
    role_count = sum(r.role is None for r in plan.roles)
    recoloured = [(role, r.held, colour) for r in plan.roles if (role := r.role) and (colour := r.new_colour)]
    new_channels = [c for c in plan.channels if c.channel is None]
    reset = [c.channel.mention for c in plan.channels if c.reset and c.channel is not None]
    unchanged = plan.unchanged
    others = len(plan.tiers) - unchanged

    if done is None:
        card = PlanCard(TIER_TITLE, f"{tiers} in the API")
        card.separator()
        card.section("Roles to create", created_roles, count=role_count)
        card.section(
            "Role colour to change",
            [f"{role.mention} · {_hex(held)} → {_hex(colour)}" for role, held, colour in recoloured],
        )
        card.section("Channels to create", [f"`#{c.name}` in {c.category.name}" for c in new_channels])
        card.section("Permissions to reset", reset, note="Their overwrites differ from the standard set and will be replaced.")
        if unchanged:
            card.text(f"-# The other {plural(unchanged, 'tier already matches and is', 'tiers already match and are')} left alone.")
        return card

    card = PlanCard(TIER_TITLE, f"Done in {duration(done.elapsed_s)} · {plural(others, 'tier', 'tiers')} changed")
    card.separator()
    card.section("Roles created", created_roles, count=role_count)
    card.section("Role colours changed", [f"{role.mention} · {_hex(colour)}" for role, _, colour in recoloured])
    card.section("Channels created", [done.made.get(c.name, f"`#{c.name}`") for c in new_channels])
    card.section("Permissions reset", reset)
    if unchanged:
        card.text(f"-# {plural(unchanged, 'tier was', 'tiers were')} left alone.")
    return card


def tiers_unchanged_card(plan: TierPlan) -> PlanCard:
    card = PlanCard(TIER_TITLE)
    card.text(f"{all_match(len(plan.tiers), 'tier', 'tiers')}: roles, colours, channels and permissions. Nothing to confirm.")
    return card
