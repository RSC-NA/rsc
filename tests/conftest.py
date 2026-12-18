import asyncio
import itertools
import logging
import os
import subprocess
import sys
import uuid
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from dotenv import load_dotenv

import aiohttp
import pytest
import discord

from pydantic import SecretStr

from rsc.api import ApiService
from rsc.core import RSC
from rsc.db import GuildSettings
from rsc.exceptions import ServerError
from rsc.logsetup import LLM_PAYLOAD_LOGGERS, QUIET_LIBRARIES
from rsc.seasons.seasons import SeasonsMixIn

from rscapi import Configuration

from .postgres import database_url, migrated_template, migrated_url, postgres_server, second_store, store  # noqa: F401
from .confirm_fakes import staff  # noqa: F401
from .memory_store import MemoryStore, api_bot
from .update_repos import checkout  # noqa: F401
from .utils import NO_SIGNUP_SEASON_BODY, random_string, generate_discord_id, raw_api_exception

# Add the project root to the path so we can import the modules
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

GUILD_ID = 395806681994493964  # RSC 3v3
NICKM_ID = 138778232802508801  # nickm discord ID
# Defaults to staging. Override to run against a local API instance, which is
# how you test changes that have not been deployed to staging yet:
#   RSC_TEST_API_URL=http://127.0.0.1:8000/api/v1 uv run pytest -m integration
#
# The trailing slash is stripped deliberately. The generated client joins paths
# as `host + "/tiers/"`, so a host ending in "/" requests `/api/v1//tiers/`.
# Staging redirects that away; Django's dev server answers 404, which surfaces
# as every single integration test failing at once.
STAGING_URL = os.getenv("RSC_TEST_API_URL", "https://staging-api.rscna.com/api/v1").rstrip("/")
LEAGUE_ID = 1

# Live API calls need far more headroom than the 10s default used by unit tests.
INTEGRATION_TIMEOUT = 30
# Database tests run `alembic` in a subprocess. The first one in each worker also builds the
# migrated template.
DATABASE_TIMEOUT = 30
# How long to wait when probing whether the staging server is up at all.
HEALTHCHECK_TIMEOUT = 5

# Transport level failures mean the staging server is unreachable, not that the
# code under test is broken. These are reported as skips rather than failures.
TRANSPORT_ERRORS = (aiohttp.ClientError, asyncio.TimeoutError)


@pytest.fixture(scope="session", autouse=True)
def load_env():
    load_dotenv()


def _runs_in_the_project(args, cwd) -> bool:
    """Whether a subprocess is git or uv acting on the project itself, by its working directory or by `git -C`."""
    argv = [os.fspath(part) for part in ([args] if isinstance(args, str | bytes | os.PathLike) else args)]
    if not argv or Path(os.fsdecode(argv[0])).name not in {"git", "uv"}:
        return False
    folders = [cwd or Path.cwd(), *(folder for flag, folder in itertools.pairwise(argv) if flag == "-C")]
    return any(Path(os.fsdecode(folder)).resolve() == project_root.resolve() for folder in folders)


@pytest.fixture(autouse=True)
def keep_the_updater_off_the_project(monkeypatch, tmp_path_factory):
    """`/dev update` ends in `git reset --hard`. No test may run it, or any git or uv command, on the project itself.

    Updater tests build throwaway repositories under `tmp_path`. This fails the test that forgets to.
    It also points the bot's state directory at a folder of the test's own, so a bot built with
    default settings never writes `state/` into the project.
    """
    start = subprocess.Popen.__init__

    def guarded(self, args, *rest, **kwargs):
        if _runs_in_the_project(args, kwargs.get("cwd")):
            raise AssertionError(f"A test ran {args!r} in the project root. Point it at a throwaway repository under tmp_path.")
        start(self, args, *rest, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded)
    # Named, not created. Only a test that writes state makes the folder.
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path_factory.getbasetemp() / f"state-{uuid.uuid4().hex}"))


@pytest.fixture
def clean_logging():
    """Put back every logger `configure_logging()` changes, and close the handlers it opened."""
    touched = ("", "rsc", *QUIET_LIBRARIES, *LLM_PAYLOAD_LOGGERS)
    saved = {name: (logging.getLogger(name).level, list(logging.getLogger(name).handlers)) for name in touched}
    retry_logger = logging.getLogger("aiohttp_retry")
    retry_filters = list(retry_logger.filters)
    yield
    for added in set(retry_logger.filters) - set(retry_filters):
        retry_logger.removeFilter(added)
    for name, (level, handlers) in saved.items():
        logger = logging.getLogger(name)
        for handler in set(logger.handlers) - set(handlers):
            logger.removeHandler(handler)
            handler.close()
        logger.setLevel(level)


def pytest_collection_modifyitems(config, items):
    """Give integration and database tests a longer timeout than the unit suite."""
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(pytest.mark.timeout(INTEGRATION_TIMEOUT))
        elif "postgres_server" in getattr(item, "fixturenames", ()):
            item.add_marker(pytest.mark.timeout(DATABASE_TIMEOUT))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    """Report staging outages as skips instead of failures.

    Only applies to integration tests. A transport error or a 5xx means the
    staging server is unhealthy; neither says anything about our code.
    """
    if "integration" not in item.keywords:
        return (yield)

    try:
        return (yield)
    except TRANSPORT_ERRORS as exc:
        pytest.skip(f"Staging API unreachable: {exc!r}")
    except ServerError as exc:
        pytest.skip(f"Staging API returned HTTP {exc.status}")


