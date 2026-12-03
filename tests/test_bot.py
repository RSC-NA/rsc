"""`RSCBot` with no Discord connection: what it is built with, what it sends, and how it starts and stops."""

import asyncio
import io
import logging
import re
import sys
import time
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import discord
import pytest
from discord.ext import commands
from pydantic import SecretStr
from sqlalchemy.engine import URL

from rsc.admin import AdminGroup
from rsc.bot import COG_EXTENSION, DEV_EXTENSION, RSCBot
from rsc.config import BotSettings
from rsc.const import RSC_COG_NAME
from rsc.core import RSC
from rsc.db import GuildSettings
from rsc.launch import run_until_stopped
from rsc.logsetup import LLM_PAYLOAD_LOGGERS, MAIN_LOG_NAME, QUIET_LIBRARIES, configure_logging
from rsc.tree import SYNCED_COMMANDS, UNPUBLISHED_COMMANDS
from rsc.update import SyncRecord

from .discord_wire import (
    APPLICATION_ID,
    CHANNEL_ID,
    MESSAGE,
    Card,
    Wire,
    connect_wire,
    deliver_interaction,
    discord_lists,
    running_commands,
    slash_command,
)

OWNER_ID = 1001
MEMBER_ID = 2002
SYNC_FOOTNOTE = "-# Changed options and descriptions were sent too. They are not listed here."
WAITING_FOOTNOTE = "-# This message changes when the sync is done."


def _settings(database_url: str = "postgresql://offline.invalid/offline") -> BotSettings:
    return BotSettings(
        discord_token=SecretStr("not-a-real-token"),
        database_url=SecretStr(database_url),
        owner_ids=frozenset({OWNER_ID}),
        # An address, not the default `localhost`. That name is also `::1` on some machines, and the listener then has two sockets.
        web_host="127.0.0.1",
        web_port=0,
        _env_file=None,
    )


@pytest.fixture
async def bot():
    """A bot that never touches its database. Enough for everything but the startup path."""
    bot = RSCBot(_settings())
    async with bot:
        yield bot


@pytest.fixture
def wire(bot, monkeypatch):
    return connect_wire(bot, monkeypatch)


def _rsc_cog(bot: RSCBot) -> RSC:
    cog = bot.get_cog(RSC_COG_NAME)
    assert isinstance(cog, RSC)
    return cog


def _startup_sync(bot: RSCBot) -> asyncio.Task[None]:
    assert bot.startup_sync is not None
    return bot.startup_sync


async def _start_with_sync(bot: RSCBot, monkeypatch: pytest.MonkeyPatch) -> Wire:
    """Take a `--sync` start through setup. The wire goes in after the cog has loaded and before the sync task first runs."""
    await bot.setup_hook()
    return connect_wire(bot, monkeypatch)


def _listener_address(bot: RSCBot) -> tuple[str, int]:
    runner = _rsc_cog(bot)._web_runner
    assert runner is not None
    ((host, port),) = runner.addresses
    return host, port


def _dsn(url: URL) -> str:
    return url.render_as_string(hide_password=False)


async def _bot_connections(url: URL) -> int:
    """How many connections the bot holds on its database, as PostgreSQL sees it."""
    conn = await asyncpg.connect(_dsn(url.set(drivername="postgresql")))
    try:
        return await conn.fetchval(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND application_name = 'rsc-bot'"
        )
    finally:
        await conn.close()


class TestConstruction:
    def test_it_is_a_sharded_bot_with_no_help_command(self, bot):
        assert isinstance(bot, commands.AutoShardedBot)
        assert bot.help_command is None

    def test_intents_cover_members_presences_voice_and_message_content(self, bot):
        assert bot.intents.members
        assert bot.intents.presences
        assert bot.intents.message_content
        assert bot.intents.voice_states
        assert bot.intents.guilds

    async def test_building_the_bot_logs_no_voice_warning(self, monkeypatch, caplog):
        """discord.py warns once per process that PyNaCl and davey are missing. The bot has no voice features."""
        monkeypatch.setattr(discord.VoiceClient, "warn_nacl", True)
        monkeypatch.setattr(discord.VoiceClient, "warn_dave", True)

        with caplog.at_level(logging.WARNING):
            async with RSCBot(_settings()):
                pass

        assert [record.getMessage() for record in caplog.records if "voice" in record.getMessage()] == []

    async def test_only_the_configured_ids_are_owners(self, bot, monkeypatch):
        """discord.py would ask Discord who owns the application and accept every team member."""
        application_info = AsyncMock(side_effect=AssertionError("asked Discord for the application owner"))
        monkeypatch.setattr(bot, "application_info", application_info)

        assert await bot.is_owner(discord.Object(id=OWNER_ID)) is True
        assert await bot.is_owner(discord.Object(id=MEMBER_ID)) is False
        application_info.assert_not_awaited()


