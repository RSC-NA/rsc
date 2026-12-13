"""Import Red's cogs/RSC/settings.json into the PostgreSQL schema. A dry run unless --apply.

    uv run python scripts/import_red_settings.py <red data>/cogs/RSC/settings.json
    DATABASE_URL=postgresql://... uv run python scripts/import_red_settings.py settings.json --apply
    DATABASE_URL=postgresql://... uv run python scripts/import_red_settings.py settings.json --apply --force
    uv run python scripts/import_red_settings.py settings.json --groups Welcome,Thread

`parse` is pure. It reads Red's JSON and accounts for every stored leaf key as one of:

  imported  its value is written to a settings document or a state table
  default   it holds null or an empty value, so the bot reads the default
  stale     the bot no longer reads it, or its identifier is not a guild id
  anomaly   part or all of it is dropped or repaired, and the report says why

The report names keys and identifiers, never stored values, so no secret reaches a log.
It exits 1 if a stored key is left unaccounted.

`apply` writes the plan in one transaction. It refuses a database that already holds a row
in any table the importer writes, writes nothing and exits 1, so a stray second run cannot
undo what the bot has stored since the first. `--force` skips that check. Every statement is
an upsert that skips rows whose values already match, so a forced second run of the same
export changes no rows. Settings documents are replaced whole per (guild, kind) with only
the keys Red stored, so a later change to a default still reaches guilds that never set it.
A forced run over a database the bot has since changed resets those documents to the export.
"""

import argparse
import asyncio
import json
import os
import sys
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, TypeGuard
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError
from sqlalchemy import TextClause, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import bindparam

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rsc.db import (
    AdminSettings,
    BallchasingSettings,
    CombinesSettings,
    DevLeagueSettings,
    EventSettings,
    GuildSettings,
    LLMSettings,
    NumbersSettings,
    ThreadSettings,
    TransactionSettings,
    WelcomeSettings,
)
from rsc.db.engine import Database, DatabaseConfig
from rsc.db.settings import Settings
from rsc.db.state.dm_runs import DmRunKind
from rsc.db.state.lobbies import LobbyKind, LobbyTeam
from rsc.db.state.permfa import PollDelivery, PollResponse
from rsc.db.state.trades import ANNOUNCED_TRADES_MAX
from scripts.red_schema import RED_SCHEMA

IDENT = "6349109713"
INT4_MAX = 2**31 - 1

# Red group -> (document class, {Red key: field name}). The one place the old names live.
SETTINGS_MAP: dict[str, tuple[type[Settings], dict[str, str]]] = {
    "GUILD": (
        GuildSettings,
        {"ApiKey": "api_key", "ApiUrl": "api_url", "League": "league", "ModmailBot": "modmail_bot", "TimeZone": "time_zone"},
    ),
    "Admin": (
        AdminSettings,
        {
            "ActivityCheckMissingRole": "activity_check_missing_role",
            "ActivityCheckMsgId": "activity_check_msg_id",
            "AgmMessage": "agm_message",
            "Dates": "dates",
            "IntentChannel": "intent_channel",
            "IntentMissingRole": "intent_missing_role",
            "IntentMissingMsg": "intent_missing_msg",
            "RetireAuditEnabled": "retire_audit_enabled",
        },
    ),
    "Ballchasing": (
        BallchasingSettings,
        {
            "LogChannel": "log_channel",
            "ManagerRole": "manager_role",
            "ReportCategory": "report_category",
        },
    ),
    "Combines": (CombinesSettings, {"Active": "active", "CombinesApi": "api_url", "CombinesCategory": "category"}),
    "DevLeague": (DevLeagueSettings, {"Active": "active", "DevLeagueCategory": "category", "DevLeagueAnnounceChannel": "announce_channel"}),
    "Events": (
        EventSettings,
        {
            "EventsEnabled": "enabled",
            "EventChannel": "channel",
            "EventInterval": "interval",
            "CategoryFilter": "category_filter",
            "ActionFilter": "action_filter",
            "SeverityFilter": "severity_filter",
            "IncludePrivate": "include_private",
            "IncludeGlobal": "include_global",
        },
    ),
    "LLM": (
        LLMSettings,
        {
            "LLMActive": "active",
            "LLMBlacklist": "blacklist",
            "OpenAIKey": "openai_key",
            "OpenAIOrg": "openai_org",
            "LLMUserCooldown": "user_cooldown",
            "LLMUserDailyCap": "user_daily_cap",
            "LLMGuildDailyCap": "guild_daily_cap",
            "LLMPublicAsk": "public_ask",
        },
    ),
    "Thread": (ThreadSettings, {"PrimaryCategory": "primary_category", "ManagementRole": "management_role", "Groups": "groups"}),
    "Numbers": (NumbersSettings, {"NumbersRole": "role"}),
    "Transactions": (
        TransactionSettings,
        {
            "TransChannel": "channel",
            "TransDMs": "dms",
            "TransLogChannel": "log_channel",
            "TransNotifications": "notifications",
            "TransGMNotifications": "gm_notifications",
            "TransRole": "role",
            "CutMessage": "cut_message",
            "ContractExpirationMessage": "contract_expiration_message",
            "TradeAnnouncements": "trade_announcements",
            "TradeRoleUpdates": "trade_role_updates",
        },
    ),
    "Welcome": (
        WelcomeSettings,
        {"WelcomeChannel": "channel", "WelcomeMsg": "message", "WelcomeRoles": "roles", "WelcomeStatus": "status"},
    ),
}

