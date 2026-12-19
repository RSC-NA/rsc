import asyncio
import logging
from collections.abc import Awaitable, Sequence
from enum import Enum
from typing import Any

import discord
from discord.ui import ActionRow, Container, Item, Separator, TextDisplay, TextInput
from rsc.bot import RSCBot
from rscapi.models.league import League

from rsc.abc import RSCMixIn
from rsc.const import DEFAULT_TIMEOUT, RSC_COG_NAME
from rsc.embeds import ErrorEmbed, fit_lines
from rsc.exceptions import ApiError, RscException, error_detail_lines

log = logging.getLogger("rsc.views")


async def ready_cog(interaction: discord.Interaction, guild: discord.Guild) -> RSCMixIn | None:
    """The RSC cog for a persistent button, or None after telling the clicker the bot is still starting.

    None when the cog is not loaded, and for a guild with no API or no league,
    where the API wrappers would raise KeyError, not RscException.
    Call it after deferring: it answers with a followup.
    """
    bot = interaction.client
    cog = bot.get_cog(RSC_COG_NAME) if isinstance(bot, RSCBot) else None
    if isinstance(cog, RSCMixIn) and cog.bot.api.has_api(guild.id) and cog.bot.api.has_league(guild.id):
        return cog
    log.warning(f"[{guild.name}] Button clicked before {RSC_COG_NAME} was ready")
    await interaction.followup.send(
        embed=ErrorEmbed(description="The bot is still starting up. Please try again in a minute."),
        ephemeral=True,
    )
    return None


# Generic View structures for use in any module


async def send_view(
    interaction: discord.Interaction,
    view: discord.ui.LayoutView,
    *,
    ephemeral: bool = True,
    allowed_mentions: discord.AllowedMentions = discord.utils.MISSING,
) -> None:
    """Show `view` as the response, or as a followup if the interaction was already answered.

    After a deferred command the followup replaces the "thinking" message, so
    `edit_original_response` on that interaction still edits the view.
    """
    if interaction.response.is_done():
        await interaction.followup.send(view=view, ephemeral=ephemeral, allowed_mentions=allowed_mentions)
    else:
        await interaction.response.send_message(view=view, ephemeral=ephemeral, allowed_mentions=allowed_mentions)


class AuthorOnlyView(discord.ui.View):
    """View class designed to only interact with the interaction author. Can subclass"""

    def __init__(self, interaction: discord.Interaction, timeout: float = DEFAULT_TIMEOUT):
        super().__init__(timeout=timeout)
        self.interaction = interaction
        self.author = interaction.user

    async def on_timeout(self):
        """Display time out message if we have reference to original"""
        if self.interaction:
            embed = discord.Embed(
                title="Time out",
                description="Sorry, you didn't respond quick enough. Please try again.",
                colour=discord.Colour.orange(),
            )

            await self.interaction.edit_original_response(embed=embed, view=None)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Check if the interaction user is the author. Allow or deny callbacks"""
        return interaction.user == self.author


class AuthorOnlyLayoutView(discord.ui.LayoutView):
    """View class designed to only interact with the interaction author. Can subclass"""

    def __init__(self, interaction: discord.Interaction, timeout: float = DEFAULT_TIMEOUT):
        super().__init__(timeout=timeout)
        self.interaction = interaction
        self.author = interaction.user
        self._answer_sent = asyncio.Event()
        self._answer_sent.set()

    async def stop_and_answer(self, answer: Awaitable[object]) -> None:
        """Stop the view, then send the answer to the click that stopped it.

        `stop()` runs before any await, so no later click is dispatched while the answer is on its way.
        """
        self._answer_sent.clear()
        self.stop()
        try:
            await answer
        finally:
            self._answer_sent.set()

    async def wait(self) -> bool:
        """Wait until the view stops, and until the answer from `stop_and_answer` is sent.

        The caller edits the same message next, and Discord applies edits in arrival order.
        An edit sent before the click's answer would be covered by it.
        """
        timed_out = await super().wait()
        await self._answer_sent.wait()
        return timed_out

    async def on_timeout(self):
        """Display time out message if we have reference to original"""
        if self.interaction:
            view = ResultView(
                title="Time Out",
                description="Sorry, you didn't respond quick enough. Please try again.",
                # Timeouts are always yellow
                colour=discord.Colour.yellow(),
            )
            await self.interaction.edit_original_response(view=view)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Check if the interaction user is the author. Allow or deny callbacks"""
        return interaction.user == self.author


class ResultView(discord.ui.LayoutView):
    """A simple LayoutView that displays a result message in a single Container."""

    def __init__(self, *, title: str, description: str, colour: discord.Colour):
        super().__init__(timeout=None)
        self.add_item(
            Container(
                TextDisplay(f"## {title}"),
                TextDisplay(description),
                accent_colour=colour,
            )
        )


