"""Process logging, configured once by the entry point (`python -m rsc`).

Records go to stdout and to `rsc.log` in the log folder. Stdout gets coloured columns when it is a
terminal and plain lines when it is not. The files are always plain.

The DEBUG records of the LLM loggers hold whole questions and API payloads. They are written only in
debug mode, which is a start at the DEBUG level, and then only to `llm-debug.log`. No output gets
them outside debug mode, whatever level `/rsc loglevel` sets later.
"""

import logging
import os
import sys
from dataclasses import dataclass
from io import TextIOWrapper
from logging.handlers import RotatingFileHandler
from pathlib import Path

from rich.console import Console
from rich.logging import RichHandler

MAIN_LOG_NAME = "rsc.log"
LLM_LOG_NAME = "llm-debug.log"

# Red kept 1 MB x 9 parts, about a month of production history. This keeps up to 55 MB.
MAIN_MAX_BYTES = 5 * 1024 * 1024
MAIN_BACKUPS = 10
# The cap on the payload file. 10 MB a part and 5 older parts make 60 MB on disk at most.
# One agent question logs its whole request on every tool round, so this file fills much faster.
LLM_MAX_BYTES = 10 * 1024 * 1024
LLM_BACKUPS = 5

# `rsc.llm` is the bot's LLM feature. `openai` is the client library, whose DEBUG records are the request payloads.
LLM_PAYLOAD_LOGGERS = ("rsc.llm", "openai")

# Libraries whose DEBUG lines are transport detail. `discord` logs the raw gateway traffic. `httpcore` logs every
# step of each HTTPS request the OpenAI client makes, with the response headers, which hold account identifiers and a cookie.
QUIET_LIBRARIES = ("discord", "httpcore")

LOG_FORMAT = "[{asctime}] [{levelname}] {name}: {message}"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


class PrivateRotatingFileHandler(RotatingFileHandler):
    """A rotating log file only its owner can read. The logs hold member messages."""

    def _open(self) -> TextIOWrapper:
        fd = os.open(self.baseFilename, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        # The mode above applies only when the file is created. Tighten one that already existed.
        os.fchmod(fd, 0o600)
        return os.fdopen(fd, "a", encoding=self.encoding, errors=self.errors)


def _payload_logger(name: str) -> str | None:
    return next((base for base in LLM_PAYLOAD_LOGGERS if name == base or name.startswith(f"{base}.")), None)


class SharedOutputFilter(logging.Filter):
    """Decides what the LLM loggers send to stdout, `rsc.log` and `/logs traceback`.

    It never lets one of their DEBUG records through. Outside debug mode `/rsc loglevel` can still
    put `rsc.llm` at DEBUG, and those records must not reach an output staff can read.

    In debug mode those loggers are pinned at DEBUG to feed `llm-debug.log`, so their own level no
    longer says what the shared outputs should get. This applies the level of the logger above
    them, as if they had none of their own.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        base = _payload_logger(record.name)
        if base is None:
            return True
        parent = logging.getLogger(base.rpartition(".")[0] or None)
        return record.levelno >= max(logging.INFO, parent.getEffectiveLevel())


class FirstAttemptFilter(logging.Filter):
    """Drops the line `aiohttp_retry` logs for the first attempt of a request.

    The API client is given retries, and the library logs "Attempt 1 out of 3" at DEBUG before
    every request it sends, so a debug log fills with lines that say nothing was retried. A real
    retry is attempt 2 or later, and those lines stay.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return not record.getMessage().startswith("Attempt 1 out of ")


# One instance, so a second `configure_logging()` does not add the filter twice.
_FIRST_ATTEMPT_FILTER = FirstAttemptFilter()


def _console_handler(plain: logging.Formatter) -> logging.Handler:
    """The stdout handler. Coloured columns in a terminal, plain lines for a service's journal, a pipe or a file."""
    if not sys.stdout.isatty():
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(plain)
        return handler
    # Markup is off, so square brackets in a message are printed and never read as style tags.
    # Locals stay out of tracebacks, because they can hold API keys.
    rich = RichHandler(
        # The stream is named, so the handler writes to the one that was just checked.
        console=Console(file=sys.stdout),
        show_path=False,
        markup=False,
        rich_tracebacks=True,
        tracebacks_show_locals=False,
        log_time_format=LOG_DATE_FORMAT,
        omit_repeated_times=False,
    )
    rich.setFormatter(logging.Formatter("{name}: {message}", style="{"))
    return rich


@dataclass(frozen=True, slots=True)
class LogFiles:
    """The file handlers `configure_logging()` installed. `/logs tail` reads `main`."""

    main: RotatingFileHandler
    # The payload file. None outside debug mode, where nothing writes payloads.
    llm: RotatingFileHandler | None


def configure_logging(log_dir: Path, level: str) -> LogFiles:
    """Install the stdout and file handlers. `level` is the root level, and `/rsc loglevel` changes `rsc.*` at runtime.

    A start at DEBUG is debug mode. Only then are the LLM payloads written, to their own file.
    The choice lasts until the process ends. `/rsc loglevel` is run from Discord, and it must not
    start a log of member questions.
    """
    log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    formatter = logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT, style="{")
    shared_filter = SharedOutputFilter()

    root = logging.getLogger()
    root.setLevel(level)
    # A DEBUG root would otherwise turn these on.
    for name in QUIET_LIBRARIES:
        logging.getLogger(name).setLevel(logging.INFO)
    logging.getLogger("aiohttp_retry").addFilter(_FIRST_ATTEMPT_FILTER)

    main = PrivateRotatingFileHandler(log_dir / MAIN_LOG_NAME, maxBytes=MAIN_MAX_BYTES, backupCount=MAIN_BACKUPS, encoding="utf-8")
    main.setFormatter(formatter)
    for handler in (_console_handler(formatter), main):
        handler.addFilter(shared_filter)
        root.addHandler(handler)

    if root.level != logging.DEBUG:
        return LogFiles(main=main, llm=None)

    llm = PrivateRotatingFileHandler(log_dir / LLM_LOG_NAME, maxBytes=LLM_MAX_BYTES, backupCount=LLM_BACKUPS, encoding="utf-8")
    llm.setFormatter(formatter)
    for name in LLM_PAYLOAD_LOGGERS:
        logger = logging.getLogger(name)
        logger.setLevel(logging.DEBUG)
        logger.addHandler(llm)

    return LogFiles(main=main, llm=llm)
