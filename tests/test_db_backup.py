"""scripts/db_backup.sh, run for real with stand-ins for `docker` and `gcloud` on PATH.

The stand-ins write what they were asked and what they saw to a folder, so each test can read
back what a real database and a real bucket would have received.
"""

import os
import stat
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "db_backup.sh"

FAKE_DOCKER = """#!/bin/bash
echo "$PWD|$*" >> "$FAKE/docker.calls"
case "$*" in
    *pg_dump*)
        # What the previous dump held while this dump was still being written.
        cat "$RSC_BACKUP_DIR/rsc_bot_db.dump" > "$FAKE/previous-during-dump" 2>/dev/null
        printf '%s' "$PG_DUMP_OUTPUT"
        exit "${PG_DUMP_EXIT:-0}"
        ;;
    *pg_restore*)
        cat > "$FAKE/listed"
        exit "${PG_RESTORE_EXIT:-0}"
        ;;
esac
"""

FAKE_GCLOUD = """#!/bin/bash
echo "$*" >> "$FAKE/gcloud.calls"
[ "${GCLOUD_EXIT:-0}" = 0 ] && cat "$3" > "$FAKE/uploaded"
exit "${GCLOUD_EXIT:-0}"
"""


@dataclass
class Backup:
    folder: Path
    fake: Path
    bin: Path

    @property
    def dump(self) -> Path:
        return self.folder / "rsc_bot_db.dump"

    def run(self, **env: str) -> subprocess.CompletedProcess[str]:
        environment = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.folder.parent),
            "RSC_BACKUP_DIR": str(self.folder),
            "FAKE": str(self.fake),
            "PG_DUMP_OUTPUT": "the new dump",
        }
        return subprocess.run([str(SCRIPT)], env=environment | env, capture_output=True, text=True, check=False)

    def calls(self, program: str) -> list[str]:
        calls = self.fake / f"{program}.calls"
        return calls.read_text().splitlines() if calls.exists() else []

    def files(self) -> list[str]:
        return sorted(path.name for path in self.folder.iterdir())

    @property
    def todays_copy(self) -> Path:
        return self.folder / f"rsc_bot_db.{datetime.now().astimezone().date().isoformat()}.dump"


@pytest.fixture
def backup(tmp_path: Path) -> Backup:
    made = Backup(folder=tmp_path / "home" / "backup", fake=tmp_path / "fake", bin=tmp_path / "bin")
    for folder in (made.fake, made.bin):
        folder.mkdir()
    for name, body in (("docker", FAKE_DOCKER), ("gcloud", FAKE_GCLOUD)):
        (made.bin / name).write_text(body)
        (made.bin / name).chmod(0o755)
    return made


@pytest.fixture
def previous(backup: Backup) -> Backup:
    """A backup folder that already holds last week's dump."""
    backup.folder.mkdir(parents=True)
    backup.dump.write_text("the previous dump")
    return backup


class TestASuccessfulBackup:
    def test_the_database_in_the_compose_service_is_dumped_in_custom_format_and_uploaded(self, backup: Backup):
        result = backup.run()

        assert result.returncode == 0, result.stderr
        assert backup.dump.read_text() == "the new dump"
        assert (backup.fake / "uploaded").read_text() == "the new dump"
        assert backup.calls("docker")[0] == f"{REPO}|compose exec -T db pg_dump -U rsc -d rsc --format=custom"
        assert backup.calls("gcloud") == [f"storage cp {backup.dump} gs://rsc-storage-bucket/rsc_bot_db.dump"]

    def test_the_dump_and_the_folder_it_made_are_private_whatever_the_callers_umask(self, backup: Backup):
        old = os.umask(0o022)
        try:
            backup.run()
        finally:
            os.umask(old)

        assert stat.S_IMODE(backup.dump.stat().st_mode) == 0o600
        assert stat.S_IMODE(backup.folder.stat().st_mode) == 0o700

    def test_a_readable_previous_dump_is_replaced_by_a_private_one(self, previous: Backup):
        previous.dump.chmod(0o644)

        previous.run()

        assert previous.dump.read_text() == "the new dump"
        assert stat.S_IMODE(previous.dump.stat().st_mode) == 0o600

    def test_the_previous_dump_is_whole_until_the_new_one_is_complete(self, previous: Backup):
        previous.run()

        assert (previous.fake / "previous-during-dump").read_text() == "the previous dump"
        assert previous.files() == [previous.todays_copy.name, "rsc_bot_db.dump"]

    def test_the_file_is_checked_as_a_dump_before_it_replaces_the_previous_one(self, previous: Backup):
        previous.run()

        assert (previous.fake / "listed").read_text() == "the new dump"