class TestAllowedMentions:
    """A send that passes a partial AllowedMentions is merged with the bot's default, on every send path."""

    async def test_a_channel_send_allowing_users_cannot_ping_everyone_or_roles(self, bot, wire):
        channel = bot.get_partial_messageable(CHANNEL_ID)

        await channel.send("<@1> @everyone <@&2>", allowed_mentions=discord.AllowedMentions(users=True))

        (request,) = wire.sent
        assert request.message["allowed_mentions"]["parse"] == ["users"]

    async def test_a_channel_send_allowing_roles_cannot_ping_everyone(self, bot, wire):
        channel = bot.get_partial_messageable(CHANNEL_ID)

        await channel.send("@everyone <@&2>", allowed_mentions=discord.AllowedMentions(roles=True))

        (request,) = wire.sent
        assert "everyone" not in request.message["allowed_mentions"]["parse"]
        assert "roles" in request.message["allowed_mentions"]["parse"]

    async def test_a_plain_channel_send_cannot_ping_everyone_or_roles(self, bot, wire):
        await bot.get_partial_messageable(CHANNEL_ID).send("@everyone <@&2>")

        (request,) = wire.sent
        assert request.message["allowed_mentions"]["parse"] == ["users"]

    async def test_an_interaction_response_allowing_users_cannot_ping_everyone_or_roles(self, bot, wire):
        interaction = discord.Interaction(data=slash_command("whatami", user_id=MEMBER_ID), state=bot._connection)

        await interaction.response.send_message("<@1> @everyone", allowed_mentions=discord.AllowedMentions(users=True))

        (request,) = wire.to("/callback")
        assert request.message["allowed_mentions"]["parse"] == ["users"]

    async def test_an_interaction_response_allowing_roles_cannot_ping_everyone(self, bot, wire):
        interaction = discord.Interaction(data=slash_command("whatami", user_id=MEMBER_ID), state=bot._connection)

        await interaction.response.send_message("@everyone <@&2>", allowed_mentions=discord.AllowedMentions(roles=True))

        (request,) = wire.to("/callback")
        assert "everyone" not in request.message["allowed_mentions"]["parse"]
        assert "roles" in request.message["allowed_mentions"]["parse"]

    async def test_a_followup_allowing_users_cannot_ping_everyone_or_roles(self, bot, wire):
        interaction = discord.Interaction(data=slash_command("whatami", user_id=MEMBER_ID), state=bot._connection)

        await interaction.followup.send("<@1> @everyone", allowed_mentions=discord.AllowedMentions(users=True))

        (request,) = wire.to("/webhooks/")
        assert request.message["allowed_mentions"]["parse"] == ["users"]

    async def test_a_followup_allowing_roles_cannot_ping_everyone(self, bot, wire):
        interaction = discord.Interaction(data=slash_command("whatami", user_id=MEMBER_ID), state=bot._connection)

        await interaction.followup.send("@everyone <@&2>", allowed_mentions=discord.AllowedMentions(roles=True))

        (request,) = wire.to("/webhooks/")
        assert "everyone" not in request.message["allowed_mentions"]["parse"]


class Listener(commands.Cog):
    def __init__(self):
        self.heard: list[str] = []

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        self.heard.append(message.content)


class TestMessages:
    async def test_a_message_is_never_run_as_a_prefix_command_but_listeners_still_get_it(self, bot, caplog, capsys):
        listener = Listener()
        await bot.add_cog(listener)
        process_commands = AsyncMock()
        bot.process_commands = process_commands
        message = MagicMock(spec=discord.Message, content=f"<@{APPLICATION_ID}> help me with the rules")

        with caplog.at_level(logging.ERROR):
            bot.dispatch("message", message)
            # dispatch() starts one task per handler. Let every one of them finish.
            await asyncio.gather(*(task for task in asyncio.all_tasks() if task.get_name().startswith("discord.py: on_message")))

        assert listener.heard == [f"<@{APPLICATION_ID}> help me with the rules"]
        process_commands.assert_not_awaited()
        assert caplog.records == []
        assert "CommandNotFound" not in capsys.readouterr().err


@pytest.fixture
async def started(migrated_url):
    """A bot built from settings that point at a migrated test database, taken through its real startup path."""
    bot = RSCBot(_settings(_dsn(migrated_url)))
    async with bot:
        await bot.setup_hook()
        yield bot


