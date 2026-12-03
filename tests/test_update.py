"""`Updater`, the logic behind `/dev update`, run with real git on throwaway repositories.

`uv`, the preflight and the migration are stand-in scripts (tests/update_repos.py), so each test
chooses which step fails. Nothing here touches the project's own checkout.
"""

import dataclasses
import logging
from pathlib import Path

import pytest
from pydantic import SecretStr

from rsc import bootguard
from rsc.bootguard import PendingUpdate, UpdateState
from rsc.config import BotSettings
from rsc.update import (
    Change,
    DetachedHead,
    DirtyCheckout,
    Diverged,
    MissingTools,
    NoCheckout,
    PythonVersionChanged,
    Report,
    Restarting,
    Status,
    Step,
    StepFailed,
    SyncRecord,
    Updater,
    AlreadyCurrent,
    compare_url,
    describe,
    report,
    scrub,
    secrets_of,
    started_by_service_manager,
    status_of,
    tail,
)

from .postgres import REPO
from .update_repos import Checkout, git

DATABASE_URL = "postgresql://bot:hunter2%21@db.invalid/rsc"
PASSWORD = "hunter2!"
CHANNEL, OWNER = 11, 1001


def _updater(checkout: Checkout, **changes) -> Updater:
    updater = Updater(
        repo=checkout.repo,
        state_dir=checkout.state,
        database_url=DATABASE_URL,
        secrets=("the-token", DATABASE_URL, "hunter2%21", PASSWORD),
        find_tools=lambda: checkout.tools,
        clock=lambda: 1_800_000_000.0,
    )
    return dataclasses.replace(updater, **changes)


async def _planned(updater: Updater) -> Change:
    plan = await updater.plan()
    assert isinstance(plan, Change), plan
    return plan


async def _apply(updater: Updater, change: Change) -> Restarting | StepFailed:
    return await updater.apply(change, channel_id=CHANNEL, requested_by=OWNER)


class TestWhereItRuns:
    def test_the_updater_under_test_is_never_the_projects_own_checkout(self, checkout: Checkout):
        """The last resort of an update is `git reset --hard`. conftest.py also fails any git or uv run in the project."""
        repo = _updater(checkout).repo.resolve()

        assert repo != REPO
        assert REPO not in repo.parents
        assert repo not in REPO.parents


