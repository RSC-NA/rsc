"""The process settings the bot reads once at startup, from the environment and a `.env` file.

Per-guild settings live in PostgreSQL (`rsc.db`). These are the few values the process needs
before it can reach the database or Discord.
"""

from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from rsc import bootguard

LogLevelName = Literal["CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"]


class SettingsError(Exception):
    """The environment cannot start the bot. The message is one line for the operator and holds no values."""


class BotSettings(BaseSettings):
    # Empty counts as unset, so `DISCORD_TOKEN=` is reported as missing instead of logging in with "".
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", env_ignore_empty=True, extra="ignore", frozen=True)

    discord_token: SecretStr
    # Holds the database password, so it is kept out of reprs like the token.
    database_url: SecretStr
    # Comma or space separated Discord user IDs. Only these users pass the bot owner checks.
    owner_ids: Annotated[frozenset[int], NoDecode]

    log_dir: Path = Path("logs")
    # Small files the bot keeps between restarts: the update in progress and the last command sync.
    # systemd sets STATE_DIRECTORY for a unit with `StateDirectory=`.
    state_directory: Path = bootguard.DEFAULT_STATE_DIRECTORY
    log_level: LogLevelName = "INFO"
    web_host: str = "localhost"
    web_port: int = Field(default=8008, ge=0, le=65535)
    sentry_dsn: str | None = None
    sentry_environment: str = "production"
    sentry_release: str | None = None

    @field_validator("owner_ids", mode="before")
    @classmethod
    def _split_owner_ids(cls, value: object) -> object:
        if isinstance(value, str):
            return value.replace(",", " ").split()
        if isinstance(value, int):
            return [value]
        return value

    @field_validator("owner_ids")
    @classmethod
    def _require_an_owner(cls, value: frozenset[int]) -> frozenset[int]:
        if not value:
            raise ValueError("list at least one Discord user ID")
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @classmethod
    def load(cls, env_file: str | None = ".env") -> Self:
        """Read the environment and `env_file`. Raises `SettingsError` naming each variable that is missing or invalid."""
        # The update guard reads this one value before pydantic is imported. Taking it from the same
        # function means the guard and the bot cannot disagree about where the state files are.
        state_directory = bootguard.state_directory(env_file=Path(env_file) if env_file else None)
        try:
            return cls(_env_file=env_file, state_directory=state_directory)
        except ValidationError as exc:
            raise SettingsError(_describe(exc)) from None


def _describe(exc: ValidationError) -> str:
    # Built from the variable names and pydantic's messages only. The rejected input is never included,
    # because it can be a token or a database password.
    missing = [_variable(error["loc"]) for error in exc.errors() if error["type"] == "missing"]
    invalid = [f"{_variable(error['loc'])} is invalid ({error['msg']})" for error in exc.errors() if error["type"] != "missing"]
    problems = [f"{_join(missing)} {'is' if len(missing) == 1 else 'are'} not set"] if missing else []
    return (
        f"Cannot start the bot. {'. '.join(problems + invalid)}. Fix the environment or the .env file, as docs/configuration.md describes."
    )


def _variable(loc: tuple[int | str, ...]) -> str:
    return str(loc[0]).upper() if loc else "The environment"


def _join(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
