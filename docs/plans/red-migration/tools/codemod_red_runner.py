"""Phase 3a codemod: point the code at discord.py and `RSCBot` where it named Red.

    python3 -I docs/plans/red-migration/tools/codemod_red_runner.py          # dry run, prints a diff
    python3 -I docs/plans/red-migration/tools/codemod_red_runner.py --write
    python3 -I docs/plans/red-migration/tools/codemod_red_runner.py --write --keep-runner

`--keep-runner` leaves the two imports tied to the runner, the `Red` type and the `commands` module
that holds the cog base class. Phase 3a ran it that way first, as its own commit, before `rsc.bot`
existed.

It rewrites, under rsc/ and tests/:

  from redbot.core import app_commands             -> from discord import app_commands
  from redbot.core import app_commands, commands   -> the line above, plus `from discord.ext import commands`
  from redbot.core.app_commands import Transform   -> from discord.app_commands import Transform
  from redbot.core.bot import Red                  -> from rsc.bot import RSCBot
  the name `Red` and the forward reference "Red"   -> RSCBot, only in files that imported Red
  "red.rsc..." logger names                        -> "rsc..."

Comments and prose that mention Red are left alone. They need a person to say what is true now.
A second run changes nothing. It exits 1 if a `redbot` import it cannot rewrite is left.
"""

import argparse
import difflib
import io
import re
import sys
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
SCAN = ("rsc", "tests")

IMPORTS = {
    "from redbot.core import app_commands": ["from discord import app_commands"],
    "from redbot.core import app_commands, commands": ["from discord import app_commands", "from discord.ext import commands"],
    "from redbot.core.app_commands import Transform": ["from discord.app_commands import Transform"],
    "from redbot.core.bot import Red": ["from rsc.bot import RSCBot"],
}
RED_IMPORT = "from redbot.core.bot import Red"
RUNNER_IMPORTS = {RED_IMPORT, "from redbot.core import app_commands, commands"}
LEFTOVER = re.compile(r"^\s*(from|import)\s+redbot\b")
LOGGER_NAME = re.compile(r"""(?<=["'])red\.rsc\b""")
RED_FORWARD_REFS = {'"Red"': '"RSCBot"', "'Red'": "'RSCBot'"}


def rename_red(source: str) -> str:
    """Replace the identifier `Red` and the string "Red", token by token, so comments and other strings stay as they are."""
    out = []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.NAME and tok.string == "Red":
            tok = tok._replace(string="RSCBot")
        elif tok.type == tokenize.STRING and tok.string in RED_FORWARD_REFS:
            tok = tok._replace(string=RED_FORWARD_REFS[tok.string])
        out.append(tok)
    return _untokenize_in_place(source, out)


def _untokenize_in_place(source: str, tokens: list[tokenize.TokenInfo]) -> str:
    """Splice changed tokens back by position. `tokenize.untokenize` would reflow the whitespace."""
    lines = source.splitlines(keepends=True)
    original = list(tokenize.generate_tokens(io.StringIO(source).readline))
    for old, new in reversed(list(zip(original, tokens, strict=True))):
        if old.string == new.string:
            continue
        row, start = old.start
        _, end = old.end
        lines[row - 1] = lines[row - 1][:start] + new.string + lines[row - 1][end:]
    return "".join(lines)


def rewrite(source: str, *, runner: bool) -> str:
    had_red = runner and any(line.strip() == RED_IMPORT for line in source.splitlines())
    lines = []
    for line in source.splitlines(keepends=True):
        replacement = IMPORTS.get(line.strip())
        if replacement is None or (line.strip() in RUNNER_IMPORTS and not runner):
            lines.append(line)
            continue
        indent = line[: len(line) - len(line.lstrip())]
        ending = line[len(line.rstrip("\r\n")) :]
        lines.extend(indent + new + ending for new in replacement if indent + new + ending not in lines)
    result = LOGGER_NAME.sub("rsc", "".join(lines))
    return rename_red(result) if had_red else result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--write", action="store_true", help="rewrite the files (default: print a diff)")
    parser.add_argument("--keep-runner", action="store_true", help="leave the Red type and the cog base class for a later run")
    args = parser.parse_args()

    changed = 0
    leftovers = []
    for folder in SCAN:
        for path in sorted((ROOT / folder).rglob("*.py")):
            before = path.read_text(encoding="utf-8")
            after = rewrite(before, runner=not args.keep_runner)
            name = str(path.relative_to(ROOT))
            leftovers += [f"{name}:{n}: {line.strip()}" for n, line in enumerate(after.splitlines(), 1) if LEFTOVER.search(line)]
            if after == before:
                continue
            changed += 1
            if args.write:
                path.write_text(after, encoding="utf-8")
            else:
                sys.stdout.writelines(difflib.unified_diff(before.splitlines(True), after.splitlines(True), f"a/{name}", f"b/{name}"))

    print(f"{changed} files {'rewritten' if args.write else 'would change'}", file=sys.stderr)
    if args.keep_runner:
        leftovers = [hit for hit in leftovers if hit.partition(": ")[2] not in RUNNER_IMPORTS]
    if leftovers:
        print("redbot imports this codemod does not rewrite:", *leftovers, sep="\n  ", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
