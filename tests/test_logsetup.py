import io
import logging
import os
import pty
import re
import stat
import subprocess
import sys

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from aiohttp_retry import ExponentialRetry, RetryClient

from rsc.developer.recorder import ExceptionRecorder
from rsc.logsetup import (
    LLM_BACKUPS,
    LLM_LOG_NAME,
    LLM_PAYLOAD_LOGGERS,
    MAIN_LOG_NAME,
    PrivateRotatingFileHandler,
    SharedOutputFilter,
    configure_logging,
)

from .postgres import REPO

STDOUT = "stdout"


LLM_LOGGER_NAMES = ["rsc.llm", "rsc.llm.agent", "openai", "openai._base_client"]


@pytest.fixture
def start_logging(tmp_path, clean_logging, monkeypatch):
    """Returns a function that configures logging at a level and returns a reader for a log file or for stdout."""
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)

    def start(level: str):
        configure_logging(tmp_path / "logs", level)

        def read(name: str) -> str:
            if name == STDOUT:
                return stdout.getvalue()
            return (tmp_path / "logs" / name).read_text(encoding="utf-8")

        return read

    return start


@pytest.fixture
def logs(start_logging):
    """Logging at INFO, which is not debug mode."""
    return start_logging("INFO")


@pytest.fixture
def debug_logs(start_logging):
    """Logging in debug mode, as `--debug` or `LOG_LEVEL=DEBUG` starts it."""
    return start_logging("DEBUG")


def _written(tmp_path) -> list[str]:
    """Every file in the log folder."""
    return sorted(path.name for path in (tmp_path / "logs").iterdir())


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


@pytest.mark.parametrize("level", ["INFO", "WARNING"])
@pytest.mark.parametrize("name", LLM_LOGGER_NAMES)
def test_without_debug_mode_an_llm_debug_record_reaches_no_output_and_no_payload_file_is_created(start_logging, tmp_path, level, name):
    logs = start_logging(level)

    logging.getLogger(name).debug("Request options: the whole question")
    logging.getLogger(name).error("the answer failed")

    assert "the answer failed" in logs(MAIN_LOG_NAME)
    assert "the whole question" not in logs(MAIN_LOG_NAME)
    assert "the whole question" not in logs(STDOUT)
    assert _written(tmp_path) == [MAIN_LOG_NAME]
    assert not logging.getLogger(name).isEnabledFor(logging.DEBUG)


def test_raising_the_rsc_level_to_debug_at_runtime_writes_no_llm_payload_anywhere(logs, tmp_path):
    # What `/rsc loglevel DEBUG` does. tests/test_bot.py runs the command itself.
    logging.getLogger("rsc").setLevel(logging.DEBUG)

    logging.getLogger("rsc.core").debug("cache detail")
    logging.getLogger("rsc.llm").debug("Original Question: private text")
    logging.getLogger("rsc.llm.agent").debug("Tool arguments: private text")

    assert "cache detail" in logs(MAIN_LOG_NAME)
    assert "cache detail" in logs(STDOUT)
    assert "private text" not in logs(MAIN_LOG_NAME)
    assert "private text" not in logs(STDOUT)
    assert _written(tmp_path) == [MAIN_LOG_NAME]


def test_without_debug_mode_llm_info_records_are_logged_like_any_others(logs):
    logging.getLogger("rsc.llm.usage").info("guild=1 tokens=20")
    logging.getLogger("rsc").setLevel(logging.WARNING)
    logging.getLogger("rsc.llm.usage").info("quiet usage line")
    logging.getLogger("rsc.llm").warning("loud warning")

    assert "[INFO] rsc.llm.usage: guild=1 tokens=20" in logs(MAIN_LOG_NAME)
    assert "[INFO] rsc.llm.usage: guild=1 tokens=20" in logs(STDOUT)
    assert "quiet usage line" not in logs(MAIN_LOG_NAME)
    assert "loud warning" in logs(MAIN_LOG_NAME)


@pytest.mark.parametrize("name", LLM_LOGGER_NAMES)
def test_in_debug_mode_llm_debug_payloads_reach_only_the_llm_file(debug_logs, tmp_path, name):
    logging.getLogger("rsc.core").debug("cache detail")
    logging.getLogger(name).debug("Request options: the whole question")

    assert f"[DEBUG] {name}: Request options: the whole question" in debug_logs(LLM_LOG_NAME)
    assert "cache detail" in debug_logs(MAIN_LOG_NAME)
    assert "the whole question" not in debug_logs(MAIN_LOG_NAME)
    assert "the whole question" not in debug_logs(STDOUT)
    assert _written(tmp_path) == [LLM_LOG_NAME, MAIN_LOG_NAME]


def test_in_debug_mode_only_the_llm_loggers_write_to_the_llm_file(debug_logs):
    logging.getLogger("rsc.core").debug("cache detail")
    logging.getLogger("rsc.llm").debug("Original Question: private text")

    assert "private text" in debug_logs(LLM_LOG_NAME)
    assert "cache detail" not in debug_logs(LLM_LOG_NAME)


def test_in_debug_mode_llm_info_records_go_to_both_files(debug_logs):
    logging.getLogger("rsc.llm.usage").info("guild=1 tokens=20")

    assert "guild=1 tokens=20" in debug_logs(MAIN_LOG_NAME)
    assert "guild=1 tokens=20" in debug_logs(STDOUT)
    assert "guild=1 tokens=20" in debug_logs(LLM_LOG_NAME)