class TestPlan:
    async def test_a_checkout_level_with_origin_is_already_up_to_date(self, checkout: Checkout):
        head = checkout.head()

        plan = await _updater(checkout).plan()

        assert plan == AlreadyCurrent("master", head)
        assert describe(plan) == f"Already up to date. `master` is at `{head[:7]}`."
        assert checkout.head() == head
        assert checkout.calls() == []
        assert checkout.recorded() is None

    async def test_new_commits_are_listed_and_nothing_is_changed_yet(self, checkout: Checkout):
        old = checkout.head()
        checkout.push({"rsc/feature.py": "x = 1\n"}, "Add a feature")
        new = checkout.push({"rsc/feature.py": "x = 2\n"}, "Fix the feature")

        plan = await _updater(checkout).plan()

        assert plan == Change(
            branch="master",
            old=old,
            new=new,
            subjects=(f"{new[:7]} Fix the feature", f"{git(checkout.upstream, 'rev-parse', 'HEAD~1')[:7]} Add a feature"),
            dependencies_changed=False,
            schema_changed=False,
            compare_url=None,
        )
        assert checkout.head() == old
        assert checkout.status() == ""
        assert checkout.calls() == []
        assert checkout.recorded() is None

    @pytest.mark.parametrize(
        ("name", "dependencies", "schema"),
        [
            ("uv.lock", True, False),
            ("pyproject.toml", True, False),
            ("rsc/db/migrations/versions/0002_more.py", False, True),
            ("rsc/db/migrations/env.py", False, False),
            ("docs/uv.lock", False, False),
        ],
    )
    async def test_it_says_whether_dependencies_or_the_schema_change(self, checkout: Checkout, name, dependencies, schema):
        checkout.push({name: "changed\n"})

        plan = await _planned(_updater(checkout))

        assert (plan.dependencies_changed, plan.schema_changed) == (dependencies, schema)

    async def test_a_change_of_python_version_is_refused_because_uv_would_rebuild_the_running_environment(self, checkout: Checkout):
        old = checkout.head()
        checkout.push({"rsc/feature.py": "x = 1\n"}, "Add a feature")
        checkout.push({".python-version": "3.12.1\n"}, "Move to Python 3.12")
        new = checkout.push({"rsc/feature.py": "x = 2\n"}, "Fix the feature")

        plan = await _updater(checkout).plan()

        assert plan == PythonVersionChanged("master", new)
        assert describe(plan) == (
            f"Not updated. `origin/master` at `{new[:7]}` changes `.python-version`, and `uv sync` would rebuild the "
            "virtual environment the bot is running from. Update on the host instead. Stop the bot, run `git pull` and "
            "`uv sync --locked`, then start the bot."
        )
        assert checkout.head() == old
        assert checkout.status() == ""
        assert checkout.calls() == []
        assert checkout.recorded() is None

    async def test_merge_commits_are_left_out_of_the_list(self, checkout: Checkout):
        git(checkout.upstream, "checkout", "-b", "side")
        checkout.push({"side.txt": "side\n"}, "Work on a branch")
        git(checkout.upstream, "checkout", "master")
        git(checkout.upstream, "merge", "--no-ff", "side", "-m", "Merge pull request #1")
        git(checkout.upstream, "push", "origin", "master")

        plan = await _planned(_updater(checkout))

        assert [subject.split(" ", 1)[1] for subject in plan.subjects] == ["Work on a branch"]

    async def test_a_dirty_tree_is_refused_whether_the_change_is_tracked_or_not(self, checkout: Checkout):
        old = checkout.head()
        checkout.push({"rsc/feature.py": "x = 1\n"})
        (checkout.repo / "README.md").write_text("edited on the host\n")
        (checkout.repo / "notes.txt").write_text("left behind\n")

        plan = await _updater(checkout).plan()

        assert isinstance(plan, DirtyCheckout)
        assert sorted(line.split()[-1] for line in plan.files) == ["README.md", "notes.txt"]
        assert describe(plan).startswith("Not updated. The checkout has changes that are not committed")
        assert "notes.txt" in describe(plan)
        assert checkout.head() == old
        assert (checkout.repo / "README.md").read_text() == "edited on the host\n"

    async def test_a_detached_head_is_refused_because_there_is_no_branch_to_follow(self, checkout: Checkout):
        checkout.push({"rsc/feature.py": "x = 1\n"})
        old = checkout.head()
        git(checkout.repo, "checkout", "--detach")

        plan = await _updater(checkout).plan()

        assert plan == DetachedHead()
        assert "detached HEAD" in describe(plan)
        assert checkout.head() == old

    async def test_diverged_history_is_refused(self, checkout: Checkout):
        checkout.push({"rsc/feature.py": "x = 1\n"}, "Upstream work")
        (checkout.repo / "local.txt").write_text("committed on the host\n")
        git(checkout.repo, "add", "-A")
        git(checkout.repo, "commit", "-m", "A commit made on the host")
        local = checkout.head()

        plan = await _updater(checkout).plan()

        assert plan == Diverged("master", local, git(checkout.upstream, "rev-parse", "HEAD"))
        assert describe(plan).startswith(f"Not updated. History diverged. `master` is at `{local[:7]}`")
        assert checkout.head() == local

    async def test_a_checkout_ahead_of_origin_is_refused_too(self, checkout: Checkout):
        (checkout.repo / "local.txt").write_text("committed on the host\n")
        git(checkout.repo, "add", "-A")
        git(checkout.repo, "commit", "-m", "A commit made on the host")

        plan = await _updater(checkout).plan()

        assert isinstance(plan, Diverged)

    async def test_a_fetch_that_fails_changes_nothing_and_shows_what_git_said(self, checkout: Checkout, tmp_path):
        old = checkout.head()
        git(checkout.repo, "remote", "set-url", "origin", str(tmp_path / "gone.git"))

        plan = await _updater(checkout).plan()

        assert isinstance(plan, StepFailed)
        assert (plan.step, plan.restored_to) == (Step.FETCH, None)
        assert "gone.git" in plan.output
        assert describe(plan).startswith("Not updated. `git fetch` failed and nothing was changed.\n```\n")
        assert checkout.head() == old
        assert checkout.recorded() is None

    async def test_a_bot_with_no_checkout_is_told_to_get_a_new_image_before_git_or_uv_is_looked_for(self, tmp_path, checkout: Checkout):
        """A container image holds the code and no `.git`, and has neither program."""
        (tmp_path / "plain").mkdir()

        def find() -> bootguard.Tools:
            raise bootguard.MissingToolsError(["git", "uv"])

        plan = await _updater(checkout, repo=tmp_path / "plain", find_tools=find).plan()

        assert plan == NoCheckout()
        assert "pulling or building a new image" in describe(plan)

    async def test_a_missing_program_is_reported_before_anything_runs(self, checkout: Checkout):
        def find() -> bootguard.Tools:
            raise bootguard.MissingToolsError(["uv"])

        plan = await _updater(checkout, find_tools=find).plan()

        assert plan == MissingTools(("uv",))
        assert describe(plan) == "Not updated. `uv` is not on the bot's `PATH`. An update needs `git` and `uv`."

    async def test_the_branch_followed_is_the_one_checked_out(self, checkout: Checkout):
        git(checkout.upstream, "checkout", "-b", "staging")
        staged = checkout.push({"rsc/staged.py": "x = 1\n"}, "Only on staging")
        git(checkout.upstream, "checkout", "master")
        on_master = checkout.push({"rsc/main.py": "x = 1\n"}, "Only on master")
        git(checkout.repo, "fetch", "origin")
        git(checkout.repo, "checkout", "-b", "staging", "--track", "origin/staging")
        git(checkout.repo, "reset", "--hard", "HEAD~1")

        plan = await _planned(_updater(checkout))

        assert (plan.branch, plan.new) == ("staging", staged)
        assert plan.new != on_master

    async def test_a_github_origin_gets_a_compare_link(self, checkout: Checkout):
        old = checkout.head()
        new = checkout.push({"rsc/feature.py": "x = 1\n"})
        git(checkout.repo, "remote", "set-url", "origin", "https://github.com/example/bot.git")
        # git fetches from the local repository while the configured URL stays the GitHub one.
        git(checkout.repo, "config", f"url.{checkout.origin}.insteadOf", "https://github.com/example/bot.git")

        plan = await _planned(_updater(checkout))

        assert plan.compare_url == f"https://github.com/example/bot/compare/{old}...{new}"
        assert f"<https://github.com/example/bot/compare/{old}...{new}>" in describe(plan)


