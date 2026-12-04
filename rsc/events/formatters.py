"""Components V2 cards for league events.

Side effects live in `rsc.events.handlers`, deliberately kept out of this module:
everything rendered here is untrusted API JSON destined for a channel that
suppresses mentions, whereas handlers ping people and edit members.

Dedicated formatters cover the actions the API actually produces: `PTR` (player
traded), `WCW`/`WCL` (waiver claim resolved), `TMF`/`TLC` (the tracker problems
needing a human) and the system task events (`MTS`, `TVF`, `PSF`, `MPF`, `TKF`).
Every other action, and any action this bot's enum does not recognise, falls
through to `generic_event_card`, so an API side addition shows up as readable
key/value lines rather than an error.

Callers must send with `discord.AllowedMentions.none()`: a mention inside a text
display pings. Strings interpolated from a payload go through `_clean`, which
escapes markdown and clips, so every card fits one message on its own.
"""

import json
import logging
from collections.abc import Callable, Sequence

import discord
from discord.ui import Container, Separator, TextDisplay

from rsc.enums import EventAction, EventCategory, EventSeverity
from rsc.events.models import LeagueEventData

log = logging.getLogger("rsc.events.formatters")

# Entries rendered individually before the rest collapse into a count. The API caps a
# single event at 25 (`MAX_FAILURES_PER_EVENT` / `MAX_CONFLICTS_PER_EVENT`), which would
# blow the 4000 character budget of a message on its own.
MAX_RENDERED_ENTRIES = 5
MAX_ENTRY_CHARS = 500
MAX_ERROR_GROUPS = 8
MAX_SCALAR_LINES = 15
MAX_JSON_CHARS = 1000
MAX_ERROR_CHARS = 300
MAX_TRACEBACK_LINES = 12
MAX_TRACEBACK_CHARS = 900

#: Severity above INFO overrides a formatter's own colour, so an errored event
#: never renders as if it succeeded.
SEVERITY_COLOUR: dict[EventSeverity, discord.Colour] = {
    EventSeverity.WARNING: discord.Colour.yellow(),
    EventSeverity.ERROR: discord.Colour.red(),
    EventSeverity.CRITICAL: discord.Colour.dark_red(),
}

#: The nightly task's `stage` keys. Anything else is humanised.
STAGE_LABELS: dict[str, str] = {
    "epic_validation": "Epic validation",
    "platform_id_sync": "Platform ID sync",
    "mmr_pull": "MMR pull",
    "link_spider": "Link spider",
    "signup": "Sign-up",
}


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    # A trailing lone backslash would escape whatever follows the clip.
    return text[: limit - 1].rstrip("\\") + "\N{HORIZONTAL ELLIPSIS}"


def _clean(value: object, default: str = "N/A", limit: int = 200) -> str:
    """Render an untrusted payload value as safe, bounded card text."""
    if value is None or value == "":
        return default
    return _clip(discord.utils.escape_markdown(str(value)), limit)


def _int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _count(value: object) -> str:
    number = _int(value)
    return f"{number:,}" if number is not None else _clean(value, limit=20)


def _humanise(key: object) -> str:
    text = str(key).replace("_", " ").strip()
    return text[:1].upper() + text[1:]


def _stage_label(stage: object) -> str:
    if isinstance(stage, str) and stage in STAGE_LABELS:
        return STAGE_LABELS[stage]
    return _clean(_humanise(stage), limit=40)


def _code_block(text: str, lang: str) -> str:
    # A literal fence in the payload would close the block early.
    fenced = text.replace("```", "``\u200b`")
    return f"```{lang}\n{fenced}\n```"


def _json_block(value: object) -> str:
    try:
        rendered = json.dumps(value, indent=1, default=str, sort_keys=True)
    except (TypeError, ValueError):
        rendered = str(value)
    if len(rendered) > MAX_JSON_CHARS:
        rendered = f"{rendered[:MAX_JSON_CHARS]}\n... (truncated)"
    return _code_block(rendered, "json")


def _payload(event: LeagueEventData) -> dict:
    return event.payload if isinstance(event.payload, dict) else {}


def _actor(event: LeagueEventData) -> str | None:
    if not (event.actor_name or event.actor_discord_id):
        return None
    name = _clean(event.actor_name, default="Unknown", limit=64)
    if event.actor_discord_id:
        # Safe to render as a mention only because sends use AllowedMentions.none()
        return f"{name} (<@{event.actor_discord_id}>)"
    return name