def test_in_debug_mode_llm_loggers_follow_the_level_above_them_on_the_shared_outputs(debug_logs):
    logging.getLogger("rsc").setLevel(logging.WARNING)

    logging.getLogger("rsc.llm.usage").info("quiet usage line")
    logging.getLogger("rsc.llm").warning("loud warning")

    assert "quiet usage line" not in debug_logs(MAIN_LOG_NAME)
    assert "loud warning" in debug_logs(MAIN_LOG_NAME)
    assert "quiet usage line" in debug_logs(LLM_LOG_NAME)


def test_in_debug_mode_lowering_the_rsc_level_at_runtime_keeps_the_payload_file(debug_logs):
    logging.getLogger("rsc").setLevel(logging.INFO)

    logging.getLogger("rsc.llm").debug("Original Question: private text")

    assert "private text" in debug_logs(LLM_LOG_NAME)
    assert "private text" not in debug_logs(MAIN_LOG_NAME)


def test_the_exception_recorder_can_ignore_llm_debug_tracebacks(debug_logs):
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


async def test_the_api_clients_first_attempt_is_not_logged_and_a_real_retry_is(debug_logs):
    """`aiohttp_retry` logs "Attempt 1 out of 3" before every request. Only a later attempt says something was retried."""
    answers = iter([500, 200, 200])

    async def answer(_: web.Request) -> web.Response:
        return web.Response(status=next(answers))

    app = web.Application()
    app.router.add_get("/", answer)
    async with TestServer(app) as server, RetryClient(retry_options=ExponentialRetry(attempts=3, start_timeout=0.01)) as client:
        async with client.get(server.make_url("/")) as retried:
            assert retried.status == 200
        before_second_request = debug_logs(MAIN_LOG_NAME)
        async with client.get(server.make_url("/")) as first_time:
            assert first_time.status == 200

    assert "Attempt 2 out of 3" in before_second_request
    assert "Attempt 2 out of 3" in debug_logs(STDOUT)
    assert "Attempt 1 out of 3" not in debug_logs(MAIN_LOG_NAME)
    assert "Attempt 1 out of 3" not in debug_logs(STDOUT)
    # The request that needed no retry added no line from the library.
    assert debug_logs(MAIN_LOG_NAME).count("aiohttp_retry") == before_second_request.count("aiohttp_retry")


async def test_in_debug_mode_an_https_clients_transport_steps_and_response_headers_are_not_logged(debug_logs):
    """`httpcore` logs each step of a request at DEBUG, with every response header. The OpenAI client's carry account identifiers."""

    async def answer(_: web.Request) -> web.Response:
        return web.Response(text="ok", headers={"openai-organization": "org-must-not-be-logged"})

    app = web.Application()
    app.router.add_get("/", answer)
    async with TestServer(app) as server, httpx.AsyncClient() as client:
        response = await client.get(str(server.make_url("/")))

    assert response.headers["openai-organization"] == "org-must-not-be-logged"
    for output in (debug_logs(MAIN_LOG_NAME), debug_logs(STDOUT)):
        assert "httpcore" not in output
        assert "org-must-not-be-logged" not in output
        assert "httpx: HTTP Request: GET" in output


def test_the_returned_handlers_are_the_installed_ones(tmp_path, clean_logging):
    files = configure_logging(tmp_path, "DEBUG")

    assert files.main.baseFilename == str(tmp_path / MAIN_LOG_NAME)
    assert files.llm is not None
    assert files.llm.baseFilename == str(tmp_path / LLM_LOG_NAME)
    assert files.main in logging.getLogger().handlers
    assert files.llm not in logging.getLogger().handlers


def test_no_llm_handler_is_returned_or_installed_without_debug_mode(tmp_path, clean_logging):
    before = {name: list(logging.getLogger(name).handlers) for name in LLM_PAYLOAD_LOGGERS}

    files = configure_logging(tmp_path, "INFO")

    assert files.llm is None
    assert {name: logging.getLogger(name).handlers for name in LLM_PAYLOAD_LOGGERS} == before


def test_log_files_are_private_and_the_folder_is_created(tmp_path, clean_logging):
    log_dir = tmp_path / "var" / "logs"

    configure_logging(log_dir, "DEBUG")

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


def test_the_llm_file_is_capped_at_60_mb_on_disk(tmp_path, clean_logging):
    files = configure_logging(tmp_path, "DEBUG")

    assert files.llm is not None
    assert files.llm.maxBytes > 0
    assert files.llm.backupCount > 0
    assert files.llm.maxBytes * (files.llm.backupCount + 1) <= 60 * 1024 * 1024


def test_the_llm_file_rolls_over_and_never_holds_more_than_its_cap(tmp_path, clean_logging, monkeypatch):
    part_bytes = 2000
    monkeypatch.setattr("rsc.logsetup.LLM_MAX_BYTES", part_bytes)
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    configure_logging(tmp_path, "DEBUG")

    for n in range(400):
        logging.getLogger("rsc.llm").debug("payload %03d %s", n, "x" * 60)
        on_disk = [path for path in tmp_path.iterdir() if path.name.startswith(LLM_LOG_NAME)]
        assert len(on_disk) <= LLM_BACKUPS + 1
        assert sum(path.stat().st_size for path in on_disk) <= part_bytes * (LLM_BACKUPS + 1)

    parts = sorted(path.name for path in tmp_path.iterdir() if path.name.startswith(LLM_LOG_NAME))
    assert parts == [LLM_LOG_NAME, *(f"{LLM_LOG_NAME}.{n}" for n in range(1, LLM_BACKUPS + 1))]
    assert {_mode(tmp_path / name) for name in parts} == {0o600}
    assert "payload 399" in (tmp_path / LLM_LOG_NAME).read_text(encoding="utf-8")
    assert "payload 000" not in "".join((tmp_path / name).read_text(encoding="utf-8") for name in parts)