# Red keys that become rows in state tables.
STATE_KEYS: dict[str, frozenset[str]] = {
    "Admin": frozenset(f"{p}DmLast{k}" for p in ("Intent", "ActivityCheck") for k in ("Season", "Run", "Executor")),
    "Events": frozenset({"ConfirmedId", "ConfirmedCreatedAt", "SeenIds", "TotalProcessed"}),
    "Transactions": frozenset({"Substitutes", "AnnouncedTrades"}),
    "DevLeague": frozenset({"DevLeagueRoleUsers", "LobbyMessages"}),
    "Combines": frozenset({"LobbyMessages"}),
    "FreeAgents": frozenset({"CheckIns"}),
    "PermFAPoll": frozenset(
        {
            "PollId",
            "TierId",
            "TierName",
            "Season",
            "CreatedAt",
            "ExpiresAt",
            "CreatedBy",
            "ClosedAt",
            "ClosedBy",
            "LastRemindAt",
            "DmsCleaned",
            "Recipients",
        }
    ),
    "LLMUsage": frozenset({"day", "count", "tokens"}),
}

# Keys the cog registered for settings the bot has since dropped. They are reported stale, not imported.
RETIRED_KEYS: dict[str, frozenset[str]] = {
    "Ballchasing": frozenset({"AuthToken", "TopLevelGroup"}),
}

# Identifier depth of each group, as the cog registered it. GLOBAL is Red's flat global scope.
DEPTH = {group: g.depth for group, g in RED_SCHEMA.items()} | {"GLOBAL": 0}


def mapped_keys(group: str) -> frozenset[str]:
    return frozenset(SETTINGS_MAP[group][1] if group in SETTINGS_MAP else ()) | STATE_KEYS.get(group, frozenset())


class Disposition(StrEnum):
    IMPORTED = "imported"
    DEFAULT = "default"
    STALE = "stale"
    ANOMALY = "anomaly"


LeafKey = tuple[str, tuple[str, ...], str]


def where(group: str, ids: tuple[str, ...], keys: Iterable[str] = ()) -> str:
    path = group + "".join(f"[{i}]" for i in ids)
    names = "/".join(keys)
    return f"{path}.{names}" if names else path


@dataclass
class ImportPlan:
    settings: dict[tuple[int, str], dict[str, Any]] = field(default_factory=dict)
    dm_runs: list[dict[str, Any]] = field(default_factory=list)
    polls: list[dict[str, Any]] = field(default_factory=list)
    checkins: list[dict[str, Any]] = field(default_factory=list)
    substitutes: list[dict[str, Any]] = field(default_factory=list)
    role_users: list[dict[str, Any]] = field(default_factory=list)
    llm_usage: list[dict[str, Any]] = field(default_factory=list)
    cursors: list[dict[str, Any]] = field(default_factory=list)
    trades: list[dict[str, Any]] = field(default_factory=list)
    lobbies: list[dict[str, Any]] = field(default_factory=list)
    ledger: dict[LeafKey, Disposition] = field(default_factory=dict)
    stale: list[str] = field(default_factory=list)
    anomalies: list[str] = field(default_factory=list)

    def mark(self, group: str, ids: tuple[str, ...], keys: Iterable[str], disposition: Disposition, notes: Iterable[str] = ()) -> None:
        keys = list(keys)
        for key in keys:
            leaf = (group, ids, key)
            if leaf in self.ledger:
                raise RuntimeError(f"{where(group, ids, [key])} was accounted for twice")
            self.ledger[leaf] = disposition
        out = self.stale if disposition is Disposition.STALE else self.anomalies
        out += [f"{where(group, ids, keys)}: {note}" for note in notes]

    def row_counts(self) -> dict[str, int]:
        recipients = sum(len(p["recipients"]) for p in self.polls)
        dms = sum(len(r["messages"]) for p in self.polls for r in p["recipients"])
        return {
            "guild_settings": len(self.settings),
            "dm_runs": len(self.dm_runs),
            "permfa_polls": len(self.polls),
            "permfa_recipients": recipients,
            "permfa_dm_messages": dms,
            "fa_checkins": len(self.checkins),
            "substitutes": len(self.substitutes),
            "devleague_role_users": len(self.role_users),
            "llm_usage": len(self.llm_usage),
            "event_cursors": len(self.cursors),
            "announced_trades": len(self.trades),
            "lobbies": len(self.lobbies),
            "lobby_dms": sum(len(lobby["dms"]) for lobby in self.lobbies),
        }


