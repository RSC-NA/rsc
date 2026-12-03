"""Every settings document. One class per feature, one row per (guild, class).

JSON keys are snake_case and permanent. They are not Red's PascalCase names. The
importer owns that mapping (`SETTINGS_MAP` in scripts/import_red_settings.py). Anything
the bot writes at runtime from many places, or that grows with users, is in
rsc/db/state/ instead.
"""

from collections.abc import Mapping
from typing import Annotated
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from rsc.db.settings.base import FrozenMap, IdList, Secret, Settings, Snowflake, StrSet, TimeZone


class GuildSettings(Settings):
    """Red's GUILD group. The league binding and the API credentials."""

    kind = "guild"

    api_key: Secret | None = None
    api_url: str | None = None
    league: int | None = None
    modmail_bot: Snowflake | None = None
    time_zone: TimeZone = ZoneInfo("UTC")


class AdminSettings(Settings):
    kind = "admin"

    activity_check_missing_role: Snowflake | None = None
    activity_check_msg_id: Snowflake | None = None
    agm_message: str | None = None
    dates: str | None = None
    gm_transfer_message: str | None = None
    intent_channel: Snowflake | None = None
    intent_missing_role: Snowflake | None = None
    intent_missing_msg: str | None = None
    retire_audit_enabled: bool = True


class BallchasingSettings(Settings):
    kind = "ballchasing"

    auth_token: Secret | None = None
    top_level_group: str | None = None
    log_channel: Snowflake | None = None
    manager_role: Snowflake | None = None
    report_category: Snowflake | None = None


class CombinesSettings(Settings):
    kind = "combines"

    active: bool = False
    api_url: str | None = None
    category: Snowflake | None = None


class DevLeagueSettings(Settings):
    kind = "devleague"

    active: bool = False
    category: Snowflake | None = None
    announce_channel: Snowflake | None = None


class EventSettings(Settings):
    """Poller configuration. The cursor, seen ids and counter are state (event_cursors)."""

    kind = "events"

    enabled: bool = False
    channel: Snowflake | None = None
    interval: Annotated[int, Field(ge=5)] = 60
    category_filter: StrSet = frozenset()
    action_filter: StrSet = frozenset()
    severity_filter: StrSet = frozenset()
    include_private: bool = False
    include_global: bool = True


class LLMSettings(Settings):
    kind = "llm"

    active: bool = False
    blacklist: IdList = ()
    openai_key: Secret | None = None
    openai_org: str | None = None
    user_cooldown: Annotated[int, Field(ge=0)] = 20
    user_daily_cap: Annotated[int, Field(ge=0)] = 15
    guild_daily_cap: Annotated[int, Field(ge=0)] = 400
    public_ask: bool = True


class ThreadGroup(BaseModel):
    model_config = ConfigDict(frozen=True)

    category: Snowflake
    role: Snowflake


class ThreadSettings(Settings):
    """`groups` is read on every autocomplete keystroke, which is why this is a cached
    document and not a table: the read never leaves memory."""

    kind = "thread"

    primary_category: Snowflake | None = None
    management_role: Snowflake | None = None
    groups: Annotated[Mapping[str, ThreadGroup], *FrozenMap] = Field(default_factory=dict)


class NumbersSettings(Settings):
    kind = "numbers"

    role: Snowflake | None = None


class TransactionSettings(Settings):
    """Substitutes and the announced-trades dedup are state, not part of this document."""

    kind = "transactions"

    channel: Snowflake | None = None
    dms: bool = False
    log_channel: Snowflake | None = None
    notifications: bool = False
    gm_notifications: bool = False
    role: Snowflake | None = None
    cut_message: str | None = None
    contract_expiration_message: str | None = None
    # What the bot does when the API reports a trade made in the web UI (a `PTR` league event).
    # Role updates have their own switch because they edit real members on an external system's say-so.
    trade_announcements: bool = True
    trade_role_updates: bool = True


class WelcomeSettings(Settings):
    kind = "welcome"

    channel: Snowflake | None = None
    message: str | None = None
    roles: IdList = ()
    # On by default: the join listener ignored it until it was wired up, so every server that
    # never ran `/welcome toggle` has been posting the message all along.
    status: bool = True