def _title(event: LeagueEventData) -> str:
    category = event.event_category
    action = event.event_action

    if action:
        return action.full_name
    if category:
        return f"{category.full_name} Event"
    return "League Event"


def _card(
    event: LeagueEventData,
    *,
    title: str,
    body: Sequence[str],
    colour: discord.Colour,
    chips: Sequence[str] = (),
) -> Container:
    """The one layout every event shares: heading, subtitle, body, footer chips."""
    severity = event.event_severity
    accent = SEVERITY_COLOUR.get(severity, colour) if severity else colour

    subtitle = []
    if severity is None and event.severity:
        subtitle.append(_clean(event.severity, limit=20))
    elif severity is not None and severity is not EventSeverity.INFO:
        subtitle.append(severity.full_name)
    if category := event.event_category:
        subtitle.append(category.full_name)
    elif event.category:
        subtitle.append(_clean(event.category, limit=20))
    subtitle.append(f"Event {event.id}")
    if event.created_at:
        subtitle.append(discord.utils.format_dt(event.created_at, style="R"))

    footer = []
    if actor := _actor(event):
        footer.append(f"By {actor}")
    if event.object_id is not None:
        footer.append(f"Object {event.object_id}")
    footer.extend(chips)
    if event.is_global:
        footer.append("Global")
    if not event.is_public:
        footer.append("Private")

    parts = [part for part in body if part]
    items: list[TextDisplay | Separator] = [TextDisplay(f"## {title}\n-# {' · '.join(subtitle)}")]
    if len(parts) > 1:
        items.append(Separator(spacing=discord.SeparatorSpacing.small))
    items.extend(TextDisplay(part) for part in parts)
    if footer:
        items.append(TextDisplay(f"-# {' · '.join(footer)}"))
    return Container(*items, accent_colour=accent)


def _scalar(value: object) -> str:
    if isinstance(value, str):
        return _clean(value, default="none", limit=80)
    return _clean(value, default="none", limit=40)


def generic_event_card(event: LeagueEventData) -> Container:
    """Fallback renderer. Also handles actions this bot's enum does not know.

    Top level scalars read as `**Key** value` lines; anything nested goes in one
    compact JSON block. Must stay readable for the operational error stream,
    not just for unrecognised league activity.
    """
    payload = event.payload
    body: list[str] = []
    if isinstance(payload, dict):
        lines: list[str] = []
        nested: dict[str, object] = {}
        for key, value in payload.items():
            if (value is None or isinstance(value, str | int | float | bool)) and len(lines) < MAX_SCALAR_LINES:
                lines.append(f"**{_clean(_humanise(key), limit=40)}** {_scalar(value)}")
            else:
                nested[str(key)] = value
        body.append("\n".join(lines))
        if nested:
            body.append(_json_block(nested))
    elif payload not in (None, "", []):
        body.append(_json_block(payload))

    if event.event_action is None and event.action:
        body.append(f"-# Unrecognized action {_clean(event.action, limit=20)}. The bot may need an update.")

    return _card(event, title=_title(event), body=body, colour=discord.Colour.blue())


def _task_chips(payload: dict) -> list[str]:
    chips = []
    if task := payload.get("task"):
        chips.append(_clean(task, limit=40))
    if task_id := payload.get("task_id"):
        chips.append(f"Task {_clean(str(task_id)[:8])}")
    return chips


def _skip_summary(event: LeagueEventData, payload: dict, groups: list) -> list[str]:
    """`MTS`, and a `TVF` outage: how many trackers each error type skipped."""
    entries = [group for group in groups if isinstance(group, dict)]
    failures = _int(payload.get("failure_count"))
    if failures is None:
        failures = sum(_int(group.get("count")) or 0 for group in entries)
    attempted = _int(payload.get("attempted"))
    stage = payload.get("stage")
    where = f" in **{_stage_label(stage)}**" if stage else ""

    if attempted:
        headline = f"**{failures:,}** of **{attempted:,}** lookups skipped{where} ({round(100 * failures / attempted)}%)"
    else:
        headline = f"**{failures:,}** trackers skipped{where}"
    if event.event_action is EventAction.TRACKER_VALIDATION_FAILED:
        headline += "\nNearly every lookup failed, so this reads as an Orbit outage, not bad trackers."

    lines = []
    for group in entries[:MAX_ERROR_GROUPS]:
        lines.append(f"**{_clean(group.get('error_type'), default='Unknown error', limit=64)}** · {_count(group.get('count'))}")
        tracker_ids = group.get("tracker_ids")
        if isinstance(tracker_ids, list) and tracker_ids:
            lines.append(f"-# Trackers {_clean(', '.join(str(t) for t in tracker_ids[:3]), limit=80)}")
    if len(entries) > MAX_ERROR_GROUPS:
        lines.append(f"-# {len(entries) - MAX_ERROR_GROUPS} more error types")
    return [headline, "\n".join(lines)]