class TestApply:
    async def test_a_fast_forward_runs_every_step_and_leaves_the_record_for_the_restart(self, checkout: Checkout):
        old = checkout.head()
        new = checkout.push({"rsc/feature.py": "x = 1\n", "uv.lock": "lock two\n"}, "Add a feature")
        updater = _updater(checkout)
        change = await _planned(updater)

        outcome = await _apply(updater, change)

        assert outcome == Restarting(change)
        assert checkout.head() == new
        assert checkout.status() == ""
        assert checkout.calls() == ["uv sync --locked", "python -m rsc --check", "python -m alembic upgrade head"]
        assert checkout.recorded() == PendingUpdate(
            channel_id=CHANNEL,
            requested_by=OWNER,
            old_sha=old,
            new_sha=new,
            started_at=1_800_000_000.0,
            commits=1,
            dependencies_changed=True,
            schema_changed=False,
            compare_url=None,
            state=UpdateState.RESTARTING,
            boot_attempts=0,
        )
        assert describe(outcome) == f"Every step passed. Restarting on `{new[:7]}` now. The report follows in this channel."

    @pytest.mark.parametrize(
        ("broken", "step", "ran"),
        [
            ("uv", Step.SYNC, ["uv sync --locked", "uv sync --locked"]),
            ("rsc", Step.PREFLIGHT, ["uv sync --locked", "python -m rsc --check", "uv sync --locked"]),
            ("alembic", Step.MIGRATE, ["uv sync --locked", "python -m rsc --check", "python -m alembic upgrade head", "uv sync --locked"]),
        ],
    )
    async def test_a_step_that_fails_puts_the_old_commit_and_its_environment_back(self, checkout: Checkout, broken, step, ran):
        old = checkout.head()
        checkout.push({"rsc/feature.py": "x = 1\n", "uv.lock": "lock two\n"})
        checkout.fail(broken, f"the {broken} step said no", once=True)
        updater = _updater(checkout)

        outcome = await _apply(updater, await _planned(updater))

        assert outcome == StepFailed(step, f"the {broken} step said no", restored_to=old, restore_problem=None)
        assert checkout.head() == old
        assert checkout.status() == ""
        assert not (checkout.repo / "rsc" / "feature.py").exists()
        assert (checkout.repo / "uv.lock").read_text() == "lock one\n"
        assert checkout.calls() == ran
        assert checkout.recorded() is None
        assert describe(outcome) == (
            f"The update failed at `{step.value}` and was rolled back to `{old[:7]}`. "
            f"The bot is still running the code it had.\n```\nthe {broken} step said no\n```"
        )

    async def test_the_update_can_be_run_again_after_a_failed_one(self, checkout: Checkout):
        new = checkout.push({"rsc/feature.py": "x = 1\n"})
        checkout.fail("rsc", "SyntaxError: invalid syntax", once=True)
        updater = _updater(checkout)
        assert isinstance(await _apply(updater, await _planned(updater)), StepFailed)

        outcome = await _apply(updater, await _planned(updater))

        assert isinstance(outcome, Restarting)
        assert checkout.head() == new

    async def test_a_rollback_that_cannot_finish_says_so_and_leaves_the_record_for_the_next_start(self, checkout: Checkout):
        old = checkout.head()
        checkout.push({"rsc/feature.py": "x = 1\n"})
        checkout.fail("uv", "error: no network")
        updater = _updater(checkout)

        outcome = await _apply(updater, await _planned(updater))

        assert isinstance(outcome, StepFailed)
        assert (outcome.step, outcome.restored_to) == (Step.SYNC, old)
        assert outcome.restore_problem is not None and "`uv sync --locked` failed" in outcome.restore_problem
        assert checkout.head() == old
        recorded = checkout.recorded()
        assert recorded is not None
        assert (recorded.state, recorded.reason) == (UpdateState.ROLLING_BACK, "`uv sync --locked` failed.")
        assert "the rollback to" in describe(outcome) and "did not finish" in describe(outcome)

        checkout.mend("uv")
        assert bootguard.guard_start(checkout.state, checkout.repo, lambda: checkout.tools) is True
        finished = checkout.recorded()
        assert finished is not None and finished.state is UpdateState.ROLLED_BACK

    async def test_a_state_directory_that_cannot_be_written_stops_the_update_before_the_checkout_changes(self, checkout: Checkout):
        old = checkout.head()
        checkout.push({"rsc/feature.py": "x = 1\n"})
        checkout.state.write_text("a file where the folder should be")
        updater = _updater(checkout)

        outcome = await _apply(updater, await _planned(updater))

        assert isinstance(outcome, StepFailed)
        assert (outcome.step, outcome.restored_to) == (Step.RECORD, None)
        assert checkout.head() == old
        assert checkout.calls() == []
        assert describe(outcome).startswith("Not updated. `writing the update record` failed and nothing was changed.")

    async def test_the_record_says_applying_while_the_steps_run(self, checkout: Checkout):
        """A bot killed half way through is found by its next start, which puts the old commit back."""
        checkout.push({"rsc/feature.py": "x = 1\n"})
        seen: list[UpdateState] = []

        def watching(argv, *, cwd, timeout, env=None):
            if "sync" in argv:
                recorded = checkout.recorded()
                assert recorded is not None
                seen.append(recorded.state)
            return bootguard.run_command(argv, cwd=cwd, timeout=timeout, env=env)

        updater = _updater(checkout, run=watching)

        await _apply(updater, await _planned(updater))

        assert seen == [UpdateState.APPLYING]


