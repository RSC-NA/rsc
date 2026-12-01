"""Discord's limits on a slash command, checked before the bot uploads it.

When one command breaks a limit, Discord refuses the whole sync and no command is
updated. `problems()` takes the payload discord.py uploads for one top-level
command (`command.to_dict(tree)`) and lists every limit it breaks, so a test can
check every command, group or not, without knowing anything about it.
`list_problems()` does the same for the whole list, which is what the preflight
(`python -m rsc --check`) runs.

Limits are from https://discord.com/developers/docs/interactions/application-commands
"""

import re
from collections.abc import Sequence
from typing import Any

MAX_COMMAND_SIZE = 8000
MAX_NAME = 32
MAX_DESCRIPTION = 100
MAX_CHILDREN = 25
MAX_CHOICES = 25
MAX_CHOICE_NAME = 100
MAX_CHOICE_VALUE = 100
MAX_TOP_LEVEL_COMMANDS = 100

SUBCOMMAND = 1
SUBCOMMAND_GROUP = 2

NAME_PATTERN = re.compile(r"^[-_'\w]{1,32}$")


def size(node: dict[str, Any]) -> int:
    """Characters Discord counts toward MAX_COMMAND_SIZE: every name, description and choice."""
    total = len(node["name"]) + len(node.get("description", ""))
    total += sum(len(choice["name"]) + len(str(choice["value"])) for choice in node.get("choices") or [])
    return total + sum(size(option) for option in node.get("options") or [])


def problems(command: dict[str, Any]) -> list[str]:
    """Every limit the top-level command payload `command` breaks, as readable lines."""
    found = []
    total = size(command)
    if total > MAX_COMMAND_SIZE:
        found.append(f"/{command['name']} is {total} characters, over Discord's {MAX_COMMAND_SIZE}")
    _check(command, f"/{command['name']}", found)
    return found


def list_problems(commands: Sequence[dict[str, Any]]) -> list[str]:
    """Every limit the uploaded command list breaks: how many commands there are, then each command's own."""
    found = []
    if len(commands) > MAX_TOP_LEVEL_COMMANDS:
        found.append(f"{len(commands)} top-level commands, over Discord's {MAX_TOP_LEVEL_COMMANDS}")
    return found + [line for command in commands for line in problems(command)]


def _check(node: dict[str, Any], path: str, found: list[str]) -> None:
    name = node["name"]
    if len(name) > MAX_NAME or not NAME_PATTERN.match(name) or name != name.lower():
        found.append(f"{path}: name must be 1-{MAX_NAME} lowercase letters, digits, - or _")
    description = node.get("description", "")
    if not 1 <= len(description) <= MAX_DESCRIPTION:
        found.append(f"{path}: description is {len(description)} characters, allowed 1-{MAX_DESCRIPTION}")

    options = node.get("options") or []
    if len(options) > MAX_CHILDREN:
        found.append(f"{path}: has {len(options)} options or subcommands, max {MAX_CHILDREN}")

    choices = node.get("choices") or []
    if len(choices) > MAX_CHOICES:
        found.append(f"{path}: has {len(choices)} choices, max {MAX_CHOICES}")
    for choice in choices:
        if not 1 <= len(choice["name"]) <= MAX_CHOICE_NAME:
            found.append(f"{path}: choice {choice['name']!r} name is over {MAX_CHOICE_NAME} characters")
        if isinstance(choice["value"], str) and len(choice["value"]) > MAX_CHOICE_VALUE:
            found.append(f"{path}: choice {choice['name']!r} value is over {MAX_CHOICE_VALUE} characters")

    for option in options:
        child = f"{path} {option['name']}" if option.get("type") in (SUBCOMMAND, SUBCOMMAND_GROUP) else f"{path} [{option['name']}]"
        _check(option, child, found)
