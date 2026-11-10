import io
import logging
import stat
import sys

import pytest

from rsc.developer.recorder import ExceptionRecorder
from rsc.logsetup import (
    LLM_LOG_NAME,
    LLM_PAYLOAD_LOGGERS,
    MAIN_LOG_NAME,
    PrivateRotatingFileHandler,
    SharedOutputFilter,
    configure_logging,
)

TOUCHED_LOGGERS = ("", "rsc", "discord", *LLM_PAYLOAD_LOGGERS)


@pytest.fixture
def clean_logging():
    """Put back every logger `configure_logging()` changes, and close the handlers it opened."""
    saved = {name: (logging.getLogger(name).level, list(logging.getLogger(name).handlers)) for name in TOUCHED_LOGGERS}
    yield
    for name, (level, handlers) in saved.items():
        logger = logging.getLogger(name)
        for handler in set(logger.handlers) - set(handlers):
            logger.removeHandler(handler)
            handler.close()
        logger.setLevel(level)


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


def _mode(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_an_info_record_reaches_stdout_and_the_main_file(logs):
    logging.getLogger("rsc.core").info("bot started")

    assert "[INFO] rsc.core: bot started" in logs(MAIN_LOG_NAME)
    assert "[INFO] rsc.core: bot started" in logs(STDOUT)
    assert "bot started" not in logs(LLM_LOG_NAME)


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