def entries(data: object, depth: int) -> list[tuple[tuple[str, ...], object]]:
    """Flatten a Red group into (identifiers, record) pairs."""
    if depth == 0 or not isinstance(data, dict):
        return [((), data)]
    return [((key, *ids), record) for key, value in data.items() for ids, record in entries(value, depth - 1)]


def stored_leaf_keys(red: dict[str, Any], groups: frozenset[str] | None = None) -> set[LeafKey]:
    """Every leaf key in the file, found independently of `parse` so the report can prove nothing was skipped."""
    found: set[LeafKey] = set()
    for group, data in red.get(IDENT, {}).items():
        if groups is None or group in groups:
            for ids, record in entries(data, DEPTH.get(group, 1)):
                found |= {(group, ids, key) for key in record} if isinstance(record, dict) else {(group, ids, "")}
    return found


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_id_list(values: object) -> TypeGuard[list[int]]:
    return isinstance(values, list) and all(_is_int(v) and v > 0 for v in values)


def _instant(value: object, notes: list[str], what: str, zone: str = "UTC") -> datetime | None:
    """Read any of Red's datetime shapes (unix seconds, ISO 8601 with T or a space) as an aware instant."""
    try:
        if _is_int(value) or isinstance(value, float):
            return datetime.fromtimestamp(value, UTC)
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                notes.append(f"{what} has no offset, read in {zone}")
                return parsed.replace(tzinfo=ZoneInfo(zone))
            return parsed
    except (ValueError, OSError, OverflowError, ZoneInfoNotFoundError):
        pass
    notes.append(f"{what} is not a readable time")
    return None


def parse(red: dict[str, Any], groups: frozenset[str] | None = None) -> ImportPlan:
    """`groups` limits the import to some Red groups, so Phase 2 can import each group as its
    call sites are ported while the rest of the bot still reads Red's file."""
    plan = ImportPlan()
    root = red.get(IDENT, {})
    zones = {g: p["TimeZone"] for g, p in root.get("GUILD", {}).items() if isinstance(p, dict) and isinstance(p.get("TimeZone"), str)}
    for group, data in root.items():
        if groups is not None and group not in groups:
            continue
        registered = group in RED_SCHEMA
        for ids, record in entries(data, DEPTH.get(group, 1)):
            if not isinstance(record, dict):
                plan.mark(group, ids, [""], Disposition.ANOMALY, ["the record is not an object, not imported"])
            elif not registered:
                plan.mark(group, ids, record, Disposition.STALE, ["unregistered group, not imported"])
            elif not all(i.isdigit() for i in ids):
                plan.mark(group, ids, record, Disposition.STALE, ["identifier is not a numeric id, not imported"])
            else:
                _record(plan, group, ids, record, zones.get(ids[0], "UTC"))
    return plan


def _record(plan: ImportPlan, group: str, ids: tuple[str, ...], record: dict[str, Any], zone: str) -> None:
    guild = int(ids[0])
    if group in SETTINGS_MAP:
        _settings(plan, guild, group, ids, record)
    match group:
        case "Admin":
            _dm_runs(plan, guild, ids, record)
        case "Events":
            _cursor(plan, guild, ids, record)
        case "Transactions":
            _substitutes(plan, guild, ids, record, zone)
            _trades(plan, guild, ids, record)
        case "FreeAgents":
            _checkins(plan, guild, ids, record, zone)
        case "DevLeague":
            _role_users(plan, guild, ids, record)
            _lobbies(plan, guild, ids, record, LobbyKind.DEV_LEAGUE)
        case "Combines":
            _lobbies(plan, guild, ids, record, LobbyKind.COMBINE)
        case "PermFAPoll":
            _poll(plan, guild, ids, record)
        case "LLMUsage":
            _usage(plan, guild, ids, record)
    known = mapped_keys(group)
    for key in record:
        if (group, ids, key) in plan.ledger:
            continue
        if key in known:
            raise RuntimeError(f"{where(group, ids, [key])} is mapped but no handler accounted for it")
        reason = "a retired setting" if key in RETIRED_KEYS.get(group, ()) else "no longer read by the bot"
        plan.mark(group, ids, [key], Disposition.STALE, [f"{reason}, not imported"])


def _settings(plan: ImportPlan, guild: int, group: str, ids: tuple[str, ...], record: dict[str, Any]) -> None:
    model, mapping = SETTINGS_MAP[group]
    valid: dict[str, object] = {}
    for key, name in mapping.items():
        if key not in record:
            continue
        value = record[key]
        if value is None:
            plan.mark(group, ids, [key], Disposition.DEFAULT)
            continue
        try:
            model.model_validate({name: value})
        except ValidationError as exc:
            plan.mark(group, ids, [key], Disposition.ANOMALY, [f"invalid value ({exc.errors()[0]['msg']}), not imported"])
            continue
        valid[name] = value
        plan.mark(group, ids, [key], Disposition.IMPORTED)
    if valid:
        plan.settings[(guild, model.kind)] = model.model_validate(valid).model_dump(mode="json", exclude_unset=True)


