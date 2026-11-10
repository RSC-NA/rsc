import logging
import re
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from rsc.developer.recorder import ExceptionRecorder
from rsc.transformers import MemberTransformer
from rsc.tree import SYNCED_COMMANDS, UNPUBLISHED_COMMANDS, RSCTree, command_list_problems

OWNER_ID = 1001
MEMBER_ID = 2002


@app_commands.command(name="ping", description="Ping")
async def ping(interaction: discord.Interaction):
    pass


settings_group = app_commands.Group(name="rsc", description="Settings")


@settings_group.command(name="timezone", description="Time zone")
async def timezone(interaction: discord.Interaction):
    pass


@pytest.fixture
def tree():
    bot = commands.Bot(command_prefix="!", intents=discord.Intents.default(), tree_cls=RSCTree, owner_ids={OWNER_ID})
    assert isinstance(bot.tree, RSCTree)
    return bot.tree


def _interaction(tree, *, user_id=MEMBER_ID, responded=False, expired=False):
    interaction = MagicMock(spec=discord.Interaction)
    interaction.client = tree.client
    interaction.user = MagicMock(spec=discord.Member, id=user_id, bot=False)
    interaction.response = MagicMock(is_done=MagicMock(return_value=responded), send_message=AsyncMock())
    interaction.followup = MagicMock(send=AsyncMock(return_value=MagicMock(delete=AsyncMock())))
    interaction.is_expired = MagicMock(return_value=expired)
    interaction.channel = MagicMock(spec=discord.TextChannel, send=AsyncMock())
    return interaction


def _replies(interaction) -> dict[str, list]:
    """Every reply the handler sent, by delivery path."""
    return {
        "response": interaction.response.send_message.await_args_list,
        "followup": interaction.followup.send.await_args_list,
        "channel": interaction.channel.send.await_args_list,
    }


def _only_reply(interaction, path: str):
    replies = _replies(interaction)
    assert [name for name, calls in replies.items() if calls] == [path]
    (call,) = replies[path]
    return call


async def _fresh_reply(tree, error, **kwargs) -> str:
    interaction = _interaction(tree, **kwargs)
    await tree.on_error(interaction, error)
    call = _only_reply(interaction, "response")
    assert call.kwargs["ephemeral"] is True
    return call.args[0]


def _exception(record: logging.LogRecord) -> BaseException | None:
    assert isinstance(record.exc_info, tuple)
    return record.exc_info[1]


def _errors(caplog) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.levelno >= logging.ERROR]


class TestReplies:
    async def test_command_not_found(self, tree, caplog):
        with caplog.at_level(logging.WARNING, logger="rsc.tree"):
            reply = await _fresh_reply(tree, app_commands.CommandNotFound("oldcommand", []))

        assert reply == "Command not found."
        assert [record.levelno for record in caplog.records] == [logging.WARNING]
        assert "oldcommand" in caplog.text

    async def test_command_invoke_error_for_a_member(self, tree):
        reply = await _fresh_reply(tree, app_commands.CommandInvokeError(timezone, RuntimeError("boom")))

        assert reply == "`Error in command 'rsc timezone'.`"

    async def test_command_invoke_error_points_an_owner_at_the_logs(self, tree):
        error = app_commands.CommandInvokeError(ping, RuntimeError("boom"))

        reply = await _fresh_reply(tree, error, user_id=OWNER_ID)

        assert reply == "`Error in command 'ping'. Check your console or logs for details.`"

    async def test_transformer_error(self, tree, caplog):
        error = app_commands.TransformerError("nobody", discord.AppCommandOptionType.user, MemberTransformer())

        reply = await _fresh_reply(tree, error)

        assert reply == "Failed to convert nobody to Member"
        assert _errors(caplog) == []

    @pytest.mark.parametrize(
        ("missing", "expected"),
        [
            (["manage_roles"], 'I require the "Manage Roles" permission to execute that command.'),
            (["manage_roles", "manage_guild"], 'I require "Manage Roles" and "Manage Server" permissions to execute that command.'),
            (
                ["manage_roles", "manage_channels", "manage_nicknames"],
                'I require "Manage Roles", "Manage Channels", and "Manage Nicknames" permissions to execute that command.',
            ),
        ],
    )
    async def test_bot_missing_permissions_is_not_reported_as_the_members_fault(self, tree, missing, expected):
        assert await _fresh_reply(tree, app_commands.BotMissingPermissions(missing)) == expected

    async def test_no_private_message(self, tree):
        assert await _fresh_reply(tree, app_commands.NoPrivateMessage()) == "That command is not available in DMs."

    async def test_command_on_cooldown_says_when_and_removes_itself(self, tree):
        interaction = _interaction(tree)

        await tree.on_error(interaction, app_commands.CommandOnCooldown(app_commands.Cooldown(1, 30.0), 12.5))

        call = _only_reply(interaction, "response")
        assert re.fullmatch(r"This command is on cooldown\. Try again <t:\d+:R>\.", call.args[0])
        assert call.kwargs == {"ephemeral": True, "delete_after": 12.5}

    @pytest.mark.parametrize("error", [app_commands.CheckFailure(), app_commands.MissingPermissions(["manage_guild"])])
    async def test_check_failure(self, tree, error, caplog):
        assert await _fresh_reply(tree, error) == "You are not permitted to use this command."
        assert _errors(caplog) == []

    async def test_any_other_error_gets_no_reply(self, tree):
        interaction = _interaction(tree)

        await tree.on_error(interaction, app_commands.AppCommandError("unexpected"))

        assert not any(_replies(interaction).values())


