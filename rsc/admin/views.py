import contextlib
import logging
import re
from enum import IntEnum
from typing import TYPE_CHECKING, Any, cast

import discord

from rsc.const import DEFAULT_MODMAIL_BOT_ID, RSC_COG_NAME
from rsc.db import AdminSettings
from rsc.db.state.permfa import PollResponse
from rsc.embeds import (
    ApiExceptionErrorEmbed,
    GreenEmbed,
    OrangeEmbed,
    RedEmbed,
    YellowEmbed,
)
from rsc.exceptions import ConflictError, RscException, SignupsClosedError

if TYPE_CHECKING:
    from rsc.bot import RSCBot

    from rsc.abc import RSCMixIn

    # Activity check config accessors live on AdminMixIn, not the ABC. Type-only
    # import: a runtime one would be circular via `rsc.admin`.
    from rsc.admin.admin import AdminMixIn
    from rsc.admin.permfa_poll import AdminPermFAPollMixIn

log = logging.getLogger("rsc.admin.views")


class CreateState(IntEnum):
    START = 1
    TEAMS = 2
    CONFIRM = 3
    FINISHED = 4
    CANCELLED = 5
    NOTIERS = 6


class InactiveCheckView(discord.ui.View):
    def __init__(self, guild: discord.Guild, rsc: "RSCMixIn", timeout: float | None = None):
        super().__init__(timeout=timeout)
        self._guild = guild
        self._rsc = rsc

    @discord.ui.button(
        label="I'm active",
        style=discord.ButtonStyle.green,
        custom_id="inactive_check_view:green",
    )
    async def active(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not isinstance(interaction.user, discord.Member):
            return

        await interaction.response.defer(ephemeral=True)
        try:
            result = await self._rsc.activity_check(self._guild, interaction.user, returning_status=True)
            log.debug(f"Active Result: {result}")
        except RscException as exc:
            log.warning(f"[{self._guild.name}] Activity Check Error: {exc.message}")
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)

        await interaction.followup.send(
            embed=GreenEmbed(
                title="Marked Active",
                description="You have declared yourself as **active** for the RSC season.",
            ),
            ephemeral=True,
        )

    @discord.ui.button(
        label="Withdraw",
        style=discord.ButtonStyle.red,
        custom_id="inactive_check_view:red",
    )
    async def withdraw(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not isinstance(interaction.user, discord.Member):
            return

        await interaction.response.defer(ephemeral=True)
        try:
            result = await self._rsc.activity_check(self._guild, interaction.user, returning_status=False)
            log.debug(f"Active Result: {result}")
        except RscException as exc:
            log.warning(f"[{self._guild.name}] Activity Check Error: {exc.message}")
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)

        await interaction.followup.send(
            embed=RedEmbed(
                title="Marked In-Active",
                description=(
                    "You have declared yourself as **inactive** for the RSC season.\n\n**You will be removed from playing this season.**"
                ),
            ),
            ephemeral=True,
        )


INTENT_DM_TEMPLATE = r"intent_dm:(?P<guild>\d+):(?P<season>\d+):(?P<returning>yes|no)"


def modmail_reference(modmail_id: int) -> str:
    """Render the ModMail bot as a mention plus a profile link.

    A bare mention can display as a raw ID in a DM when the client has not
    cached the bot user, so the link is included as a guaranteed fallback.
    """
    return f"<@{modmail_id}> (https://discord.com/users/{modmail_id})"


