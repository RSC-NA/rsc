"""The Red settings importer, on a synthetic Red file that covers every group."""

import copy
import json
import sys
from datetime import UTC, date, datetime
from typing import Any

import pytest
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.engine import URL

from rsc.db import DatabaseConfig, GuildSettings, LLMSettings, Store, ThreadSettings, TransactionSettings, WelcomeSettings
from rsc.db.engine import Database
from rsc.db.state.dm_runs import DmRunKind
from rsc.db.state.llm_usage import GUILD_BUCKET
from rsc.db.state.lobbies import LobbyKind
from rsc.db.state.permfa import PollResponse
from scripts import import_red_settings as importer

G = "1001"
G2 = "1002"
SECRETS = ("synthetic-api-key", "synthetic-openai-key", "synthetic-bc-token", "synthetic-lobby-pass")

RED = {
    importer.IDENT: {
        "GUILD": {
            G: {
                "ApiKey": SECRETS[0],
                "ApiUrl": "https://api.example.test",
                "League": 3,
                "TimeZone": "America/Chicago",
                "RapidApi": "stale",
            },
            G2: {"TimeZone": "UTC", "ModmailBot": 0},
        },
        "Admin": {
            G: {
                "IntentDmLastSeason": 25,
                "IntentDmLastRun": 1762000000,
                "IntentDmLastExecutor": 9,
                "ActivityCheckDmLastSeason": 25,
                "ActivityCheckDmLastRun": None,
                "ActivityCheckDmLastExecutor": None,
                "ActivityCheckMsgId": None,
                "RetireAuditEnabled": False,
            }
        },
        "Ballchasing": {G: {"AuthToken": SECRETS[2], "LogChannel": 31}},
        "Combines": {G: {"Active": True, "CombinesApi": "https://combines.example.test", "LobbyMessages": {}}},
        "DevLeague": {
            G: {
                "DevLeagueRoleUsers": None,
                "LobbyMessages": {
                    "42": {
                        "card": {"lobby_id": 42, "kind": "devleague", "lobby_pass": SECRETS[3]},
                        "channel_id": 1,
                        "message_id": 2,
                        "dms": [[3, 4, "Home"], [5, 6, "Away"]],
                        "executor_id": None,
                    },
                    "abc": {"card": {}, "channel_id": 1, "message_id": 2},
                },
            },
            G2: {"DevLeagueRoleUsers": [21, 22, 22]},
        },
        "Events": {
            G: {"ConfirmedId": 100, "ConfirmedCreatedAt": "2026-11-03T10:00:00-06:00", "SeenIds": [101, 103], "TotalProcessed": 5},
            G2: {"ConfirmedId": 0, "ConfirmedCreatedAt": None, "SeenIds": [], "EventsEnabled": True},
        },
        "FreeAgents": {
            G: {
                "CheckIns": [
                    {"date": "2026-11-03 09:00:05-06:00", "player": 7, "tier": "A", "visible": True},
                    {"date": "2026-11-03 09:00:00-06:00", "player": 7, "tier": "A", "visible": True},
                    {"date": "2026-11-03 09:01:00-06:00", "player": 8, "tier": "B", "visible": False},
                ]
            }
        },
        "LLM": {
            G: {"LLMActive": True, "LLMBlacklist": None, "OpenAIKey": SECRETS[1], "SimilarityCount": 3, "LLMGuildDailyCap": 400},
            G2: {"LLMBlacklist": [33, 31, 32]},
        },
        "LLMUsage": {
            G: {
                "0": {"day": "2026-11-03", "count": 4, "tokens": 900},
                "55": {"day": "2026-11-03", "count": 2, "tokens": 400},
                "56": {"day": None, "count": 0, "tokens": 0},
            }
        },
        "Thread": {G: {"Groups": {"mods": {"category": 5, "role": 6}}, "PrimaryCategory": 4}},
        "Numbers": {G: {"NumbersRole": 11}},
        "Transactions": {
            G: {
                "TransDMs": True,
                "AnnouncedTrades": [11, 12, 13],
                "Substitutes": [
                    {"date": "2026-11-03 10:00:00-06:00", "franchise": "F", "gm": 1, "player_in": 2, "player_out": 3, "team": "T"}
                ],
            },
            "devguild": {"TransDMs": True},
        },
        "Welcome": {G: {"WelcomeRoles": [12, 13], "WelcomeMsg": "Hi {member.mention}"}},
        "PermFAPoll": {
            G: {
                "77": {
                    "PollId": 5001,
                    "TierId": 77,
                    "TierName": "Elite",
                    "Season": 25,
                    "CreatedAt": 1762000000,
                    "ExpiresAt": 1762172800,
                    "CreatedBy": 1,
                    "ClosedAt": None,
                    "ClosedBy": None,
                    "LastRemindAt": None,
                    "DmsCleaned": False,
                    "Recipients": {
                        "10": {
                            "name": "a",
                            "mmr": 1500,
                            "delivery": "sent",
                            "messages": [[1, 2]],
                            "response": "yes",
                            "responded_at": 1762000100,
                        },
                        "11": {"name": "b", "mmr": None, "delivery": "sent", "messages": [], "response": "no", "responded_at": None},
                    },
                },
                "78": {"PollId": None, "TierId": None, "DmsCleaned": False},
            }
        },
        "GLOBAL": {"ApiKey": "stale-global", "ApiUrl": "https://old.example.test"},
    }
}


