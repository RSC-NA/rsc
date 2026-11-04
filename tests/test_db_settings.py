"""The settings documents and their cache: read-your-writes, foreign writers, and the rules that keep
the expand-only migration story true."""

import json
from datetime import date, datetime
from pathlib import Path

import pytest
from sqlalchemy import text

from rsc.db import GuildSettings, LLMSettings, Store, ThreadGroup, ThreadSettings
from rsc.db.settings import Settings

G = 100
GOLDEN = Path(__file__).parent / "golden" / "settings"


async def test_unconfigured_guild_reads_defaults_without_io(store: Store):
    s = store.settings.get(LLMSettings, 999)
    assert (s.active, s.user_cooldown, s.blacklist) == (False, 20, frozenset())


async def test_update_is_visible_to_the_caller_immediately(store: Store):
    await store.settings.update(LLMSettings, G, lambda s: s.replace(active=True))
    assert store.settings.get(LLMSettings, G).active is True


async def test_update_refuses_an_async_change(store: Store):
    async def change(s: LLMSettings) -> LLMSettings:
        return s.replace(active=True)

    with pytest.raises(TypeError, match="coroutine function"):
        await store.settings.update(LLMSettings, G, change)  # ty: ignore[invalid-argument-type]
    assert store.settings.get(LLMSettings, G).active is False


async def test_update_refuses_a_change_that_returns_an_awaitable(store: Store):
    async def later(s: LLMSettings) -> LLMSettings:
        return s.replace(active=True)

    def change(s: LLMSettings):
        return later(s)

    with pytest.raises(TypeError, match="returned an awaitable"):
        await store.settings.update(LLMSettings, G, change)
    await store.settings.refresh()
    assert store.settings.get(LLMSettings, G).active is False


async def test_a_script_write_reaches_the_bot_on_the_next_sweep(store: Store, second_store: Store):
    await store.settings.update(GuildSettings, G, lambda s: s.replace(time_zone="UTC"))
    await second_store.settings.refresh()
    await second_store.settings.update(GuildSettings, G, lambda s: s.replace(time_zone="America/Chicago"))
    assert store.settings.get(GuildSettings, G).time_zone.key == "UTC"
    await store.settings.refresh()
    assert store.settings.get(GuildSettings, G).time_zone.key == "America/Chicago"


async def test_bare_sql_update_bumps_the_version_and_is_noticed(store: Store):
    await store.settings.update(LLMSettings, G, lambda s: s.replace(active=False))
    async with store._db.begin() as tx:
        await tx.execute(text("UPDATE guild_settings SET doc = doc || '{\"active\": true}' WHERE guild_id = :g AND kind = 'llm'"), {"g": G})
    await store.settings.refresh()
    assert store.settings.get(LLMSettings, G).active is True


async def test_a_hand_edited_bad_document_keeps_the_last_good_value(store: Store):
    await store.settings.update(LLMSettings, G, lambda s: s.replace(user_cooldown=30))
    async with store._db.begin() as tx:
        await tx.execute(text("UPDATE guild_settings SET doc = '{\"user_cooldown\": -5}' WHERE guild_id = :g AND kind = 'llm'"), {"g": G})
    await store.settings.refresh()
    assert store.settings.get(LLMSettings, G).user_cooldown == 30


async def test_listener_fires_for_own_and_foreign_writes(store: Store, second_store: Store):
    seen: list[tuple[int, str | None]] = []

    async def on_change(guild_id: int, value: GuildSettings) -> None:
        seen.append((guild_id, value.api_url))

    store.settings.subscribe(GuildSettings, on_change)
    await store.settings.update(GuildSettings, G, lambda s: s.replace(api_url="https://one.example"))
    await second_store.settings.update(GuildSettings, G, lambda s: s.replace(api_url="https://two.example"))
    await store.settings.refresh()
    assert seen == [(G, "https://one.example"), (G, "https://two.example")]


async def test_a_failing_listener_does_not_break_the_write(store: Store):
    async def broken(guild_id: int, value: LLMSettings) -> None:
        raise RuntimeError("listener bug")

    store.settings.subscribe(LLMSettings, broken)
    await store.settings.update(LLMSettings, G, lambda s: s.replace(active=True))
    assert store.settings.get(LLMSettings, G).active is True


async def test_old_commit_write_preserves_keys_it_does_not_know(store: Store):
    # A newer commit wrote `future_key`. This commit's model ignores it on read, and its write is a
    # top-level merge, so the key survives.
    async with store._db.begin() as tx:
        await tx.execute(text("INSERT INTO guild_settings (guild_id, kind, doc) VALUES (:g, 'llm', '{\"future_key\": 1}')"), {"g": G})
    await store.settings.refresh()
    await store.settings.update(LLMSettings, G, lambda s: s.replace(active=True))
    async with store._db.begin() as tx:
        doc = (await tx.execute(text("SELECT doc FROM guild_settings WHERE guild_id = :g AND kind = 'llm'"), {"g": G})).scalar_one()
    assert doc == {"future_key": 1, "active": True}


async def test_documents_are_immutable_and_secrets_do_not_print(store: Store):
    await store.settings.update(ThreadSettings, G, lambda s: s.replace(groups={**s.groups, "mods": ThreadGroup(category=1, role=2)}))
    groups = store.settings.get(ThreadSettings, G).groups
    with pytest.raises(TypeError):
        groups["x"] = ThreadGroup(category=1, role=2)  # ty: ignore[invalid-assignment]
    await store.settings.update(GuildSettings, G, lambda s: s.replace(api_key="hunter2"))
    stored = store.settings.get(GuildSettings, G)
    assert "hunter2" not in repr(stored)
    assert stored.api_key is not None and stored.api_key.get_secret_value() == "hunter2"


def test_replace_rejects_an_unknown_field():
    with pytest.raises(TypeError, match="no field"):
        LLMSettings().replace(enabled=True)


@pytest.mark.parametrize("kind", sorted(Settings.registry))
def test_every_document_builds_from_nothing(kind: str):
    # A missing row, an old row and an empty doc all validate, so adding a field with a default is
    # always safe for the previous commit's rows and the next one's.
    assert Settings.registry[kind]().model_dump(mode="json") is not None


@pytest.mark.parametrize("kind", sorted(Settings.registry))
def test_documents_hold_no_timestamps(kind: str):
    for name, field in Settings.registry[kind].model_fields.items():
        assert field.annotation not in (datetime, date), f"{kind}.{name}: timestamps are state, not settings"


@pytest.mark.parametrize("kind", sorted(Settings.registry))
def test_golden_documents_still_read_back_unchanged(kind: str):
    # tests/golden/settings/<kind>.json is a document as a released commit wrote it. Renaming or
    # retyping a field without the alias and mirror of a rename release loses a key here.
    golden = json.loads((GOLDEN / f"{kind}.json").read_text())
    assert Settings.registry[kind].model_validate(golden).model_dump(mode="json") == golden