class TestAdminGroup:
    async def test_admin_and_every_subgroup_check_for_administrator(self, started):
        admin = started.tree.get_command("admin")

        assert isinstance(admin, AdminGroup)
        assert admin.default_permissions == discord.Permissions(administrator=True)
        subgroups = [c for c in admin.walk_commands() if isinstance(c, discord.app_commands.Group)]
        assert subgroups
        assert all(isinstance(group, AdminGroup) for group in subgroups)

    async def test_manage_server_without_administrator_is_refused(self, started, monkeypatch):
        wire = connect_wire(started, monkeypatch)

        await deliver_interaction(
            started,
            slash_command("admin", "dmstatus", user_id=MEMBER_ID, guild_permissions=discord.Permissions(manage_guild=True)),
        )

        (reply,) = wire.sent
        assert reply.message["content"] == "You are not permitted to use this command."


class TestDevSync:
    async def test_dev_is_hidden_from_non_admins_and_from_dms(self, started):
        group = started.tree.get_command("dev")

        assert isinstance(group, discord.app_commands.Group)
        assert group.default_permissions == discord.Permissions(administrator=True)
        assert group.guild_only is True

    async def test_an_owner_syncs_the_allowlist_and_is_shown_what_was_added_and_removed(self, started, monkeypatch):
        wire = connect_wire(started, monkeypatch)
        wire.commands = discord_lists("retired", *sorted(SYNCED_COMMANDS - {"whatami", "dev"}))

        await deliver_interaction(started, slash_command("dev", "sync", user_id=OWNER_ID))

        (sync,) = wire.to("/commands", "PUT")
        assert {command["name"] for command in sync.body} == SYNCED_COMMANDS
        (reply,) = wire.to("/webhooks/")
        assert reply.card == Card(
            title="Commands synced",
            body=(
                f"Discord now lists **{len(SYNCED_COMMANDS)}** commands for the bot.",
                "**Added (2)**\n`/dev` `/whatami`",
                "**Removed (1)**\n`/retired`",
                SYNC_FOOTNOTE,
            ),
            colour=discord.Colour.green(),
            ephemeral=True,
        )

    async def test_a_sync_that_changes_no_name_says_so(self, started, monkeypatch):
        wire = connect_wire(started, monkeypatch)
        wire.commands = discord_lists(*SYNCED_COMMANDS)

        await deliver_interaction(started, slash_command("dev", "sync", user_id=OWNER_ID))

        (reply,) = wire.to("/webhooks/")
        assert reply.card == Card(
            title="Commands synced",
            body=(
                f"Discord now lists **{len(SYNCED_COMMANDS)}** commands for the bot.",
                "No commands were added or removed.",
                SYNC_FOOTNOTE,
            ),
            colour=discord.Colour.green(),
            ephemeral=True,
        )

    async def test_a_sync_discord_rejects_is_a_red_card_and_is_not_recorded(self, started, monkeypatch, caplog):
        wire = connect_wire(started, monkeypatch)
        answer = started.http.request

        async def reject_the_sync(route, **kwargs):
            if route.method == "PUT":
                raise discord.HTTPException(MagicMock(status=500, reason="Internal Server Error"), "Discord is having a bad day")
            return await answer(route, **kwargs)

        monkeypatch.setattr(started.http, "request", reject_the_sync)

        with caplog.at_level(logging.ERROR, logger="rsc.dev"):
            await deliver_interaction(started, slash_command("dev", "sync", user_id=OWNER_ID))

        (reply,) = wire.to("/webhooks/")
        assert reply.card == Card(
            title="Sync failed",
            body=("Discord answered 500. The command list is unchanged. The log has the details.",),
            colour=discord.Colour.red(),
            ephemeral=True,
        )
        assert started.sync_record() is SyncRecord.UNKNOWN
        (record,) = [record for record in caplog.records if record.name == "rsc.dev"]
        assert record.exc_info is not None

    def _hold_the_sync(self, bot: RSCBot, monkeypatch) -> asyncio.Event:
        """Make Discord sit on the sync, as it does for one sent too soon. Setting the event lets Discord answer."""
        answer = bot.http.request
        release = asyncio.Event()

        async def held(route, **kwargs):
            if route.method == "PUT":
                await release.wait()
            return await answer(route, **kwargs)

        monkeypatch.setattr(bot.http, "request", held)
        return release

    def _edits_the_message(self, request) -> bool:
        return request.method == "PATCH" and request.url.endswith(f"/messages/{MESSAGE['id']}")

    async def test_a_sync_inside_a_minute_of_the_last_says_when_it_goes_through_and_then_becomes_the_result(self, started, monkeypatch):
        wire = connect_wire(started, monkeypatch)
        earliest = int(time.time()) + 60
        await started.sync_commands()
        latest = int(time.time()) + 60

        await deliver_interaction(started, slash_command("dev", "sync", user_id=OWNER_ID))

        waiting, result = wire.to("/webhooks/")
        assert waiting.method == "POST"
        assert (waiting.card.title, waiting.card.colour, waiting.card.ephemeral) == ("Waiting for Discord", discord.Colour.blurple(), True)
        detail, footnote = waiting.card.body
        when = re.fullmatch(r"Discord takes one command sync a minute\. This one goes through <t:(\d+):R>\.", detail)
        assert when is not None, detail
        assert earliest <= int(when[1]) <= latest
        assert footnote == WAITING_FOOTNOTE
        assert self._edits_the_message(result)
        assert (result.card.title, result.card.colour) == ("Commands synced", discord.Colour.green())
        assert len(wire.to("/commands", "PUT")) == 2

    async def test_a_sync_more_than_a_minute_after_the_last_is_answered_with_the_result_alone(self, started, monkeypatch):
        monkeypatch.setattr("rsc.bot.SYNC_INTERVAL", timedelta(0))
        wire = connect_wire(started, monkeypatch)
        await started.sync_commands()

        await deliver_interaction(started, slash_command("dev", "sync", user_id=OWNER_ID))

        (reply,) = wire.to("/webhooks/")
        assert reply.card.title == "Commands synced"

    async def test_a_sync_discord_is_slow_to_answer_shows_a_waiting_card_that_becomes_the_result(self, started, monkeypatch):
        monkeypatch.setattr(started.extensions[DEV_EXTENSION], "SLOW_SYNC_SECONDS", 0.01)
        wire = connect_wire(started, monkeypatch)
        release = self._hold_the_sync(started, monkeypatch)

        started._connection.parse_interaction_create(slash_command("dev", "sync", user_id=OWNER_ID))
        (waiting,) = await wire.wait_for("/webhooks/")
        release.set()
        await asyncio.wait(running_commands())

        assert waiting.card == Card(
            title="Waiting for Discord",
            body=("Discord has not answered yet. The bot is running normally.", WAITING_FOOTNOTE),
            colour=discord.Colour.blurple(),
            ephemeral=True,
        )
        _, result = wire.to("/webhooks/")
        assert self._edits_the_message(result)
        assert result.card.title == "Commands synced"

    async def test_a_second_sync_while_one_is_waiting_is_told_so_and_starts_nothing(self, started, monkeypatch):
        monkeypatch.setattr(started.extensions[DEV_EXTENSION], "SLOW_SYNC_SECONDS", 0.01)
        wire = connect_wire(started, monkeypatch)
        release = self._hold_the_sync(started, monkeypatch)
        started._connection.parse_interaction_create(slash_command("dev", "sync", user_id=OWNER_ID))
        await wire.wait_for("/webhooks/")
        first = running_commands()

        started._connection.parse_interaction_create(slash_command("dev", "sync", user_id=OWNER_ID))
        await asyncio.wait(running_commands() - first)
        second = wire.to("/callback")[-1]
        release.set()
        await asyncio.wait(first)

        assert second.card == Card(
            title="Already syncing",
            body=("A sync is waiting for Discord. Its own message shows the result.",),
            colour=discord.Colour.red(),
            ephemeral=True,
        )
        assert [request.method for request in wire.to("/commands")] == ["GET", "PUT"]
        assert len(wire.to("/webhooks/")) == 2

    async def test_a_non_owner_is_refused_and_nothing_is_synced(self, started, monkeypatch):
        wire = connect_wire(started, monkeypatch)

        await deliver_interaction(started, slash_command("dev", "sync", user_id=MEMBER_ID))

        (reply,) = wire.sent
        assert reply.message["content"] == "You are not permitted to use this command."
        assert reply.message["flags"] == discord.MessageFlags(ephemeral=True).value

    async def test_an_interaction_from_a_bot_is_ignored(self, started, monkeypatch):
        wire = connect_wire(started, monkeypatch)

        await deliver_interaction(started, slash_command("dev", "sync", user_id=OWNER_ID, user_is_bot=True))

        assert wire.sent == []


