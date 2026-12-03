from collections.abc import Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum

from rsc.const import TRANSACTION_CHANNEL_SUFFIX

INVALID_PREFIX = "invalid-"


class Fate(StrEnum):
    """What the sync does with a channel. `OTHER` is not a franchise channel, and the sync leaves it alone."""

    FOUND = "found"
    CREATED = "created"
    RESTORED = "restored"
    MARKED = "marked"
    ALREADY_MARKED = "already marked"
    OTHER = "other"


ACTIVE_FATES = frozenset({Fate.FOUND, Fate.CREATED, Fate.RESTORED})


@dataclass(frozen=True)
class Listed:
    """A channel in the category's text list. `text` is false for a forum, which is never a franchise channel."""

    id: int
    name: str
    text: bool


@dataclass(frozen=True)
class Planned:
    """A channel as the sync leaves it. `name` is its name afterwards, and `id` is None only for one to create."""

    name: str
    fate: Fate
    id: int | None = None


@dataclass(frozen=True)
class ChannelPlan:
    """`listing` is the category's text list after the sync, top to bottom. `deleted` is what `delete_stale` removes."""

    listing: tuple[Planned, ...]
    deleted: tuple[Listed, ...]


def plan_channels(
    listed: Sequence[Listed],
    active: Collection[str],
    *,
    elsewhere: Collection[str] = (),
    delete_stale: bool = False,
) -> ChannelPlan:
    """Plan the category from the channels it shows, top to bottom, and the active franchises' channel names.

    `elsewhere` names the active franchises whose channel sits outside the
    category. They need no channel here.

    Franchise channels end up in alphabetical order, active ones first and
    marked ones after them. Every other channel keeps its place, counted from
    the top, and one below the last franchise channel stays below it.
    """
    here = {c.name for c in listed if c.text}
    missing = {name for name in active if name not in here and name not in elsewhere}

    kept: list[Planned] = []
    deleted: list[Listed] = []
    for channel in listed:
        fate, name = _fate(channel, active, missing)
        if fate is Fate.RESTORED:
            missing.discard(name)
        if delete_stale and channel.text and fate not in ACTIVE_FATES:
            deleted.append(channel)
        else:
            kept.append(Planned(name, fate, channel.id))

    last_franchise = max((i for i, c in enumerate(kept) if c.fate is not Fate.OTHER), default=len(kept) - 1)
    kept[last_franchise + 1 : last_franchise + 1] = [Planned(name, Fate.CREATED) for name in missing]

    franchise = sorted((c for c in kept if c.fate is not Fate.OTHER), key=lambda c: (c.fate not in ACTIVE_FATES, c.name))
    in_order = iter(franchise)
    return ChannelPlan(tuple(c if c.fate is Fate.OTHER else next(in_order) for c in kept), tuple(deleted))


def _fate(channel: Listed, active: Collection[str], missing: Collection[str]) -> tuple[Fate, str]:
    name = channel.name
    if not channel.text:
        return Fate.OTHER, name
    if name in active:
        return Fate.FOUND, name
    if not name.endswith(TRANSACTION_CHANNEL_SUFFIX):
        return Fate.OTHER, name
    if not name.startswith(INVALID_PREFIX):
        return Fate.MARKED, INVALID_PREFIX + name
    restored = name.removeprefix(INVALID_PREFIX)
    if restored in missing:
        return Fate.RESTORED, restored
    return Fate.ALREADY_MARKED, name