class TestDatedCopies:
    def test_a_run_keeps_a_private_copy_named_for_the_day(self, backup: Backup):
        backup.run()

        assert backup.todays_copy.read_text() == "the new dump"
        assert stat.S_IMODE(backup.todays_copy.stat().st_mode) == 0o600

    def test_an_earlier_days_copy_still_holds_that_days_dump_after_the_next_run(self, previous: Backup):
        yesterday = previous.folder / "rsc_bot_db.2001-01-01.dump"
        os.link(previous.dump, yesterday)

        previous.run()

        assert yesterday.read_text() == "the previous dump"
        assert previous.dump.read_text() == "the new dump"

    def test_only_the_newest_copies_are_kept(self, previous: Backup):
        for day in ("2001-01-01", "2001-01-02", "2001-01-03"):
            (previous.folder / f"rsc_bot_db.{day}.dump").write_text(day)

        result = previous.run(RSC_BACKUP_KEEP="2")

        assert result.returncode == 0, result.stderr
        assert previous.files() == ["rsc_bot_db.2001-01-03.dump", previous.todays_copy.name, "rsc_bot_db.dump"]

    def test_a_second_run_on_the_same_day_replaces_that_days_copy(self, backup: Backup):
        backup.run()
        backup.run(PG_DUMP_OUTPUT="the later dump")

        assert backup.todays_copy.read_text() == "the later dump"
        assert backup.files() == [backup.todays_copy.name, "rsc_bot_db.dump"]

    def test_a_failed_dump_adds_no_copy_and_removes_none(self, previous: Backup):
        old = previous.folder / "rsc_bot_db.2001-01-01.dump"
        old.write_text("an old copy")

        previous.run(PG_DUMP_EXIT="1", RSC_BACKUP_KEEP="0")

        assert previous.files() == ["rsc_bot_db.2001-01-01.dump", "rsc_bot_db.dump"]


class TestAFailedBackup:
    def test_a_dump_that_fails_part_way_keeps_the_previous_dump_and_uploads_nothing(self, previous: Backup):
        result = previous.run(PG_DUMP_OUTPUT="half of a du", PG_DUMP_EXIT="1")

        assert result.returncode != 0
        assert previous.dump.read_text() == "the previous dump"
        assert previous.files() == ["rsc_bot_db.dump"]
        assert previous.calls("gcloud") == []

    def test_output_that_is_not_a_dump_keeps_the_previous_dump_and_uploads_nothing(self, previous: Backup):
        result = previous.run(PG_RESTORE_EXIT="1")

        assert result.returncode != 0
        assert previous.dump.read_text() == "the previous dump"
        assert previous.files() == ["rsc_bot_db.dump"]
        assert previous.calls("gcloud") == []

    def test_a_failed_upload_fails_the_run_and_leaves_the_complete_new_dump_on_disk(self, previous: Backup):
        result = previous.run(GCLOUD_EXIT="1")

        assert result.returncode != 0
        assert previous.dump.read_text() == "the new dump"
        assert not (previous.fake / "uploaded").exists()

    def test_a_first_run_that_fails_leaves_no_dump_behind(self, backup: Backup):
        result = backup.run(PG_DUMP_EXIT="1")

        assert result.returncode != 0
        assert backup.files() == []
