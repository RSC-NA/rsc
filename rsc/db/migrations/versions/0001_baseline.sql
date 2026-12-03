-- Baseline DDL: settings documents plus relational state.
-- Alembic revision 0001 executes exactly this file, so the two cannot drift. rsc/db/tables.py
-- is checked against the migrated database by tests/test_migrations.py (alembic compare_metadata).
--
-- Conventions
--   * Every Discord snowflake is bigint. No foreign keys to a guilds table (the bot has none).
--   * Every instant is timestamptz. The data layer rejects naive datetimes before they get here.
--   * Expand-only: later revisions may add tables, add nullable or defaulted columns, and add
--     indexes. They never drop, rename or retype anything the previous commit reads.

-- ---------------------------------------------------------------------------
-- Settings: one document per (guild, feature)
-- ---------------------------------------------------------------------------

CREATE TABLE guild_settings (
    guild_id   bigint      NOT NULL,
    kind       text        NOT NULL,                 -- 'guild', 'llm', 'welcome', ... (registry in code)
    doc        jsonb       NOT NULL DEFAULT '{}'::jsonb,
    version    bigint      NOT NULL DEFAULT 1,       -- bumped by the trigger below, on every write by anyone
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT pk_guild_settings PRIMARY KEY (guild_id, kind),
    CONSTRAINT ck_guild_settings_doc_is_object CHECK (jsonb_typeof(doc) = 'object')
);

-- The version is the only thing other processes are compared on, so the database owns it.
-- A script that runs a bare UPDATE is still noticed by the bot's version sweep.
CREATE FUNCTION guild_settings_touch() RETURNS trigger
    LANGUAGE plpgsql AS $$
BEGIN
    NEW.version    := OLD.version + 1;
    NEW.updated_at := now();
    RETURN NEW;
END
$$;

CREATE TRIGGER trg_guild_settings_touch
    BEFORE UPDATE ON guild_settings
    FOR EACH ROW EXECUTE FUNCTION guild_settings_touch();

-- ---------------------------------------------------------------------------
-- Admin: the "claim the run" token for intent and activity-check DMs
-- One row per (guild, kind). run_no is the compare-and-set token.
-- ---------------------------------------------------------------------------

CREATE TABLE dm_runs (
    guild_id    bigint      NOT NULL,
    kind        text        NOT NULL,
    season      integer     NOT NULL,
    run_no      integer     NOT NULL DEFAULT 1,
    run_at      timestamptz NOT NULL,
    executor_id bigint,
    CONSTRAINT pk_dm_runs PRIMARY KEY (guild_id, kind),
    CONSTRAINT ck_dm_runs_kind CHECK (kind IN ('intent', 'activity_check'))
);

-- ---------------------------------------------------------------------------
-- PermFA conversion polls: one live poll per (guild, tier). poll_id is the
-- interaction snowflake that started it and keys every child row, so a callback
-- holding a replaced poll's id matches nothing by construction.
-- ---------------------------------------------------------------------------

CREATE TABLE permfa_polls (
    poll_id        bigint      NOT NULL,
    guild_id       bigint      NOT NULL,
    tier_id        bigint      NOT NULL,
    tier_name      text        NOT NULL,
    season         integer,
    created_at     timestamptz NOT NULL,
    expires_at     timestamptz NOT NULL,
    created_by     bigint      NOT NULL,
    closed_at      timestamptz,
    closed_by      bigint,
    last_remind_at timestamptz,
    dms_cleaned    boolean     NOT NULL DEFAULT false,
    CONSTRAINT pk_permfa_polls PRIMARY KEY (poll_id),
    CONSTRAINT uq_permfa_polls_guild_tier UNIQUE (guild_id, tier_id)
);

CREATE TABLE permfa_recipients (
    poll_id      bigint      NOT NULL,
    user_id      bigint      NOT NULL,
    name         text        NOT NULL,
    mmr          integer,
    delivery     text        NOT NULL DEFAULT 'queued',
    response     text,
    responded_at timestamptz,
    CONSTRAINT pk_permfa_recipients PRIMARY KEY (poll_id, user_id),
    CONSTRAINT fk_permfa_recipients_poll FOREIGN KEY (poll_id)
        REFERENCES permfa_polls (poll_id) ON DELETE CASCADE,
    CONSTRAINT ck_permfa_recipients_delivery CHECK (delivery IN ('queued', 'sent', 'failed', 'skipped')),
    CONSTRAINT ck_permfa_recipients_answered CHECK ((response IS NULL) = (responded_at IS NULL))
);

-- DM message references, held only until the close sweep has edited the message.
CREATE TABLE permfa_dm_messages (
    poll_id    bigint NOT NULL,
    user_id    bigint NOT NULL,
    channel_id bigint NOT NULL,
    message_id bigint NOT NULL,
    CONSTRAINT pk_permfa_dm_messages PRIMARY KEY (poll_id, user_id, message_id),
    CONSTRAINT fk_permfa_dm_messages_recipient FOREIGN KEY (poll_id, user_id)
        REFERENCES permfa_recipients (poll_id, user_id) ON DELETE CASCADE
);

-- ---------------------------------------------------------------------------
-- Free agent check-ins. The primary key is the H-17 fix: a player can hold one.
-- ---------------------------------------------------------------------------

