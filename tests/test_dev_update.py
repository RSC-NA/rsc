"""`/dev update` and the report after the restart, driven through discord.py with no Discord connection."""

import asyncio
import logging
import os
import stat
import subprocess
import sys
import threading
from unittest.mock import MagicMock

import discord
import pytest
from discord.ext import commands
from discord.webhook.async_ import AsyncWebhookAdapter
from pydantic import SecretStr
from sqlalchemy.engine import URL

from rsc import bootguard
from rsc.bootguard import PENDING_UPDATE_FILE, UpdateState
from rsc.bot import COG_EXTENSION, DEV_EXTENSION, SYNCED_HASH_FILE, RSCBot
from rsc.config import BotSettings
from rsc.const import RSC_COG_NAME
from rsc.launch import Stopped, serve
from rsc.tree import command_list_hash
from rsc.update import SyncRecord, Updater, secrets_of

from .discord_wire import CHANNEL_ID, Card, connect_wire, deliver_interaction, running_commands, slash_command
from .postgres import REPO
from .update_repos import Checkout

OWNER_ID = 1001
MEMBER_ID = 2002
TOKEN = "the-token"
OFFLINE_DATABASE = "postgresql://bot:hunter2@offline.invalid/offline"


def _bot(checkout: Checkout, database_url: str = OFFLINE_DATABASE, *, updates: bool = True, **updater_changes) -> RSCBot:
    settings = BotSettings(
        discord_token=SecretStr(TOKEN),
        database_url=SecretStr(database_url),
        owner_ids=frozenset({OWNER_ID}),
        web_port=0,
        state_directory=checkout.state,
        _env_file=None,
    )
    updater = Updater(
        repo=checkout.repo,
        state_dir=checkout.state,
        database_url=database_url,
        secrets=secrets_of(settings),
        find_tools=lambda: checkout.tools,
        **updater_changes,
    )
    return RSCBot(settings, updater=updater if updates else None)


@pytest.fixture
async def bot(checkout: Checkout):
    """A bot with only the `/dev` commands loaded, which is all an update needs. It never touches its database."""
    bot = _bot(checkout)
    async with bot:
        await bot.load_extension(DEV_EXTENSION)
        yield bot


def _update(user_id: int = OWNER_ID):
    """`/dev update` as Discord sends it, which includes the channel it was run in."""
    return slash_command("dev", "update", user_id=user_id) | {"channel": {"id": str(CHANNEL_ID), "type": 1, "recipients": []}}


GREEN, BLURPLE, RED = discord.Colour.green(), discord.Colour.blurple(), discord.Colour.red()


def _card(text: str, colour: discord.Colour) -> Card:
    """A message about an update as the channel sees it: the one title, the text, a stripe, and never private."""
    return Card(title="Bot update", body=(text,), colour=colour, ephemeral=False)


def _replies(wire) -> list[Card]:
    return [request.card for request in wire.to("/webhooks/")]


def _channel_messages(wire) -> list[Card]:
    return [request.card for request in wire.to(f"/channels/{CHANNEL_ID}/messages")]


async def _ready(bot: RSCBot) -> None:
    """Deliver READY the way the gateway does, and wait for the handlers."""
    bot.dispatch("ready")
    handlers = [task for task in asyncio.all_tasks() if task.get_name().startswith("discord.py: on_ready")]
    if handlers:
        await asyncio.wait(handlers)