def _stage_failure(payload: dict) -> list[str]:
    """A stage or the whole task aborted: what raised, where, and the end of the traceback."""
    error_type = _clean(payload.get("error_type"), default="Error", limit=64)
    stage = payload.get("stage")
    headline = f"**{error_type}** in **{_stage_label(stage)}**" if stage else f"**{error_type}**"
    if error := payload.get("error"):
        headline += f"\n{_clean(error, limit=MAX_ERROR_CHARS)}"

    parts = [headline]
    if traceback := payload.get("traceback"):
        tail = "\n".join(str(traceback).strip().splitlines()[-MAX_TRACEBACK_LINES:])
        parts.append(_code_block(tail[-MAX_TRACEBACK_CHARS:], "py"))
    return parts


def system_task_card(event: LeagueEventData) -> Container:
    """`MTS`/`TVF`/`PSF`/`MPF`/`TKF` - the nightly task's own reports.

    One action can carry either shape (`TVF` is a skip summary during an Orbit
    outage and a stage failure otherwise), so this dispatches on the payload.
    """
    payload = _payload(event)
    groups = payload.get("by_error")
    if isinstance(groups, list):
        body = _skip_summary(event, payload, groups)
    elif payload.get("error") or payload.get("error_type"):
        body = _stage_failure(payload)
    else:
        return generic_event_card(event)
    return _card(event, title=_title(event), body=body, colour=discord.Colour.orange(), chips=_task_chips(payload))


def player_traded_card(event: LeagueEventData) -> Container:
    """`PTR` - a compact audit record, not the announcement.

    The real announcement goes to the transaction channel via
    `rsc.transactions.trade_announce`, complete with GM pings. Repeating the whole
    transaction here would just be noise, so this records only enough to tie the
    event back to a transaction and to spot a trade the handler skipped.
    """
    transaction = _payload(event).get("transaction")
    if not isinstance(transaction, dict):
        return generic_event_card(event)

    players = transaction.get("player_updates") or []
    picks = transaction.get("pick_trades") or []
    lines = [
        f"**Transaction** {_clean(transaction.get('id'))}",
        f"**Players** {len(players)} · **Picks** {len(picks)}",
    ]

    names = []
    for key in ("first_franchise", "second_franchise"):
        franchise = transaction.get(key)
        if isinstance(franchise, dict) and franchise.get("name"):
            names.append(_clean(franchise["name"], limit=64))
    if names:
        lines.append(f"**Franchises** {' ⇄ '.join(names)}")
    if notes := transaction.get("notes"):
        lines.append(f"**Notes** {_clean(notes, limit=1000)}")

    return _card(event, title="Player Traded", body=["\n".join(lines)], colour=discord.Colour.yellow())


def waiver_claim_card(event: LeagueEventData) -> Container:
    """`WCW`/`WCL` - payload carries a `waiver_claim` object."""
    claim = _payload(event).get("waiver_claim")
    if not isinstance(claim, dict):
        return generic_event_card(event)

    won = event.event_action is EventAction.WAIVER_CLAIM_WON
    lines = [
        f"**Player** {_clean(claim.get('player_name'))}",
        f"**Franchise** {_clean(claim.get('franchise_name'))}",
        f"**Tier** {_clean(claim.get('tier_name'))}",
    ]
    if outcome := claim.get("outcome"):
        lines.append(f"**Outcome** {_clean(outcome)}")
    if reason := claim.get("reason"):
        lines.append(f"**Reason** {_clean(reason, limit=1000)}")

    return _card(
        event,
        title="Waiver Claim Won" if won else "Waiver Claim Lost",
        body=["\n".join(lines)],
        colour=discord.Colour.green() if won else discord.Colour.orange(),
    )


