"""Tracker cards: the accounts card shared by `/accounts` and the player card's Trackers button,
and the staff cards for `/trackers list`, `/trackers add` and a link that is already taken."""

import re
from collections import Counter
from collections.abc import Sequence

import discord
from discord import ui
from rscapi.models.tracker_link import TrackerLink

from rsc.api import ApiService
from rsc.const import RSC_TRACKER_URL
from rsc.enums import Platform, TrackerLinksStatus
from rsc.exceptions import TrackerLinkConflictError
from rsc.utils.utils import fix_tracker_url
from rsc.utils.website import player_page_url, rsc_id_number, website_url

# Plenty for any real player, and well inside a TextDisplay's limit
MAX_TRACKERS = 25
UNKNOWN_PLATFORM = "Other"
UNKNOWN_STATUS = "Unknown"

# `/trackers list` stops at whichever comes first. The text budget keeps long account names
# inside a message's 4000 characters of text.
MAX_LISTED_TRACKERS = 20
LIST_TEXT_BUDGET = 3600

# Problems first, so the trackers staff have to act on are never the ones cut off
STATUS_ORDER = (
    TrackerLinksStatus.FAILED,
    TrackerLinksStatus.INVALID,
    TrackerLinksStatus.MISSING,
    TrackerLinksStatus.REPULL,
    TrackerLinksStatus.STALE,
    TrackerLinksStatus.NEW,
    TrackerLinksStatus.PULLED,
)


async def tracker_accounts_card(
    *,
    mention: str,
    trackers: Sequence[TrackerLink],
    avatar_url: str | None = None,
) -> ui.LayoutView:
    """Every tracker account a player has, grouped by platform, each linked to its profile.

    Send it with `AllowedMentions.none()`: it names the player, and the old embed never pinged them.
    """
    shown = trackers[:MAX_TRACKERS]
    count = f"{len(trackers)} account{'' if len(trackers) == 1 else 's'}"
    heading = ui.TextDisplay(f"### Tracker accounts\n-# {mention} · {count}" if trackers else f"### Tracker accounts\n-# {mention}")

    if shown:
        groups: dict[str, list[str]] = {}
        for tracker in shown:
            groups.setdefault(_platform_label(tracker), []).append(f"- {await _account_link(tracker)}")
        ordered = sorted(groups.items(), key=lambda group: _platform_rank(group[0]))
        sections = [f"**{platform}**\n" + "\n".join(lines) for platform, lines in ordered]
        if len(trackers) > MAX_TRACKERS:
            sections.append(f"-# And {len(trackers) - MAX_TRACKERS} more")
        body = ui.TextDisplay("\n".join(sections))
    else:
        body = ui.TextDisplay("No registered RL trackers.")

    container = ui.Container(accent_colour=discord.Colour.blue())
    if avatar_url:
        # The list sits beside the avatar too: a Section is as tall as its thumbnail, so the heading
        # alone would leave a blank band under it
        container.add_item(ui.Section(heading, body, accessory=ui.Thumbnail(avatar_url)))
    else:
        container.add_item(heading)
        container.add_item(body)
    container.add_item(ui.ActionRow(ui.Button(label="RSC Tracker Links", url=RSC_TRACKER_URL)))

    view = ui.LayoutView(timeout=None)
    view.add_item(container)
    return view


async def tracker_list_card(*, player_id: int, trackers: Sequence[TrackerLink], avatar_url: str) -> ui.LayoutView:
    """`/trackers list`: every tracker a player has, grouped by status with problems first, each with its ID.

    Send it with `AllowedMentions.none()`: it names the player.
    """
    count = f"{len(trackers)} account{'' if len(trackers) == 1 else 's'}" if trackers else "No trackers on record"
    container = ui.Container(accent_colour=discord.Colour.blue())
    container.add_item(ui.Section(f"### Trackers\n<@{player_id}>\n-# {count}", accessory=ui.Thumbnail(avatar_url)))

    ordered = sorted(trackers, key=lambda t: (_status_rank(t), _platform_rank(_platform_label(t)), _account_name(t).casefold()))
    groups: dict[str, list[str]] = {}
    used = 0
    shown = 0
    for tracker in ordered[:MAX_LISTED_TRACKERS]:
        lines = f"{await _account_link(tracker)}\n-# {' · '.join([f'ID {tracker.id}', _platform_label(tracker), *_pull_parts(tracker)])}"
        if used + len(lines) > LIST_TEXT_BUDGET:
            break
        used += len(lines)
        shown += 1
        groups.setdefault(_status_label(tracker), []).append(lines)

    totals = Counter(_status_label(t) for t in trackers)
    texts = [f"**{status}** · {totals[status]}\n" + "\n".join(lines) for status, lines in groups.items()]
    if hidden := len(trackers) - shown:
        if texts:
            texts[-1] += f"\n-# And {hidden} more"
        else:
            texts.append(f"-# And {hidden} more")
    for text in texts:
        container.add_item(ui.TextDisplay(text))

    view = ui.LayoutView(timeout=None)
    view.add_item(container)
    return view