class TestDevUpdate:
    async def test_the_command_takes_no_arguments_so_the_caller_chooses_nothing(self, bot):
        group = bot.tree.get_command("dev")
        assert isinstance(group, discord.app_commands.Group)
        update = group.get_command("update")
        assert isinstance(update, discord.app_commands.Command)

        assert update.parameters == []
        assert update.to_dict(bot.tree)["options"] == []

    async def test_an_owner_updates_and_the_bot_closes_for_the_restart(self, bot, checkout: Checkout, monkeypatch):
        old = checkout.head()
        new = checkout.push({"rsc/feature.py": "x = 1\n"}, "Add a feature")
        wire = connect_wire(bot, monkeypatch)

        await deliver_interaction(bot, _update())

        plan, restarting = _replies(wire)
        assert plan == _card(
            f"Updating `master` from `{old[:7]}` to `{new[:7]}`, 1 commit.\n```\n{new[:7]} Add a feature\n```\n"
            "No dependency changes. The database schema does not change.\n"
            "Installing, checking and migrating now. The bot restarts when every step passes.",
            BLURPLE,
        )
        assert restarting == _card(f"Every step passed. Restarting on `{new[:7]}` now. The report follows in this channel.", GREEN)
        assert checkout.head() == new
        assert bot.is_closed()
        recorded = checkout.recorded()
        assert recorded is not None
        assert (recorded.state, recorded.channel_id, recorded.requested_by) == (UpdateState.RESTARTING, CHANNEL_ID, OWNER_ID)
        assert (recorded.old_sha, recorded.new_sha, recorded.boot_attempts) == (old, new, 0)

    async def test_the_process_ends_cleanly_after_an_update_so_the_service_manager_restarts_it(self, checkout: Checkout, monkeypatch):
        """Exit code 0 from a bot that closed itself. Nothing in the bot starts the next process."""
        new = checkout.push({"rsc/feature.py": "x = 1\n"})
        bot = _bot(checkout)
        wire = connect_wire(bot, monkeypatch)
        closed = asyncio.Event()
        close = bot.close

        async def recorded_close() -> None:
            await close()
            closed.set()

        monkeypatch.setattr(bot, "close", recorded_close)

        async def connect() -> None:
            # Stands in for the gateway connection, which ends when the bot is closed.
            await bot.load_extension(DEV_EXTENSION)
            bot._connection.parse_interaction_create(_update())
            await closed.wait()

        stopped = await asyncio.wait_for(serve(bot, connect), timeout=20)

        assert stopped == Stopped(0)
        assert _replies(wire)[-1] == _card(f"Every step passed. Restarting on `{new[:7]}` now. The report follows in this channel.", GREEN)
        assert checkout.recorded_or_fail().state is UpdateState.RESTARTING

    async def test_with_no_service_manager_the_cards_say_to_start_the_bot_again_and_it_still_closes(
        self, checkout: Checkout, monkeypatch, caplog
    ):
        new = checkout.push({"rsc/feature.py": "x = 1\n"})
        bot = _bot(checkout, supervised=False)
        async with bot:
            await bot.load_extension(DEV_EXTENSION)
            wire = connect_wire(bot, monkeypatch)

            with caplog.at_level(logging.INFO, logger="rsc.dev"):
                await deliver_interaction(bot, _update())

            plan, stopping = _replies(wire)
            assert plan.body[-1].endswith(
                "The bot stops when every step passes. No service manager runs it here, so you start it again yourself."
            )
            assert stopping == _card(
                f"Every step passed. `{new[:7]}` is installed and the bot is stopping now. No service manager runs it here, "
                "so start it again yourself. The report follows in this channel when it starts.",
                GREEN,
            )
            assert bot.is_closed()
            assert checkout.recorded_or_fail().state is UpdateState.RESTARTING
            assert "no service manager will start it again" in caplog.text

    async def test_a_checkout_that_is_level_with_origin_says_so_and_keeps_running(self, bot, checkout: Checkout, monkeypatch):
        wire = connect_wire(bot, monkeypatch)

        await deliver_interaction(bot, _update())

        assert _replies(wire) == [_card(f"Already up to date. `master` is at `{checkout.head()[:7]}`.", GREEN)]
        assert not bot.is_closed()
        assert checkout.calls() == []

    async def test_a_change_of_python_version_is_refused_before_anything_runs(self, bot, checkout: Checkout, monkeypatch):
        old = checkout.head()
        new = checkout.push({".python-version": "3.12.1\n", "uv.lock": "lock two\n"}, "Move to Python 3.12")
        wire = connect_wire(bot, monkeypatch)

        await deliver_interaction(bot, _update())

        (reply,) = _replies(wire)
        assert reply == _card(
            f"Not updated. `origin/master` at `{new[:7]}` changes `.python-version`, and `uv sync` would rebuild the "
            "virtual environment the bot is running from. Update on the host instead. Stop the bot, run `git pull` and "
            "`uv sync --locked`, then start the bot.",
            RED,
        )
        assert checkout.head() == old
        assert checkout.calls() == []
        assert checkout.recorded() is None
        assert not bot.is_closed()

    async def test_a_failed_step_is_reported_with_its_output_and_the_bot_keeps_running(self, bot, checkout: Checkout, monkeypatch):
        old = checkout.head()
        checkout.push({"rsc/feature.py": "x = (\n"})
        checkout.fail("rsc", "The commands failed to load. SyntaxError: '(' was never closed", once=True)
        wire = connect_wire(bot, monkeypatch)

        await deliver_interaction(bot, _update())

        assert _replies(wire)[1] == _card(
            f"The update failed at `python -m rsc --check` and was rolled back to `{old[:7]}`. The bot is still running the code it had.\n"
            "```\nThe commands failed to load. SyntaxError: '(' was never closed\n```",
            RED,
        )
        assert checkout.head() == old
        assert checkout.status() == ""
        assert not bot.is_closed()
        assert checkout.recorded() is None

    async def test_anyone_but_an_owner_is_refused_before_git_is_run(self, bot, checkout: Checkout, monkeypatch):
        old = checkout.head()
        checkout.push({"rsc/feature.py": "x = 1\n"})
        wire = connect_wire(bot, monkeypatch)

        await deliver_interaction(bot, _update(MEMBER_ID))

        (reply,) = wire.sent
        assert reply.message["content"] == "You are not permitted to use this command."
        assert checkout.head() == old
        assert not (checkout.bin / "git.env").exists()

    async def test_a_second_update_is_turned_away_while_one_is_running(self, checkout: Checkout, monkeypatch):
        new = checkout.push({"rsc/feature.py": "x = 1\n"})
        reached_sync, finish_sync = threading.Event(), threading.Event()

        def slow_sync(argv, *, cwd, timeout, env=None):
            if "sync" in argv:
                reached_sync.set()
                finish_sync.wait(timeout=10)
            return bootguard.run_command(argv, cwd=cwd, timeout=timeout, env=env)

        bot = _bot(checkout, run=slow_sync)
        async with bot:
            await bot.load_extension(DEV_EXTENSION)
            wire = connect_wire(bot, monkeypatch)
            bot._connection.parse_interaction_create(_update())
            await asyncio.to_thread(reached_sync.wait, 10)

            first = running_commands()
            bot._connection.parse_interaction_create(_update())
            await asyncio.wait(running_commands() - first)
            second = wire.to("/callback")[-1]
            finish_sync.set()
            await asyncio.wait(first)

        assert second.message["content"] == "An update is already running."
        assert second.message["flags"] == discord.MessageFlags(ephemeral=True).value
        assert checkout.calls().count("uv sync --locked") == 1
        assert checkout.head() == new

    async def test_an_interaction_with_no_channel_is_turned_away_because_the_report_needs_one(self, bot, checkout: Checkout, monkeypatch):
        checkout.push({"rsc/feature.py": "x = 1\n"})
        wire = connect_wire(bot, monkeypatch)

        await deliver_interaction(bot, slash_command("dev", "update", user_id=OWNER_ID))

        (reply,) = wire.sent
        assert reply.message["content"] == "Run this in a channel, so the report after the restart has somewhere to go."
        assert not (checkout.bin / "git.env").exists()

    async def test_a_bot_that_was_not_given_a_checkout_cannot_update(self, checkout: Checkout, monkeypatch):
        checkout.push({"rsc/feature.py": "x = 1\n"})
        bot = _bot(checkout, updates=False)
        async with bot:
            await bot.load_extension(DEV_EXTENSION)
            wire = connect_wire(bot, monkeypatch)

            await deliver_interaction(bot, _update())

        (reply,) = wire.sent
        assert reply.message["content"] == "This bot cannot update itself. It was not started with `python -m rsc`."
        assert not (checkout.bin / "git.env").exists()

    async def test_a_result_that_can_no_longer_be_sent_as_a_reply_goes_to_the_channel(self, bot, checkout: Checkout, monkeypatch):
        """An interaction can be answered for 15 minutes. A slow dependency install can outlast that."""
        wire = connect_wire(bot, monkeypatch)
        answer = AsyncWebhookAdapter.request

        async def expired(self, route, **kwargs):
            if "/webhooks/" in route.url:
                raise discord.NotFound(MagicMock(status=404, reason="Not Found"), "Unknown Webhook")
            return await answer(self, route, **kwargs)

        monkeypatch.setattr(AsyncWebhookAdapter, "request", expired)

        await deliver_interaction(bot, _update())

        assert _channel_messages(wire) == [_card(f"Already up to date. `master` is at `{checkout.head()[:7]}`.", GREEN)]