def _entry_source(payload: dict) -> str | None:
    """Where the event came from.

    The nightly task sends `task`; the on-demand admin and spider views send
    `source` instead. Neither is guaranteed.
    """
    return payload.get("task") or payload.get("source")


def _merge_failure_lines(entry: dict) -> str:
    """One `failures` entry from a `TMF` payload."""
    lines = []
    if group_key := entry.get("group_key"):
        group_type = entry.get("group_type")
        label = f"{_clean(group_type)}: " if group_type else ""
        lines.append(f"{label}{_clean(group_key)}")
    if tracker_ids := entry.get("tracker_ids"):
        if isinstance(tracker_ids, list):
            lines.append(f"Trackers: {_clean(', '.join(str(t) for t in tracker_ids))}")
        else:
            lines.append(f"Trackers: {_clean(tracker_ids)}")
    if error := entry.get("error"):
        error_type = entry.get("error_type")
        prefix = f"[{_clean(error_type)}] " if error_type else ""
        lines.append(f"{prefix}{_clean(error)}")
    return "\n".join(lines) or "No detail provided."


def _link_conflict_lines(entry: dict) -> str:
    """One `conflicts` entry from a `TLC` payload.

    The nightly spider sends `member_id` and `epic_tracker_id`; a sign-up sends the link and both
    players' names and Discord IDs. `existing_*` are nullable - a conflicting row can be an
    unclaimed orphan - so they render as "none" rather than being dropped.
    """
    lines = []
    platform = entry.get("platform")
    platform_id = entry.get("platform_id")
    if platform or platform_id:
        lines.append(f"Account: {_clean(platform)} / {_clean(platform_id)}")
    holder_tracker = _clean(entry.get("existing_tracker_id"), default="none")
    if "member_discord_id" in entry:
        if link := entry.get("link"):
            lines.append(f"Link: {_clean(link)}")
        holder = _named(entry.get("existing_rsc_name"), entry.get("existing_discord_id"))
        lines.append(f"Claimed by {holder} · tracker {holder_tracker}")
        lines.append(f"Signing up: {_named(entry.get('member_rsc_name'), entry.get('member_discord_id'))}")
        return "\n".join(lines)
    holder = _clean(entry.get("existing_member_id"), default="none")
    lines.append(f"Claimed by member {holder} (tracker {holder_tracker})")
    spidered_for = _clean(entry.get("member_id"))
    spidered_from = _clean(entry.get("epic_tracker_id"))
    lines.append(f"Spidered for member {spidered_for} from tracker {spidered_from}")
    return "\n".join(lines)


def _named(name: object, discord_id: object) -> str:
    """`Name (1234)`, or "none" when neither is known."""
    if discord_id is None or discord_id == "":
        return _clean(name, default="none")
    return f"{_clean(name, default='Unknown')} ({_clean(discord_id)})"


