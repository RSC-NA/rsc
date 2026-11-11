import io
import logging
import os
import pty
import re
import stat
import subprocess
import sys

import pytest

from rsc.developer.recorder import ExceptionRecorder
from rsc.logsetup import (
    LLM_LOG_NAME,
    MAIN_LOG_NAME,
    PrivateRotatingFileHandler,
    SharedOutputFilter,
    configure_logging,
)

from .postgres import REPO

STDOUT = "stdout"


@pytest.fixture
def logs(tmp_path, clean_logging, monkeypatch):
    """Configure logging at INFO and return a reader for `rsc.log`, `llm-debug.log` and what went to stdout."""
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    files = configure_logging(tmp_path / "logs", "INFO")

    def read(name: str) -> str:
        if name == STDOUT:
            return stdout.getvalue()
        for handler in (files.main, files.llm):
            handler.flush()
        return (tmp_path / "logs" / name).read_text(encoding="utf-8")

    return read


class Terminal(io.StringIO):
    """A stdout that says it is a terminal."""

    def isatty(self) -> bool:
        return True


def _without_colour(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


@pytest.fixture
def terminal(tmp_path, clean_logging, monkeypatch):
    """Configure logging at INFO with stdout as a terminal, and return a reader for what was printed, colour codes removed."""
    stdout = Terminal()
    monkeypatch.setattr(sys, "stdout", stdout)
    # Wide enough that no line here is wrapped.
    monkeypatch.setenv("COLUMNS", "200")
    configure_logging(tmp_path / "logs", "INFO")
    return lambda: _without_colour(stdout.getvalue())


def _rich_line(level: str, message: str) -> str:
    """A pattern for one line of the rich console: the time, the level in its column, then the message."""
    return rf"\d{{4}}-\d\d-\d\d \d\d:\d\d:\d\d {level} +{re.escape(message)} *"


def _mode(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_an_info_record_reaches_stdout_and_the_main_file(logs):
    logging.getLogger("rsc.core").info("bot started")

    assert "[INFO] rsc.core: bot started" in logs(MAIN_LOG_NAME)
    assert "[INFO] rsc.core: bot started" in logs(STDOUT)
    assert "bot started" not in logs(LLM_LOG_NAME)


def test_a_terminal_gets_the_time_the_level_and_the_logger_in_columns(terminal):
    logging.getLogger("rsc.core").info("bot started")

    (line,) = terminal().splitlines()
    assert re.fullmatch(_rich_line("INFO", "rsc.core: bot started"), line), line


def test_the_main_file_stays_plain_when_stdout_is_a_terminal(terminal, tmp_path):
    logging.getLogger("rsc.core").info("bot started")

    assert "[INFO] rsc.core: bot started" in (tmp_path / "logs" / MAIN_LOG_NAME).read_text(encoding="utf-8")


def test_a_terminal_prints_every_time_and_no_source_path(terminal):
    logging.getLogger("rsc.core").info("first")
    logging.getLogger("rsc.core").info("second")

    first, second = terminal().splitlines()
    assert re.fullmatch(_rich_line("INFO", "rsc.core: first"), first), first
    assert re.fullmatch(_rich_line("INFO", "rsc.core: second"), second), second
    assert "test_logsetup.py" not in terminal()


def test_a_terminal_prints_square_brackets_as_they_are(terminal):
    logging.getLogger("rsc.core").info("[RSC 3v3] [bold]Team[/bold] signed [red]a player")

    assert "rsc.core: [RSC 3v3] [bold]Team[/bold] signed [red]a player" in terminal()


def test_a_traceback_in_a_terminal_leaves_out_local_variables(terminal):
    def fail() -> None:
        # Built here, so the value is in a local variable and not in the source lines a traceback shows.
        api_key = "sek" + str(len("rit")) + "rit"
        raise RuntimeError(f"the request failed with a key of {len(api_key)} characters")

    try:
        fail()
    except RuntimeError:
        logging.getLogger("rsc.core").exception("the lookup failed")

    printed = terminal()
    assert "rsc.core: the lookup failed" in printed
    assert "RuntimeError: the request failed with a key of 7 characters" in printed
    assert "sek3rit" not in printed


def test_llm_debug_payloads_stay_off_a_terminal(terminal):
    logging.getLogger("rsc").setLevel(logging.DEBUG)

    logging.getLogger("rsc.core").debug("cache detail")
    logging.getLogger("rsc.llm").debug("Original Question: private text")
    logging.getLogger("openai._base_client").debug("Request options: private text")

    assert "rsc.core: cache detail" in terminal()
    assert "private text" not in terminal()


CONSOLE_SCRIPT = """
import logging, sys
from pathlib import Path
from rsc.logsetup import configure_logging
configure_logging(Path(sys.argv[1]), "DEBUG")
logging.getLogger("rsc.core").info("bot started")
logging.getLogger("rsc.llm").debug("Original Question: private text")
"""


def _console_output(tmp_path, *, terminal: bool) -> str:
    """What a real process prints with `configure_logging()` in force, on a pseudo-terminal or on a pipe."""
    env = os.environ | {"PYTHONPATH": str(REPO), "COLUMNS": "200"}
    argv = [sys.executable, "-c", CONSOLE_SCRIPT, str(tmp_path / "logs")]
    if not terminal:
        return subprocess.run(argv, cwd=tmp_path, env=env, capture_output=True, text=True, check=True).stdout
    reader, writer = pty.openpty()
    try:
        try:
            subprocess.run(argv, cwd=tmp_path, env=env, stdout=writer, stderr=subprocess.PIPE, check=True)
        finally:
            os.close(writer)
        printed = b""
        # Reading a pseudo-terminal whose other end is closed ends in EIO on Linux, not in an empty read.
        try:
            while chunk := os.read(reader, 4096):
                printed += chunk
        except OSError:
            pass
    finally:
        os.close(reader)
    return _without_colour(printed.decode())


@pytest.mark.timeout(60)
def test_a_process_on_a_terminal_prints_rich_lines_and_one_on_a_pipe_prints_plain_lines(tmp_path):
    on_terminal = _console_output(tmp_path, terminal=True)
    on_pipe = _console_output(tmp_path, terminal=False)

    (rich_line,) = on_terminal.splitlines()
    assert re.fullmatch(_rich_line("INFO", "rsc.core: bot started"), rich_line), rich_line
    (plain_line,) = on_pipe.splitlines()
    assert re.fullmatch(r"\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\] \[INFO\] rsc\.core: bot started", plain_line), plain_line
    assert "private text" in (tmp_path / "logs" / LLM_LOG_NAME).read_text(encoding="utf-8")


def test_a_debug_record_is_dropped_at_the_default_level(logs):
    logging.getLogger("rsc.core").debug("noisy detail")

    assert "noisy detail" not in logs(MAIN_LOG_NAME)
    assert "noisy detail" not in logs(STDOUT)


@pytest.mark.parametrize("name", ["rsc.llm", "rsc.llm.agent", "openai", "openai._base_client"])
def test_llm_debug_payloads_reach_only_the_llm_file(logs, name):
    logging.getLogger(name).debug("Request options: the whole question")

    assert f"[DEBUG] {name}: Request options: the whole question" in logs(LLM_LOG_NAME)
    assert "the whole question" not in logs(MAIN_LOG_NAME)
    assert "the whole question" not in logs(STDOUT)


def test_llm_payloads_stay_out_of_the_main_file_when_rsc_is_at_debug(logs):
    logging.getLogger("rsc").setLevel(logging.DEBUG)

    logging.getLogger("rsc.core").debug("cache detail")
    logging.getLogger("rsc.llm").debug("Original Question: private text")

    assert "cache detail" in logs(MAIN_LOG_NAME)
    assert "private text" not in logs(MAIN_LOG_NAME)
    assert "private text" not in logs(STDOUT)
    assert "private text" in logs(LLM_LOG_NAME)


def test_llm_info_records_go_to_both_files(logs):
    logging.getLogger("rsc.llm.usage").info("guild=1 tokens=20")

    assert "guild=1 tokens=20" in logs(MAIN_LOG_NAME)
    assert "guild=1 tokens=20" in logs(LLM_LOG_NAME)


def test_llm_loggers_follow_the_level_above_them_on_the_shared_outputs(logs):
    logging.getLogger("rsc").setLevel(logging.WARNING)

    logging.getLogger("rsc.llm.usage").info("quiet usage line")
    logging.getLogger("rsc.llm").warning("loud warning")

    assert "quiet usage line" not in logs(MAIN_LOG_NAME)
    assert "loud warning" in logs(MAIN_LOG_NAME)
    assert "quiet usage line" in logs(LLM_LOG_NAME)


def test_the_exception_recorder_can_ignore_llm_debug_tracebacks(logs):
    recorder = ExceptionRecorder()
    recorder.addFilter(SharedOutputFilter())
    logging.getLogger().addHandler(recorder)
    try:
        try:
            raise TimeoutError("retried by the client")
        except TimeoutError:
            logging.getLogger("openai._base_client").debug("Encountered httpx.TimeoutException", exc_info=True)
            logging.getLogger("rsc.llm").exception("the answer failed")
    finally:
        logging.getLogger().removeHandler(recorder)

    assert [entry.message for entry in recorder.entries()] == ["the answer failed"]


def test_the_discord_logger_stays_at_info_under_a_debug_root(tmp_path, clean_logging):
    files = configure_logging(tmp_path, "DEBUG")

    logging.getLogger("discord.gateway").debug("raw gateway frame")
    logging.getLogger("rsc.core").debug("wanted detail")
    files.main.flush()

    text = (tmp_path / MAIN_LOG_NAME).read_text(encoding="utf-8")
    assert "raw gateway frame" not in text
    assert "wanted detail" in text


def test_the_returned_handlers_are_the_installed_ones(tmp_path, clean_logging):
    files = configure_logging(tmp_path, "INFO")

    assert files.main.baseFilename == str(tmp_path / MAIN_LOG_NAME)
    assert files.llm.baseFilename == str(tmp_path / LLM_LOG_NAME)
    assert files.main in logging.getLogger().handlers
    assert files.llm not in logging.getLogger().handlers


def test_log_files_are_private_and_the_folder_is_created(tmp_path, clean_logging):
    log_dir = tmp_path / "var" / "logs"

    configure_logging(log_dir, "INFO")

    assert _mode(log_dir / MAIN_LOG_NAME) == 0o600
    assert _mode(log_dir / LLM_LOG_NAME) == 0o600


def test_an_existing_readable_log_file_is_tightened(tmp_path):
    path = tmp_path / MAIN_LOG_NAME
    path.write_text("old line\n", encoding="utf-8")
    path.chmod(0o644)

    handler = PrivateRotatingFileHandler(path, maxBytes=1000, backupCount=1, encoding="utf-8")
    handler.close()

    assert _mode(path) == 0o600
    assert path.read_text(encoding="utf-8") == "old line\n"


def test_rotated_parts_stay_private_and_old_ones_are_dropped(tmp_path):
    path = tmp_path / MAIN_LOG_NAME
    handler = PrivateRotatingFileHandler(path, maxBytes=200, backupCount=2, encoding="utf-8")
    logger = logging.getLogger("tests.rotation")
    logger.propagate = False
    logger.addHandler(handler)
    try:
        for n in range(40):
            logger.warning("line %03d %s", n, "x" * 60)
    finally:
        logger.removeHandler(handler)
        handler.close()

    parts = sorted(p.name for p in tmp_path.iterdir())
    assert parts == [MAIN_LOG_NAME, f"{MAIN_LOG_NAME}.1", f"{MAIN_LOG_NAME}.2"]
    assert {_mode(tmp_path / name) for name in parts} == {0o600}
    assert "line 039" in path.read_text(encoding="utf-8")


def test_the_main_file_keeps_several_times_the_history_red_did(tmp_path, clean_logging):
    files = configure_logging(tmp_path, "INFO")
    red_bytes = 9 * 1024 * 1024

    assert files.main.maxBytes * (files.main.backupCount + 1) >= 5 * red_bytes
    assert files.llm.maxBytes > 0
    assert files.llm.backupCount > 0