def _dm_runs(plan: ImportPlan, guild: int, ids: tuple[str, ...], record: dict[str, Any]) -> None:
    for kind, prefix in ((DmRunKind.INTENT, "Intent"), (DmRunKind.ACTIVITY_CHECK, "ActivityCheck")):
        keys = [k for k in (f"{prefix}DmLastSeason", f"{prefix}DmLastRun", f"{prefix}DmLastExecutor") if k in record]
        if not keys:
            continue
        season, run, executor = (record.get(f"{prefix}DmLast{k}") for k in ("Season", "Run", "Executor"))
        notes: list[str] = []
        if season is None and run is None:
            if executor is not None:
                notes.append("an executor with no season or run, not imported")
            plan.mark("Admin", ids, keys, Disposition.ANOMALY if notes else Disposition.DEFAULT, notes)
            continue
        at = _instant(run, notes, "the run time") if run is not None else None
        if season is None or run is None:
            notes.append("season and run must both be set, not imported")
        elif not _is_int(season) or (executor is not None and not _is_int(executor)):
            notes.append("season or executor is not an integer, not imported")
        elif at is not None:
            plan.dm_runs.append({"g": guild, "k": kind.value, "s": season, "at": at, "e": executor})
        plan.mark("Admin", ids, keys, Disposition.ANOMALY if notes else Disposition.IMPORTED, notes)


def _cursor(plan: ImportPlan, guild: int, ids: tuple[str, ...], record: dict[str, Any]) -> None:
    keys = [k for k in ("ConfirmedId", "ConfirmedCreatedAt", "SeenIds", "TotalProcessed") if k in record]
    if not keys:
        return
    notes: list[str] = []
    confirmed_id = record.get("ConfirmedId") or 0
    raw_at = record.get("ConfirmedCreatedAt")
    at = _instant(raw_at, notes, "ConfirmedCreatedAt") if raw_at is not None else None
    seen = record.get("SeenIds") or []
    total = record.get("TotalProcessed") or 0
    if not (_is_int(confirmed_id) and _is_int(total) and _is_id_list(seen)):
        plan.mark("Events", ids, keys, Disposition.ANOMALY, ["ConfirmedId, SeenIds or TotalProcessed has the wrong type, not imported"])
        return
    if not confirmed_id and at is None:
        if seen or total:
            notes.append("seen ids or a count without a cursor position, not imported")
        plan.mark("Events", ids, keys, Disposition.ANOMALY if notes else Disposition.DEFAULT, notes)
        return
    plan.cursors.append({"g": guild, "id": confirmed_id, "at": at, "seen": sorted(set(seen)), "n": total})
    plan.mark("Events", ids, keys, Disposition.ANOMALY if notes else Disposition.IMPORTED, notes)


def _list_key(plan: ImportPlan, group: str, ids: tuple[str, ...], record: dict[str, Any], key: str) -> list[object] | None:
    """The list stored under `key`, or None once the key is accounted for as empty or malformed."""
    if key not in record:
        return None
    value = record[key]
    if not value:
        plan.mark(group, ids, [key], Disposition.DEFAULT)
        return None
    if not isinstance(value, list):
        plan.mark(group, ids, [key], Disposition.ANOMALY, ["is not a list, not imported"])
        return None
    return value


def _substitutes(plan: ImportPlan, guild: int, ids: tuple[str, ...], record: dict[str, Any], zone: str) -> None:
    subs = _list_key(plan, "Transactions", ids, record, "Substitutes")
    if subs is None:
        return
    notes: list[str] = []
    seen: set[tuple[object, ...]] = set()
    required = ("date", "franchise", "gm", "player_in", "player_out", "team")
    for n, sub in enumerate(subs):
        if not isinstance(sub, dict) or any(sub.get(k) is None for k in required):
            notes.append(f"entry {n} is missing a field, dropped")
            continue
        at = _instant(sub["date"], notes, f"entry {n} date", zone)
        if at is None:
            continue
        natural = (sub["player_in"], sub["player_out"], at)
        if natural in seen:
            notes.append(f"entry {n} repeats an earlier sub, dropped")
            continue
        seen.add(natural)
        plan.substitutes.append(
            {
                "g": guild,
                "at": at,
                "fr": sub["franchise"],
                "gm": sub["gm"],
                "pin": sub["player_in"],
                "pout": sub["player_out"],
                "team": sub["team"],
                "tier": sub.get("tier"),
            }
        )
    plan.mark("Transactions", ids, ["Substitutes"], Disposition.ANOMALY if notes else Disposition.IMPORTED, notes)


def _trades(plan: ImportPlan, guild: int, ids: tuple[str, ...], record: dict[str, Any]) -> None:
    trades = _list_key(plan, "Transactions", ids, record, "AnnouncedTrades")
    if trades is None:
        return
    notes: list[str] = []
    kept = [t for t in trades if _is_int(t)]
    if len(kept) < len(trades):
        notes.append(f"{len(trades) - len(kept)} entries are not ids, dropped")
    if len(kept) > ANNOUNCED_TRADES_MAX:
        notes.append(f"{len(kept) - ANNOUNCED_TRADES_MAX} oldest beyond the {ANNOUNCED_TRADES_MAX} cap, dropped")
        kept = kept[-ANNOUNCED_TRADES_MAX:]
    if len(set(kept)) < len(kept):
        notes.append("repeated ids, kept the first")
    # Source order, oldest first, so the identity column keeps the newest last for the prune.
    plan.trades += [{"g": guild, "t": t} for t in dict.fromkeys(kept)]
    plan.mark("Transactions", ids, ["AnnouncedTrades"], Disposition.ANOMALY if notes else Disposition.IMPORTED, notes)