async def tracker_added_card(*, player_id: int, tracker: TrackerLink) -> ui.LayoutView:
    """`/trackers add` succeeded. Send it with `AllowedMentions.none()`: it names the player."""
    container = ui.Container(accent_colour=discord.Colour.green())
    container.add_item(ui.TextDisplay(f"## Tracker added\nAdded to <@{player_id}>."))
    container.add_item(ui.TextDisplay(await _tracker_summary(tracker)))
    view = ui.LayoutView(timeout=None)
    view.add_item(container)
    return view


async def tracker_conflict_card(
    conflict: TrackerLinkConflictError,
    *,
    outcome: str,
    site: str | None,
    league_id: int | None,
) -> ui.LayoutView:
    """A tracker link staff tried to add is already on another tracker: who has it, and how to move it.

    `outcome` is the sentence saying what did not happen, such as "Not added to <@1>.". `site` and
    `league_id` link each owner's name to their player page. Send it with `AllowedMentions.none()`.
    """
    trackers = conflict.trackers
    if len(trackers) > 1:
        reason = f"This link is already on {len(trackers)} other trackers."
    elif trackers and trackers[0].member:
        reason = "This link is already on another player's tracker."
    elif trackers:
        reason = "This link is already on an unowned tracker."
    else:
        reason = conflict.message

    container = ui.Container(accent_colour=discord.Colour.red())
    container.add_item(ui.TextDisplay(f"## Tracker already linked\n{outcome} {reason}\n-# Link {_conflict_link(conflict.link)}"))
    if trackers:
        container.add_item(ui.Separator())
        owners: dict[int | None, list[TrackerLink]] = {}
        for tracker in trackers:
            owners.setdefault(tracker.member.discord_id if tracker.member else None, []).append(tracker)
        for owned in owners.values():
            container.add_item(ui.TextDisplay(await _owner_block(owned, site=site, league_id=league_id)))
        container.add_item(ui.Separator())
        container.add_item(ui.TextDisplay(f"-# {_conflict_advice(trackers)}"))

    view = ui.LayoutView(timeout=None)
    view.add_item(container)
    return view


async def send_tracker_conflict(
    interaction: discord.Interaction,
    api: ApiService,
    conflict: TrackerLinkConflictError,
    *,
    outcome: str,
    ephemeral: bool = False,
) -> None:
    """Answer a deferred interaction with the conflict card."""
    guild_id = interaction.guild_id
    api_url = api.base_url(guild_id) if guild_id else None
    view = await tracker_conflict_card(
        conflict,
        outcome=outcome,
        site=website_url(api_url) if api_url else None,
        league_id=api.find_league_id(guild_id) if guild_id else None,
    )
    await interaction.followup.send(view=view, ephemeral=ephemeral, allowed_mentions=discord.AllowedMentions.none())


async def _owner_block(trackers: Sequence[TrackerLink], *, site: str | None, league_id: int | None) -> str:
    """One owner's trackers that hold the link. Every tracker in `trackers` has the same member."""
    first = trackers[0]
    summaries = [await _tracker_summary(t) for t in trackers]
    if not first.member:
        return "\n".join([f"### Unowned tracker{'s' if len(trackers) > 1 else ''}", *summaries])

    name = _escape(first.member.rsc_name or first.member_name or "Unknown player")
    number = rsc_id_number(first.rscid) if first.rscid else None
    url = player_page_url(site, number, league_id=league_id) if site and league_id and number is not None else None
    lines = [f"### Linked to [{name}]({url})" if url else f"### Linked to **{name}**"]
    discord_id = first.member.discord_id
    if discord_id:
        lines.append(f"<@{discord_id}>")
    ids = [f"Discord ID {discord_id}" if discord_id else None, first.rscid]
    if details := " · ".join(i for i in ids if i):
        lines.append(f"-# {details}")
    return "\n".join([*lines, *summaries])


