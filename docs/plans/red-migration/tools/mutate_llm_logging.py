"""Mutation check for LLM payload logging: break one behaviour at a time and show which tests notice.

    python3 -I docs/plans/red-migration/tools/mutate_llm_logging.py

The payloads are written only in debug mode, only to `llm-debug.log`, and that file has a cap.
Each mutation edits one source file, runs the tests that cover logging, and puts the file back.
It prints the tests that failed. A mutation no test notices is printed as SURVIVED, and the exit
code is then 1. Run it on a clean tree, because it rewrites files under rsc/ while it runs.
"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
TESTS = ["tests/test_logsetup.py", "tests/test_bot.py", "tests/test_entrypoint.py"]

NOT_DEBUG_MODE = "    if root.level != logging.DEBUG:\n        return LogFiles(main=main, llm=None)\n"
SHARED_OUTPUTS = "    for handler in (_console_handler(formatter), main):\n        handler.addFilter(shared_filter)\n"
PAYLOAD_HANDLER = "maxBytes=LLM_MAX_BYTES, backupCount=LLM_BACKUPS, encoding"
FILTER_VERDICT = "        return record.levelno >= max(logging.INFO, parent.getEffectiveLevel())\n"
SET_LEVELS = '        logging.getLogger("ballchasing").setLevel(level)\n'

MUTATIONS = [
    ("the payload file is written without debug mode", "rsc/logsetup.py", NOT_DEBUG_MODE, ""),
    ("debug mode writes no payload file", "rsc/logsetup.py", "    if root.level != logging.DEBUG:\n", "    if True:\n"),
    ("the LLM loggers are pinned at DEBUG without debug mode", "rsc/logsetup.py",
     NOT_DEBUG_MODE, "    for name in LLM_PAYLOAD_LOGGERS:\n        logging.getLogger(name).setLevel(logging.DEBUG)\n" + NOT_DEBUG_MODE),
    ("payloads reach rsc.log", "rsc/logsetup.py",
     SHARED_OUTPUTS, "    for handler in (_console_handler(formatter), main):\n        if handler is not main:\n            handler.addFilter(shared_filter)\n"),
    ("payloads reach the console", "rsc/logsetup.py",
     SHARED_OUTPUTS, "    for handler in (_console_handler(formatter), main):\n        main.addFilter(shared_filter)\n"),
    ("the shared outputs drop payloads only in debug mode, so /rsc loglevel DEBUG logs them", "rsc/logsetup.py",
     FILTER_VERDICT, FILTER_VERDICT.rstrip("\n") + " or logging.getLogger(base).level != logging.DEBUG\n"),
    ("/rsc loglevel DEBUG starts the payload file", "rsc/core.py",
     SET_LEVELS,
     SET_LEVELS + "        from pathlib import Path\n\n        from rsc.logsetup import configure_logging\n\n"
     "        if self.bot.log_files:\n            configure_logging(Path(self.bot.log_files.main.baseFilename).parent, level)\n"),
    ("the openai client's payloads are treated as ordinary records", "rsc/logsetup.py",
     'LLM_PAYLOAD_LOGGERS = ("rsc.llm", "openai")', 'LLM_PAYLOAD_LOGGERS = ("rsc.llm",)'),
    ("the payload file never rolls over", "rsc/logsetup.py", PAYLOAD_HANDLER, "maxBytes=0, backupCount=LLM_BACKUPS, encoding"),
    ("the payload file keeps no older part, so it never rolls over", "rsc/logsetup.py",
     PAYLOAD_HANDLER, "maxBytes=LLM_MAX_BYTES, backupCount=0, encoding"),
    ("the payload file keeps ten times the parts", "rsc/logsetup.py", "LLM_BACKUPS = 5\n", "LLM_BACKUPS = 50\n"),
    ("the payload file's parts are ten times the size", "rsc/logsetup.py",
     "LLM_MAX_BYTES = 10 * 1024 * 1024\n", "LLM_MAX_BYTES = 100 * 1024 * 1024\n"),
    ("/logs traceback takes LLM DEBUG records", "rsc/developer/developer.py",
     "        self._exception_recorder.addFilter(SharedOutputFilter())\n", ""),
    ("Sentry takes DEBUG records as breadcrumbs", "rsc/sentry.py",
     "LoggingIntegration(level=logging.INFO, event_level=logging.ERROR)", "LoggingIntegration(level=logging.DEBUG, event_level=logging.ERROR)"),
]

for name, rel, old, _ in MUTATIONS:
    found = (ROOT / rel).read_text().count(old)
    assert found == 1, f"{name}: the text to replace appears {found} times in {rel}"

chosen = [mutation for mutation in MUTATIONS if all(text in mutation[0] for text in sys.argv[1:])]
survived = 0
for name, rel, old, new in chosen:
    path = ROOT / rel
    original = path.read_text()
    path.write_text(original.replace(old, new))
    try:
        run = subprocess.run(
            ["uv", "run", "pytest", "-q", "-n", "8", "-p", "no:cacheprovider", *TESTS],
            cwd=ROOT,
            capture_output=True,
            text=True,
            # The shell may export another checkout's venv, which uv would then complain about.
            env={k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"},
        )
    finally:
        path.write_text(original)
    # "ERROR tests/" and not "ERROR", which is also how a captured log line of a failing test starts.
    failed = [line.split(" - ")[0].split(" ", 1)[1] for line in run.stdout.splitlines() if line.startswith(("FAILED tests/", "ERROR tests/"))]
    verdict = "CAUGHT" if failed else "SURVIVED"
    survived += not failed
    print(f"{verdict}: {name} ({len(failed)} failing)", flush=True)
    for test in failed[:4]:
        print(f"    {test}", flush=True)
    if not failed:
        print(run.stdout[-400:], flush=True)
print(f"{len(chosen) - survived}/{len(chosen)} caught")
sys.exit(1 if survived else 0)
