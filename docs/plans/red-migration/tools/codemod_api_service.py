"""Phase 3b codemod: point every caller at `bot.api` where it used the cog's API state.

    python3 -I docs/plans/red-migration/tools/codemod_api_service.py          # dry run, prints a diff
    python3 -I docs/plans/red-migration/tools/codemod_api_service.py --write

Under rsc/ it rewrites, for `self` and `cog` alike:

  self.api_client(guild)                                    -> self.bot.api.client(guild.id)
  self._league[guild.id]                                    -> self.bot.api.league_id(guild.id)
  self._api_conf.get(guild.id) and self._league.get(...)    -> self.bot.api.has_api(guild.id) and self.bot.api.has_league(guild.id)
  if not self._api_conf.get(guild.id):                      -> if not self.bot.api.has_api(guild.id):
  if not self._league.get(guild.id):                        -> if not self.bot.api.has_league(guild.id):
  self._league.get(guild.id)                                -> self.bot.api.find_league_id(guild.id)
  conf = self._api_conf.get(guild.id)                       -> api_url = self.bot.api.base_url(guild.id)
  site = website_url(conf.host) if conf else None           -> site = website_url(api_url) if api_url else None

Under tests/ it rewrites the setup that poked those attributes into settings read by the real service:

  patch("rsc.abc.ApiClient")                                -> patch("rsc.api.ApiClient")
  _api_conf={G: MagicMock()}, _league={G: N}                -> bot=api_bot(G, league=N)
  _api_conf={G: MagicMock()}                                -> bot=api_bot(G)
  _league={G: N}                                            -> bot=api_bot(G, url=None, league=N)
  m._api_conf = {G: MagicMock()} / m._league = {G: N}       -> m.bot = api_bot(G, league=N)
  MagicMock(host=URL) in any of the above                   -> api_bot(G, url=URL, ...)
  "_api_conf": {...}, "_league": {...} in a dictionary      -> "bot": api_bot(...)

and imports `api_bot` from tests/memory_store.py where it is now used.

It never touches an assignment to the old attributes, a comment, or a shape not listed here. Those
need a person. They are printed at the end, and the exit code is 1 while any is left. A second run
changes nothing.
"""

import argparse
import difflib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]

OWNER = r"\b(self|cog)"
GUILD = r"\(guild\.id\)"
# An assignment target is the old state being written, which has no counterpart on the service.
NOT_ASSIGNED = r"(?!\s*=[^=])"

RSC_RULES = [
    (rf"{OWNER}\.api_client\(guild\)", r"\1.bot.api.client(guild.id)"),
    (
        rf"{OWNER}\._api_conf\.get{GUILD} and {OWNER}\._league\.get{GUILD}",
        r"\1.bot.api.has_api(guild.id) and \2.bot.api.has_league(guild.id)",
    ),
    (rf"if not {OWNER}\._api_conf\.get{GUILD}:", r"if not \1.bot.api.has_api(guild.id):"),
    (rf"if not {OWNER}\._league\.get{GUILD}:", r"if not \1.bot.api.has_league(guild.id):"),
    (rf"{OWNER}\._league\.get{GUILD}", r"\1.bot.api.find_league_id(guild.id)"),
    (rf"{OWNER}\._league\[guild\.id\]{NOT_ASSIGNED}", r"\1.bot.api.league_id(guild.id)"),
    (rf"\bconf = {OWNER}\._api_conf\.get{GUILD}", r"api_url = \1.bot.api.base_url(guild.id)"),
    (r"\bsite = website_url\(conf\.host\) if conf else None", "site = website_url(api_url) if api_url else None"),
]

KEY = r"[\w.]+"
# A league is a name or an attribute of one, such as `THREES.id`.
LEAGUE = r"(?!None\b)[\w.]+"
# `_api_conf=` in a call, or `"_api_conf": ` in a dictionary of attributes.
NAME = r'(?P<q>"?){}(?P=q)(?P<sep>=|: )'
CONF = NAME.format("_api_conf") + rf"\{{(?P<guild>{KEY}): MagicMock\((?:host=(?P<url>[^()]+))?\)\}}"
PAIRED_LEAGUE = rf',\s*(?P=q)_league(?P=q)(?P=sep)\{{(?P=guild): (?P<league>{LEAGUE})\}}'
# A league with no `_api_conf` beside it is a guild whose API is not configured.
LONE_LEAGUE = NAME.format("_league") + rf"\{{(?P<guild>{KEY}): (?P<league>{LEAGUE})\}}(?P<no_api>)"
# `{...} if configured else {}` is a decision the test makes, so a person rewrites it.
UNCONDITIONAL = r"(?! if\b)"
CONF_LINE = rf"(?P<indent>[ \t]*)(?P<owner>\w+)\._api_conf = \{{(?P<guild>{KEY}): MagicMock\(\)\}}"


