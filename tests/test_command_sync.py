"""Which slash commands exist, and which of them Discord is told about."""

from rsc.core import RSC
from rsc.dev import Dev
from rsc.tree import command_list_problems


def _defined() -> set[str]:
    return {command.name for cog in (RSC, Dev) for command in cog.__cog_app_commands__ if command.parent is None}


def test_every_top_level_command_has_a_decision():
    """A new command must be put in one of the two sets in rsc/tree.py. The failure message says which."""
    problems = command_list_problems(_defined())

    assert problems == [], "\n".join(problems)