class TestWithoutAServiceManager:
    """A bot started in a terminal or under a debugger. Nothing starts it again after an update stops it."""

    @pytest.mark.parametrize(
        ("environ", "supervised"),
        [({"INVOCATION_ID": "0f4c2d9e8b1a4c6f9d2e7a5b3c1d0e9f"}, True), ({}, False), ({"INVOCATION_ID": ""}, False)],
    )
    def test_only_a_bot_that_systemd_started_expects_to_be_started_again(self, checkout: Checkout, environ, supervised):
        settings = BotSettings(
            discord_token=SecretStr("the-token"),
            database_url=SecretStr(DATABASE_URL),
            owner_ids=frozenset({OWNER}),
            state_directory=checkout.state,
            _env_file=None,
        )

        assert started_by_service_manager(environ) is supervised
        assert Updater.for_settings(checkout.repo, settings, environ).supervised is supervised

    async def test_the_replies_say_the_bot_stops_and_has_to_be_started_by_hand(self, checkout: Checkout):
        new = checkout.push({"rsc/feature.py": "x = 1\n"})
        updater = _updater(checkout, supervised=False)

        plan = await _planned(updater)
        outcome = await updater.apply(plan, channel_id=CHANNEL, requested_by=OWNER)

        assert describe(plan).endswith(
            "Installing, checking and migrating now. The bot stops when every step passes. "
            "No service manager runs it here, so you start it again yourself."
        )
        assert isinstance(outcome, Restarting)
        assert describe(outcome) == (
            f"Every step passed. `{new[:7]}` is installed and the bot is stopping now. No service manager runs it here, "
            "so start it again yourself. The report follows in this channel when it starts."
        )
        assert checkout.recorded_or_fail().state is UpdateState.RESTARTING

    async def test_a_bot_under_a_service_manager_keeps_the_restart_wording(self, checkout: Checkout):
        checkout.push({"rsc/feature.py": "x = 1\n"})

        plan = await _planned(_updater(checkout, supervised=True))

        assert describe(plan).endswith("Installing, checking and migrating now. The bot restarts when every step passes.")


