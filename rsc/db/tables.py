"""Core table definitions. Private to `rsc.db` (tests/test_store_boundaries.py fails on an import from elsewhere).

Hand-written to mirror the baseline migration's SQL. `tests/test_migrations.py` runs
alembic's `compare_metadata` between a migrated database and this MetaData and
fails on any difference, so the two cannot drift.
"""

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData(
    naming_convention={
        "pk": "pk_%(table_name)s",
        "uq": "uq_%(table_name)s_%(column_0_N_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(referred_table_name)s",
        "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    }
)

TS = DateTime(timezone=True)

guild_settings = Table(
    "guild_settings",
    metadata,
    Column("guild_id", BigInteger, nullable=False),
    Column("kind", Text, nullable=False),
    Column("doc", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("version", BigInteger, nullable=False, server_default=text("1")),
    Column("updated_at", TS, nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("guild_id", "kind", name="pk_guild_settings"),
    CheckConstraint("jsonb_typeof(doc) = 'object'", name="doc_is_object"),
)

dm_runs = Table(
    "dm_runs",
    metadata,
    Column("guild_id", BigInteger, nullable=False),
    Column("kind", Text, nullable=False),
    Column("season", Integer, nullable=False),
    Column("run_no", Integer, nullable=False, server_default=text("1")),
    Column("run_at", TS, nullable=False),
    Column("executor_id", BigInteger),
    PrimaryKeyConstraint("guild_id", "kind", name="pk_dm_runs"),
    CheckConstraint("kind IN ('intent', 'activity_check')", name="kind"),
)

permfa_polls = Table(
    "permfa_polls",
    metadata,
    Column("poll_id", BigInteger, nullable=False),
    Column("guild_id", BigInteger, nullable=False),
    Column("tier_id", BigInteger, nullable=False),
    Column("tier_name", Text, nullable=False),
    Column("season", Integer),
    Column("created_at", TS, nullable=False),
    Column("expires_at", TS, nullable=False),
    Column("created_by", BigInteger, nullable=False),
    Column("closed_at", TS),
    Column("closed_by", BigInteger),
    Column("last_remind_at", TS),
    Column("dms_cleaned", Boolean, nullable=False, server_default=text("false")),
    PrimaryKeyConstraint("poll_id", name="pk_permfa_polls"),
    UniqueConstraint("guild_id", "tier_id", name="uq_permfa_polls_guild_tier"),
)

permfa_recipients = Table(
    "permfa_recipients",
    metadata,
    Column("poll_id", BigInteger, nullable=False),
    Column("user_id", BigInteger, nullable=False),
    Column("name", Text, nullable=False),
    Column("mmr", Integer),
    Column("delivery", Text, nullable=False, server_default=text("'queued'")),
    Column("response", Text),
    Column("responded_at", TS),
    PrimaryKeyConstraint("poll_id", "user_id", name="pk_permfa_recipients"),
    ForeignKeyConstraint(["poll_id"], ["permfa_polls.poll_id"], name="fk_permfa_recipients_poll", ondelete="CASCADE"),
    CheckConstraint("delivery IN ('queued', 'sent', 'failed', 'skipped')", name="delivery"),
    CheckConstraint("(response IS NULL) = (responded_at IS NULL)", name="answered"),
)

permfa_dm_messages = Table(
    "permfa_dm_messages",
    metadata,
    Column("poll_id", BigInteger, nullable=False),
    Column("user_id", BigInteger, nullable=False),
    Column("channel_id", BigInteger, nullable=False),
    Column("message_id", BigInteger, nullable=False),
    PrimaryKeyConstraint("poll_id", "user_id", "message_id", name="pk_permfa_dm_messages"),
    ForeignKeyConstraint(
        ["poll_id", "user_id"],
        ["permfa_recipients.poll_id", "permfa_recipients.user_id"],
        name="fk_permfa_dm_messages_recipient",
        ondelete="CASCADE",
    ),
)

fa_checkins = Table(
    "fa_checkins",
    metadata,
    Column("guild_id", BigInteger, nullable=False),
    Column("player_id", BigInteger, nullable=False),
    Column("tier", Text, nullable=False),
    Column("checked_in_at", TS, nullable=False),
    Column("visible", Boolean, nullable=False, server_default=text("true")),
    PrimaryKeyConstraint("guild_id", "player_id", name="pk_fa_checkins"),
)

substitutes = Table(
    "substitutes",
    metadata,
    Column("id", BigInteger, Identity(always=True), nullable=False),
    Column("guild_id", BigInteger, nullable=False),
    Column("subbed_at", TS, nullable=False),
    Column("franchise", Text, nullable=False),
    Column("gm_id", BigInteger, nullable=False),
    Column("player_in_id", BigInteger, nullable=False),
    Column("player_out_id", BigInteger, nullable=False),
    Column("team", Text, nullable=False),
    Column("tier", Text),
    PrimaryKeyConstraint("id", name="pk_substitutes"),
    UniqueConstraint("guild_id", "player_in_id", "player_out_id", "subbed_at", name="uq_substitutes_natural"),
    Index("ix_substitutes_guild_subbed_at", "guild_id", "subbed_at"),
)

devleague_role_users = Table(
    "devleague_role_users",
    metadata,
    Column("guild_id", BigInteger, nullable=False),
    Column("user_id", BigInteger, nullable=False),
    Column("recorded_at", TS, nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("guild_id", "user_id", name="pk_devleague_role_users"),
)

llm_usage = Table(
    "llm_usage",
    metadata,
    Column("guild_id", BigInteger, nullable=False),
    Column("user_id", BigInteger, nullable=False),
    Column("day", Date, nullable=False),
    Column("count", Integer, nullable=False, server_default=text("0")),
    Column("tokens", BigInteger, nullable=False, server_default=text("0")),
    PrimaryKeyConstraint("guild_id", "user_id", "day", name="pk_llm_usage"),
    CheckConstraint("count >= 0 AND tokens >= 0 AND user_id >= 0", name="nonneg"),
)

event_cursors = Table(
    "event_cursors",
    metadata,
    Column("guild_id", BigInteger, nullable=False),
    Column("confirmed_id", BigInteger, nullable=False, server_default=text("0")),
    Column("confirmed_created_at", TS),
    Column("seen_ids", ARRAY(BigInteger), nullable=False, server_default=text("'{}'")),
    Column("total_processed", BigInteger, nullable=False, server_default=text("0")),
    Column("rev", BigInteger, nullable=False, server_default=text("0")),
    PrimaryKeyConstraint("guild_id", name="pk_event_cursors"),
)

announced_trades = Table(
    "announced_trades",
    metadata,
    Column("guild_id", BigInteger, nullable=False),
    Column("transaction_id", BigInteger, nullable=False),
    Column("seq", BigInteger, Identity(always=True), nullable=False),
    PrimaryKeyConstraint("guild_id", "transaction_id", name="pk_announced_trades"),
    Index("ix_announced_trades_guild_seq", "guild_id", text("seq DESC")),
)

lobbies = Table(
    "lobbies",
    metadata,
    Column("guild_id", BigInteger, nullable=False),
    Column("kind", Text, nullable=False),
    Column("lobby_id", BigInteger, nullable=False),
    Column("channel_id", BigInteger, nullable=False),
    Column("message_id", BigInteger, nullable=False),
    Column("executor_id", BigInteger),
    Column("card", JSONB, nullable=False),
    Column("created_at", TS, nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("guild_id", "kind", "lobby_id", name="pk_lobbies"),
    CheckConstraint("kind IN ('combine', 'devleague')", name="kind"),
)

lobby_dms = Table(
    "lobby_dms",
    metadata,
    Column("guild_id", BigInteger, nullable=False),
    Column("kind", Text, nullable=False),
    Column("lobby_id", BigInteger, nullable=False),
    Column("channel_id", BigInteger, nullable=False),
    Column("message_id", BigInteger, nullable=False),
    Column("team", Text, nullable=False),
    PrimaryKeyConstraint("guild_id", "kind", "lobby_id", "message_id", name="pk_lobby_dms"),
    ForeignKeyConstraint(
        ["guild_id", "kind", "lobby_id"],
        ["lobbies.guild_id", "lobbies.kind", "lobbies.lobby_id"],
        name="fk_lobby_dms_lobby",
        ondelete="CASCADE",
    ),
    CheckConstraint("team IN ('Home', 'Away')", name="team"),
)