CREATE TABLE fa_checkins (
    guild_id      bigint      NOT NULL,
    player_id     bigint      NOT NULL,
    tier          text        NOT NULL,
    checked_in_at timestamptz NOT NULL,
    visible       boolean     NOT NULL DEFAULT true,
    CONSTRAINT pk_fa_checkins PRIMARY KEY (guild_id, player_id)
);

-- ---------------------------------------------------------------------------
-- Substitutes. A surrogate key replaces whole-dict equality as the row identity.
-- The natural key makes the importer idempotent and rejects a double-submitted sub.
-- ---------------------------------------------------------------------------

CREATE TABLE substitutes (
    id            bigint GENERATED ALWAYS AS IDENTITY,
    guild_id      bigint      NOT NULL,
    subbed_at     timestamptz NOT NULL,
    franchise     text        NOT NULL,
    gm_id         bigint      NOT NULL,
    player_in_id  bigint      NOT NULL,
    player_out_id bigint      NOT NULL,
    team          text        NOT NULL,
    tier          text,                                  -- absent on records written before tier existed
    CONSTRAINT pk_substitutes PRIMARY KEY (id),
    CONSTRAINT uq_substitutes_natural UNIQUE (guild_id, player_in_id, player_out_id, subbed_at)
);
CREATE INDEX ix_substitutes_guild_subbed_at ON substitutes (guild_id, subbed_at);

-- ---------------------------------------------------------------------------
-- Dev League: users the bot has already decided on, so it never grants twice.
-- ---------------------------------------------------------------------------

CREATE TABLE devleague_role_users (
    guild_id    bigint      NOT NULL,
    user_id     bigint      NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT pk_devleague_role_users PRIMARY KEY (guild_id, user_id)
);

-- ---------------------------------------------------------------------------
-- LLM usage. One row per (guild, user, guild-local day). user_id 0 is the guild bucket.
-- A new day is a new row, so the read-compare-reset step disappears.
-- ---------------------------------------------------------------------------

CREATE TABLE llm_usage (
    guild_id bigint  NOT NULL,
    user_id  bigint  NOT NULL,
    day      date    NOT NULL,
    count    integer NOT NULL DEFAULT 0,
    tokens   bigint  NOT NULL DEFAULT 0,
    CONSTRAINT pk_llm_usage PRIMARY KEY (guild_id, user_id, day),
    CONSTRAINT ck_llm_usage_nonneg CHECK (count >= 0 AND tokens >= 0 AND user_id >= 0)
);

-- ---------------------------------------------------------------------------
-- League events poller. cursor + seen ids + counter move together in one row.
-- No row means "not bootstrapped".
-- ---------------------------------------------------------------------------

CREATE TABLE event_cursors (
    guild_id             bigint      NOT NULL,
    confirmed_id         bigint      NOT NULL DEFAULT 0,
    confirmed_created_at timestamptz,
    seen_ids             bigint[]    NOT NULL DEFAULT '{}',
    total_processed      bigint      NOT NULL DEFAULT 0,
    rev                  bigint      NOT NULL DEFAULT 0,   -- compare-and-set token
    CONSTRAINT pk_event_cursors PRIMARY KEY (guild_id)
);

-- ---------------------------------------------------------------------------
-- Announced trades: the dedup is a unique key, claimed with INSERT .. ON CONFLICT.
-- seq orders rows so the bounded prune keeps the newest.
-- ---------------------------------------------------------------------------

CREATE TABLE announced_trades (
    guild_id       bigint NOT NULL,
    transaction_id bigint NOT NULL,
    seq            bigint GENERATED ALWAYS AS IDENTITY,
    CONSTRAINT pk_announced_trades PRIMARY KEY (guild_id, transaction_id)
);
CREATE INDEX ix_announced_trades_guild_seq ON announced_trades (guild_id, seq DESC);

-- ---------------------------------------------------------------------------
-- Lobbies (Combines and Dev League share the tables, split by kind)
-- ---------------------------------------------------------------------------

CREATE TABLE lobbies (
    guild_id    bigint      NOT NULL,
    kind        text        NOT NULL,
    lobby_id    bigint      NOT NULL,
    channel_id  bigint      NOT NULL,
    message_id  bigint      NOT NULL,
    executor_id bigint,
    card        jsonb       NOT NULL,            -- the LobbyCard, opaque to SQL, validated on read
    created_at  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT pk_lobbies PRIMARY KEY (guild_id, kind, lobby_id),
    CONSTRAINT ck_lobbies_kind CHECK (kind IN ('combine', 'devleague'))
);

CREATE TABLE lobby_dms (
    guild_id   bigint NOT NULL,
    kind       text   NOT NULL,
    lobby_id   bigint NOT NULL,
    channel_id bigint NOT NULL,
    message_id bigint NOT NULL,
    team       text   NOT NULL,
    CONSTRAINT pk_lobby_dms PRIMARY KEY (guild_id, kind, lobby_id, message_id),
    CONSTRAINT fk_lobby_dms_lobby FOREIGN KEY (guild_id, kind, lobby_id)
        REFERENCES lobbies (guild_id, kind, lobby_id) ON DELETE CASCADE,
    CONSTRAINT ck_lobby_dms_team CHECK (team IN ('Home', 'Away'))
);