class TestSubprocessHygiene:
    async def test_no_subprocess_is_given_the_token_and_only_the_migration_gets_the_database_url(self, checkout: Checkout, monkeypatch):
        monkeypatch.setenv("DISCORD_TOKEN", "the-token")
        monkeypatch.setenv("DATABASE_URL", "postgresql://from-the-shell.invalid/other")
        monkeypatch.setenv("UV_NO_DEV", "1")
        checkout.push({"rsc/feature.py": "x = 1\n"})
        updater = _updater(checkout)

        assert isinstance(await _apply(updater, await _planned(updater)), Restarting)

        environments = {name: checkout.environment_of(name) for name in ("git", "uv", "rsc", "alembic")}
        assert all("DISCORD_TOKEN" not in environment for environment in environments.values())
        assert all("the-token" not in environment.values() for environment in environments.values())
        assert [name for name, environment in environments.items() if "DATABASE_URL" in environment] == ["alembic"]
        assert environments["alembic"]["DATABASE_URL"] == DATABASE_URL
        # uv's own switches reach uv, so the operator chooses the dependency groups.
        assert environments["uv"]["UV_NO_DEV"] == "1"

    @pytest.mark.parametrize("leak", [DATABASE_URL, f"password authentication failed for {PASSWORD}", "sent hunter2%21 on the wire"])
    async def test_a_database_password_in_a_commands_output_never_reaches_the_reply_or_the_log(self, checkout: Checkout, caplog, leak):
        checkout.push({"rsc/feature.py": "x = 1\n"})
        checkout.fail("alembic", f"sqlalchemy.exc.OperationalError: {leak}", once=True)
        updater = _updater(checkout)

        with caplog.at_level(logging.DEBUG):
            outcome = await _apply(updater, await _planned(updater))

        assert isinstance(outcome, StepFailed)
        for text in (outcome.output, describe(outcome), caplog.text):
            assert "hunter2" not in text
        assert "sqlalchemy.exc.OperationalError" in describe(outcome)
        assert "[redacted]" in describe(outcome)

    def test_the_secrets_are_every_secret_setting_and_the_password_as_written_and_decoded(self):
        settings = BotSettings(
            discord_token=SecretStr("the-token"), database_url=SecretStr(DATABASE_URL), owner_ids=frozenset({1}), _env_file=None
        )

        assert set(secrets_of(settings)) == {"the-token", DATABASE_URL, "hunter2%21", PASSWORD}
        assert (
            scrub(f"token the-token url {DATABASE_URL} pw {PASSWORD}", secrets_of(settings))
            == "token [redacted] url [redacted] pw [redacted]"
        )

    def test_only_the_end_of_a_long_output_is_shown_and_it_cannot_close_the_code_block(self):
        output = "\n".join(f"line {number} " + "x" * 200 for number in range(100)) + "\n```\nlast line"

        shown = tail(output)

        assert shown.endswith("last line")
        assert len(shown) <= 1200
        assert "```" not in shown
        assert "line 10 " not in shown

    def test_a_secret_cut_in_half_by_the_tail_is_still_removed(self):
        output = "x" * 1190 + f" {PASSWORD} trailing"

        assert "hunter" not in tail("\n" + output, (PASSWORD,))


