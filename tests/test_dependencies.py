"""Every third-party package `rsc/` imports is a declared dependency, not something another package happens to bring in."""

import ast
import re
import sys
import tomllib
from importlib.metadata import packages_distributions
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _imported_modules() -> dict[str, str]:
    """Top-level third-party module -> one file that imports it."""
    found: dict[str, str] = {}
    for path in sorted((REPO / "rsc").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                top = name.partition(".")[0]
                if top not in sys.stdlib_module_names and top != "rsc":
                    found.setdefault(top, str(path.relative_to(REPO)))
    return found


def _declared() -> set[str]:
    with (REPO / "pyproject.toml").open("rb") as fd:
        requirements = tomllib.load(fd)["project"]["dependencies"]
    return {_normalize(re.split(r"[\s\[<>=!~;@]", requirement, maxsplit=1)[0]) for requirement in requirements}


def test_every_package_rsc_imports_is_declared():
    declared = _declared()
    providers = packages_distributions()

    undeclared = {
        module: where
        for module, where in _imported_modules().items()
        if not declared & {_normalize(distribution) for distribution in providers.get(module, [])}
    }

    assert undeclared == {}, f"Add these to [project] dependencies in pyproject.toml: {undeclared}"