class TestReportAfterRestart:
    async def test_the_first_ready_posts_the_report_to_the_recorded_channel_and_drops_the_record(
        self, bot, checkout: Checkout, monkeypatch
    ):
        checkout.move_to({"rsc/feature.py": "x = 1\n"})
        pending = checkout.pending(commits=2, boot_attempts=1)
        wire = connect_wire(bot, monkeypatch)

        await _ready(bot)

        (message,) = _channel_messages(wire)
        assert (message.title, message.colour, message.ephemeral) == ("Bot update", GREEN, False)
        (text,) = message.body
        assert text.startswith(f"<@{OWNER_ID}> Updated `{pending.old_sha[:7]}..{pending.new_sha[:7]}`, 2 commits. The restart took ")
        assert "No dependency changed. No migration ran." in text
        assert checkout.recorded() is None

    async def test_the_report_may_notify_the_owner_it_mentions_and_nobody_else(self, bot, checkout: Checkout, monkeypatch):
        checkout.move_to({"rsc/feature.py": "x = 1\n"})
        checkout.pending(boot_attempts=1)
        wire = connect_wire(bot, monkeypatch)

        await _ready(bot)

        (request,) = wire.to(f"/channels/{CHANNEL_ID}/messages")
        assert request.card.body[0].startswith(f"<@{OWNER_ID}> ")
        allowed = request.message["allowed_mentions"]
        assert (allowed["users"], allowed["parse"]) == ([OWNER_ID], [])

    async def test_a_later_ready_in_the_same_process_posts_nothing(self, bot, checkout: Checkout, monkeypatch):
        """Discord sends READY again after a reconnect. A record written by then belongs to the next restart."""
        checkout.move_to({"rsc/feature.py": "x = 1\n"})
        checkout.pending(boot_attempts=1)
        wire = connect_wire(bot, monkeypatch)
        await _ready(bot)
        later = checkout.pending(boot_attempts=1)

        await _ready(bot)
        await _ready(bot)

        assert len(_channel_messages(wire)) == 1
        assert checkout.recorded() == later

    async def test_a_ready_with_no_record_posts_nothing(self, bot, checkout: Checkout, monkeypatch):
        wire = connect_wire(bot, monkeypatch)

        await _ready(bot)

        assert wire.sent == []
        assert not checkout.state.exists()

    async def test_the_record_is_dropped_even_when_the_report_cannot_be_posted(self, bot, checkout: Checkout, monkeypatch, caplog):
        checkout.move_to({"rsc/feature.py": "x = 1\n"})
        checkout.pending(boot_attempts=1)
        connect_wire(bot, monkeypatch)

        async def refuse(route, **kwargs):
            raise discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Access")

        monkeypatch.setattr(bot.http, "request", refuse)

        with caplog.at_level(logging.ERROR, logger="rsc.update"):
            await _ready(bot)

        assert checkout.recorded() is None
        assert not (checkout.state / PENDING_UPDATE_FILE).exists()
        assert "The update report could not be posted" in caplog.text
        assert "Updated `" in caplog.text

    async def test_the_record_is_already_gone_while_the_report_is_being_posted(self, bot, checkout: Checkout, monkeypatch):
        """A bot stopped in the middle of the post has come up. Its next start must not count against the update."""
        checkout.move_to({"rsc/feature.py": "x = 1\n"})
        checkout.pending(boot_attempts=1)
        wire = connect_wire(bot, monkeypatch)
        post = bot.http.request
        recorded_during_post = []

        async def watched(route, **kwargs):
            recorded_during_post.append(checkout.recorded())
            return await post(route, **kwargs)

        monkeypatch.setattr(bot.http, "request", watched)

        await _ready(bot)

        assert recorded_during_post == [None]
        assert len(_channel_messages(wire)) == 1

    async def test_a_rolled_back_update_is_reported_as_one(self, bot, checkout: Checkout, monkeypatch):
        checkout.move_to({"rsc/feature.py": "x = 1\n"})
        pending = checkout.pending(boot_attempts=2)
        assert bootguard.guard_start(checkout.state, checkout.repo, lambda: checkout.tools) is True
        wire = connect_wire(bot, monkeypatch)

        await _ready(bot)

        (message,) = _channel_messages(wire)
        assert message == _card(
            f"<@{OWNER_ID}> The update to `{pending.new_sha[:7]}` failed to start and was rolled back to `{pending.old_sha[:7]}`.\n"
            "Reason: It did not come up in 2 starts.",
            RED,
        )
        assert checkout.recorded() is None

    async def test_a_record_that_cannot_be_read_is_dropped_without_a_report(self, bot, checkout: Checkout, monkeypatch, caplog):
        checkout.state.mkdir()
        (checkout.state / PENDING_UPDATE_FILE).write_text("{ half a record")
        wire = connect_wire(bot, monkeypatch)

        await _ready(bot)

        assert wire.sent == []
        assert not (checkout.state / PENDING_UPDATE_FILE).exists()
        assert "cannot be read" in caplog.text

    @pytest.mark.parametrize(
        ("synced", "line"),
        [
            ("the loaded list", "The command list matches the last sync."),
            ("another list", "The command list differs from the last sync. Run `/dev sync`."),
            (None, "There is no record of a command sync. Run `/dev sync` if a command changed."),
        ],
    )
    async def test_the_report_says_whether_the_commands_differ_from_the_last_sync(self, bot, checkout: Checkout, monkeypatch, synced, line):
        checkout.move_to({"rsc/feature.py": "x = 1\n"})
        checkout.pending(boot_attempts=1)
        if synced is not None:
            bootguard.write_private(
                checkout.state / SYNCED_HASH_FILE, command_list_hash(bot.tree) if synced == "the loaded list" else "0" * 64
            )
        wire = connect_wire(bot, monkeypatch)

        await _ready(bot)

        (message,) = _channel_messages(wire)
        assert message.body[0].splitlines()[-1] == line