def _checkins(plan: ImportPlan, guild: int, ids: tuple[str, ...], record: dict[str, Any], zone: str) -> None:
    checkins = _list_key(plan, "FreeAgents", ids, record, "CheckIns")
    if checkins is None:
        return
    notes: list[str] = []
    parsed: list[tuple[datetime, dict[str, Any]]] = []
    for n, c in enumerate(checkins):
        if not isinstance(c, dict) or not _is_int(c.get("player")) or not isinstance(c.get("tier"), str):
            notes.append(f"entry {n} is missing its player or tier, dropped")
            continue
        at = _instant(c.get("date"), notes, f"entry {n} date", zone)
        if at is not None:
            parsed.append((at, c))
    players: set[int] = set()
    for at, c in sorted(parsed, key=lambda pair: pair[0]):
        if c["player"] in players:
            notes.append(f"player {c['player']} is checked in twice (AUDIT H-17), kept the earliest")
            continue
        players.add(c["player"])
        plan.checkins.append({"g": guild, "p": c["player"], "tier": c["tier"], "at": at, "vis": c.get("visible") is not False})
    plan.mark("FreeAgents", ids, ["CheckIns"], Disposition.ANOMALY if notes else Disposition.IMPORTED, notes)


def _role_users(plan: ImportPlan, guild: int, ids: tuple[str, ...], record: dict[str, Any]) -> None:
    users = _list_key(plan, "DevLeague", ids, record, "DevLeagueRoleUsers")
    if users is None:
        return
    notes: list[str] = []
    valid = [u for u in users if _is_int(u) and u > 0]
    if len(valid) < len(users):
        notes.append(f"{len(users) - len(valid)} entries are not user ids, dropped")
    if len(set(valid)) < len(valid):
        notes.append("repeated user ids, stored once")
    plan.role_users += [{"g": guild, "u": u} for u in dict.fromkeys(valid)]
    plan.mark("DevLeague", ids, ["DevLeagueRoleUsers"], Disposition.ANOMALY if notes else Disposition.IMPORTED, notes)


def _lobbies(plan: ImportPlan, guild: int, ids: tuple[str, ...], record: dict[str, Any], kind: LobbyKind) -> None:
    group = "Combines" if kind is LobbyKind.COMBINE else "DevLeague"
    if "LobbyMessages" not in record:
        return
    lobbies = record["LobbyMessages"]
    if not lobbies:
        plan.mark(group, ids, ["LobbyMessages"], Disposition.DEFAULT)
        return
    if not isinstance(lobbies, dict):
        plan.mark(group, ids, ["LobbyMessages"], Disposition.ANOMALY, ["is not an object, not imported"])
        return
    notes: list[str] = []
    teams = {t.value for t in LobbyTeam}
    for key, rec in lobbies.items():
        if not key.isdigit():
            notes.append(f"lobby {key!r} is not a numeric id, dropped")
            continue
        if (
            not isinstance(rec, dict)
            or not isinstance(rec.get("card"), dict)
            or not _is_int(rec.get("channel_id"))
            or not _is_int(rec.get("message_id"))
        ):
            notes.append(f"lobby {key} is missing its card, channel or message, dropped")
            continue
        if rec["card"].get("lobby_id") != int(key):
            notes.append(f"lobby {key} has a card for another lobby id")
        dms = []
        for dm in rec.get("dms") or []:
            if isinstance(dm, list) and len(dm) == 3 and _is_int(dm[0]) and _is_int(dm[1]) and dm[2] in teams:
                dms.append({"c": dm[0], "m": dm[1], "team": dm[2]})
            else:
                notes.append(f"lobby {key} has a malformed DM entry, dropped")
        executor = rec.get("executor_id")
        plan.lobbies.append(
            {
                "g": guild,
                "k": kind.value,
                "id": int(key),
                "ch": rec["channel_id"],
                "msg": rec["message_id"],
                "ex": executor if _is_int(executor) else None,
                "card": rec["card"],
                "dms": dms,
            }
        )
    plan.mark(group, ids, ["LobbyMessages"], Disposition.ANOMALY if notes else Disposition.IMPORTED, notes)