class TestStartup:
    async def test_setup_loads_the_cog_onto_a_started_store(self, started):
        bot = started

        assert _rsc_cog(bot).store is bot.store
        assert bot.store.settings.get(GuildSettings, 1) == GuildSettings()

    async def test_the_tree_holds_exactly_the_allowlist(self, started):
        bot = started

        assert {command.name for command in bot.tree.get_commands()} == SYNCED_COMMANDS

    async def test_a_sync_sends_discord_exactly_the_allowlist(self, started, monkeypatch):
        bot = started
        wire = connect_wire(bot, monkeypatch)

        result = await bot.sync_commands()

        (request,) = wire.to("/commands", "PUT")
        assert request.url.endswith(f"/applications/{APPLICATION_ID}/commands")
        assert {command["name"] for command in request.body} == SYNCED_COMMANDS
        assert UNPUBLISHED_COMMANDS.isdisjoint(command["name"] for command in request.body)
        assert set(result.registered) == SYNCED_COMMANDS

    @pytest.mark.parametrize("name", sorted(UNPUBLISHED_COMMANDS))
    async def test_an_unpublished_command_cannot_be_invoked(self, started, monkeypatch, name):
        bot = started
        wire = connect_wire(bot, monkeypatch)

        await deliver_interaction(bot, slash_command(name, user_id=OWNER_ID))

        (reply,) = wire.sent
        assert reply.message["content"] == "Command not found."

    async def test_a_published_command_answers(self, started, monkeypatch):
        bot = started
        wire = connect_wire(bot, monkeypatch)

        await deliver_interaction(bot, slash_command("whatami", user_id=MEMBER_ID))

        (reply,) = wire.sent
        assert reply.message["embeds"][0]["title"] == "What Am I?"

    async def test_the_web_listener_is_bound_to_the_configured_address(self, started):
        bot = started
        host, port = _listener_address(bot)

        _, writer = await asyncio.open_connection(host, port)
        writer.close()
        await writer.wait_closed()

        assert host == "127.0.0.1"
        assert port not in (0, 8008)

    async def test_a_normal_start_does_not_sync(self, migrated_url, monkeypatch):
        bot = RSCBot(_settings(_dsn(migrated_url)))
        sync = AsyncMock(return_value=[])
        monkeypatch.setattr(bot.tree, "sync", sync)

        async with bot:
            await bot.setup_hook()

        sync.assert_not_awaited()

    async def test_a_sync_start_syncs_once_after_the_commands_are_loaded(self, migrated_url, monkeypatch):
        bot = RSCBot(_settings(_dsn(migrated_url)), sync_on_start=True)

        async with bot:
            wire = await _start_with_sync(bot, monkeypatch)
            await _startup_sync(bot)

        (sync,) = wire.to("/commands", "PUT")
        assert {command["name"] for command in sync.body} == SYNCED_COMMANDS

    async def test_a_sync_start_logs_what_was_added_and_removed(self, migrated_url, monkeypatch, caplog):
        bot = RSCBot(_settings(_dsn(migrated_url)), sync_on_start=True)

        with caplog.at_level(logging.INFO, logger="rsc.bot"):
            async with bot:
                wire = await _start_with_sync(bot, monkeypatch)
                wire.commands = discord_lists("retired", *sorted(SYNCED_COMMANDS - {"whatami", "dev"}))
                await _startup_sync(bot)

        assert f"Synced {len(SYNCED_COMMANDS)} commands with Discord. Added: dev, whatami. Removed: retired." in caplog.messages

    async def test_a_sync_start_counts_as_a_recent_sync_for_dev_sync(self, migrated_url, monkeypatch):
        bot = RSCBot(_settings(_dsn(migrated_url)), sync_on_start=True)

        async with bot:
            wire = await _start_with_sync(bot, monkeypatch)
            await _startup_sync(bot)
            await deliver_interaction(bot, slash_command("dev", "sync", user_id=OWNER_ID))

        waiting, result = wire.to("/webhooks/")
        assert waiting.card.title == "Waiting for Discord"
        assert "This one goes through <t:" in waiting.card.body[0]
        assert result.card.title == "Commands synced"

    async def test_a_sync_start_does_not_wait_for_discord_and_closing_cancels_the_sync(self, migrated_url, monkeypatch, caplog):
        """Discord took 46 s to answer a repeated sync. The bot has to connect meanwhile."""
        bot = RSCBot(_settings(_dsn(migrated_url)), sync_on_start=True)
        ended: list[str] = []

        async def sync() -> list:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                ended.append("cancelled")
                raise
            return []

        monkeypatch.setattr(bot.tree, "sync", sync)

        with caplog.at_level(logging.INFO, logger="rsc.bot"):
            async with bot:
                await asyncio.wait_for(_start_with_sync(bot, monkeypatch), timeout=5)
                await asyncio.sleep(0)
                assert not _startup_sync(bot).done()
                assert _rsc_cog(bot) is not None

        assert ended == ["cancelled"]
        assert _startup_sync(bot).cancelled()
        assert "Syncing the commands with Discord in the background." in caplog.text

    async def test_a_slow_sync_is_reported_once_while_the_bot_keeps_running(self, migrated_url, monkeypatch, caplog):
        monkeypatch.setattr("rsc.bot.SYNC_SLOW_AFTER", 0.01)
        bot = RSCBot(_settings(_dsn(migrated_url)), sync_on_start=True)
        answered = asyncio.Event()

        async def sync() -> list:
            await answered.wait()
            return []

        monkeypatch.setattr(bot.tree, "sync", sync)

        with caplog.at_level(logging.INFO, logger="rsc.bot"):
            async with bot:
                await _start_with_sync(bot, monkeypatch)
                await asyncio.sleep(0.05)
                slow = [record for record in caplog.records if record.name == "rsc.bot" and record.levelno == logging.WARNING]
                answered.set()
                await _startup_sync(bot)

        (warning,) = slow
        assert "Discord has not answered the command sync after 0.01 s" in warning.getMessage()
        assert "The bot is otherwise running" in warning.getMessage()
        assert "Synced 0 commands with Discord" in caplog.text
        assert [record for record in caplog.records if record.name == "rsc.bot" and record.levelno > logging.WARNING] == []

    async def test_a_fast_sync_logs_no_slow_warning(self, migrated_url, monkeypatch, caplog):
        monkeypatch.setattr("rsc.bot.SYNC_SLOW_AFTER", 0.01)
        bot = RSCBot(_settings(_dsn(migrated_url)), sync_on_start=True)
        monkeypatch.setattr(bot.tree, "sync", AsyncMock(return_value=[]))

        with caplog.at_level(logging.INFO, logger="rsc.bot"):
            async with bot:
                await _start_with_sync(bot, monkeypatch)
                await _startup_sync(bot)
                await asyncio.sleep(0.05)

        assert [record for record in caplog.records if record.name == "rsc.bot" and record.levelno >= logging.WARNING] == []

    async def test_a_failed_sync_is_logged_with_the_reason_and_the_bot_stays_up(self, migrated_url, monkeypatch, caplog):
        bot = RSCBot(_settings(_dsn(migrated_url)), sync_on_start=True)
        monkeypatch.setattr(bot.tree, "sync", AsyncMock(side_effect=RuntimeError("Discord said no")))

        with caplog.at_level(logging.INFO, logger="rsc.bot"):
            async with bot:
                await _start_with_sync(bot, monkeypatch)
                await _startup_sync(bot)

                assert not bot.is_closed()
                assert _rsc_cog(bot) is not None

        (error,) = [record for record in caplog.records if record.name == "rsc.bot" and record.levelno == logging.ERROR]
        assert error.getMessage() == "The command sync failed. RuntimeError: Discord said no"

    async def test_closing_unloads_the_cog_and_then_closes_the_pool(self, migrated_url, monkeypatch):
        events: list[str] = []
        bot = RSCBot(_settings(_dsn(migrated_url)))
        async with bot:
            await bot.setup_hook()
            cog = _rsc_cog(bot)
            host, port = _listener_address(bot)
            unload = cog.cog_unload

            async def recorded_unload() -> None:
                events.append(f"cog_unload with {await _bot_connections(migrated_url)} connections")
                await unload()

            monkeypatch.setattr(cog, "cog_unload", recorded_unload)
            assert await _bot_connections(migrated_url) > 0

        assert bot.get_cog(RSC_COG_NAME) is None
        assert len(events) == 1
        assert events[0] != "cog_unload with 0 connections"
        assert await _bot_connections(migrated_url) == 0
        with pytest.raises(OSError):
            await asyncio.open_connection(host, port)

    async def test_the_bot_does_not_stop_until_a_close_that_a_command_started_has_finished(self, migrated_url, monkeypatch, caplog):
        """`/dev update` closes the bot from the command's own task, and the gateway connection ends part way through that close."""
        bot = RSCBot(_settings(_dsn(migrated_url)))
        commands_running: list[asyncio.Task[None]] = []
        discord_closed = asyncio.Event()
        close_http = bot.http.close

        async def recorded_close_http() -> None:
            await close_http()
            discord_closed.set()

        # The last step of discord.py's own close. The API clients and the pool are still open then.
        monkeypatch.setattr(bot.http, "close", recorded_close_http)

        async def connect() -> None:
            await bot.setup_hook()
            assert await _bot_connections(migrated_url) > 0
            commands_running.append(asyncio.create_task(bot.close()))
            # Stands in for the gateway connection, which ends once discord.py has closed it.
            await discord_closed.wait()

        with caplog.at_level(logging.ERROR):
            await asyncio.wait_for(run_until_stopped(bot, connect), timeout=20)
            (command,) = commands_running
            finished = command.done()
            # What asyncio.run() does to a task that is still running when the entry point returns.
            command.cancel()
            await asyncio.wait({command})

        assert finished
        assert await _bot_connections(migrated_url) == 0
        assert [record.getMessage() for record in caplog.records] == []

    async def test_the_api_service_reads_the_settings_the_bot_stores(self, started):
        bot = started
        assert not bot.api.has_api(1)

        await bot.store.settings.update(
            GuildSettings, 1, lambda s: s.replace(api_url="https://api.example.test", api_key=SecretStr("key"), league=3)
        )

        assert bot.api.has_api(1)
        assert bot.api.league_id(1) == 3

    async def test_closing_closes_the_api_service_after_the_cog_unloads_and_before_the_pool(self, migrated_url, monkeypatch):
        closed: list[dict[str, bool]] = []
        bot = RSCBot(_settings(_dsn(migrated_url)))
        async with bot:
            await bot.setup_hook()
            await bot.store.settings.update(
                GuildSettings, 1, lambda s: s.replace(api_url="https://api.example.test", api_key=SecretStr("key"))
            )
            async with bot.api.client(1) as client:
                close = client.close

            async def recorded_close() -> None:
                closed.append({"cog unloaded": bot.get_cog(RSC_COG_NAME) is None, "pool open": await _bot_connections(migrated_url) > 0})
                await close()

            monkeypatch.setattr(client, "close", recorded_close)

        assert closed == [{"cog unloaded": True, "pool open": True}]

    async def test_a_database_that_cannot_be_reached_stops_startup_before_any_command_loads(self, tmp_path):
        # A socket folder with no server in it, so the connection fails at once.
        bot = RSCBot(_settings(f"postgresql://nobody@/none?host={tmp_path}"))

        async with bot:
            with pytest.raises(OSError):
                await bot.setup_hook()

            assert bot.get_cog(RSC_COG_NAME) is None
            assert bot.extensions == {}

    def _break_the_cog(self, bot, monkeypatch) -> None:
        real_load = bot.load_extension

        async def load_extension(name: str, **kwargs) -> None:
            if name == COG_EXTENSION:
                raise commands.ExtensionFailed(name, RuntimeError("broken cog"))
            await real_load(name, **kwargs)

        monkeypatch.setattr(bot, "load_extension", load_extension)

    async def test_a_sync_is_refused_while_the_cog_is_broken_so_discord_keeps_its_commands(self, migrated_url, monkeypatch, caplog):
        bot = RSCBot(_settings(_dsn(migrated_url)), sync_on_start=True)
        self._break_the_cog(bot, monkeypatch)
        wire = connect_wire(bot, monkeypatch)

        async with bot:
            await bot.setup_hook()
            await _startup_sync(bot)
            await deliver_interaction(bot, slash_command("dev", "sync", user_id=OWNER_ID))

        assert wire.to("/commands") == []
        (reply,) = wire.to("/webhooks/")
        reason = (
            f"{len(SYNCED_COMMANDS) - 1} commands are not loaded, and a sync now would remove them from Discord. "
            "Fix the RSC cog and restart the bot first."
        )
        assert reply.card == Card(title="Not synced", body=(reason,), colour=discord.Colour.red(), ephemeral=True)
        assert f"Not synced. {reason}" in caplog.text

    async def test_a_cog_that_fails_to_load_leaves_the_bot_up_with_the_dev_commands(self, migrated_url, monkeypatch, caplog):
        bot = RSCBot(_settings(_dsn(migrated_url)))
        self._break_the_cog(bot, monkeypatch)

        async with bot:
            with caplog.at_level(logging.ERROR, logger="rsc.bot"):
                await bot.setup_hook()

            assert [command.name for command in bot.tree.get_commands()] == ["dev"]
            assert bot.get_cog(RSC_COG_NAME) is None
        (record,) = [r for r in caplog.records if r.name == "rsc.bot"]
        assert record.exc_info is not None


