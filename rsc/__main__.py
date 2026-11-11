"""Start the bot with `python -m rsc`.

python -m rsc           run the bot
python -m rsc --sync    register the slash commands with Discord once, then run the bot
python -m rsc --check   load every command without Discord or the database, and say what is wrong
"""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from rsc import bootguard

EXIT_ERROR = 1


def main(argv: Sequence[str] | None = None, *, checkout: Path = bootguard.REPO_ROOT) -> int:
    """Run the update guard, then the bot. `checkout` is the git checkout the bot may update, which is the one it runs from."""
    parser = argparse.ArgumentParser(prog="python -m rsc", description="Run the RSC Discord bot.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--sync", action="store_true", help="register the slash commands with Discord at startup, then keep running")
    mode.add_argument("--check", action="store_true", help="load every command without Discord or the database, then exit")
    args = parser.parse_args(argv)

    # The bot is imported only below this line. The guard has to count this start, and may have to put
    # the last build back, before an import of the new build gets the chance to fail.
    if args.check:
        from rsc.launch import check  # noqa: PLC0415

        return check()

    state_dir = bootguard.state_directory()
    if bootguard.guard_start(state_dir, checkout):
        return EXIT_ERROR
    try:
        from rsc.launch import run  # noqa: PLC0415
    except Exception as exc:
        bootguard.record_failed_start(state_dir, f"{type(exc).__name__}: {exc}")
        raise
    return run(sync=args.sync, checkout=checkout)


if __name__ == "__main__":
    sys.exit(main())
