"""The settings-document base class and the value types its fields are built from.

A document is one validated, frozen pydantic model per (guild, feature). It is stored
as a JSONB object and cached whole in memory. Rules every document follows, enforced
by tests/test_settings_compat.py so they are structure and not folklore:

  1. Every field has a default, so `Model()` is always valid. A missing row, a missing
     key, and a key an older commit never wrote all read as the default.
  2. Fields are immutable (tuple, frozenset, read-only mapping). The cached instance is
     shared by every reader, so nothing a caller does can change it.
  3. No datetimes. Anything with a timestamp is state, not configuration.
  4. Keys are never renamed in place. tests/test_db_settings_evolution.py plays a rename
     across three releases.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Any, ClassVar, Self
from zoneinfo import ZoneInfo

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    PlainValidator,
    SecretStr,
    WrapSerializer,
)

# A Discord id. A plain int alias, on purpose: discord.py hands out `int`, and a NewType
# would force a wrapper call at every one of the ~150 ported call sites.
Snowflake = Annotated[int, Field(gt=0)]


def _none_is_empty(value: object) -> object:
    """Red stored `null` for some list keys (LLMBlacklist). Both mean "none"."""
    return () if value is None else value


IdSet = Annotated[
    frozenset[Snowflake],
    BeforeValidator(_none_is_empty),
    PlainSerializer(sorted, return_type=list[int]),
]
"""A set of ids stored as a sorted JSON array, so a rewrite with no change is byte-identical."""

IdList = Annotated[tuple[Snowflake, ...], BeforeValidator(_none_is_empty)]
"""An ordered list of ids (WelcomeRoles keeps the order staff set)."""

StrSet = Annotated[
    frozenset[str],
    BeforeValidator(_none_is_empty),
    PlainSerializer(sorted, return_type=list[str]),
]


def _freeze_map(value: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType(dict(value))


FrozenMap = (AfterValidator(_freeze_map), WrapSerializer(lambda value, serialize: serialize(dict(value))))
"""Read-only view on the way in, plain dict on the way out: `Annotated[Mapping[str, X], *FrozenMap]`."""


def _as_zone(value: object) -> ZoneInfo:
    if isinstance(value, ZoneInfo):
        return value
    if isinstance(value, str):
        return ZoneInfo(value)
    raise TypeError(f"expected an IANA zone name, got {type(value).__name__}")


TimeZone = Annotated[ZoneInfo, PlainValidator(_as_zone), PlainSerializer(lambda z: z.key, return_type=str)]
"""Stored as an IANA name, held as a ZoneInfo. A bad name fails when the document loads,
not at the 15 call sites that used to build a ZoneInfo from a raw string."""


def _reveal(value: SecretStr) -> str:
    return value.get_secret_value()


Secret = Annotated[SecretStr, PlainSerializer(_reveal, return_type=str)]
"""A credential. `repr()` and f-strings show `**********`, so a logged document leaks
nothing. It still serializes to plain text in the database, exactly as Red stored it."""


class Settings(BaseModel):
    """Base for every document. A subclass sets `kind`, the value of the `kind` column."""

    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=True)

    kind: ClassVar[str]
    mirrors: ClassVar[Mapping[str, str]] = {}
    """During a rename's transition release: `{new_key: old_key}`. `update` writes both, so
    the previous commit (which still reads `old_key`) stays correct if we roll back."""
    registry: ClassVar[dict[str, type["Settings"]]] = {}

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: object) -> None:
        super().__pydantic_init_subclass__(**kwargs)
        kind = cls.__dict__.get("kind")
        if kind is None:
            return
        if kind in Settings.registry:
            raise TypeError(f"settings kind {kind!r} is registered twice")
        Settings.registry[kind] = cls

    def replace(self, **changes: object) -> Self:
        """A validated copy with some fields changed. The only way to build a new value.

        Unknown names raise, so a typo cannot silently become a no-op write.
        """
        unknown = changes.keys() - type(self).model_fields.keys()
        if unknown:
            raise TypeError(f"{type(self).__name__} has no field(s) {sorted(unknown)}")
        return type(self).model_validate({**self.model_dump(), **changes})