class TestLogCommands:
    """`/rsc loglevel` and `/logs tail`, run against the logging the entry point sets up."""

    @pytest.fixture(params=["INFO"])
    async def logged_bot(self, request, migrated_url, tmp_path, monkeypatch):
        """A bot whose logging started at INFO. A test that asks for "DEBUG" gets one started in debug mode."""
        touched = ("", "rsc", "ballchasing", *QUIET_LIBRARIES, *LLM_PAYLOAD_LOGGERS)
        saved = {name: (logging.getLogger(name).level, list(logging.getLogger(name).handlers)) for name in touched}
        monkeypatch.setattr(sys, "stdout", io.StringIO())
        bot = RSCBot(_settings(_dsn(migrated_url)), log_files=configure_logging(tmp_path, request.param))
        try:
            async with bot:
                await bot.setup_hook()
                yield bot
        finally:
            for name, (level, handlers) in saved.items():
                logger = logging.getLogger(name)
                for handler in set(logger.handlers) - set(handlers):
                    logger.removeHandler(handler)
                    handler.close()
                logger.setLevel(level)

    async def test_logs_tail_shows_the_end_of_the_bots_own_log_file(self, logged_bot, monkeypatch):
        wire = connect_wire(logged_bot, monkeypatch)
        logging.getLogger("rsc.core").info("a line only this test wrote")

        await deliver_interaction(
            logged_bot,
            slash_command("logs", "tail", user_id=MEMBER_ID, guild_permissions=discord.Permissions(administrator=True)),
        )

        (reply,) = wire.sent
        assert "rsc.core: a line only this test wrote" in reply.message["content"]
        assert reply.message["flags"] == discord.MessageFlags(ephemeral=True).value

    async def test_rsc_loglevel_turns_debug_records_on_in_the_log_file(self, logged_bot, monkeypatch, tmp_path):
        connect_wire(logged_bot, monkeypatch)
        logging.getLogger("rsc.core").debug("debug before the command")

        await deliver_interaction(logged_bot, slash_command("rsc", "loglevel", user_id=OWNER_ID, options={"level": "DEBUG"}))
        logging.getLogger("rsc.core").debug("debug after the command")

        text = (tmp_path / MAIN_LOG_NAME).read_text(encoding="utf-8")
        assert "debug after the command" in text
        assert "debug before the command" not in text

    @pytest.mark.parametrize(
        ("levels", "written"),
        [
            (["DEBUG"], ["[INFO] rsc.core: Log level changed from INFO to DEBUG by user {owner}."]),
            (["WARNING"], ["[INFO] rsc.core: Log level changed from INFO to WARNING by user {owner}."]),
            (
                ["ERROR", "WARNING"],
                [
                    "[INFO] rsc.core: Log level changed from INFO to ERROR by user {owner}.",
                    "[WARNING] rsc.core: Log level changed from ERROR to WARNING by user {owner}.",
                ],
            ),
            (["INFO"], ["[INFO] rsc.core: Log level changed from INFO to INFO by user {owner}."]),
        ],
    )
    async def test_every_rsc_loglevel_change_is_written_to_the_log_whichever_way_it_goes(
        self, logged_bot, monkeypatch, tmp_path, levels, written
    ):
        connect_wire(logged_bot, monkeypatch)

        for level in levels:
            await deliver_interaction(logged_bot, slash_command("rsc", "loglevel", user_id=OWNER_ID, options={"level": level}))

        lines = (tmp_path / MAIN_LOG_NAME).read_text(encoding="utf-8").splitlines()
        assert [line.partition("] ")[2] for line in lines if "Log level changed" in line] == [
            line.format(owner=OWNER_ID) for line in written
        ]

    async def test_rsc_loglevel_at_debug_does_not_start_llm_payload_logging(self, logged_bot, monkeypatch, tmp_path):
        connect_wire(logged_bot, monkeypatch)

        await deliver_interaction(logged_bot, slash_command("rsc", "loglevel", user_id=OWNER_ID, options={"level": "DEBUG"}))
        logging.getLogger("rsc.core").debug("debug after the command")
        logging.getLogger("rsc.llm").debug("Original Question: private text")
        logging.getLogger("rsc.llm.agent").debug("Tool arguments: private text")

        assert sorted(path.name for path in tmp_path.iterdir()) == [MAIN_LOG_NAME]
        text = (tmp_path / MAIN_LOG_NAME).read_text(encoding="utf-8")
        assert "debug after the command" in text
        assert "private text" not in text

    @pytest.mark.parametrize("logged_bot", ["INFO", "DEBUG"], indirect=True)
    async def test_logs_traceback_never_shows_an_llm_debug_record(self, logged_bot, monkeypatch):
        wire = connect_wire(logged_bot, monkeypatch)
        traceback = slash_command("logs", "traceback", user_id=MEMBER_ID, guild_permissions=discord.Permissions(administrator=True))
        await deliver_interaction(logged_bot, slash_command("rsc", "loglevel", user_id=OWNER_ID, options={"level": "DEBUG"}))
        try:
            raise TimeoutError("retried by the client")
        except TimeoutError:
            logging.getLogger("rsc.llm").debug("Original Question: private text", exc_info=True)

        await deliver_interaction(logged_bot, traceback)
        try:
            raise TimeoutError("not retried")
        except TimeoutError:
            logging.getLogger("rsc.llm").exception("the answer failed")
        await deliver_interaction(logged_bot, traceback)

        _, nothing_yet, shown = wire.sent
        assert nothing_yet.message["embeds"][0]["description"].startswith("No exceptions logged since")
        assert "the answer failed" in shown.message["content"]
        assert "private text" not in str(nothing_yet.message) + str(shown.message)