def tracker_conflict_card(event: LeagueEventData) -> Container:
    """`TMF`/`TLC` - the two tracker problems a human has to resolve by hand.

    Both actions share an envelope (`stage`, a count, `truncated`) but carry
    different entry lists: `TMF` sends `failures` describing trackers that could
    not be merged, `TLC` sends `conflicts` describing a linked account already
    held by someone else. They are rendered together because the useful output is
    the same either way - what to look at, and how much was left out.
    """
    payload = _payload(event)
    conflicts = event.event_action is EventAction.TRACKER_LINK_CONFLICT

    entries = payload.get("conflicts" if conflicts else "failures")
    if not isinstance(entries, list) or not entries:
        # Nothing this formatter can say that generic cannot say better.
        return generic_event_card(event)

    noun = "Conflict" if conflicts else "Failure"
    if not conflicts:
        description = "Duplicate trackers could not be merged automatically."
    elif payload.get("stage") == "signup":
        description = "Tracker links given at sign-up are already held by another member and were not created."
    else:
        description = "Linked accounts are already held by another member and were not created."

    # Prefer the server's own count. It is the true total; `entries` is already
    # capped at 25 by the emitter, so len() understates a large run.
    reported = _int(payload.get("conflict_count" if conflicts else "failure_count"))
    total = reported if reported is not None else len(entries)

    stats = [f"**{noun}s** {total:,}"]
    if source := _entry_source(payload):
        stats.append(f"**Source** {_clean(source, limit=40)}")
    if stage := payload.get("stage"):
        stats.append(f"**Stage** {_stage_label(stage)}")
    if not conflicts:
        for name, field in (("Merged", "merged_count"), ("Normalized", "normalized_count")):
            if (number := _int(payload.get(field))) is not None:
                stats.append(f"**{name}** {number:,}")

    body = [f"{description}\n{' · '.join(stats)}"]
    renderer = _link_conflict_lines if conflicts else _merge_failure_lines
    for idx, entry in enumerate(entries[:MAX_RENDERED_ENTRIES], start=1):
        if isinstance(entry, dict):
            body.append(f"**{noun} {idx}**\n{_clip(renderer(entry), MAX_ENTRY_CHARS)}")

    # Two independent kinds of omission. `truncated` means the API dropped
    # entries before sending; the slice above means this card did. Reporting
    # only one would make an event look complete when it is not.
    hidden = max(total - min(len(entries), MAX_RENDERED_ENTRIES), 0)
    notes = []
    if hidden:
        notes.append(f"{hidden:,} more not shown.")
    if payload.get("truncated"):
        notes.append("The API truncated this list.")
    if notes:
        body.append(f"-# {' '.join(notes)}")

    return _card(
        event,
        title="Tracker Link Conflict" if conflicts else "Tracker Merge Failed",
        body=body,
        colour=discord.Colour.orange(),
    )


#: Action to card builder. Anything absent renders via `generic_event_card`.
EVENT_FORMATTERS: dict[EventAction, Callable[[LeagueEventData], Container]] = {
    EventAction.PLAYER_TRADED: player_traded_card,
    EventAction.WAIVER_CLAIM_WON: waiver_claim_card,
    EventAction.WAIVER_CLAIM_LOST: waiver_claim_card,
    EventAction.TRACKER_MERGE_FAILED: tracker_conflict_card,
    EventAction.TRACKER_LINK_CONFLICT: tracker_conflict_card,
    EventAction.MMR_TRACKER_SKIPPED: system_task_card,
    EventAction.TRACKER_VALIDATION_FAILED: system_task_card,
    EventAction.PLATFORM_ID_SYNC_FAILED: system_task_card,
    EventAction.MMR_PULL_FAILED: system_task_card,
    EventAction.TASK_FAILED: system_task_card,
}


def build_event_card(event: LeagueEventData) -> Container:
    """Render one event, falling back to generic on any formatter failure."""
    action = event.event_action
    formatter = EVENT_FORMATTERS.get(action) if action else None
    if formatter is None:
        return generic_event_card(event)

    try:
        return formatter(event)
    except Exception:
        # A malformed payload must not stop the event from being logged.
        log.exception("Formatter failed for event %d (%s). Falling back to generic.", event.id, event.action)
        return generic_event_card(event)


def _notice(title: str, body: str, colour: discord.Colour) -> Container:
    return Container(TextDisplay(f"## {title}"), TextDisplay(body), accent_colour=colour)


def backlog_summary_card(count: int, low: int, high: int) -> Container:
    """Posted instead of individual cards when a response is oversized."""
    return _notice(
        "League Event Backlog Skipped",
        f"Received **{count:,}** events in a single poll, which is above the posting threshold. "
        "The cursor was advanced without logging them individually to avoid flooding this channel.\n"
        f"**Event ID range** {low} - {high}",
        discord.Colour.yellow(),
    )


def unhealthy_card(failures: int, error: str | None) -> Container:
    return _notice(
        "League Event Poller Unhealthy",
        f"The poller has failed **{failures}** consecutive times. Events are not being processed.\n"
        f"**Last error** {_clean(error, default='Unknown', limit=1000)}",
        discord.Colour.red(),
    )


def recovered_card() -> Container:
    return _notice("League Event Poller Recovered", "Polling has resumed successfully.", discord.Colour.green())


def category_label(value: str) -> str:
    try:
        return EventCategory(value).full_name
    except ValueError:
        return value


def action_label(value: str) -> str:
    try:
        return EventAction(value).full_name
    except ValueError:
        return value


def severity_label(value: str) -> str:
    try:
        return EventSeverity(value).full_name
    except ValueError:
        return value
