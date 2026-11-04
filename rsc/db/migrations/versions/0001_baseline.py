"""Baseline: every settings and state table.

The DDL is the sibling .sql file, so the migration and the reviewed schema are the same
bytes. asyncpg takes one statement per execute, so the file is split at top-level
semicolons (a `$$ .. $$` function body is kept whole).

Revision ID: 0001
"""

from pathlib import Path

from alembic import op

revision = "0001"
down_revision = None


def _statements(sql: str) -> list[str]:
    out: list[str] = []
    current: list[str] = []
    in_body = False
    for line in sql.splitlines():
        if line.lstrip().startswith("--"):
            continue
        current.append(line)
        if line.count("$$") % 2 == 1:
            in_body = not in_body
        if not in_body and line.rstrip().endswith(";"):
            out.append("\n".join(current))
            current = []
    return out


def upgrade() -> None:
    for statement in _statements(Path(__file__).with_suffix(".sql").read_text()):
        op.execute(statement)


def downgrade() -> None:
    # Baseline only. Later revisions are expand-only and have no destructive downgrade.
    op.execute(
        "DROP TABLE lobby_dms, lobbies, announced_trades, event_cursors, llm_usage, devleague_role_users, "
        "substitutes, fa_checkins, permfa_dm_messages, permfa_recipients, permfa_polls, dm_runs, guild_settings CASCADE"
    )
    op.execute("DROP FUNCTION guild_settings_touch()")