def _poll(plan: ImportPlan, guild: int, ids: tuple[str, ...], record: dict[str, Any]) -> None:
    keys = [k for k in record if k in STATE_KEYS["PermFAPoll"]]
    notes: list[str] = []
    created = _instant(record.get("CreatedAt"), notes, "CreatedAt")
    expires = _instant(record.get("ExpiresAt"), notes, "ExpiresAt")
    required = {"PollId": record.get("PollId"), "TierId": record.get("TierId"), "CreatedBy": record.get("CreatedBy")}
    missing = [k for k, v in required.items() if not _is_int(v)]
    if not isinstance(record.get("TierName"), str):
        missing.append("TierName")
    if missing or created is None or expires is None:
        reason = f"no {', '.join(missing)}" if missing else "an unreadable CreatedAt or ExpiresAt"
        plan.mark("PermFAPoll", ids, keys, Disposition.ANOMALY, [f"{reason}, poll not imported"])
        return
    if record["TierId"] != int(ids[1]):
        notes.append("TierId differs from the identifier it is stored under, used TierId")
    optional = {name: record.get(name) for name in ("ClosedAt", "LastRemindAt")}
    times = {name: _instant(v, notes, name) if v is not None else None for name, v in optional.items()}
    recipients, recipient_notes = _recipients(record.get("Recipients"), created)
    plan.polls.append(
        {
            "p": record["PollId"],
            "g": guild,
            "t": record["TierId"],
            "name": record["TierName"],
            "season": record.get("Season") if _is_int(record.get("Season")) else None,
            "c": created,
            "e": expires,
            "by": record["CreatedBy"],
            "closed": times["ClosedAt"],
            "closed_by": record.get("ClosedBy") if _is_int(record.get("ClosedBy")) else None,
            "reminded": times["LastRemindAt"],
            "cleaned": record.get("DmsCleaned") is True,
            "recipients": recipients,
        }
    )
    plan.mark("PermFAPoll", ids, [k for k in keys if k != "Recipients"], Disposition.ANOMALY if notes else Disposition.IMPORTED, notes)
    if "Recipients" in record:
        disposition = Disposition.ANOMALY if recipient_notes else (Disposition.IMPORTED if recipients else Disposition.DEFAULT)
        plan.mark("PermFAPoll", ids, ["Recipients"], disposition, recipient_notes)


def _recipients(raw: object, created: datetime) -> tuple[list[dict[str, Any]], list[str]]:
    """Recipient rows, repaired to fit the table's constraints. Each repair is a note."""
    if not raw:
        return [], []
    if not isinstance(raw, dict):
        return [], ["is not an object, not imported"]
    rows: list[dict[str, Any]] = []
    notes: list[str] = []
    deliveries = {d.value for d in PollDelivery}
    responses = {r.value for r in PollResponse}
    for uid, rc in raw.items():
        if not uid.isdigit() or not isinstance(rc, dict):
            notes.append(f"recipient {uid!r} is not a user id with a record, dropped")
            continue
        name = rc.get("name")
        if not isinstance(name, str):
            notes.append(f"recipient {uid} has no name, stored as Unknown")
            name = "Unknown"
        mmr = rc.get("mmr")
        if mmr is not None and not (_is_int(mmr) and -INT4_MAX <= mmr <= INT4_MAX):
            notes.append(f"recipient {uid} has an MMR that is not a 32-bit integer, stored as unset")
            mmr = None
        delivery = rc.get("delivery")
        if delivery not in deliveries:
            notes.append(f"recipient {uid} has an unknown delivery state, stored as queued")
            delivery = PollDelivery.QUEUED.value
        response = rc.get("response")
        if response is not None and response not in responses:
            notes.append(f"recipient {uid} has an unknown response, stored as unanswered")
            response = None
        raw_at = rc.get("responded_at")
        at = _instant(raw_at, notes, f"recipient {uid} responded_at") if raw_at is not None else None
        if response is not None and at is None:
            notes.append(f"recipient {uid} answered with no time, stamped with the poll's creation time")
            at = created
        if response is None and at is not None:
            notes.append(f"recipient {uid} has a response time but no answer, time dropped")
            at = None
        messages = []
        for m in rc.get("messages") or []:
            if isinstance(m, list) and len(m) == 2 and _is_int(m[0]) and _is_int(m[1]):
                messages.append({"c": m[0], "m": m[1]})
            else:
                notes.append(f"recipient {uid} has a malformed DM reference, dropped")
        rows.append({"u": int(uid), "name": name, "mmr": mmr, "delivery": delivery, "response": response, "at": at, "messages": messages})
    return rows, notes


def _usage(plan: ImportPlan, guild: int, ids: tuple[str, ...], record: dict[str, Any]) -> None:
    keys = [k for k in ("day", "count", "tokens") if k in record]
    raw_day, count, tokens = record.get("day"), record.get("count") or 0, record.get("tokens") or 0
    if not (_is_int(count) and _is_int(tokens) and count >= 0 and tokens >= 0):
        plan.mark("LLMUsage", ids, keys, Disposition.ANOMALY, ["count or tokens is not a non-negative integer, not imported"])
        return
    if raw_day is None:
        if count or tokens:
            plan.mark("LLMUsage", ids, keys, Disposition.ANOMALY, ["counts without a day, not imported"])
        else:
            plan.mark("LLMUsage", ids, keys, Disposition.DEFAULT)
        return
    try:
        day = date.fromisoformat(raw_day)
    except (TypeError, ValueError):
        plan.mark("LLMUsage", ids, keys, Disposition.ANOMALY, ["day is not a YYYY-MM-DD date, not imported"])
        return
    plan.llm_usage.append({"g": guild, "u": int(ids[1]), "d": day, "c": count, "t": tokens})
    plan.mark("LLMUsage", ids, keys, Disposition.IMPORTED)