def test_every_stored_key_is_accounted_for_once():
    plan = importer.parse(RED)
    assert set(plan.ledger) == importer.stored_leaf_keys(RED)
    _, complete = importer.report(RED, plan)
    assert complete


def test_stale_keys_and_identifiers_are_listed():
    plan = importer.parse(RED)
    stale = {leaf for leaf, d in plan.ledger.items() if d is importer.Disposition.STALE}
    assert stale == {
        ("Ballchasing", (G,), "AuthToken"),
        ("GUILD", (G,), "RapidApi"),
        ("LLM", (G,), "SimilarityCount"),
        ("Transactions", ("devguild",), "TransDMs"),
        ("GLOBAL", (), "ApiKey"),
        ("GLOBAL", (), "ApiUrl"),
    }


def test_anomalies_name_what_was_dropped_or_repaired():
    plan = importer.parse(RED)
    anomalous = {leaf for leaf, d in plan.ledger.items() if d is importer.Disposition.ANOMALY}
    assert anomalous == {
        ("GUILD", (G2,), "ModmailBot"),
        ("Admin", (G,), "ActivityCheckDmLastSeason"),
        ("Admin", (G,), "ActivityCheckDmLastRun"),
        ("Admin", (G,), "ActivityCheckDmLastExecutor"),
        ("DevLeague", (G,), "LobbyMessages"),
        ("DevLeague", (G2,), "DevLeagueRoleUsers"),
        ("FreeAgents", (G,), "CheckIns"),
        ("PermFAPoll", (G, "77"), "Recipients"),
        ("PermFAPoll", (G, "78"), "PollId"),
        ("PermFAPoll", (G, "78"), "TierId"),
        ("PermFAPoll", (G, "78"), "DmsCleaned"),
    }
    notes = "\n".join(plan.anomalies)
    assert "player 7 is checked in twice" in notes
    assert "recipient 11 answered with no time" in notes
    assert "lobby 'abc' is not a numeric id" in notes


def test_the_report_never_prints_a_stored_value():
    plan = importer.parse(RED)
    output, _ = importer.report(RED, plan)
    for value in (*SECRETS, "stale-global", "https://api.example.test", "Hi {member.mention}"):
        assert value not in output


def test_groups_limits_the_plan():
    plan = importer.parse(RED, frozenset({"Welcome", "Thread"}))
    assert {group for group, _, _ in plan.ledger} == {"Welcome", "Thread"}
    assert {kind for _, kind in plan.settings} == {"welcome", "thread"}
    assert plan.row_counts()["llm_usage"] == 0