def api_bot(match: re.Match[str]) -> str:
    """The `api_bot(...)` call that sets the settings a matched `_api_conf` and `_league` stood for."""
    found = match.groupdict()
    args = [found["guild"]]
    if found.get("url"):
        args.append(f"url={found['url']}")
    elif "no_api" in found:
        args.append("url=None")
    if found.get("league"):
        args.append(f"league={found['league']}")
    call = f"api_bot({', '.join(args)})"
    if "owner" in found:
        return f"{found['indent']}{found['owner']}.bot = {call}"
    return f"{found['q']}bot{found['q']}{found['sep']}{call}"


TEST_RULES = [
    (r"rsc\.abc\.ApiClient", "rsc.api.ApiClient"),
    (CONF + PAIRED_LEAGUE + UNCONDITIONAL, api_bot),
    (CONF + UNCONDITIONAL, api_bot),
    (LONE_LEAGUE + UNCONDITIONAL, api_bot),
    (rf"^{CONF_LINE}\n(?P=indent)(?P=owner)\._league = \{{(?P=guild): (?P<league>{LEAGUE})\}}$", api_bot),
    (rf"^{CONF_LINE}$", api_bot),
]

LEFTOVER = re.compile(r"_api_conf|_api_clients|\b_league\b(?!\()|\bapi_client\(|close_api_clients|apicall|rsc\.abc\.ApiClient")
HELPER_IMPORT = "from tests.memory_store import api_bot\n"
MEMORY_STORE_IMPORT = re.compile(r"^from (tests|)\.memory_store import ([\w, ]+)$", re.MULTILINE)
FIRST_PROJECT_IMPORT = re.compile(r"^(from|import) (rsc|tests|\.)", re.MULTILINE)


def apply(rules: list, source: str) -> str:
    for pattern, replacement in rules:
        source = re.sub(pattern, replacement, source, flags=re.MULTILINE)
    return source


def import_helper(source: str) -> str:
    """Import `api_bot` in a test file that now calls it."""
    imported = re.search(r"^(from .*memory_store import .*\bapi_bot\b|def api_bot\()", source, re.MULTILINE)
    if "api_bot(" not in source or imported:
        return source
    existing = MEMORY_STORE_IMPORT.search(source)
    if existing:
        return source[: existing.end()] + ", api_bot" + source[existing.end() :]
    first = FIRST_PROJECT_IMPORT.search(source)
    at = first.start() if first else 0
    return source[:at] + HELPER_IMPORT + source[at:]


def rewrite(folder: str, source: str) -> str:
    if folder == "rsc":
        return apply(RSC_RULES, source)
    return import_helper(apply(TEST_RULES, source))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--write", action="store_true", help="rewrite the files (default: print a diff)")
    args = parser.parse_args()

    changed = 0
    leftovers = []
    broken = []
    for folder in ("rsc", "tests"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            before = path.read_text(encoding="utf-8")
            after = rewrite(folder, before)
            name = str(path.relative_to(ROOT))
            leftovers += [f"{name}:{n}: {line.strip()}" for n, line in enumerate(after.splitlines(), 1) if LEFTOVER.search(line)]
            if after == before:
                continue
            try:
                compile(after, name, "exec")
            except SyntaxError as exc:
                broken.append(f"{name}:{exc.lineno}: {exc.msg}")
            changed += 1
            if args.write:
                path.write_text(after, encoding="utf-8")
            else:
                sys.stdout.writelines(difflib.unified_diff(before.splitlines(True), after.splitlines(True), f"a/{name}", f"b/{name}"))

    print(f"{changed} files {'rewritten' if args.write else 'would change'}", file=sys.stderr)
    if broken:
        print("rewritten files that no longer compile:", *broken, sep="\n  ", file=sys.stderr)
    if leftovers:
        print(f"{len(leftovers)} lines this codemod does not rewrite:", *leftovers, sep="\n  ", file=sys.stderr)
    return 1 if broken or leftovers else 0


if __name__ == "__main__":
    sys.exit(main())
