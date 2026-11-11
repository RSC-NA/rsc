"""The bot's slash command tree. It decides which commands Discord gets and what a failed command replies."""

import hashlib
import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands
from discord.utils import MISSING

log = logging.getLogger("rsc.tree")

# The top-level commands the bot registers with Discord. A command in neither set fails
# tests/test_command_sync.py, so adding one is always a decision.
SYNCED_COMMANDS = frozenset(
    {
        "8ball",
        "accolades",
        "accounts",
        "addrole",
        "admin",
        "ask",
        "assign",
        "ballchasing",
        "bulkaddrole",
        "bulkremoverole",
        "captains",
        "combinemanager",
        "combines",
        "dates",
        "dev",
        "devleague",
        "devleaguemanager",
        "drafteligible",
        "feet",
        "franchises",
        "freeagent",
        "freeagents",
        "getallwithrole",
        "getid",
        "getmassid",
        "getreactlist",
        "help",
        "intent",
        "leagues",
        "llm",
        "logs",
        "match",
        "numbers",
        "permfa",
        "playerinfo",
        "playerstats",
        "playoffs",
        "removerole",
        "reportmatch",
        "resolve",
        "roll",
        "roster",
        "rps",
        "rsc",
        "schedule",
        "season",
        "serverinfo",
        "setchannelperm",
        "signup",
        "signupstatus",
        "standings",
        "teams",
        "teamstats",
        "thread",
        "tiers",
        "trackers",
        "transactions",
        "unassign",
        "userinfo",
        "waivers",
        "welcome",
        "whatami",
    }
)
# Defined in the cog but kept out of Discord, as production had them disabled under Red. Issue #30.
UNPUBLISHED_COMMANDS = frozenset({"clearallavailability", "clearavailability", "devtest", "leagueinfo", "mod", "staff"})


def command_list_problems(defined: set[str]) -> list[str]:
    """What is wrong with the two command sets, given the top-level commands the code defines. Empty when they agree."""
    problems = [
        f"/{name} is defined but is in neither rsc.tree.SYNCED_COMMANDS nor UNPUBLISHED_COMMANDS. "
        "Add it to SYNCED_COMMANDS to publish it, or to UNPUBLISHED_COMMANDS to keep it out of Discord."
        for name in sorted(defined - SYNCED_COMMANDS - UNPUBLISHED_COMMANDS)
    ]
    problems += [
        f"/{name} is listed in rsc.tree but no such command is defined. Remove it from the list."
        for name in sorted((SYNCED_COMMANDS | UNPUBLISHED_COMMANDS) - defined)
    ]
    problems += [f"/{name} is in both SYNCED_COMMANDS and UNPUBLISHED_COMMANDS." for name in sorted(SYNCED_COMMANDS & UNPUBLISHED_COMMANDS)]
    return problems


def command_list_hash(tree: app_commands.CommandTree[Any]) -> str:
    """A hash of what a sync would send Discord: every command with its options, descriptions and permissions."""
    payload = sorted((command.to_dict(tree) for command in tree.get_commands()), key=lambda command: command["name"])
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _permission_list(permissions: list[str]) -> str:
    names = [f'"{permission.replace("_", " ").title()}"' for permission in permissions]
    joined = f"{', '.join(names[:-1])}, and {names[-1]}" if len(names) > 2 else " and ".join(names)
    return joined.replace("Guild", "Server")


class RSCTree(app_commands.CommandTree[commands.Bot]):
    def __init__(self, client: commands.Bot) -> None:
        super().__init__(client)
        # discord.py assigns on_error per instance, and the type checker rejects a subclass method in its place.
        self.error(reply_to_error)

    def add_command(
        self,
        command: app_commands.Command[Any, ..., Any] | app_commands.ContextMenu | app_commands.Group,
        /,
        *,
        guild: discord.abc.Snowflake | None = MISSING,
        guilds: Sequence[discord.abc.Snowflake] = MISSING,
        override: bool = False,
    ) -> None:
        """Add a command only if it is in `SYNCED_COMMANDS`.

        A command that never enters the tree cannot be synced or invoked, however it is loaded.
        """
        if command.name in SYNCED_COMMANDS:
            super().add_command(command, guild=guild, guilds=guilds, override=override)

    async def interaction_check(self, interaction: discord.Interaction[commands.Bot]) -> bool:
        return not interaction.user.bot


async def reply_to_error(interaction: discord.Interaction[commands.Bot], error: app_commands.AppCommandError, /) -> None:
    """Reply to a failed command and log what was unexpected.

    The branch order matters. `BotMissingPermissions` is a `CheckFailure`, so it has to be
    matched first or members are told they lack a permission the bot lacks. Every unexpected
    error is logged with its traceback, which is what Sentry and `/logs traceback` read.
    """
    if isinstance(error, app_commands.CommandNotFound):
        await _reply(interaction, "Command not found.")
        log.warning(
            f"Application command {error.name} could not be resolved. Discord still lists a command the bot no longer has. "
            "Run /dev sync to update the list."
        )
    elif isinstance(error, app_commands.CommandInvokeError):
        name = error.command.qualified_name
        log.error(f"Exception in command '{name}'", exc_info=error.original)
        message = f"Error in command '{name}'."
        if interaction.user.id in (interaction.client.owner_ids or ()):
            message += " Check your console or logs for details."
        await _reply(interaction, f"`{message}`")
    elif isinstance(error, app_commands.TransformerError):
        if error.__cause__:
            log.error("Error in an app command transformer.", exc_info=error.__cause__)
        await _reply(interaction, str(error))
    elif isinstance(error, app_commands.BotMissingPermissions):
        permissions = _permission_list(error.missing_permissions)
        if len(error.missing_permissions) == 1:
            await _reply(interaction, f"I require the {permissions} permission to execute that command.")
        else:
            await _reply(interaction, f"I require {permissions} permissions to execute that command.")
    elif isinstance(error, app_commands.NoPrivateMessage):
        await _reply(interaction, "That command is not available in DMs.")
    elif isinstance(error, app_commands.CommandOnCooldown):
        retry_at = discord.utils.format_dt(datetime.now(UTC) + timedelta(seconds=error.retry_after), "R")
        await _reply(interaction, f"This command is on cooldown. Try again {retry_at}.", delete_after=error.retry_after)
    elif isinstance(error, app_commands.CheckFailure):
        await _reply(interaction, "You are not permitted to use this command.")
    else:
        log.error(type(error).__name__, exc_info=error)


async def _reply(interaction: discord.Interaction[commands.Bot], content: str, *, delete_after: float | None = None) -> None:
    """Send an error reply by whichever route the interaction still has."""
    if not interaction.response.is_done():
        await interaction.response.send_message(content, ephemeral=True, delete_after=delete_after)
        return
    if interaction.is_expired():
        # The token is spent, so only a plain channel message can still arrive. It is public.
        if not isinstance(interaction.channel, discord.abc.Messageable):
            return
        if delete_after is None:
            await interaction.channel.send(content)
        else:
            await interaction.channel.send(content, delete_after=delete_after)
        return
    message = await interaction.followup.send(content, ephemeral=True, wait=True)
    if delete_after is not None:
        await message.delete(delay=delete_after)