def api_error_view(exc: RscException) -> ResultView:
    """The API's message and detail lines, then the status and error type, as a red card."""
    message = exc.message or "An unknown error occurred..."
    if not isinstance(exc, ApiError):
        return ResultView(title="API Error", description=f"{message}\n-# {type(exc).__name__}", colour=discord.Colour.red())
    # Room for the status line inside Discord's 4,000 characters.
    body = fit_lines(message, error_detail_lines(exc.extra), 3800)
    return ResultView(title="API Error", description=f"{body}\n-# Status {exc.status} · {type(exc).__name__}", colour=discord.Colour.red())


class Choice(Enum):
    """What the user pressed on a `ConfirmLayoutView`. A timeout leaves no choice."""

    CONFIRM = "confirm"
    DRY_RUN = "dry run"
    CANCEL = "cancel"


class _ConfirmLayoutButton(discord.ui.Button["ConfirmLayoutView"]):
    def __init__(self, *, choice: Choice, label: str, style: discord.ButtonStyle):
        super().__init__(label=label, style=style)
        self.choice = choice

    async def callback(self, interaction: discord.Interaction):
        if self.view is not None:
            await self.view.finish(interaction, self.choice)


class ConfirmLayoutView(AuthorOnlyLayoutView):
    """A Components V2 confirm/cancel prompt for the invoking user, with an optional Dry run button.

    Every click is answered with one `interaction.response.edit_message`, so Discord
    never shows "This interaction failed", and the buttons are replaced by a result
    (`working_title` on confirm, `cancelled_title` on cancel). On timeout the prompt
    is replaced by a "Time Out" result and `choice` stays None. `result` is True only
    after Confirm, so a cancel, a dry run and a timeout all mean "do not write".

    Usage:
        view = ConfirmLayoutView(interaction, title="Delete Franchise", description=..., confirm_style=discord.ButtonStyle.danger)
        await view.prompt()
        await view.wait()
        if view.result:
            ...  # then edit_original_response with the outcome

    `body` replaces the title and description with prebuilt items, shown above the buttons as given.
    """

    def __init__(
        self,
        interaction: discord.Interaction,
        *,
        title: str = "",
        description: str = "",
        body: Sequence[Item[Any]] = (),
        confirm_label: str = "Confirm",
        confirm_style: discord.ButtonStyle = discord.ButtonStyle.success,
        dry_run_label: str | None = None,
        cancel_label: str = "Cancel",
        working_title: str = "Working",
        working_description: str = "Please wait...",
        cancelled_title: str = "Cancelled",
        cancelled_description: str = "Nothing was changed.",
        colour: discord.Colour | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ):
        super().__init__(interaction=interaction, timeout=timeout)
        self.choice: Choice | None = None
        self.outcomes = {
            Choice.CONFIRM: (working_title, working_description, discord.Colour.yellow()),
            Choice.DRY_RUN: ("Dry Run", "Nothing will be changed. Please wait...", discord.Colour.yellow()),
            Choice.CANCEL: (cancelled_title, cancelled_description, discord.Colour.red()),
        }
        if not body:
            body = (TextDisplay(f"## {title}"), TextDisplay(description), Separator(spacing=discord.SeparatorSpacing.small))
        buttons = [_ConfirmLayoutButton(choice=Choice.CONFIRM, label=confirm_label, style=confirm_style)]
        if dry_run_label:
            buttons.append(_ConfirmLayoutButton(choice=Choice.DRY_RUN, label=dry_run_label, style=discord.ButtonStyle.secondary))
        buttons.append(_ConfirmLayoutButton(choice=Choice.CANCEL, label=cancel_label, style=discord.ButtonStyle.secondary))
        self.add_item(Container(*body, ActionRow(*buttons), accent_colour=colour or discord.Colour.orange()))

    @property
    def result(self) -> bool:
        return self.choice is Choice.CONFIRM

    async def prompt(self, *, ephemeral: bool = True):
        """Show the prompt as the response, or as a followup if the interaction was already answered.

        A mention in a Components V2 text display pings, and a prompt only names people.
        """
        await send_view(self.interaction, self, ephemeral=ephemeral, allowed_mentions=discord.AllowedMentions.none())

    async def finish(self, interaction: discord.Interaction, choice: Choice):
        """Record the first choice and answer its click by replacing the prompt with the outcome.

        A click dispatched in the same instant as the first finds the choice made and
        is left alone, so the prompt is answered once.
        """
        if self.choice is not None:
            return
        self.choice = choice
        title, description, colour = self.outcomes[choice]
        await self.stop_and_answer(interaction.response.edit_message(view=ResultView(title=title, description=description, colour=colour)))

    async def on_timeout(self):
        if self.interaction:
            view = ResultView(
                title="Time Out",
                description="Sorry, you didn't respond quick enough. Nothing was changed. Please try again.",
                colour=discord.Colour.yellow(),
            )
            await self.interaction.edit_original_response(view=view)


