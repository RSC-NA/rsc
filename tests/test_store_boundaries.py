"""Import rules that keep the database behind `rsc.db`. Pure AST, no database.

Only `rsc/db/`, `scripts/` and `tests/` may import sqlalchemy, asyncpg or the table definitions.
Feature code reaches the database through `rsc.db.Store` and the types it returns.
"""

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
BANNED = ("sqlalchemy", "asyncpg", "rsc.db.tables")


def _banned(module: str) -> bool:
    return any(module == b or module.startswith(f"{b}.") for b in BANNED)


def _banned_imports(tree: ast.Module, package: list[str]) -> list[str]:
    """One entry per offending import statement. Relative imports are resolved against `package`."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [alias.name for alias in node.names if _banned(alias.name)]
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            module = ".".join([*base, *([node.module] if node.module else [])])
            names = [module, *(f"{module}.{alias.name}" for alias in node.names)]
            found += [name for name in names if _banned(name)][:1]
    return found


def boundary_violations(repo: Path) -> list[str]:
    allowed = (repo / "rsc" / "db", repo / "scripts", repo / "tests")
    offenders = []
    for path in sorted((repo / "rsc").rglob("*.py")):
        if any(path.is_relative_to(a) for a in allowed):
            continue
        package = list(path.relative_to(repo).parent.parts)
        offenders += [f"{path.relative_to(repo)} imports {m}" for m in _banned_imports(ast.parse(path.read_text()), package)]
    return offenders


def test_only_the_data_layer_touches_the_database():
    assert boundary_violations(REPO) == []


def test_a_planted_import_is_caught(tmp_path: Path):
    feature = tmp_path / "rsc" / "llm"
    feature.mkdir(parents=True)
    (feature / "peek.py").write_text(
        "import asyncpg\n"
        "from sqlalchemy import text\n"
        "from rsc.db import tables\n"
        "from ..db.tables import guild_settings\n"
        "from rsc.db import Store\n"
    )
    assert [v.split(" imports ")[1] for v in boundary_violations(tmp_path)] == [
        "asyncpg",
        "sqlalchemy",
        "rsc.db.tables",
        "rsc.db.tables",
    ]