def _conflict_advice(trackers: Sequence[TrackerLink]) -> str:
    if len(trackers) > 1:
        others = "the other" if len(trackers) == 2 else "the others"
        return (
            f"The same link is on {len(trackers)} trackers. Move the right one with `/trackers unlink` and `/trackers link`, "
            f"then merge or delete {others} with `/trackers merge` or `/trackers delete`."
        )
    tracker = trackers[0]
    if tracker.member:
        return f"To move it, run `/trackers unlink` on the current owner, then `/trackers link` with tracker ID {tracker.id}."
    return f"To give it to them, run `/trackers link` with tracker ID {tracker.id}."


def _conflict_link(link: str) -> str:
    """`[epic/TSG\\_KingRaven](link)`: the platform and account from a tracker profile URL, or the URL itself."""
    match = re.search(r"/profile/([^/?#]+/[^/?#]+)", link)
    return f"[{_escape(match[1])}]({link})" if match else link


async def _tracker_summary(tracker: TrackerLink) -> str:
    """One tracker on its own, with no status heading above it, so its status is in the subtext."""
    if _status(tracker) is TrackerLinksStatus.PULLED:
        state = [f"Pulled {discord.utils.format_dt(tracker.last_updated, 'd')}", *_pulls(tracker)]
    else:
        state = [f"**{_status_label(tracker)}**", *_pull_parts(tracker)]
    subtext = " · ".join([f"ID {tracker.id}", *state])
    return f"**{_platform_label(tracker)}** · {await _account_link(tracker)}\n-# {subtext}"


def _pull_parts(tracker: TrackerLink) -> list[str]:
    """When the tracker was last pulled and how many pulls it has: `last pulled <t:…:d>`, `24 pulls`."""
    # last_updated is the row's save time, so only the pull count says whether it was ever pulled
    when = f"last pulled {discord.utils.format_dt(tracker.last_updated, 'd')}" if tracker.pulls else "never pulled"
    return [when, *_pulls(tracker)]


def _pulls(tracker: TrackerLink) -> list[str]:
    pulls = tracker.pulls or 0
    return [f"{pulls} pull{'' if pulls == 1 else 's'}"] if pulls else []


async def _account_link(tracker: TrackerLink) -> str:
    return f"[{_escape(_account_name(tracker))}]({await fix_tracker_url(tracker.link)})"


def _account_name(tracker: TrackerLink) -> str:
    # Steam accounts are known by their Steam64ID; the rest by account name
    ident = tracker.platform_id if tracker.platform and tracker.platform.value == Platform.STEAM else tracker.name
    return ident or "Unknown"


def _escape(text: str) -> str:
    """Safe inside a masked link's label."""
    return discord.utils.escape_markdown(text).replace("]", "\\]")


def _status(tracker: TrackerLink) -> TrackerLinksStatus | None:
    try:
        return TrackerLinksStatus(tracker.status.value) if tracker.status else None
    except ValueError:
        return None


def _status_label(tracker: TrackerLink) -> str:
    if status := _status(tracker):
        return status.full_name
    return tracker.status.value if tracker.status else UNKNOWN_STATUS


def _status_rank(tracker: TrackerLink) -> int:
    status = _status(tracker)
    return STATUS_ORDER.index(status) if status in STATUS_ORDER else len(STATUS_ORDER)


def _platform_label(tracker: TrackerLink) -> str:
    value = tracker.platform.value if tracker.platform else None
    try:
        return Platform(value).label if value else UNKNOWN_PLATFORM
    except ValueError:
        return value or UNKNOWN_PLATFORM


def _platform_rank(label: str) -> int:
    """Platforms in `Platform` order, anything unrecognised last."""
    labels = [p.label for p in Platform]
    return labels.index(label) if label in labels else len(labels)