# Generic Buttons


class ConfirmButton(discord.ui.Button):
    """Generic Confirm Button"""

    def __init__(self):
        super().__init__(label="Confirm", custom_id="confirmed", style=discord.ButtonStyle.green)

    async def callback(self, interaction: discord.Interaction):
        """Button will callback to the containing view `confirm()` function"""
        if self.view:
            await self.view.confirm(interaction)


class DeclineButton(discord.ui.Button):
    """Generic Decline Button"""

    def __init__(self):
        super().__init__(label="Decline", custom_id="declined", style=discord.ButtonStyle.red)

    async def callback(self, interaction: discord.Interaction):
        """Button will callback to the containing view `decline()` function"""
        if self.view:
            await self.view.decline(interaction)


class NextButton(discord.ui.Button):
    """Generic Next Button"""

    def __init__(self):
        super().__init__(label="Next", custom_id="next", style=discord.ButtonStyle.green)

    async def callback(self, interaction: discord.Interaction):
        """Button will callback to the containing view `decline()` function"""
        if self.view:
            await self.view.confirm(interaction)


class NoButton(discord.ui.Button):
    """Generic No Button"""

    def __init__(self):
        super().__init__(label="No", custom_id="no", style=discord.ButtonStyle.red)

    async def callback(self, interaction: discord.Interaction):
        """Button will callback to the containing view `no()` function"""
        if self.view:
            await self.view.decline(interaction)


class YesButton(discord.ui.Button):
    """Generic Yes Button"""

    def __init__(self):
        super().__init__(label="Yes", custom_id="yes", style=discord.ButtonStyle.green)

    async def callback(self, interaction: discord.Interaction):
        """Button will callback to the containing view `confirm()` function"""
        if self.view:
            await self.view.confirm(interaction)


class AgreeButton(discord.ui.Button):
    """Generic Agree Button"""

    def __init__(self):
        super().__init__(label="Agree", custom_id="agree", style=discord.ButtonStyle.green)

    async def callback(self, interaction: discord.Interaction):
        """Button will callback to the containing view `confirm()` function"""
        if self.view:
            await self.view.confirm(interaction)


class LinkButton(discord.ui.Button):
    def __init__(self, label: str, url: str, style: discord.ButtonStyle = discord.ButtonStyle.link):
        super().__init__(label=label, url=url, style=style)


# RSC League Selection


class LeagueSelect(discord.ui.Select):
    def __init__(self, leagues: list[League]):
        super().__init__(placeholder="Select a league...")
        self.build(leagues)

        # Typing
        self.view: LeagueSelectView

    def build(self, leagues: list[League]):
        for league in leagues:
            self.add_option(label=league.name, value=str(league.id))

    async def callback(self, interaction: discord.Interaction):
        if self.view:
            await self.view.save_selection(interaction, self.values)


class LeagueSelectView(AuthorOnlyView):
    def __init__(
        self,
        interaction: discord.Interaction,
        leagues: list[League],
        timeout: float = DEFAULT_TIMEOUT,
    ):
        self.result: int | None = None
        self.leagues = leagues
        super().__init__(interaction=interaction, timeout=timeout)
        self.add_item(LeagueSelect(self.leagues))

    async def on_timeout(self):
        """Display time out message if we have reference to original"""
        embed = discord.Embed(
            title="Time out",
            description="Sorry, you didn't respond quick enough. Please try again.",
            colour=discord.Colour.orange(),
        )
        await self.interaction.edit_original_response(embed=embed, view=None)

    async def prompt(self):
        embed = discord.Embed(
            title="RSC League Selection",
            description="Please select the appropriate league from the drop down",
            color=discord.Color.blue(),
        )
        await self.interaction.response.send_message(embed=embed, view=self, ephemeral=True)

    async def save_selection(self, interaction: discord.Interaction, league_id: list[str]):
        log.debug(f"League Selection: {league_id}")
        self.result = int(league_id[0])
        league = next(x for x in self.leagues if x.id == self.result)
        embed = discord.Embed(
            title="RSC League Configured",
            description=f"League has been set to **{league.name}**",
            color=discord.Color.green(),
        )
        await self.interaction.edit_original_response(embed=embed, view=None)
        self.stop()


# RSC Setup Modal


class RSCSetupModal(discord.ui.Modal, title="RSC Setup"):
    url: TextInput = TextInput(
        label="Provide the RSC API url.",
        placeholder="https://staging-api.rscna.com/api/v1",
        min_length=10,  # Url size validation
        style=discord.TextStyle.short,
        required=True,
    )
    key: TextInput = TextInput(
        label="Provide your RSC API key",
        placeholder="...",
        min_length=30,  # Key size validation
        style=discord.TextStyle.short,
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