class TestCompareLink:
    @pytest.mark.parametrize(
        "remote",
        [
            "https://github.com/RSC-NA/rsc.git",
            "https://github.com/RSC-NA/rsc",
            "https://github.com/RSC-NA/rsc/",
            "git@github.com:RSC-NA/rsc.git",
            "ssh://git@github.com/RSC-NA/rsc.git",
            "https://a-user:a-password@github.com/RSC-NA/rsc.git\n",
        ],
    )
    def test_a_github_remote_in_any_form_gives_the_same_link_with_no_credentials(self, remote):
        assert compare_url(remote, "abc", "def") == "https://github.com/RSC-NA/rsc/compare/abc...def"

    @pytest.mark.parametrize("remote", ["/srv/git/rsc.git", "https://gitlab.com/RSC-NA/rsc.git", "https://github.com.evil.example/a/b", ""])
    def test_any_other_remote_gives_no_link(self, remote):
        assert compare_url(remote, "abc", "def") is None


def _pending(**changes) -> PendingUpdate:
    pending = PendingUpdate(
        channel_id=CHANNEL,
        requested_by=OWNER,
        old_sha="a" * 40,
        new_sha="b" * 40,
        started_at=1_800_000_000.0,
        commits=3,
        dependencies_changed=False,
        schema_changed=False,
        state=UpdateState.RESTARTING,
        boot_attempts=1,
    )
    return dataclasses.replace(pending, **changes)


class TestReportText:
    def test_a_finished_update_says_what_changed_and_how_long_the_restart_took(self):
        pending = _pending(dependencies_changed=True, schema_changed=True, compare_url="https://github.com/RSC-NA/rsc/compare/a...b")

        found = report(pending, now=1_800_000_021.4, sync=SyncRecord.CURRENT)

        assert found == Report(
            channel_id=CHANNEL,
            requested_by=OWNER,
            text=(
                "<@1001> Updated `aaaaaaa..bbbbbbb`, 3 commits. The restart took 21 s.\n"
                "<https://github.com/RSC-NA/rsc/compare/a...b>\n"
                "Dependencies changed and were installed. A database migration ran.\n"
                "The command list matches the last sync."
            ),
            status=Status.OK,
        )

    def test_one_commit_is_singular_and_no_link_is_shown_without_one(self):
        found = report(_pending(commits=1), now=1_800_000_005.0, sync=SyncRecord.CURRENT)

        assert found is not None
        assert found.text.splitlines() == [
            "<@1001> Updated `aaaaaaa..bbbbbbb`, 1 commit. The restart took 5 s.",
            "No dependency changed. No migration ran.",
            "The command list matches the last sync.",
        ]

    def test_a_changed_command_list_asks_for_a_sync(self):
        found = report(_pending(), now=1_800_000_005.0, sync=SyncRecord.STALE)

        assert found is not None
        assert found.text.splitlines()[-1] == "The command list differs from the last sync. Run `/dev sync`."
        assert found.status is Status.OK

    def test_with_no_sync_on_record_it_says_so(self):
        found = report(_pending(), now=1_800_000_005.0, sync=SyncRecord.UNKNOWN)

        assert found is not None
        assert found.text.splitlines()[-1] == "There is no record of a command sync. Run `/dev sync` if a command changed."

    def test_a_build_that_would_not_start_is_reported_as_rolled_back_with_the_reason(self):
        pending = _pending(
            state=UpdateState.ROLLED_BACK,
            boot_attempts=3,
            reason="It did not come up in 2 starts.",
            last_error="OSError: `connection` refused",
        )

        found = report(pending, now=1_800_000_060.0, sync=SyncRecord.STALE)

        assert found == Report(
            channel_id=CHANNEL,
            requested_by=OWNER,
            text=(
                "<@1001> The update to `bbbbbbb` failed to start and was rolled back to `aaaaaaa`.\n"
                "Reason: It did not come up in 2 starts.\n"
                "Last error: `OSError:  connection  refused`"
            ),
            status=Status.FAILED,
        )

    def test_an_update_that_never_reached_a_start_did_not_finish(self):
        pending = _pending(state=UpdateState.ROLLED_BACK, boot_attempts=0, reason="The bot stopped while the update was being applied.")

        found = report(pending, now=1_800_000_060.0, sync=SyncRecord.CURRENT)

        assert found is not None
        assert found.text == (
            "<@1001> The update to `bbbbbbb` did not finish and was rolled back to `aaaaaaa`.\n"
            "Reason: The bot stopped while the update was being applied."
        )
        assert found.status is Status.FAILED

    @pytest.mark.parametrize("state", [UpdateState.APPLYING, UpdateState.ROLLING_BACK])
    def test_an_update_still_in_progress_has_no_report(self, state):
        assert report(_pending(state=state), now=1_800_000_060.0, sync=SyncRecord.CURRENT) is None