async def _snapshot(db: Database) -> dict[str, list[tuple[str, ...]]]:
    tables = {
        "guild_settings": "guild_id, kind, doc, version",
        "dm_runs": "guild_id, kind, season, run_at, executor_id, run_no",
        "permfa_polls": "poll_id, guild_id, tier_id, tier_name, created_at, expires_at, closed_at",
        "permfa_recipients": "poll_id, user_id, name, mmr, delivery, response, responded_at",
        "permfa_dm_messages": "poll_id, user_id, channel_id, message_id",
        "fa_checkins": "guild_id, player_id, tier, checked_in_at, visible",
        "substitutes": "id, guild_id, subbed_at, player_in_id, tier",
        "devleague_role_users": "guild_id, user_id",
        "llm_usage": "guild_id, user_id, day, count, tokens",
        "event_cursors": "guild_id, confirmed_id, confirmed_created_at, seen_ids, total_processed, rev",
        "announced_trades": "guild_id, transaction_id, seq",
        "lobbies": "guild_id, kind, lobby_id, card",
        "lobby_dms": "guild_id, kind, lobby_id, channel_id, message_id, team",
    }
    out = {}
    async with db.begin() as tx:
        for table, columns in tables.items():
            rows = (await tx.execute(text(f"SELECT {columns} FROM {table}"))).all()  # noqa: S608
            out[table] = sorted(tuple(str(v) for v in row) for row in rows)
    return out


async def test_apply_writes_every_group_and_a_second_run_changes_nothing(migrated_url: URL):
    url = migrated_url.render_as_string(hide_password=False)
    plan = importer.parse(RED)
    db = Database.create(DatabaseConfig(url))
    try:
        first = await importer.apply(db, plan)
        assert dict(first) == {table: n for table, n in plan.row_counts().items() if n}
        before = await _snapshot(db)
        assert sum((await importer.apply(db, importer.parse(copy.deepcopy(RED)), force=True)).values()) == 0
        assert await _snapshot(db) == before
    finally:
        await db.close()


def _edited() -> dict[str, Any]:
    """RED with one guild's time zone changed, so an import over RED's rows has something to write."""
    return json.loads(json.dumps(RED).replace("America/Chicago", "Europe/London"))


async def test_apply_refuses_a_database_that_holds_rows_and_force_imports_over_them(migrated_url: URL):
    db = Database.create(DatabaseConfig(migrated_url.render_as_string(hide_password=False)))
    try:
        await importer.apply(db, importer.parse(RED))
        before = await _snapshot(db)
        with pytest.raises(importer.DatabaseNotEmptyError) as refused:
            await importer.apply(db, importer.parse(_edited()))
        assert "guild_settings" in refused.value.tables
        assert await _snapshot(db) == before

        forced = await importer.apply(db, importer.parse(_edited()), force=True)
        assert {table: n for table, n in forced.items() if n} == {"guild_settings": 1}
    finally:
        await db.close()


async def test_apply_refuses_when_only_a_table_outside_the_plan_holds_rows(store: Store, migrated_url: URL):
    await store.llm_usage.reserve(int(G), 55, date(2026, 11, 3), guild_cap=None, user_cap=None)
    db = Database.create(DatabaseConfig(migrated_url.render_as_string(hide_password=False)))
    try:
        with pytest.raises(importer.DatabaseNotEmptyError) as refused:
            await importer.apply(db, importer.parse(RED, frozenset({"Welcome"})))
        assert refused.value.tables == ["llm_usage"]
        assert (await _snapshot(db))["guild_settings"] == []
    finally:
        await db.close()


async def _run_cli(monkeypatch, capsys, tmp_path, url: URL, red: dict[str, Any], *flags: str) -> tuple[int, str]:
    export = tmp_path / "settings.json"
    export.write_text(json.dumps(red))
    monkeypatch.setenv("DATABASE_URL", url.render_as_string(hide_password=False))
    monkeypatch.setattr(sys, "argv", ["import_red_settings.py", str(export), *flags])
    code = await importer.main()
    return code, capsys.readouterr().out


