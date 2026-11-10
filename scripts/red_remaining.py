#!/usr/bin/env python3
"""Count what is left of Red-DiscordBot in the repo.

Run it to see migration progress. With --gate it exits 1 while anything remains,
which is the "done" check for the migration in docs/plans/red-migration/.
"""

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CHECKS: dict[str, tuple[str, re.Pattern[str]]] = {
    # `[b]` keeps the package name out of this file, so a search of the repo for it finds only real uses.
    "Red package imports": ("rsc tests scripts", re.compile(r"^\s*(from|import)\s+red[b]ot\b")),
    "Red Config calls": ("rsc", re.compile(r"\.config\.(custom|guild|member|user|channel|role|all_|clear_all|get_conf)|Config\.get_conf")),
    "red.* logger names": ("rsc tests", re.compile(r"""["']red\.""")),
    "Red bot type": ("rsc tests", re.compile(r"import Red\b|:\s*Red\b[^.' ]|\[\"?Red\"?\]|[,=]\s*Red\)|->\s*Red\b")),
}


def scan(dirs: str, pattern: re.Pattern[str]) -> list[str]:
    hits = []
    for d in dirs.split():
        for path in sorted((ROOT / d).rglob("*.py")):
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line):
                    hits.append(f"{path.relative_to(ROOT)}:{n}: {line.strip()}")
    return hits


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gate", action="store_true", help="exit 1 while any Red usage remains")
    parser.add_argument("-v", "--verbose", action="store_true", help="list every hit")
    args = parser.parse_args()

    total = 0
    for name, (dirs, pattern) in CHECKS.items():
        hits = scan(dirs, pattern)
        total += len(hits)
        files = len({h.split(":", 1)[0] for h in hits})
        print(f"{name:28} {len(hits):5} hits in {files:3} files")
        if args.verbose:
            print("\n".join(f"    {h}" for h in hits))

    found = [p for p in ("pyproject.toml", "uv.lock") if "red-discordbot" in (ROOT / p).read_text(encoding="utf-8")]
    total += len(found)
    print(f"{'red-discordbot dependency':28} {', '.join(found) or 'gone'}")

    info = sorted(str(p.relative_to(ROOT)) for p in ROOT.glob("**/info.json") if ".venv" not in p.parts)
    total += len(info)
    print(f"{'Red info.json files':28} {', '.join(info) or 'gone'}")

    return 1 if args.gate and total else 0


if __name__ == "__main__":
    sys.exit(main())