def _dsn(url: URL) -> str:
    return url.render_as_string(hide_password=False)


class TestSyncRecord:
    async def test_a_sync_records_the_command_list_and_a_changed_list_is_then_stale(self, checkout: Checkout, migrated_url, monkeypatch):
        bot = _bot(checkout, _dsn(migrated_url))
        async with bot:
            await bot.setup_hook()
            wire = connect_wire(bot, monkeypatch)
            assert bot.sync_record() is SyncRecord.UNKNOWN

            await deliver_interaction(bot, slash_command("dev", "sync", user_id=OWNER_ID))

            assert len(wire.to("/commands", "PUT")) == 1
            assert bot.sync_record() is SyncRecord.CURRENT
            assert stat.S_IMODE((checkout.state / SYNCED_HASH_FILE).stat().st_mode) == 0o600

            bot.tree.remove_command("whatami")
            assert bot.sync_record() is SyncRecord.STALE

    async def test_a_refused_sync_records_nothing(self, bot, checkout: Checkout, monkeypatch):
        wire = connect_wire(bot, monkeypatch)

        await deliver_interaction(bot, slash_command("dev", "sync", user_id=OWNER_ID))

        assert wire.to("/commands") == []
        assert bot.sync_record() is SyncRecord.UNKNOWN

    @pytest.mark.timeout(60)
    def test_the_hash_of_the_command_list_is_the_same_in_every_process(self, tmp_path):
        """A hash that moved between restarts would tell the operator to sync after every update."""
        code = (
            "import asyncio\n"
            "from pydantic import SecretStr\n"
            "from rsc.bot import RSCBot\n"
            "from rsc.config import BotSettings\n"
            "from rsc.tree import command_list_hash\n"
            "async def main():\n"
            "    settings = BotSettings(discord_token=SecretStr('x'), database_url=SecretStr('postgresql://offline.invalid/x'),\n"
            "                           owner_ids=frozenset({1}), web_port=0, _env_file=None)\n"
            "    async with RSCBot(settings) as bot:\n"
            "        await bot.load_commands()\n"
            "        print(command_list_hash(bot.tree))\n"
            "asyncio.run(main())\n"
        )
        env = {name: value for name, value in os.environ.items() if name != "PYTHONPATH"} | {"PYTHONPATH": str(REPO)}

        hashes = [
            subprocess.run(
                [sys.executable, "-c", code], cwd=tmp_path, env=env | {"PYTHONHASHSEED": seed}, capture_output=True, text=True, check=True
            ).stdout.strip()
            for seed in ("1", "2")
        ]

        assert hashes[0] == hashes[1]
        assert len(hashes[0]) == 64


