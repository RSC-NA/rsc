"""A settings document evolving under the expand-only rule, played across three commits against
one database row. V1 is the previous commit, V2 the one being deployed, V3 the cleanup release.
Each step checks that the previous commit still reads the right value.

The commits are class factories because the registry refuses two classes for one kind."""

from collections.abc import Mapping
from typing import Annotated, ClassVar

from pydantic import AliasChoices, Field
from sqlalchemy import text

from rsc.db import Store
from rsc.db.settings import Settings

G = 5


def v1() -> type[Settings]:
    Settings.registry.pop("demo", None)

    class V1(Settings):
        kind = "demo"
        user_cooldown: int = 20

    return V1


def v2() -> type[Settings]:
    """Rename user_cooldown -> cooldown_seconds, with a mirror, and add a new key."""
    Settings.registry.pop("demo", None)

    class V2(Settings):
        kind = "demo"
        mirrors: ClassVar[Mapping[str, str]] = {"cooldown_seconds": "user_cooldown"}
        cooldown_seconds: Annotated[int, Field(validation_alias=AliasChoices("cooldown_seconds", "user_cooldown"))] = 20
        burst: int = 3

    return V2


def v3() -> type[Settings]:
    Settings.registry.pop("demo", None)

    class V3(Settings):
        kind = "demo"
        cooldown_seconds: int = 20
        burst: int = 3

    return V3


async def _doc(store: Store) -> dict:
    async with store._db.begin() as tx:
        return (await tx.execute(text("SELECT doc FROM guild_settings WHERE guild_id = :g AND kind = 'demo'"), {"g": G})).scalar_one()


async def test_add_rename_remove(store: Store):
    try:
        V1 = v1()
        await store.settings.update(V1, G, lambda s: s.replace(user_cooldown=45))

        # Deploy V2. Old rows read through the alias, and writes go to both names.
        V2 = v2()
        store.settings._cache.clear()  # a deploy restarts the process, so the cache starts empty
        await store.settings.refresh()
        assert store.settings.get(V2, G).model_dump()["cooldown_seconds"] == 45  # the old key, read under the new name
        await store.settings.update(V2, G, lambda s: s.replace(cooldown_seconds=60))
        doc = await _doc(store)
        assert doc["cooldown_seconds"] == 60 and doc["user_cooldown"] == 60  # a rolled-back V1 would still read 60
        assert "burst" not in doc  # an added key is written only when somebody sets it, never backfilled

        # V1 (rollback) writes an unrelated change. The merge patch leaves V2's keys alone.
        V1 = v1()
        store.settings._cache.clear()
        await store.settings.update(V1, G, lambda s: s.replace(user_cooldown=61))
        doc = await _doc(store)
        assert doc["user_cooldown"] == 61 and doc["cooldown_seconds"] == 60

        # Deploy V3. The mirror and alias are gone, and the old key is inert data.
        V3 = v3()
        store.settings._cache.clear()
        await store.settings.update(V3, G, lambda s: s.replace(burst=9))
        assert (await _doc(store))["burst"] == 9
    finally:
        Settings.registry.pop("demo", None)