class TestDelivery:
    async def test_a_fresh_interaction_gets_an_ephemeral_response(self, tree):
        interaction = _interaction(tree)

        await tree.on_error(interaction, app_commands.CheckFailure())

        call = _only_reply(interaction, "response")
        assert call.kwargs["ephemeral"] is True

    async def test_an_answered_interaction_gets_an_ephemeral_followup(self, tree):
        interaction = _interaction(tree, responded=True)

        await tree.on_error(interaction, app_commands.CheckFailure())

        call = _only_reply(interaction, "followup")
        assert call.args == ("You are not permitted to use this command.",)
        assert call.kwargs["ephemeral"] is True

    async def test_an_expired_interaction_gets_a_public_channel_message(self, tree):
        interaction = _interaction(tree, responded=True, expired=True)

        await tree.on_error(interaction, app_commands.CommandInvokeError(ping, RuntimeError("boom")))

        call = _only_reply(interaction, "channel")
        assert call.args == ("`Error in command 'ping'.`",)

    async def test_an_expired_interaction_with_no_channel_is_dropped_quietly(self, tree):
        interaction = _interaction(tree, responded=True, expired=True)
        interaction.channel = None

        await tree.on_error(interaction, app_commands.CheckFailure())

        interaction.followup.send.assert_not_awaited()

    async def test_a_cooldown_followup_is_deleted_when_the_cooldown_ends(self, tree):
        interaction = _interaction(tree, responded=True)

        await tree.on_error(interaction, app_commands.CommandOnCooldown(app_commands.Cooldown(1, 30.0), 4.0))

        _only_reply(interaction, "followup")
        interaction.followup.send.return_value.delete.assert_awaited_once_with(delay=4.0)


class TestLogging:
    """Sentry and `/logs traceback` only see errors logged at ERROR with the exception attached."""

    @pytest.fixture
    def recorder(self):
        recorder = ExceptionRecorder()
        logging.getLogger().addHandler(recorder)
        yield recorder
        logging.getLogger().removeHandler(recorder)

    async def test_a_command_crash_is_logged_with_the_original_exception(self, tree, caplog, recorder):
        boom = RuntimeError("boom")

        await tree.on_error(_interaction(tree), app_commands.CommandInvokeError(timezone, boom))

        (record,) = _errors(caplog)
        assert _exception(record) is boom
        assert "rsc timezone" in record.getMessage()
        assert [entry.summary for entry in recorder.entries()] == ["RuntimeError: boom"]

    async def test_an_unknown_error_is_logged_with_the_exception(self, tree, caplog, recorder):
        error = app_commands.AppCommandError("unexpected")

        await tree.on_error(_interaction(tree), error)

        (record,) = _errors(caplog)
        assert _exception(record) is error
        assert len(recorder.entries()) == 1

    async def test_a_transformer_that_crashed_is_logged_with_its_cause(self, tree, caplog, recorder):
        cause = KeyError("lookup")
        error = app_commands.TransformerError("nobody", discord.AppCommandOptionType.user, MemberTransformer())
        error.__cause__ = cause

        await tree.on_error(_interaction(tree), error)

        (record,) = _errors(caplog)
        assert _exception(record) is cause
        assert len(recorder.entries()) == 1


class TestInteractionCheck:
    async def test_bots_are_ignored(self, tree):
        interaction = _interaction(tree)
        interaction.user.bot = True

        assert await tree.interaction_check(interaction) is False

    async def test_members_pass(self, tree):
        assert await tree.interaction_check(_interaction(tree)) is True


class TestAllowlist:
    def test_a_listed_command_enters_the_tree(self, tree):
        assert "rsc" in SYNCED_COMMANDS

        tree.add_command(settings_group)

        assert [command.name for command in tree.get_commands()] == ["rsc"]
        assert tree.unpublished == set()

    def test_an_unlisted_command_never_enters_the_tree(self, tree):
        assert "ping" not in SYNCED_COMMANDS

        tree.add_command(ping)

        assert tree.get_commands() == []
        assert tree.get_command("ping") is None
        assert tree.unpublished == {"ping"}

    def test_the_two_lists_agree_with_matching_definitions(self):
        assert command_list_problems(set(SYNCED_COMMANDS | UNPUBLISHED_COMMANDS)) == []

    def test_a_new_command_in_neither_list_is_a_problem_that_says_what_to_do(self):
        (problem,) = command_list_problems({*SYNCED_COMMANDS, *UNPUBLISHED_COMMANDS, "brandnew"})

        assert "/brandnew" in problem
        assert "SYNCED_COMMANDS" in problem
        assert "UNPUBLISHED_COMMANDS" in problem

    def test_a_listed_command_that_no_longer_exists_is_a_problem(self):
        defined = set(SYNCED_COMMANDS | UNPUBLISHED_COMMANDS) - {"whatami", "devtest"}

        problems = command_list_problems(defined)

        assert len(problems) == 2
        assert any("/whatami" in problem for problem in problems)
        assert any("/devtest" in problem for problem in problems)