class TestCogFailsAfterAnUpdate:
    def _break_the_cog(self, bot: RSCBot, monkeypatch) -> None:
        real_load = bot.load_extension

        async def load_extension(name: str, **kwargs) -> None:
            if name == COG_EXTENSION:
                raise commands.ExtensionFailed(name, RuntimeError(f"broken cog, connecting with {TOKEN}"))
            await real_load(name, **kwargs)

        monkeypatch.setattr(bot, "load_extension", load_extension)

    async def test_the_update_is_rolled_back_on_that_first_start_and_the_bot_stops(self, checkout: Checkout, migrated_url, monkeypatch):
        old = checkout.head()
        checkout.move_to({"rsc/feature.py": "x = 1\n"})
        checkout.pending(boot_attempts=1)
        bot = _bot(checkout, _dsn(migrated_url))
        self._break_the_cog(bot, monkeypatch)

        async with bot:
            with pytest.raises(commands.ExtensionFailed):
                await bot.setup_hook()

        assert checkout.head() == old
        assert checkout.status() == ""
        assert checkout.calls() == ["uv sync --locked"]
        recorded = checkout.recorded()
        assert recorded is not None
        assert (recorded.state, recorded.boot_attempts) == (UpdateState.ROLLED_BACK, 1)
        assert (
            recorded.reason
            == "The RSC cog failed to load. Extension 'rsc.cog' raised an error: RuntimeError: broken cog, connecting with [redacted]"
        )

    async def test_with_no_update_waiting_the_bot_stays_up_with_the_dev_commands(self, checkout: Checkout, migrated_url, monkeypatch):
        head = checkout.move_to({"rsc/feature.py": "x = 1\n"})
        bot = _bot(checkout, _dsn(migrated_url))
        self._break_the_cog(bot, monkeypatch)

        async with bot:
            await bot.setup_hook()

            assert [command.name for command in bot.tree.get_commands()] == ["dev"]
            assert bot.get_cog(RSC_COG_NAME) is None
        assert checkout.head() == head
        assert checkout.calls() == []