async def test_a_second_apply_exits_nonzero_writes_nothing_and_names_force(migrated_url: URL, monkeypatch, capsys, tmp_path):
    assert (await _run_cli(monkeypatch, capsys, tmp_path, migrated_url, RED, "--apply"))[0] == 0
    db = Database.create(DatabaseConfig(migrated_url.render_as_string(hide_password=False)))
    try:
        before = await _snapshot(db)
        code, output = await _run_cli(monkeypatch, capsys, tmp_path, migrated_url, _edited(), "--apply")
        assert code != 0
        assert "--force" in output
        assert await _snapshot(db) == before

        dry_code, dry_output = await _run_cli(monkeypatch, capsys, tmp_path, migrated_url, _edited())
        assert dry_code == 0 and "--force" not in dry_output
        assert await _snapshot(db) == before

        forced_code, forced_output = await _run_cli(monkeypatch, capsys, tmp_path, migrated_url, _edited(), "--apply", "--force")
        assert forced_code == 0 and "rows changed: 1" in forced_output
        assert await _snapshot(db) != before
    finally:
        await db.close()


async def test_the_bot_reads_what_was_imported(migrated_url: URL):
    url = migrated_url.render_as_string(hide_password=False)
    db = Database.create(DatabaseConfig(url))
    try:
        await importer.apply(db, importer.parse(RED))
    finally:
        await db.close()
    store = await Store.open(DatabaseConfig(url), sweep_interval=None)
    try:
        g = int(G)
        guild = store.settings.get(GuildSettings, g)
        assert guild.time_zone.key == "America/Chicago" and guild.api_key is not None
        assert guild.api_key.get_secret_value() == SECRETS[0]
        assert store.settings.get(GuildSettings, int(G2)).modmail_bot is None
        llm = store.settings.get(LLMSettings, g)
        assert (llm.active, llm.blacklist, llm.guild_daily_cap, llm.user_cooldown) == (True, (), 400, 20)
        assert store.settings.get(LLMSettings, int(G2)).blacklist == (33, 31, 32)
        assert store.settings.get(ThreadSettings, g).groups["mods"].role == 6
        assert store.settings.get(TransactionSettings, g).dms is True
        assert store.settings.get(WelcomeSettings, g).roles == (12, 13)

        checkins = await store.checkins.in_guild(g)
        assert [(c.player, c.date) for c in checkins] == [
            (7, datetime(2026, 11, 3, 15, 0, tzinfo=UTC)),
            (8, datetime(2026, 11, 3, 15, 1, tzinfo=UTC)),
        ]
        assert checkins[1].visible is False
        assert [s.player_in for s in await store.substitutes.in_guild(g)] == [2]
        assert await store.trades.contains(g, 13)
        assert await store.devleague_roles.snapshot(g) == frozenset()
        assert await store.devleague_roles.snapshot(int(G2)) == frozenset({21, 22})
        assert (await store.llm_usage.today(g, GUILD_BUCKET, date(2026, 11, 3))).count == 4
        assert (await store.llm_usage.today(g, 55, date(2026, 11, 3))).tokens == 400
        cursor = await store.event_cursors.get(g)
        assert cursor is not None and cursor.seen_ids == frozenset({101, 103}) and cursor.total_processed == 5
        assert await store.event_cursors.get(int(G2)) is None

        intent = await store.dm_runs.last(g, DmRunKind.INTENT)
        assert intent is not None and (intent.season, intent.executor_id) == (25, 9)

        poll = await store.permfa_polls.get(g, 77)
        assert poll is not None and poll.created_at == datetime.fromtimestamp(1762000000, UTC)
        assert poll.recipients[10].response is PollResponse.YES and poll.recipients[10].messages[0].message_id == 2
        assert poll.recipients[11].responded_at == poll.created_at

        class Card(BaseModel):
            lobby_id: int
            lobby_pass: str

        lobby = await store.lobby_book(LobbyKind.DEV_LEAGUE, Card).get(g, 42)
        assert lobby is not None and lobby.card.lobby_pass == SECRETS[3] and len(lobby.dms) == 2
    finally:
        await store.close()
