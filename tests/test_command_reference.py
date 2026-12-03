from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from rsc.checks import bot_owner_required, configured_role_required, elevated_role_required
from rsc.command_reference import collect, page, published_commands, render
from rsc.enums import StaffPositions
from rsc.tree import SYNCED_COMMANDS, UNPUBLISHED_COMMANDS

COMMANDS_PAGE = Path(__file__).parent.parent / "docs" / "commands.md"


def test_committed_page_matches_the_code():
    assert page() == COMMANDS_PAGE.read_text(), (
        "docs/commands.md is out of date. Run `uv run python -m rsc.command_reference` and commit the result."
    )


def test_the_page_is_built_from_every_command_discord_gets():
    assert {command.name for command in published_commands()} == SYNCED_COMMANDS


def test_the_page_documents_no_command_that_is_kept_out_of_discord():
    headings = {line.split()[1] for line in page().splitlines() if line.startswith("## /")}

    assert headings.isdisjoint(f"/{name}" for name in UNPUBLISHED_COMMANDS)
    assert "/dev" in headings


def test_the_page_ends_by_naming_the_unpublished_commands_and_their_issue():
    closing = page().splitlines()[-1]

    assert all(f"`/{name}`" in closing for name in UNPUBLISHED_COMMANDS)
    assert "https://github.com/RSC-NA/rsc/issues/30" in closing


def test_every_bot_owner_command_is_hidden_from_members_without_administrator():
    """Discord shows a command only to members with its top-level default_permissions, and the owner check refuses
    everyone else, so an owner-only command needs both gates. Administrator is the strongest gate Discord has."""
    roots = {root.name: root for root in published_commands()}
    exposed = [
        command.qualified_name
        for top in collect(list(roots.values()))
        for command in top.commands
        if command.access.owner_only and not (roots[top.name].default_permissions or discord.Permissions.none()).administrator
    ]

    assert exposed == []


def test_the_dev_commands_are_shown_as_bot_owner_only():
    for heading in ("### /dev sync", "### /dev update"):
        assert "**Who can run it:** Bot owner only" in _section(page(), heading)


class AccessCog(commands.Cog):
    _settings = app_commands.Group(
        name="settings",
        description="Settings",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )
    _stats = app_commands.Group(name="stats", description="Stats", guild_only=True)

    @_settings.command(name="secret", description="Owner only")
    @bot_owner_required()
    async def _secret(self, interaction: discord.Interaction): ...

    @_settings.command(name="roles", description="Needs roles too")
    @app_commands.checks.has_permissions(manage_roles=True)
    async def _roles(self, interaction: discord.Interaction): ...

    @_stats.command(name="pull", description="Staff positions")
    @elevated_role_required(StaffPositions.NUMBERS, StaffPositions.ADMIN)
    async def _pull(self, interaction: discord.Interaction): ...

    @_stats.command(name="peaks", description="Configured role")
    @configured_role_required("Numbers Committee", lambda cog, guild: cog.numbers_role(guild))
    async def _peaks(self, interaction: discord.Interaction): ...

    @app_commands.command(name="kick", description="Permissions only")
    @app_commands.default_permissions(kick_members=True)
    @app_commands.guild_only
    async def _kick(self, interaction: discord.Interaction): ...

    @app_commands.command(name="ping", description="Anyone, anywhere")
    async def _ping(self, interaction: discord.Interaction): ...


def _section(page: str, heading: str) -> str:
    start = page.index(f"{heading}\n")
    end = page.find("\n#", start + len(heading))
    return page[start : end if end != -1 else None]


def test_who_can_run_it():
    page = render(collect(AccessCog.__cog_app_commands__))

    assert "**Who can run it:** Bot owner only" in _section(page, "### /settings secret")
    assert "**Who can run it:** Manage Roles and Manage Server" in _section(page, "### /settings roles")
    assert "**Who can run it:** Manage Server, or staff position: Admin, Numbers\n" in _section(page, "### /stats pull")
    assert "**Who can run it:** Manage Server, or the Numbers Committee role\n" in _section(page, "### /stats peaks")
    assert "**Who can run it:** Kick Members\n" in _section(page, "## /kick")
    assert "**Who can run it:** Anyone\n" in _section(page, "## /ping")


def test_every_option_has_a_description_that_fits():
    """Discord shows an option's description as its only help, and allows 100 characters.

    discord.py fills in "…" for an option with no describe() text, and cuts a longer
    one to 100 characters ending in "…", so a trailing "…" means one or the other.
    """
    problems = []
    for root in published_commands():
        nodes = [root, *root.walk_commands()] if isinstance(root, app_commands.Group) else [root]
        for node in nodes:
            if len(node.description) > 100:
                problems.append(f"/{node.qualified_name} description is {len(node.description)} characters")
            if isinstance(node, app_commands.Command):
                problems += [
                    f"/{node.qualified_name} {p.name} has no description, or one over 100 characters"
                    for p in node.parameters
                    if p.description.endswith("…")
                ]
    assert not problems, "\n".join(problems)


def test_only_commands_outside_guild_only_mention_direct_messages():
    page = render(collect(AccessCog.__cog_app_commands__))

    assert "direct messages" in _section(page, "## /ping")
    assert "direct messages" not in _section(page, "## /kick")
