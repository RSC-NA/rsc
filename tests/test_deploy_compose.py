"""compose.yaml, as Docker Compose resolves it. Nothing is started. `docker compose config` only prints the model."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parent.parent
COMPOSE = REPO / "compose.yaml"

ENV = """\
POSTGRES_PASSWORD=compose-check
DISCORD_TOKEN=not-a-token
OWNER_IDS=1
DATABASE_URL=postgresql://rsc:compose-check@127.0.0.1:5432/rsc
WEB_HOST=localhost
STATE_DIRECTORY=/somewhere/on/the/host
"""


def _config(project: Path, *options: str, **env: str) -> dict[str, Any]:
    """The model for a project folder that holds only a `.env`. The compose file is the repository's."""
    docker = shutil.which("docker")
    if docker is None:
        if os.environ.get("CI"):
            pytest.fail("docker is not installed on the CI runner")
        pytest.skip("docker is not installed")
    (project / ".env").write_text(ENV)
    # The project is always named, so this can never be read as a project that is running.
    named = [docker, "compose", "-p", "rsc-compose-check", "--project-directory", str(project), "-f", str(COMPOSE)]
    result = subprocess.run(
        [*named, *options, "config", "--format", "json"],
        capture_output=True,
        text=True,
        check=False,
        # Not the whole environment, so a POSTGRES_PORT or WEB_PORT in the developer's shell cannot change the model.
        env={"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", str(project))} | env,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _published(model: dict[str, Any]) -> dict[str, list[tuple[str | None, str, int]]]:
    return {
        name: [(port.get("host_ip"), port["published"], port["target"]) for port in service.get("ports", [])]
        for name, service in model["services"].items()
    }


pytestmark = pytest.mark.timeout(30)


class TestServices:
    def test_the_database_starts_alone_unless_the_bot_profile_is_named(self, tmp_path):
        assert set(_config(tmp_path)["services"]) == {"db"}
        assert set(_config(tmp_path, "--profile", "bot")["services"]) == {"db", "bot"}

    def test_every_published_port_is_on_the_hosts_loopback(self, tmp_path):
        published = _published(_config(tmp_path, "--profile", "bot"))

        assert published == {"db": [("127.0.0.1", "5432", 5432)], "bot": [("127.0.0.1", "8008", 8008)]}

    def test_the_port_variables_move_the_host_side_only_and_never_off_loopback(self, tmp_path):
        published = _published(_config(tmp_path, "--profile", "bot", POSTGRES_PORT="15432", WEB_PORT="18008"))

        assert published == {"db": [("127.0.0.1", "15432", 5432)], "bot": [("127.0.0.1", "18008", 8008)]}

    def test_a_stop_gives_postgresql_a_minute_to_finish_its_shutdown_checkpoint(self, tmp_path):
        assert _config(tmp_path)["services"]["db"]["stop_grace_period"] == "1m0s"

    def test_the_project_name_is_fixed_in_the_file_so_the_volume_does_not_follow_the_folder_name(self):
        # Compose takes the name from the folder unless the file gives one. `config` cannot show
        # that here, because every run above names its project.
        assert re.findall(r"^name: (\S+)$", COMPOSE.read_text(), flags=re.MULTILINE) == ["rsc-bot"]


class TestBotService:
    @pytest.fixture
    def bot(self, tmp_path) -> dict[str, Any]:
        return _config(tmp_path, "--profile", "bot")["services"]["bot"]

    def test_it_reaches_the_database_by_service_name_whatever_env_says_for_the_host(self, bot):
        assert bot["environment"]["DATABASE_URL"] == "postgresql://rsc:compose-check@db:5432/rsc"
        assert bot["depends_on"]["db"]["condition"] == "service_healthy"

    def test_the_token_and_owners_come_from_env(self, bot):
        assert (bot["environment"]["DISCORD_TOKEN"], bot["environment"]["OWNER_IDS"]) == ("not-a-token", "1")

    def test_the_listener_binds_inside_the_container_on_the_port_that_is_published(self, bot):
        assert (bot["environment"]["WEB_HOST"], bot["environment"]["WEB_PORT"]) == ("0.0.0.0", "8008")  # noqa: S104

    def test_state_and_logs_are_on_named_volumes_whatever_env_says_for_the_host(self, bot):
        mounts = {mount["target"]: (mount["type"], mount["source"]) for mount in bot["volumes"]}

        assert mounts[bot["environment"]["STATE_DIRECTORY"]] == ("volume", "botstate")
        assert mounts[bot["environment"]["LOG_DIR"]] == ("volume", "botlogs")

    def test_the_database_is_migrated_before_the_bot_starts(self, bot):
        assert bot["command"] == ["sh", "-c", "alembic upgrade head && exec python -m rsc"]


def test_the_build_context_is_an_allowlist_that_leaves_env_out():
    patterns = [line for line in (REPO / ".dockerignore").read_text().splitlines() if line and not line.startswith("#")]

    assert patterns[0] == "*"
    assert {pattern for pattern in patterns if pattern.startswith("!")} == {
        "!.python-version",
        "!alembic.ini",
        "!pyproject.toml",
        "!uv.lock",
        "!rsc/",
    }
