"""Every slash command fits Discord's limits, so `/dev sync` never fails at upload.

The command list is the one the command reference is built from, every command
Discord gets, so a new command or group is checked without adding anything
here. A failure names the command and the limit.
"""

from typing import Any

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from rsc import command_limits
from rsc.command_reference import published_commands
from rsc.enums import Status
from rsc.transformers import StatusTransformer

TOP_LEVEL = published_commands()


def _payload(command: Any) -> dict[str, Any]:
    """What discord.py uploads for one top-level command."""
    return command.to_dict(app_commands.CommandTree(discord.Client(intents=discord.Intents.default())))


@pytest.mark.parametrize("command", TOP_LEVEL, ids=lambda c: c.name)
def test_command_fits_discord_limits(command):
    """A group counts as one command, with every subcommand, option and choice under it.

    Over 8000 characters, shorten descriptions, swap a fixed choice list for
    autocomplete (see StatusTransformer), or move a subgroup out to its own
    top-level command (issue #55).
    """
    found = command_limits.problems(_payload(command))
    assert not found, "\n".join(found)


def test_top_level_command_count_fits():
    assert len(TOP_LEVEL) <= command_limits.MAX_TOP_LEVEL_COMMANDS


def test_the_whole_list_is_checked_for_its_size_and_for_each_command():
    payloads = [{"name": f"cmd{n}", "description": "d"} for n in range(command_limits.MAX_TOP_LEVEL_COMMANDS)]
    assert command_limits.list_problems(payloads) == []

    found = command_limits.list_problems([*payloads, {"name": "Bad Name", "description": "d"}])

    assert found[0] == "101 top-level commands, over Discord's 100"
    assert any(line.startswith("/Bad Name: name must be") for line in found)


# The checker itself, on commands built to break each limit.


def test_checker_counts_every_name_description_and_choice():
    payload = {
        "name": "group",
        "description": "abc",
        "options": [
            {
                "name": "sub",
                "description": "de",
                "type": 1,
                "options": [{"name": "opt", "description": "f", "choices": [{"name": "Yes", "value": "Y"}]}],
            }
        ],
    }
    assert command_limits.size(payload) == len("groupabcsubdeoptfYesY")


def test_checker_reports_an_oversized_group_by_name():
    class Big(commands.Cog):
        big = app_commands.Group(name="big", description="Too much")

        for n in range(25):

            @big.command(name=f"sub{n}", description="x" * 100)
            @app_commands.describe(**{f"o{i}": "y" * 100 for i in range(4)})
            async def _sub(self, interaction: discord.Interaction, o0: str, o1: str, o2: str, o3: str): ...

    found = command_limits.problems(_payload(Big.__cog_app_commands__[0]))
    assert any(line.startswith("/big is ") and "over Discord's 8000" in line for line in found), found


def test_checker_reports_each_broken_limit_with_its_path():
    payload = {
        "name": "Bad Name",
        "description": "",
        "options": [
            {"name": "sub", "description": "ok", "type": 1, "options": [{"name": f"o{i}", "description": "d"} for i in range(26)]},
            {"name": "pick", "description": "ok", "type": 3, "choices": [{"name": f"c{i}", "value": "v" * 101} for i in range(26)]},
        ],
    }
    found = "\n".join(command_limits.problems(payload))

    assert "/Bad Name: name must be" in found
    assert "/Bad Name: description is 0 characters" in found
    assert "/Bad Name sub: has 26 options" in found
    assert "/Bad Name [pick]: has 26 choices" in found
    assert "/Bad Name [pick]: choice 'c0' value is over 100" in found


def test_autocomplete_options_add_no_choices_to_the_upload():
    class Cog(commands.Cog):
        @app_commands.command(name="cmd", description="d")
        async def _cmd(self, interaction: discord.Interaction, status: app_commands.Transform[Status, StatusTransformer]): ...

    (option,) = _payload(Cog.__cog_app_commands__[0])["options"]
    assert option["autocomplete"] is True
    assert not option.get("choices")
