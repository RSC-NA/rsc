"""Migrations apply, reverse, match the table definitions, and only expand.

Expand-only means the previous commit keeps running against the new schema. `/dev update`
migrates while the old process still serves, and rolls the code back on a failed boot. It never
runs a downgrade, so the rollback is safe only if the old code can still do two things on the
migrated database: read every object it read before, and make every write it made before.
The lint below refuses what would break either one.
"""

import ast
import re
from pathlib import Path

import asyncpg
import pytest
from sqlalchemy.engine import URL

from .postgres import REPO, alembic, run_sync

VERSIONS = REPO / "rsc" / "db" / "migrations" / "versions"
BASELINE = "0001_baseline"

# Operations that break the previous commit. A revision may use one only when it names, in a
# module constant, what stopped reading the object and in which release:
#   CONTRACT = "column fa_checkins.visible unused since 1a2b3c4"
CONTRACTING_OPS = {"drop_column", "drop_table", "drop_constraint", "drop_index", "rename_table"}
CONTRACTING_SQL = re.compile(
    r"\bDROP\s+(TABLE|COLUMN|CONSTRAINT|INDEX|VIEW|MATERIALIZED\s+VIEW|FUNCTION|TRIGGER|TYPE|SEQUENCE|SCHEMA|DOMAIN|EXTENSION)\b"
    r"|\bRENAME\b|\bTRUNCATE\b",
    re.IGNORECASE,
)
# Operations that can make a write from the previous commit fail on a table it already writes to.
# The same declaration allows them. A table the revision creates itself has no earlier writer.
TIGHTENING_OPS = {
    "create_unique_constraint",
    "create_check_constraint",
    "create_foreign_key",
    "create_exclude_constraint",
    "create_primary_key",
}
TIGHTENING_SQL = re.compile(r"\bADD\s+CONSTRAINT\b|\bCREATE\s+UNIQUE\s+INDEX\b|\bSET\s+NOT\s+NULL\b|\bDROP\s+DEFAULT\b", re.IGNORECASE)
RETYPE_SQL = re.compile(r"\bALTER\s+COLUMN\s+\S+\s+(SET\s+DATA\s+)?TYPE\b", re.IGNORECASE)
ADD_COLUMN_SQL = re.compile(r"\bADD\s+COLUMN\b[^,;]*", re.IGNORECASE)
NOT_NULL_SQL = re.compile(r"\bNOT\s+NULL\b", re.IGNORECASE)
DEFAULT_SQL = re.compile(r"\bDEFAULT\b", re.IGNORECASE)