def _upsert(table: str, columns: str, values: str, conflict: str, updates: Iterable[str] = ()) -> str:
    """INSERT that leaves a matching row untouched, so its rowcount is the number of rows it changed."""
    sql = f"INSERT INTO {table} ({columns}) VALUES ({values}) ON CONFLICT {conflict} "  # noqa: S608
    updates = list(updates)
    if not updates:
        return sql + "DO NOTHING"
    assignments = ", ".join(f"{c} = EXCLUDED.{c}" for c in updates)
    current = ", ".join(f"{table}.{c}" for c in updates)
    incoming = ", ".join(f"EXCLUDED.{c}" for c in updates)
    return sql + f"DO UPDATE SET {assignments} WHERE ({current}) IS DISTINCT FROM ({incoming})"


SETTINGS_SQL = text(_upsert("guild_settings", "guild_id, kind, doc", ":g, :k, :d", "(guild_id, kind)", ["doc"])).bindparams(
    bindparam("d", type_=JSONB)
)
DM_RUN_SQL = text(
    _upsert(
        "dm_runs",
        "guild_id, kind, season, run_at, executor_id",
        ":g, :k, :s, :at, :e",
        "(guild_id, kind)",
        ["season", "run_at", "executor_id"],
    )
)
POLL_SQL = text(
    _upsert(
        "permfa_polls",
        "poll_id, guild_id, tier_id, tier_name, season, created_at, expires_at, created_by, "
        "closed_at, closed_by, last_remind_at, dms_cleaned",
        ":p, :g, :t, :name, :season, :c, :e, :by, :closed, :closed_by, :reminded, :cleaned",
        "(poll_id)",
        ["tier_name", "season", "created_at", "expires_at", "created_by", "closed_at", "closed_by", "last_remind_at", "dms_cleaned"],
    )
)
RECIPIENT_SQL = text(
    _upsert(
        "permfa_recipients",
        "poll_id, user_id, name, mmr, delivery, response, responded_at",
        ":p, :u, :name, :mmr, :delivery, :response, :at",
        "(poll_id, user_id)",
        ["name", "mmr", "delivery", "response", "responded_at"],
    )
)
POLL_DM_SQL = text(
    _upsert("permfa_dm_messages", "poll_id, user_id, channel_id, message_id", ":p, :u, :c, :m", "(poll_id, user_id, message_id)")
)
CHECKIN_SQL = text(
    _upsert(
        "fa_checkins",
        "guild_id, player_id, tier, checked_in_at, visible",
        ":g, :p, :tier, :at, :vis",
        "(guild_id, player_id)",
        ["tier", "checked_in_at", "visible"],
    )
)
SUBSTITUTE_SQL = text(
    _upsert(
        "substitutes",
        "guild_id, subbed_at, franchise, gm_id, player_in_id, player_out_id, team, tier",
        ":g, :at, :fr, :gm, :pin, :pout, :team, :tier",
        "ON CONSTRAINT uq_substitutes_natural",
    )
)
ROLE_USER_SQL = text(_upsert("devleague_role_users", "guild_id, user_id", ":g, :u", "(guild_id, user_id)"))
USAGE_SQL = text(
    _upsert("llm_usage", "guild_id, user_id, day, count, tokens", ":g, :u, :d, :c, :t", "(guild_id, user_id, day)", ["count", "tokens"])
)
CURSOR_SQL = text(
    _upsert(
        "event_cursors",
        "guild_id, confirmed_id, confirmed_created_at, seen_ids, total_processed",
        ":g, :id, :at, CAST(:seen AS bigint[]), :n",
        "(guild_id)",
        ["confirmed_id", "confirmed_created_at", "seen_ids", "total_processed"],
    )
)
TRADE_SQL = text(_upsert("announced_trades", "guild_id, transaction_id", ":g, :t", "(guild_id, transaction_id)"))
LOBBY_SQL = text(
    _upsert(
        "lobbies",
        "guild_id, kind, lobby_id, channel_id, message_id, executor_id, card",
        ":g, :k, :id, :ch, :msg, :ex, :card",
        "(guild_id, kind, lobby_id)",
        ["channel_id", "message_id", "executor_id", "card"],
    )
).bindparams(bindparam("card", type_=JSONB))
LOBBY_DM_SQL = text(
    _upsert(
        "lobby_dms",
        "guild_id, kind, lobby_id, channel_id, message_id, team",
        ":g, :k, :id, :c, :m, :team",
        "(guild_id, kind, lobby_id, message_id)",
    )
)


class DatabaseNotEmptyError(Exception):
    """`apply` found rows in `tables` and was not told to write over them."""

    def __init__(self, tables: list[str]) -> None:
        super().__init__(f"rows already in {', '.join(tables)}")
        self.tables = tables