@pytest.fixture(scope="session")
def staging_reachable() -> bool:
    """Probe the staging server once per session.

    Any HTTP response (including 401/403) proves the server is up. Only a
    transport failure counts as unreachable.
    """
    try:
        with urllib.request.urlopen(STAGING_URL, timeout=HEALTHCHECK_TIMEOUT):  # noqa: S310
            return True
    except urllib.error.HTTPError:
        return True
    except Exception:
        return False


@pytest.fixture
def mock_guild():
    """Create a mock Discord guild for testing."""
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD_ID
    guild.name = "RSC 3v3"
    guild.icon = MagicMock()
    guild.icon.url = "https://example.com/icon.png"
    guild.text_channels = []
    guild.roles = []
    guild.get_channel = MagicMock(return_value=None)
    guild.get_role = MagicMock(return_value=None)
    guild.get_member = MagicMock(return_value=None)
    return guild


@pytest.fixture
def mock_member():
    """Create a mock Discord member for testing."""
    member = MagicMock(spec=discord.Member)
    member.id = NICKM_ID
    member.name = "nickm"
    member.display_name = "nickm"
    member.mention = f"<@{NICKM_ID}>"
    member.display_avatar = "https://example.com/avatar.png"
    member.guild = MagicMock(spec=discord.Guild)
    member.guild.id = GUILD_ID
    member.roles = []
    return member


@pytest.fixture
def mock_executor():
    """Create a mock Discord member to act as a transaction executor."""
    member = MagicMock(spec=discord.Member)
    member.id = 222222222
    member.name = "Executor"
    member.display_name = "Executor"
    member.mention = "<@222222222>"
    return member


@pytest.fixture
def mock_player_out():
    """Create a mock Discord member to act as a subbed-out player."""
    member = MagicMock(spec=discord.Member)
    member.id = 333333333
    member.name = "PlayerOut"
    member.display_name = "PlayerOut"
    member.mention = "<@333333333>"
    return member


@pytest.fixture
def no_signup_season_lookup():
    """The bot's own `next_signup_season`, against a website where no season is taking sign-ups.

    Goes through the real API client boundary, so a caller under test gets
    whatever the bot makes of that answer.
    """
    saved = SeasonsMixIn.__abstractmethods__
    SeasonsMixIn.__abstractmethods__ = frozenset()
    try:
        seasons = object.__new__(SeasonsMixIn)
    finally:
        SeasonsMixIn.__abstractmethods__ = saved

    async def lookup(guild):
        # Tests bring guilds of their own, so the API is configured for whichever one asks.
        seasons.bot = api_bot(guild.id, league=LEAGUE_ID)
        return await seasons.next_signup_season(guild)

    api = AsyncMock()
    api.seasons_signup_season_retrieve.side_effect = raw_api_exception(404, NO_SIGNUP_SEASON_BODY)
    with patch("rsc.api.ApiClient"), patch("rsc.seasons.seasons.SeasonsApi", return_value=api):
        yield lookup


@pytest.fixture
def api_key() -> str:
    """Get API key from environment variable."""
    key = os.getenv("RSC_API_KEY")
    if not key:
        pytest.skip("RSC_API_KEY environment variable not set")
    return key


@pytest.fixture
def api_url():
    """Get API URL"""
    return STAGING_URL


class MockBot(RSC):
    def __init__(self, guild, api_url: str, api_key: str, league_id: int = LEAGUE_ID):
        # Skip the parent __init__ to avoid dependency issues
        self.bot = MagicMock()

        # The API state is the guild's settings, read by the real service
        self.guild_id = guild.id
        self.store = MemoryStore(guild.id, GuildSettings(api_url=api_url, api_key=SecretStr(api_key), league=league_id))
        self.bot.api = ApiService(self.store.settings)

        # Cache
        self._franchise_cache = {GUILD_ID: []}
        self._team_cache = {GUILD_ID: []}
        self._tier_cache = {GUILD_ID: []}


@pytest.fixture
def rsc_bot(mock_guild, api_url, api_key, staging_reachable) -> RSC:
    if not staging_reachable:
        pytest.skip(f"Staging API is unreachable ({api_url})")
    print()
    return MockBot(mock_guild, api_url, api_key)


@pytest.fixture
def rsc_bot_no_key(mock_guild, staging_reachable, monkeypatch) -> RSC:
    """A bot whose requests carry no API key.

    No settings give a guild that, because a guild without a key has no API at all. So the
    key is dropped where the service configures its client.
    """
    if not staging_reachable:
        pytest.skip(f"Staging API is unreachable ({STAGING_URL})")
    monkeypatch.setattr("rsc.api.Configuration", lambda *, host, **_: Configuration(host=host))

    return MockBot(mock_guild, STAGING_URL, "never sent")


@pytest.fixture
def rsc_bot_invalid_key(mock_guild, staging_reachable) -> RSC:
    """Testable version of MemberMixIn with minimal dependencies."""
    if not staging_reachable:
        pytest.skip(f"Staging API is unreachable ({STAGING_URL})")

    return MockBot(mock_guild, STAGING_URL, "invalid_key")


@pytest.fixture(scope="function")
def generated_discord_member():
    member = MagicMock(spec=discord.Member)
    member.id = generate_discord_id()
    name = random_string()
    member.name = name
    member.display_name = name
    member.mention = f"<@{member.id}>"
    member.tracker_link = f"https://rocketleague.tracker.network/rocket-league/profile/steam/{name}/overview"
    return member
