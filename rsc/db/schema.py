"""Whether the database's schema is the one this code was written for.

Alembic records the revisions a database is at in its `alembic_version` table. The code's own
revisions are the files in `rsc/db/migrations/versions`. A database that lacks a revision the code
has is behind, and the bot must not run on it. A database at a revision the code has never heard
of is ahead, which is what a rollback leaves, and migrations only expand, so the bot runs on it.
"""

import enum
import logging
from pathlib import Path

from alembic.script import ScriptDirectory
from sqlalchemy import text

from rsc.db.engine import Database

log = logging.getLogger("rsc.db.schema")

MIGRATIONS = Path(__file__).parent / "migrations"


class SchemaBehindError(Exception):
    """The database is older than the code. The message is one line that says what to run."""


class Schema(enum.Enum):
    CURRENT = "current"
    BEHIND = "behind"
    AHEAD = "ahead"


def compare(database: frozenset[str], heads: frozenset[str], known: frozenset[str]) -> Schema:
    """Place the database's revisions against the code's. `known` is every revision the code has, `heads` the newest."""
    if database == heads:
        return Schema.CURRENT
    # An empty set is a database that was never migrated.
    return Schema.BEHIND if database <= known else Schema.AHEAD


async def database_revisions(db: Database) -> frozenset[str]:
    """The revisions in `alembic_version`. Empty when the table does not exist."""
    async with db.begin() as conn:
        if (await conn.execute(text("SELECT to_regclass('alembic_version')"))).scalar_one() is None:
            return frozenset()
        return frozenset((await conn.execute(text("SELECT version_num FROM alembic_version"))).scalars())


async def check_schema(db: Database, migrations: Path = MIGRATIONS) -> Schema:
    """Raise `SchemaBehindError` when the database is behind the code. Log one line when it is ahead.

    Raises the driver's own error when the database cannot be reached. A retry can fix that, and
    it cannot fix a schema that is behind.
    """
    script = ScriptDirectory(migrations)
    heads = frozenset(script.get_heads())
    database = await database_revisions(db)
    state = compare(database, heads, frozenset(revision.revision for revision in script.walk_revisions()))
    at, needs = _listed(database) or "no revision", _listed(heads)
    if state is Schema.BEHIND:
        raise SchemaBehindError(
            f"Cannot start the bot. The database schema is at {at} and this code needs {needs}. "
            "Run `alembic upgrade head` in the checkout with DATABASE_URL set, as docs/deployment.md describes, then start the bot."
        )
    if state is Schema.AHEAD:
        log.info(
            f"The database schema is at {at}, which is newer than this code's {needs}. "
            "That is what a rollback leaves. Migrations only add, so the bot runs on it."
        )
    return state


def _listed(revisions: frozenset[str]) -> str:
    return ", ".join(sorted(revisions))