class IntentDMButton(discord.ui.DynamicItem[discord.ui.Button], template=INTENT_DM_TEMPLATE):
    """Declare Intent to Play directly from a DM button.

    Registered once globally with `bot.add_dynamic_items()`. The guild and season
    ride along inside the custom_id, so a click resolves without persisting
    anything per message or per season, and buttons from prior seasons keep
    matching the template instead of dying silently.

    The season in the custom_id does NOT enforce the signup deadline - it only
    identifies which prompt was clicked. `next_signup_season` is the authority
    on whether signups are still open.
    """

    def __init__(self, guild_id: int, season: int, returning: bool):
        self.guild_id = guild_id
        self.season = season
        self.returning = returning
        # Set once the API has accepted the declaration, so the catch-all can tell
        # "we never recorded it" apart from "recorded, but the reply failed".
        self.declared = False
        super().__init__(
            discord.ui.Button(
                label="Returning" if returning else "Not Returning",
                style=discord.ButtonStyle.green if returning else discord.ButtonStyle.red,
                custom_id=f"intent_dm:{guild_id}:{season}:{'yes' if returning else 'no'}",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> "IntentDMButton":
        # Parsing only. This runs inside the same 3 second budget as the callback
        # and any exception raised here is logged then swallowed, which would
        # leave the player staring at a dead button.
        return cls(
            guild_id=int(match["guild"]),
            season=int(match["season"]),
            returning=match["returning"] == "yes",
        )

    async def callback(self, interaction: discord.Interaction["RSCBot"]):
        # Acknowledge before anything else. Every branch below hits the RSC API,
        # which can easily exceed the 3 second initial response deadline.
        await interaction.response.defer()

        # discord.py swallows anything raised out of a dynamic item callback, and
        # a type 6 deferral leaves the message untouched. Without this catch-all an
        # escaping error looks to the player like a click that silently did nothing.
        try:
            await self._declare(interaction)
        except Exception:
            log.exception(f"[Intent DM] Unhandled error handling click from {interaction.user.id}")
            with contextlib.suppress(discord.HTTPException):
                await self._retry(interaction, self._late_error() if self.declared else self._player_error())

    async def _declare(self, interaction: discord.Interaction["RSCBot"]):
        bot = interaction.client
        raw_cog = bot.get_cog(RSC_COG_NAME)
        guild = bot.get_guild(self.guild_id)
        if not (raw_cog and guild):
            log.warning(f"[Intent DM] Unable to resolve guild {self.guild_id} or {RSC_COG_NAME} cog")
            return await self._retry(interaction, self._player_error())

        cog = cast("RSCMixIn", raw_cog)
        # Reads config only, so it is safe before the API readiness check below
        modmail = modmail_reference(await cog._get_modmail_bot(guild))

        # The API wrappers raise KeyError for an unconfigured guild, not RscException.
        if not (cog.bot.api.has_api(guild.id) and cog.bot.api.has_league(guild.id)):
            log.warning(f"[{guild.name}] [Intent DM] Guild is not configured for API access")
            return await self._retry(interaction, self._player_error(modmail))

        # Signups closed is the authoritative deadline check
        try:
            season = await cog.next_signup_season(guild)
        except SignupsClosedError:
            return await self._finish(
                interaction,
                OrangeEmbed(
                    title="Signups Are Closed",
                    description=(
                        f"Signups for **{guild.name}** have closed, so intent can no longer be declared here.\n\n"
                        f"If you still need to sign up, please message {modmail} to open a ticket."
                    ),
                ),
            )
        except RscException as exc:
            log.warning(f"[{guild.name}] [Intent DM] Error fetching signup season: {exc.message}")
            return await self._retry(interaction, self._player_error(modmail))

        if not (season and season.number):
            return await self._finish(
                interaction,
                OrangeEmbed(
                    title="Signups Are Closed",
                    description=(
                        f"There is no season currently open for signups in **{guild.name}**.\n\n"
                        f"If you still need to sign up, please message {modmail} to open a ticket."
                    ),
                ),
            )

        # The DM belongs to an older season than the one now open for signups
        if season.number != self.season:
            return await self._finish(
                interaction,
                YellowEmbed(
                    title="This Message Is Out Of Date",
                    description=(
                        f"This message asked about **Season {self.season}**, but signups are now open for "
                        f"**Season {season.number}**.\n\n"
                        f"Please run `/signup` in **{guild.name}** to declare your intent for the current season."
                    ),
                ),
            )

        try:
            result = await cog.declare_intent(guild=guild, member=interaction.user.id, returning=self.returning)
            self.declared = True
            log.debug(f"[{guild.name}] [Intent DM] Result for {interaction.user.id}: {result}")
        except ConflictError as exc:
            return await self._finish(
                interaction,
                YellowEmbed(
                    title="Intent to Play",
                    description=exc.message or "You have already declared your intent for this season.",
                ),
            )
        except RscException as exc:
            log.warning(f"[{guild.name}] [Intent DM] Error declaring intent: {exc.message}")
            return await self._retry(interaction, self._player_error(modmail))

        if self.returning:
            embed = GreenEmbed(
                title="Intent to Play Declared",
                description=f"You are marked as **RETURNING** for Season {season.number} of **{guild.name}**.",
            )
        else:
            embed = RedEmbed(
                title="Intent to Play Declared",
                description=f"You are marked as **NOT RETURNING** for Season {season.number} of **{guild.name}**.",
            )
        await self._finish(interaction, embed)

    @staticmethod
    def _late_error() -> discord.Embed:
        """The declaration landed but the reply did not.

        Must not tell the player to try again - the intent is already recorded and
        a retry would only earn them a 409.
        """
        return YellowEmbed(
            title="Intent Recorded",
            description=(
                "Your intent was recorded, but we could not update this message.\n\n"
                "No further action is needed. Use `/intent status` in the server to confirm."
            ),
        )

    @staticmethod
    def _player_error(modmail: str | None = None) -> discord.Embed:
        """Player facing error. The technical detail goes to the log, not the DM.

        `modmail` is optional so the catch-all in `callback` can still produce a
        useful message when the failure happened before the guild's configured
        ModMail bot could be resolved.
        """
        return RedEmbed(
            title="Something Went Wrong",
            description=(
                "We could not record your intent right now. Please try the buttons again in a few minutes.\n\n"
                f"If it keeps failing, message {modmail or modmail_reference(DEFAULT_MODMAIL_BOT_ID)} to open a ticket."
            ),
        )

    async def _finish(self, interaction: discord.Interaction, embed: discord.Embed):
        """Terminal outcome. Replace the DM body and strip the buttons.

        Never call `self.stop()` or mutate the buttons here - a dynamic item is
        reconstructed per click, but the underlying view belongs to the message.
        """
        await interaction.edit_original_response(embed=embed, view=None)

    async def _retry(self, interaction: discord.Interaction, embed: discord.Embed):
        """Transient failure. Leave the buttons in place so the player can retry."""
        await interaction.followup.send(embed=embed, ephemeral=True)


def build_intent_dm_view(guild_id: int, season: int) -> discord.ui.View:
    """Build the button pair sent in an Intent to Play DM.

    Deliberately not registered with `add_view()`. Dispatch happens through the
    `IntentDMButton` template registered once via `add_dynamic_items()`.
    """
    view = discord.ui.View(timeout=None)
    view.add_item(IntentDMButton(guild_id=guild_id, season=season, returning=True))
    view.add_item(IntentDMButton(guild_id=guild_id, season=season, returning=False))
    return view


ACTIVITY_DM_TEMPLATE = r"activity_dm:(?P<guild>\d+):(?P<season>\d+):(?P<active>yes|no)"


class ActivityCheckDMButton(discord.ui.DynamicItem[discord.ui.Button], template=ACTIVITY_DM_TEMPLATE):
    """Complete the activity check directly from a DM button.

    The same question `InactiveCheckView` asks in the channel, but that view
    cannot be reused here: it is registered per message id via `add_view()`,
    and DM message ids are never recorded. It also guards on
    `isinstance(interaction.user, discord.Member)`, which is False in a DM, so
    both of its handlers would silently no-op.

    Registered once globally with `bot.add_dynamic_items()`. The guild and
    season ride inside the custom_id, so a click resolves without persisting
    anything per message, and buttons survive a restart.

    The season in the custom_id does NOT decide whether the check is still
    running - it only identifies which prompt was clicked. `activity_check_msg_id`
    is the authority on that.
    """

    def __init__(self, guild_id: int, season: int, active: bool):
        self.guild_id = guild_id
        self.season = season
        self.active = active
        # Set once the API has accepted the submission, so the catch-all can tell
        # "we never recorded it" apart from "recorded, but the reply failed".
        self.submitted = False
        super().__init__(
            discord.ui.Button(
                label="I'm active" if active else "Withdraw",
                style=discord.ButtonStyle.green if active else discord.ButtonStyle.red,
                custom_id=f"activity_dm:{guild_id}:{season}:{'yes' if active else 'no'}",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> "ActivityCheckDMButton":
        # Parsing only. This runs inside the same 3 second budget as the callback
        # and any exception raised here is logged then swallowed, which would
        # leave the player staring at a dead button.
        return cls(
            guild_id=int(match["guild"]),
            season=int(match["season"]),
            active=match["active"] == "yes",
        )

    async def callback(self, interaction: discord.Interaction["RSCBot"]):
        # Acknowledge before anything else. Every branch below hits the RSC API,
        # which can easily exceed the 3 second initial response deadline.
        await interaction.response.defer()

        # discord.py swallows anything raised out of a dynamic item callback, and
        # a type 6 deferral leaves the message untouched. Without this catch-all an
        # escaping error looks to the player like a click that silently did nothing.
        try:
            await self._submit(interaction)
        except Exception:
            log.exception(f"[Activity DM] Unhandled error handling click from {interaction.user.id}")
            with contextlib.suppress(discord.HTTPException):
                await self._retry(interaction, self._late_error() if self.submitted else self._player_error())

    async def _submit(self, interaction: discord.Interaction["RSCBot"]):
        bot = interaction.client
        raw_cog = bot.get_cog(RSC_COG_NAME)
        guild = bot.get_guild(self.guild_id)
        if not (raw_cog and guild):
            log.warning(f"[Activity DM] Unable to resolve guild {self.guild_id} or {RSC_COG_NAME} cog")
            return await self._retry(interaction, self._player_error())

        cog = cast("AdminMixIn", raw_cog)
        # Reads config only, so it is safe before the API readiness check below
        modmail = modmail_reference(await cog._get_modmail_bot(guild))

        # The API wrappers raise KeyError for an unconfigured guild, not RscException.
        if not (cog.bot.api.has_api(guild.id) and cog.bot.api.has_league(guild.id)):
            log.warning(f"[{guild.name}] [Activity DM] Guild is not configured for API access")
            return await self._retry(interaction, self._player_error(modmail))

        # An ended check clears the stored message id. That, not the season in the
        # custom_id, is what says whether submissions are still accepted.
        if not cog.store.settings.get(AdminSettings, guild.id).activity_check_msg_id:
            return await self._finish(
                interaction,
                OrangeEmbed(
                    title="Activity Check Has Ended",
                    description=(
                        f"The activity check for **{guild.name}** has ended, so it can no longer be completed here.\n\n"
                        f"If you still need to respond, please message {modmail} to open a ticket."
                    ),
                ),
            )

        try:
            season = await cog.current_season(guild)
        except RscException as exc:
            log.warning(f"[{guild.name}] [Activity DM] Error fetching current season: {exc.message}")
            return await self._retry(interaction, self._player_error(modmail))

        if not (season and season.id and season.number):
            return await self._retry(interaction, self._player_error(modmail))

        # The DM belongs to an older season than the one now running
        if season.number != self.season:
            return await self._finish(
                interaction,
                YellowEmbed(
                    title="This Message Is Out Of Date",
                    description=(
                        f"This message asked about **Season {self.season}**, but the activity check is now running for "
                        f"**Season {season.number}**.\n\n"
                        f"Please complete the current activity check in **{guild.name}**."
                    ),
                ),
            )

        try:
            result = await cog.activity_check(guild, interaction.user.id, returning_status=self.active)
            self.submitted = True
            log.debug(f"[{guild.name}] [Activity DM] Result for {interaction.user.id}: {result}")
        except RscException as exc:
            # This endpoint has no 409, so a duplicate submission cannot be told
            # apart from a real failure by status code. Ask the API who is still
            # missing instead of guessing: an empty result means they are already
            # recorded and there is nothing to retry.
            if not await self._still_missing(cog, guild, season.id, interaction.user.id):
                return await self._finish(
                    interaction,
                    YellowEmbed(
                        title="Activity Check",
                        description="You have already completed your activity check for this season.",
                    ),
                )
            log.warning(f"[{guild.name}] [Activity DM] Error submitting activity check: {exc.message}")
            return await self._retry(interaction, self._player_error(modmail))

        if self.active:
            embed = GreenEmbed(
                title="Marked Active",
                description=f"You are marked as **active** for Season {season.number} of **{guild.name}**.",
            )
        else:
            embed = RedEmbed(
                title="Marked In-Active",
                description=(
                    f"You are marked as **inactive** for Season {season.number} of **{guild.name}**.\n\n"
                    "**You will be removed from playing this season.**"
                ),
            )
        await self._finish(interaction, embed)

    @staticmethod
    async def _still_missing(cog: "AdminMixIn", guild: discord.Guild, season_id: int, player_id: int) -> bool:
        """Whether the player still owes a check. Fails open, so a lookup error
        is reported as a retryable failure rather than a false "already done"."""
        try:
            checks = await cog.season_activity_checks(
                guild,
                season_id=season_id,
                discord_id=player_id,
                completed=False,
                missing=True,
            )
        except RscException:
            return True
        return any(not c.completed for c in checks)

    @staticmethod
    def _late_error() -> discord.Embed:
        """The submission landed but the reply did not.

        Must not tell the player to try again - the check is already recorded.
        """
        return YellowEmbed(
            title="Activity Check Recorded",
            description=("Your activity check was recorded, but we could not update this message.\n\nNo further action is needed."),
        )

    @staticmethod
    def _player_error(modmail: str | None = None) -> discord.Embed:
        """Player facing error. The technical detail goes to the log, not the DM.

        `modmail` is optional so the catch-all in `callback` can still produce a
        useful message when the failure happened before the guild's configured
        ModMail bot could be resolved.
        """
        return RedEmbed(
            title="Something Went Wrong",
            description=(
                "We could not record your activity check right now. Please try the buttons again in a few minutes.\n\n"
                f"If it keeps failing, message {modmail or modmail_reference(DEFAULT_MODMAIL_BOT_ID)} to open a ticket."
            ),
        )

    async def _finish(self, interaction: discord.Interaction, embed: discord.Embed):
        """Terminal outcome. Replace the DM body and strip the buttons.

        Never call `self.stop()` or mutate the buttons here - a dynamic item is
        reconstructed per click, but the underlying view belongs to the message.
        """
        await interaction.edit_original_response(embed=embed, view=None)

    async def _retry(self, interaction: discord.Interaction, embed: discord.Embed):
        """Transient failure. Leave the buttons in place so the player can retry."""
        await interaction.followup.send(embed=embed, ephemeral=True)


def build_activity_check_dm_view(guild_id: int, season: int) -> discord.ui.View:
    """Build the button pair sent in an activity check DM.

    Deliberately not registered with `add_view()`. Dispatch happens through the
    `ActivityCheckDMButton` template registered once via `add_dynamic_items()`.
    """
    view = discord.ui.View(timeout=None)
    view.add_item(ActivityCheckDMButton(guild_id=guild_id, season=season, active=True))
    view.add_item(ActivityCheckDMButton(guild_id=guild_id, season=season, active=False))
    return view


PERMFA_POLL_DM_TEMPLATE = r"pfa_poll:(?P<guild>\d+):(?P<tier>\d+):(?P<poll>\d+):(?P<choice>yes|no)"


class PermFAPollButton(discord.ui.DynamicItem[discord.ui.Button], template=PERMFA_POLL_DM_TEMPLATE):
    """Answer a PermFA to Free Agent conversion poll from a DM button.

    Registered once globally with `bot.add_dynamic_items()`. The guild, tier and
    poll ride inside the custom_id, so a click resolves without persisting
    anything per message, and buttons survive a restart.

    The poll id only identifies which prompt was clicked. The stored poll is the
    authority on whether it is still the active one and still open. All of that
    lives in `AdminPermFAPollMixIn.permfa_poll_click`; this class only adapts
    the interaction.
    """

    def __init__(self, guild_id: int, tier_id: int, poll_id: int, yes: bool):
        self.guild_id = guild_id
        self.tier_id = tier_id
        self.poll_id = poll_id
        self.yes = yes
        super().__init__(
            discord.ui.Button(
                label="Yes" if yes else "No",
                style=discord.ButtonStyle.green if yes else discord.ButtonStyle.grey,
                custom_id=f"pfa_poll:{guild_id}:{tier_id}:{poll_id}:{'yes' if yes else 'no'}",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> "PermFAPollButton":
        # Parsing only. This runs inside the same 3 second budget as the callback
        # and any exception raised here is logged then swallowed, which would
        # leave the player staring at a dead button.
        return cls(
            guild_id=int(match["guild"]),
            tier_id=int(match["tier"]),
            poll_id=int(match["poll"]),
            yes=match["choice"] == "yes",
        )

    async def callback(self, interaction: discord.Interaction["RSCBot"]):
        # Acknowledge first. Recording the answer takes a lock shared with the
        # DM queue and the close sweep, which may briefly hold it.
        await interaction.response.defer()

        # discord.py swallows anything raised out of a dynamic item callback, and
        # a type 6 deferral leaves the message untouched. Without this catch-all an
        # escaping error looks to the player like a click that silently did nothing.
        try:
            await self._respond(interaction)
        except Exception:
            log.exception(f"[PermFA Poll DM] Unhandled error handling click from {interaction.user.id}")
            with contextlib.suppress(discord.HTTPException):
                await self._retry(interaction, self._player_error())

    async def _respond(self, interaction: discord.Interaction["RSCBot"]):
        # Runtime import: `rsc.admin.permfa_poll` imports this module
        from rsc.admin.permfa_poll import PREVIEW_POLL_ID  # noqa: PLC0415

        bot = interaction.client
        raw_cog = bot.get_cog(RSC_COG_NAME)
        if not raw_cog:
            log.warning(f"[PermFA Poll DM] Unable to resolve {RSC_COG_NAME} cog")
            return await self._retry(interaction, self._player_error())

        cog = cast("AdminPermFAPollMixIn", raw_cog)
        response = PollResponse.YES if self.yes else PollResponse.NO

        # `/admin permfa dmtest` preview. Nothing is stored, so no guild is needed.
        if self.poll_id == PREVIEW_POLL_ID:
            result = cog.permfa_poll_preview_click(interaction.message, response)
        else:
            guild = bot.get_guild(self.guild_id)
            if not guild:
                log.warning(f"[PermFA Poll DM] Unable to resolve guild {self.guild_id}")
                return await self._retry(interaction, self._player_error())

            result = await cog.permfa_poll_click(
                guild,
                poll_id=self.poll_id,
                user_id=interaction.user.id,
                response=response,
            )

        if result.keep_buttons:
            # `view` omitted on purpose: the buttons stay so the answer can change
            await interaction.edit_original_response(embed=result.embed)
        else:
            await interaction.edit_original_response(embed=result.embed, view=None)

    @staticmethod
    def _player_error() -> discord.Embed:
        """Player facing error. The technical detail goes to the log, not the DM."""
        return RedEmbed(
            title="Something Went Wrong",
            description=(
                "We could not record your answer right now. Please try the buttons again in a few minutes.\n\n"
                f"If it keeps failing, message {modmail_reference(DEFAULT_MODMAIL_BOT_ID)} to open a ticket."
            ),
        )

    async def _retry(self, interaction: discord.Interaction, embed: discord.Embed):
        """Transient failure. Leave the buttons in place so the player can retry."""
        await interaction.followup.send(embed=embed, ephemeral=True)


def build_permfa_poll_view(guild_id: int, tier_id: int, poll_id: int) -> discord.ui.View:
    """Build the Yes/No pair sent in a PermFA conversion poll DM.

    Deliberately not registered with `add_view()`. Dispatch happens through the
    `PermFAPollButton` template registered once via `add_dynamic_items()`.
    """
    view = discord.ui.View(timeout=None)
    view.add_item(PermFAPollButton(guild_id=guild_id, tier_id=tier_id, poll_id=poll_id, yes=True))
    view.add_item(PermFAPollButton(guild_id=guild_id, tier_id=tier_id, poll_id=poll_id, yes=False))
    return view