CHANGE = Change("master", "a" * 40, "b" * 40, ("bbbbbbb Fix the feature",), False, False, None)


class TestStatus:
    @pytest.mark.parametrize("outcome", [AlreadyCurrent("master", "a" * 40), Restarting(CHANGE)])
    def test_up_to_date_and_restarting_are_good_news(self, outcome):
        assert status_of(outcome) is Status.OK

    def test_a_plan_is_still_in_progress(self):
        assert status_of(CHANGE) is Status.IN_PROGRESS

    @pytest.mark.parametrize(
        "outcome",
        [
            NoCheckout(),
            MissingTools(("uv",)),
            DetachedHead(),
            DirtyCheckout((" M rsc/core.py",)),
            Diverged("master", "a" * 40, "b" * 40),
            PythonVersionChanged("master", "b" * 40),
            StepFailed(Step.FETCH, "fatal: unable to access"),
            StepFailed(Step.PREFLIGHT, "SyntaxError", restored_to="a" * 40),
            StepFailed(Step.SYNC, "error", restored_to="a" * 40, restore_problem="git reset failed"),
        ],
    )
    def test_every_refusal_and_failed_step_is_a_failure(self, outcome):
        assert status_of(outcome) is Status.FAILED


class TestPlanText:
    def test_the_plan_lists_the_commits_and_what_will_run(self):
        change = Change("master", "a" * 40, "b" * 40, ("bbbbbbb Fix the feature", "ccccccc Add a feature"), True, False, None)

        assert describe(change) == (
            "Updating `master` from `aaaaaaa` to `bbbbbbb`, 2 commits.\n"
            "```\nbbbbbbb Fix the feature\nccccccc Add a feature\n```\n"
            "Dependencies change, so `uv sync` installs them. The database schema does not change.\n"
            "Installing, checking and migrating now. The bot restarts when every step passes."
        )

    def test_a_long_list_is_capped_and_fits_a_discord_message(self):
        subjects = tuple(f"{number:07x} " + "a very long subject " * 20 for number in range(60))
        change = Change("master", "a" * 40, "b" * 40, subjects, False, True, "https://github.com/RSC-NA/rsc/compare/a...b")

        text = describe(change)

        assert "60 commits" in text
        assert "and 45 more" in text
        assert len(text) < 2000


def test_every_step_that_runs_a_program_has_a_time_limit(checkout: Checkout):
    from rsc.update import TIMEOUTS  # noqa: PLC0415

    assert set(TIMEOUTS) == set(Step) - {Step.RECORD}
    assert all(0 < limit <= 600 for limit in TIMEOUTS.values())
    assert Path(checkout.tools.git).exists()