def _kw(call: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _is_false(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is False


def _is_true(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _is_none(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _table(call: ast.Call) -> object:
    """The table an `op.create_*` call names. It is the second argument of every one of them."""
    node = call.args[1] if len(call.args) > 1 else _kw(call, "table_name") or _kw(call, "source_table")
    return node.value if isinstance(node, ast.Constant) else None


def expand_only_problems(source: str) -> list[str]:
    """Why a revision's `upgrade()` would break the commit before it. Empty when it only expands."""
    tree = ast.parse(source)
    upgrade = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "upgrade")
    has_contract = any(
        isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "CONTRACT" for t in n.targets) for n in tree.body
    )
    created = {
        n.args[0].value
        for n in ast.walk(upgrade)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "create_table"
        and n.args
        and isinstance(n.args[0], ast.Constant)
    }
    problems = []
    for node in ast.walk(upgrade):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            sql = node.value
            if CONTRACTING_SQL.search(sql) and not has_contract:
                problems.append("SQL drops or renames without CONTRACT")
            if TIGHTENING_SQL.search(sql) and not has_contract:
                problems.append("SQL adds a constraint or drops a default without CONTRACT")
            if RETYPE_SQL.search(sql):
                problems.append("SQL changes a column type")
            problems += [
                "SQL adds a NOT NULL column without a default"
                for clause in ADD_COLUMN_SQL.findall(sql)
                if NOT_NULL_SQL.search(clause) and not DEFAULT_SQL.search(clause)
            ]
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        op = node.func.attr
        if op in CONTRACTING_OPS and not has_contract:
            problems.append(f"{op} without CONTRACT")
        tightens = op in TIGHTENING_OPS or (op == "create_index" and _is_true(_kw(node, "unique")))
        if tightens and _table(node) not in created and not has_contract:
            problems.append(f"{op} on an existing table without CONTRACT")
        if op == "alter_column" and _is_none(_kw(node, "server_default")) and not has_contract:
            problems.append("alter_column drops a default without CONTRACT")
        if op == "alter_column":
            if _kw(node, "type_") is not None or _kw(node, "new_column_name") is not None:
                problems.append("alter_column changes a type or a name")
            if _is_false(_kw(node, "nullable")):
                problems.append("alter_column sets NOT NULL")
        column = node.args[1] if op == "add_column" and len(node.args) > 1 else None
        if isinstance(column, ast.Call) and _is_false(_kw(column, "nullable")) and _kw(column, "server_default") is None:
            problems.append("NOT NULL add_column without server_default")
    return problems


def test_every_revision_after_the_baseline_only_expands():
    for path in sorted(VERSIONS.glob("*.py")):
        if path.stem != BASELINE:
            assert expand_only_problems(path.read_text()) == [], path.name


def test_the_lint_rejects_a_contracting_revision(tmp_path: Path):
    planted = tmp_path / "0002_bad.py"
    planted.write_text(
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    op.drop_column('fa_checkins', 'visible')\n"
        "    op.rename_table('lobbies', 'rooms')\n"
        "    op.alter_column('substitutes', 'team', type_=sa.Integer())\n"
        "    op.alter_column('substitutes', 'tier', new_column_name='tier_name')\n"
        "    op.add_column('dm_runs', sa.Column('note', sa.Text(), nullable=False))\n"
        "    op.execute('DROP TABLE lobby_dms')\n"
        "    op.execute('ALTER TABLE llm_usage ALTER COLUMN tokens TYPE integer')\n"
        "    op.execute('ALTER TABLE dm_runs ADD COLUMN note text NOT NULL')\n"
    )
    assert expand_only_problems(planted.read_text()) == [
        "drop_column without CONTRACT",
        "rename_table without CONTRACT",
        "alter_column changes a type or a name",
        "alter_column changes a type or a name",
        "NOT NULL add_column without server_default",
        "SQL drops or renames without CONTRACT",
        "SQL changes a column type",
        "SQL adds a NOT NULL column without a default",
    ]


def test_the_lint_accepts_an_expanding_or_declared_contract_revision(tmp_path: Path):
    planted = tmp_path / "0002_good.py"
    planted.write_text(
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "CONTRACT = 'column fa_checkins.visible unused since 1a2b3c4'\n"
        "def upgrade():\n"
        "    op.add_column('dm_runs', sa.Column('note', sa.Text()))\n"
        "    op.add_column('dm_runs', sa.Column('runs', sa.Integer(), nullable=False, server_default='0'))\n"
        "    op.create_index('ix_dm_runs_run_at', 'dm_runs', ['run_at'])\n"
        "    op.execute('ALTER TABLE dm_runs ADD COLUMN flag boolean NOT NULL DEFAULT false')\n"
        "    op.drop_column('fa_checkins', 'visible')\n"
    )
    assert expand_only_problems(planted.read_text()) == []


@pytest.mark.parametrize(
    ("statement", "problem"),
    [
        (
            "op.create_unique_constraint('uq_subs_team', 'substitutes', ['team'])",
            "create_unique_constraint on an existing table without CONTRACT",
        ),
        ("op.create_check_constraint('ck_runs', 'dm_runs', 'runs >= 0')", "create_check_constraint on an existing table without CONTRACT"),
        (
            "op.create_foreign_key('fk_poll', 'lobby_dms', 'lobbies', ['lobby'], ['id'])",
            "create_foreign_key on an existing table without CONTRACT",
        ),
        ("op.create_index('ix_subs_team', 'substitutes', ['team'], unique=True)", "create_index on an existing table without CONTRACT"),
        ("op.alter_column('dm_runs', 'runs', server_default=None)", "alter_column drops a default without CONTRACT"),
        (
            "op.execute('ALTER TABLE dm_runs ADD CONSTRAINT ck_runs CHECK (runs >= 0)')",
            "SQL adds a constraint or drops a default without CONTRACT",
        ),
        (
            "op.execute('CREATE UNIQUE INDEX ix_subs_team ON substitutes (team)')",
            "SQL adds a constraint or drops a default without CONTRACT",
        ),
        ("op.execute('ALTER TABLE dm_runs ALTER COLUMN note SET NOT NULL')", "SQL adds a constraint or drops a default without CONTRACT"),
        ("op.execute('ALTER TABLE dm_runs ALTER COLUMN runs DROP DEFAULT')", "SQL adds a constraint or drops a default without CONTRACT"),
        ("op.execute('DROP TYPE lobby_kind')", "SQL drops or renames without CONTRACT"),
        ("op.execute('DROP SEQUENCE dm_runs_id_seq')", "SQL drops or renames without CONTRACT"),
        ("op.execute('TRUNCATE lobby_dms')", "SQL drops or renames without CONTRACT"),
    ],
)
def test_the_lint_rejects_what_would_fail_a_write_from_the_previous_commit(statement: str, problem: str):
    """A rollback restarts the old code on the migrated database. Each of these lets an insert or a read it makes fail."""
    revision = f"import sqlalchemy as sa\nfrom alembic import op\ndef upgrade():\n    {statement}\n"

    assert expand_only_problems(revision) == [problem]
    assert expand_only_problems(f"CONTRACT = 'nothing has written such rows since 1a2b3c4'\n{revision}") == []


def test_the_lint_accepts_constraints_on_a_table_the_revision_creates():
    revision = (
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        "    op.create_table('awards', sa.Column('id', sa.Integer(), primary_key=True), sa.Column('name', sa.Text(), nullable=False))\n"
        "    op.create_unique_constraint('uq_awards_name', 'awards', ['name'])\n"
        "    op.create_index('ix_awards_name', 'awards', ['name'], unique=True)\n"
        "    op.create_index('ix_dm_runs_run_at', 'dm_runs', ['run_at'])\n"
        "    op.alter_column('dm_runs', 'runs', server_default='0')\n"
    )

    assert expand_only_problems(revision) == []


def _public_tables(url: URL) -> set[str]:
    async def query() -> set[str]:
        conn = await asyncpg.connect(url.set(drivername="postgresql").render_as_string(hide_password=False))
        try:
            return {r["tablename"] for r in await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")}
        finally:
            await conn.close()

    return run_sync(query())


def test_upgrade_head_then_downgrade_base_on_an_empty_database(database_url: URL):
    alembic(database_url, "upgrade", "head")
    assert {"guild_settings", "permfa_polls", "lobby_dms", "alembic_version"} <= _public_tables(database_url)
    alembic(database_url, "downgrade", "base")
    assert _public_tables(database_url) == {"alembic_version"}


def test_table_definitions_match_head(migrated_url: URL):
    alembic(migrated_url, "check")


def test_no_select_star_in_the_data_layer():
    # asyncpg caches prepared statements per connection, so a star-select fails once in the running
    # bot after a migration adds a column. Explicit column lists keep expand-only migrations safe.
    offenders = [p.name for p in (REPO / "rsc" / "db").rglob("*.py") if re.search(r"SELECT\s+\*", p.read_text(), re.IGNORECASE)]
    assert offenders == []
