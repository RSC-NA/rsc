"""Rename Red Config keys in the docs to the fields the bot stores now.

    uv run python docs/plans/red-migration/tools/codemod_doc_keys.py          rewrite the pages
    uv run python docs/plans/red-migration/tools/codemod_doc_keys.py --check  list what is left, exit 1 if anything is

The current pages named settings by their Red key, such as `TransNotifications`, where they
describe what the bot does today. The bot stores `notifications` in the `transactions` settings
document, and no code but the importer knows the old name. This rewrites each key to its field,
from `SETTINGS_MAP` in scripts/import_red_settings.py.

It leaves the lines whose job is to map old names to new ones: a table with a "Red key" column,
and a sentence that says what a Red key or group was replaced by. It leaves the plans, the cutover
guide and the events API record alone, because they describe Red or the past. A second run changes
nothing.
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))

from scripts.import_red_settings import SETTINGS_MAP  # noqa: E402

FIELDS = {key: field for _, mapping in SETTINGS_MAP.values() for key, field in mapping.items()}
# The event cursor's columns. The other state keys became whole tables, and only mapping lines name them.
FIELDS |= {"ConfirmedId": "confirmed_id", "ConfirmedCreatedAt": "confirmed_created_at", "SeenIds": "seen_ids", "TotalProcessed": "total_processed"}
# Ordinary words that are also Red keys.
for word in ("Active", "Dates", "League", "Groups"):
    del FIELDS[word]

KEY = re.compile(r"`(" + "|".join(sorted(FIELDS, key=len, reverse=True)) + r")`")
HISTORY = re.compile(r"Red key|Red custom group|Red's|[Rr]eplac(e|es|ing) the Red")
SKIPPED = {"migration-from-red.md", "events-api-requests.md"}


def rewrite(text: str) -> tuple[str, list[tuple[int, str]]]:
    """The page with its keys renamed, and the (line number, key) pairs that were renamed."""
    lines = text.split("\n")
    renamed: list[tuple[int, str]] = []
    maps_red_keys = False
    for number, line in enumerate(lines):
        if not line.startswith("|"):
            maps_red_keys = False
        elif number == 0 or not lines[number - 1].startswith("|"):
            maps_red_keys = "Red key" in line
        if maps_red_keys or HISTORY.search(line):
            continue
        renamed += [(number + 1, key) for key in KEY.findall(line)]
        lines[number] = KEY.sub(lambda match: f"`{FIELDS[match.group(1)]}`", line)
    return "\n".join(lines), renamed


check = "--check" in sys.argv[1:]
left = 0
for path in sorted((ROOT / "docs").rglob("*.md")):
    if "plans" in path.relative_to(ROOT).parts or path.name in SKIPPED:
        continue
    text = path.read_text(encoding="utf-8")
    new, renamed = rewrite(text)
    if not renamed:
        continue
    left += len(renamed)
    print(f"{path.relative_to(ROOT)}: {len(renamed)}")
    for number, key in renamed:
        print(f"    {number}: {key} -> {FIELDS[key]}")
    if not check:
        path.write_text(new, encoding="utf-8")
print(f"{left} Red keys {'left' if check else 'renamed'}")
sys.exit(1 if check and left else 0)
