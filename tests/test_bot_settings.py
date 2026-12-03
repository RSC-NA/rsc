from pathlib import Path

import pytest

from rsc.config import BotSettings, SettingsError

VARIABLES = (
    "DISCORD_TOKEN",
    "DATABASE_URL",
    "OWNER_IDS",
    "LOG_DIR",
    "LOG_LEVEL",
    "WEB_HOST",
    "WEB_PORT",
    "SENTRY_DSN",
    "SENTRY_ENVIRONMENT",
    "SENTRY_RELEASE",
)
REQUIRED = {"DISCORD_TOKEN": "not-a-real-token", "DATABASE_URL": "postgresql://bot:hunter2@db.invalid/rsc", "OWNER_IDS": "42"}


@pytest.fixture
def env(monkeypatch):
    """A process environment with none of the bot's variables, then the three required ones."""
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)
    for name, value in REQUIRED.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


def test_required_values_and_defaults(env):
    settings = BotSettings.load(env_file=None)

    assert settings.discord_token.get_secret_value() == "not-a-real-token"
    assert settings.database_url.get_secret_value() == "postgresql://bot:hunter2@db.invalid/rsc"
    assert settings.owner_ids == frozenset({42})
    assert (settings.web_host, settings.web_port) == ("localhost", 8008)
    assert settings.log_level == "INFO"
    assert settings.log_dir == Path("logs")
    assert settings.sentry_dsn is None
    assert settings.sentry_environment == "production"


@pytest.mark.parametrize("missing", list(REQUIRED))
def test_a_missing_required_variable_is_named(env, missing):
    env.delenv(missing)

    with pytest.raises(SettingsError) as excinfo:
        BotSettings.load(env_file=None)

    message = str(excinfo.value)
    assert f"{missing} is not set" in message
    assert "\n" not in message
    assert all(other not in message for other in REQUIRED if other != missing)


def test_every_missing_variable_is_named_at_once(env):
    for name in REQUIRED:
        env.delenv(name)

    with pytest.raises(SettingsError, match="DISCORD_TOKEN, DATABASE_URL and OWNER_IDS are not set"):
        BotSettings.load(env_file=None)


@pytest.mark.parametrize("name", list(REQUIRED))
def test_an_empty_required_variable_counts_as_missing(env, name):
    env.setenv(name, "")

    with pytest.raises(SettingsError, match=f"{name} is not set"):
        BotSettings.load(env_file=None)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("42", {42}), ("1,2", {1, 2}), ("1, 2 3", {1, 2, 3}), (" 7 ", {7})],
)
def test_owner_ids_are_split_on_commas_and_spaces(env, raw, expected):
    env.setenv("OWNER_IDS", raw)

    assert BotSettings.load(env_file=None).owner_ids == frozenset(expected)


@pytest.mark.parametrize("raw", [",", " , "])
def test_owner_ids_with_no_id_stop_startup(env, raw):
    env.setenv("OWNER_IDS", raw)

    with pytest.raises(SettingsError, match="OWNER_IDS is invalid"):
        BotSettings.load(env_file=None)


def test_secrets_stay_out_of_the_repr(env):
    settings = BotSettings.load(env_file=None)

    for text in (repr(settings), str(settings), repr(settings.model_dump())):
        assert "not-a-real-token" not in text
        assert "hunter2" not in text


def test_an_invalid_value_is_named_without_being_echoed(env):
    env.setenv("OWNER_IDS", "pasted-a-secret-here")
    env.setenv("WEB_PORT", "70000")

    with pytest.raises(SettingsError) as excinfo:
        BotSettings.load(env_file=None)

    message = str(excinfo.value)
    assert "OWNER_IDS is invalid" in message
    assert "WEB_PORT is invalid" in message
    assert "pasted-a-secret-here" not in message


def test_log_level_is_case_insensitive_and_checked(env):
    env.setenv("LOG_LEVEL", "debug")
    assert BotSettings.load(env_file=None).log_level == "DEBUG"

    env.setenv("LOG_LEVEL", "loud")
    with pytest.raises(SettingsError, match="LOG_LEVEL is invalid"):
        BotSettings.load(env_file=None)


def test_values_come_from_the_env_file_and_the_environment_wins(env, tmp_path):
    env.delenv("DISCORD_TOKEN")
    env_file = tmp_path / ".env"
    env_file.write_text("DISCORD_TOKEN=from-the-file\nOWNER_IDS=7\nWEB_PORT=9001\nUNRELATED_KEY=ignored\n", encoding="utf-8")

    settings = BotSettings.load(env_file=str(env_file))

    assert settings.discord_token.get_secret_value() == "from-the-file"
    assert settings.web_port == 9001
    assert settings.owner_ids == frozenset({42})