async def apply(db: Database, plan: ImportPlan, *, force: bool = False) -> Counter[str]:
    """Write the plan in one transaction. Returns the number of rows each table gained or changed.

    Unless `force` is set, a row in any table the importer writes raises `DatabaseNotEmptyError`
    before anything is written, whether or not this plan has rows for that table.
    """
    changed: Counter[str] = Counter()

    async def run(tx: AsyncConnection, table: str, statement: TextClause, params: dict[str, Any]) -> None:
        changed[table] += (await tx.execute(statement, params)).rowcount

    async with db.begin() as tx:
        if not force:
            holding = [
                table
                for table in plan.row_counts()
                if (await tx.execute(text(f"SELECT EXISTS (SELECT 1 FROM {table})"))).scalar_one()  # noqa: S608
            ]
            if holding:
                raise DatabaseNotEmptyError(holding)
        for (guild, kind), doc in plan.settings.items():
            await run(tx, "guild_settings", SETTINGS_SQL, {"g": guild, "k": kind, "d": doc})
        for row in plan.dm_runs:
            await run(tx, "dm_runs", DM_RUN_SQL, row)
        for poll in plan.polls:
            await run(tx, "permfa_polls", POLL_SQL, {k: v for k, v in poll.items() if k != "recipients"})
            for rc in poll["recipients"]:
                await run(tx, "permfa_recipients", RECIPIENT_SQL, {"p": poll["p"], **{k: v for k, v in rc.items() if k != "messages"}})
                for m in rc["messages"]:
                    await run(tx, "permfa_dm_messages", POLL_DM_SQL, {"p": poll["p"], "u": rc["u"], **m})
        for row in plan.checkins:
            await run(tx, "fa_checkins", CHECKIN_SQL, row)
        for row in plan.substitutes:
            await run(tx, "substitutes", SUBSTITUTE_SQL, row)
        for row in plan.role_users:
            await run(tx, "devleague_role_users", ROLE_USER_SQL, row)
        for row in plan.llm_usage:
            await run(tx, "llm_usage", USAGE_SQL, row)
        for row in plan.cursors:
            await run(tx, "event_cursors", CURSOR_SQL, row)
        for row in plan.trades:
            await run(tx, "announced_trades", TRADE_SQL, row)
        for lobby in plan.lobbies:
            await run(tx, "lobbies", LOBBY_SQL, {k: v for k, v in lobby.items() if k != "dms"})
            for dm in lobby["dms"]:
                await run(tx, "lobby_dms", LOBBY_DM_SQL, {"g": lobby["g"], "k": lobby["k"], "id": lobby["id"], **dm})
    return changed


def report(red: dict[str, Any], plan: ImportPlan, groups: frozenset[str] | None = None) -> tuple[str, bool]:
    """The report text, and whether every stored leaf key is accounted for."""
    stored = stored_leaf_keys(red, groups)
    unaccounted = sorted(stored - plan.ledger.keys())
    counts = Counter(plan.ledger.values())
    lines = [
        f"leaf keys stored: {len(stored)}",
        *(f"  {d.value:9} {counts[d]}" for d in Disposition),
        f"  unaccounted {len(unaccounted)}",
        *(f"    {where(g, i, [k])}" for g, i, k in unaccounted),
        "",
        "rows to write:",
        *(f"  {table:21} {n}" for table, n in plan.row_counts().items()),
        "",
        f"stale ({len(plan.stale)}):",
        *(f"  {s}" for s in plan.stale),
        "",
        f"anomalies ({len(plan.anomalies)}):",
        *(f"  {a}" for a in plan.anomalies),
    ]
    return "\n".join(lines), not unaccounted


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("settings_json", type=Path, help="cogs/RSC/settings.json from a Red data folder")
    ap.add_argument("--apply", action="store_true", help="write to the database in DATABASE_URL, if it holds no data yet")
    ap.add_argument("--force", action="store_true", help="with --apply, write over a database that already holds data")
    ap.add_argument("--groups", help="comma-separated Red groups, such as Welcome,Thread (default: all)")
    args = ap.parse_args()
    groups = frozenset(args.groups.split(",")) if args.groups else None
    red = json.loads(args.settings_json.read_text())
    plan = parse(red, groups)
    text_report, complete = report(red, plan, groups)
    print(text_report)
    if not complete:
        print("\nSome stored keys are unaccounted for. Nothing was written.")
        return 1
    if args.apply:
        db = Database.create(DatabaseConfig(os.environ["DATABASE_URL"]))
        try:
            changed = await apply(db, plan, force=args.force)
        except DatabaseNotEmptyError as exc:
            print(f"\nThe database already holds rows in {', '.join(exc.tables)}. Nothing was written.")
            print("Pass --force to import over them. Settings the bot has changed since are reset to the export.")
            return 1
        finally:
            await db.close()
        print(f"\napplied. rows changed: {sum(changed.values())}")
        print("\n".join(f"  {table:21} {changed[table]}" for table in plan.row_counts()))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
