import logging
import tempfile
from collections import Counter
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from rscapi.models.franchise_rebrand import FranchiseRebrand
from rscapi.models.team_rebrand import TeamRebrand

from rsc import const
from rsc.admin import AdminGroup, AdminMixIn
from rsc.admin.admin import GM_CHANNEL_OVERWRITE
from rsc.admin.modals import FranchiseRebrandModal, GmTransferMessageModal
from rsc.admin.transaction_channels import INVALID_PREFIX
from rsc.db import AdminSettings
from rsc.embeds import (
    ApiExceptionErrorEmbed,
    ErrorEmbed,
    GreenEmbed,
    SuccessEmbed,
    YellowEmbed,
)
from rsc.enums import TransactionType
from rsc.exceptions import RscException
from rsc.franchises import FranchiseMixIn
from rsc.logs import GuildLogAdapter
from rsc.teams import TeamMixIn
from rsc.tiers import TierMixIn
from rsc.transactions.views import TransactionCard
from rsc.types import RebrandTeamDict
from rsc.utils import utils
from rsc.views import ConfirmLayoutView, LinkButton, ResultView, api_error_view

if TYPE_CHECKING:
    from rscapi.models.franchise import Franchise
    from rscapi.models.franchise_gm import FranchiseGM

logger = logging.getLogger("rsc.admin.franchise")
log = GuildLogAdapter(logger)

# The website's franchise endpoint leaves out DELETE, so `/admin franchise delete` only
# says so. Flip this once the API can delete franchises; the full flow is kept below.
FRANCHISE_DELETE_SUPPORTED = False


def transaction_category(guild: discord.Guild) -> discord.CategoryChannel | None:
    """The category most franchise transaction channels sit in, which `/admin sync transactionchannels` was pointed at."""
    counts = Counter(
        c.category
        for c in guild.text_channels
        if c.category and c.name.endswith(const.TRANSACTION_CHANNEL_SUFFIX) and not c.name.startswith(INVALID_PREFIX)
    )
    return counts.most_common(1)[0][0] if counts else None


def rebrand_length_errors(prefix: str, teams: list[str]) -> list[str]:
    """Report every rebrand field that exceeds the API's length limits.

    The client models enforce these with pydantic, which raises while the
    request is still being built. Nothing handles a `ValidationError` on an app
    command, so an over-long entry would abandon the interaction on its loading
    embed. Checking first turns that into an actionable message, and reporting
    every offender at once saves reopening the modal one name at a time.
    """
    errors: list[str] = []
    if len(prefix) > const.FRANCHISE_PREFIX_MAX_LENGTH:
        errors.append(f"Prefix **{prefix}** is {len(prefix)} characters. Limit is {const.FRANCHISE_PREFIX_MAX_LENGTH}.")
    errors.extend(
        f"Team name **{name}** is {len(name)} characters. Limit is {const.TEAM_NAME_MAX_LENGTH}."
        for name in teams
        if len(name) > const.TEAM_NAME_MAX_LENGTH
    )
    return errors


class AdminFranchiseMixIn(AdminMixIn):
    def __init__(self):
        log.debug("Initializing AdminMixIn:Franchise")

        super().__init__()

    _franchise = AdminGroup(
        name="franchise",
        description="Franchises",
        parent=AdminMixIn._admin,
        guild_only=True,
        default_permissions=discord.Permissions(administrator=True),
    )

    @_franchise.command(name="addteam", description="Add a new team to a franchise")
    @app_commands.describe(franchise="Franchise name", tier="Team Tier", name="Team Name")
    @app_commands.autocomplete(
        franchise=FranchiseMixIn.franchise_autocomplete,
        tier=TierMixIn.tier_autocomplete,
    )
    async def _franchise_addteam_cmd(self, interaction: discord.Interaction, franchise: str, tier: str, name: str):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=True)

        tier = tier.capitalize()

        try:
            result = await self.create_team(guild, franchise=franchise, tier=tier, name=name)
            log.debug(f"Result: {result}")
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)

        # Update team cache. The API is the authority on the stored name, so
        # caching the raw input risks a second entry that differs only in case.
        if result.name not in self._team_cache[guild.id]:
            self._team_cache[guild.id].append(result.name)
            self._team_cache[guild.id].sort()

        embed = GreenEmbed(title="Team Created", description="Team has been created.")
        embed.add_field(name="Name", value=result.name, inline=True)
        embed.add_field(name="Franchise", value=result.franchise.name, inline=True)
        if result.tier:
            embed.add_field(name="Tier", value=result.tier.name, inline=True)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @_franchise.command(name="delteam", description="Remove a team from a franchise")
    @app_commands.describe(franchise="Franchise name", tier="Team Tier", team="Team to delete")
    @app_commands.autocomplete(
        franchise=FranchiseMixIn.franchise_autocomplete,
        tier=TierMixIn.tier_autocomplete,
        team=TeamMixIn.teams_autocomplete,
    )
    async def _franchise_rmteam_cmd(self, interaction: discord.Interaction, franchise: str, tier: str, team: str):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=True)

        tier = tier.capitalize()

        fteams = await self.teams(guild, franchise=franchise, tier=tier, name=team)
        if not fteams:
            return await interaction.followup.send(
                embed=ErrorEmbed(description="Unable to find a matching team in API."),
                ephemeral=True,
            )

        if len(fteams) > 1:
            return await interaction.followup.send(
                embed=ErrorEmbed(description="API returned multiple results for that team."),
                ephemeral=True,
            )

        fteam = fteams.pop(0)

        if not fteam.id:
            return await interaction.followup.send(
                embed=ErrorEmbed(description="API returned a team without an ID."),
                ephemeral=True,
            )

        try:
            await self.delete_team(guild, team_id=fteam.id)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)

        # Update team cache. `team` is whatever was typed, which only matches
        # the stored name when it came from autocomplete, so drop the name the
        # API returned for the deleted team.
        if fteam.name in self._team_cache[guild.id]:
            self._team_cache[guild.id].remove(fteam.name)

        embed = GreenEmbed(title="Team Deleted", description="Team has been deleted.")
        embed.add_field(name="Name", value=team, inline=True)
        embed.add_field(name="Franchise", value=franchise, inline=True)
        embed.add_field(name="Tier", value=tier, inline=True)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @_franchise.command(name="logo", description="Upload a logo for the franchise")
    @app_commands.describe(franchise="Franchise name", logo="Franchise logo file (PNG)")
    @app_commands.autocomplete(franchise=FranchiseMixIn.franchise_autocomplete)
    async def _franchise_logo(self, interaction: discord.Interaction, franchise: str, logo: discord.Attachment):
        guild = interaction.guild
        if not guild:
            return

        # Defer in case file is large
        await interaction.response.defer(ephemeral=True)

        # validate franchise
        flist = await self.franchises(guild, name=franchise)
        if not flist:
            await interaction.followup.send(
                embed=ErrorEmbed(description=f"**{franchise}** does not exist."),
                ephemeral=True,
            )
            return

        if len(flist) > 1:
            await interaction.followup.send(
                embed=ErrorEmbed(description=f"**{franchise}** matches more than one franchise name."),
                ephemeral=True,
            )
            return

        fdata = flist.pop()

        # Validate franchise data
        if not (fdata.id and fdata.prefix and fdata.name):
            await interaction.followup.send(
                embed=ErrorEmbed(description=f"**{franchise}** returned malformed data from API."),
                ephemeral=True,
            )
            return

        logo_bytes = await logo.read()
        max_size = 1024 * 200  # 200 KB
        if len(logo_bytes) > max_size:
            await interaction.followup.send(
                embed=ErrorEmbed(description=f"Logo file is too large. Maximum allowed size is {max_size / 1024} KB."),
                ephemeral=True,
            )
            return

        # have to do this because monty sux
        try:
            with tempfile.NamedTemporaryFile() as fp:
                fp.write(logo_bytes)
                fp.seek(0)
                result: Franchise = await self.upload_franchise_logo(guild, fdata.id, fp.name)
        except RscException as exc:
            await interaction.followup.send(
                embed=ApiExceptionErrorEmbed(exc=exc),
                ephemeral=True,
            )
            return

        # Validate result
        if not result.logo:
            await interaction.followup.send(
                embed=ErrorEmbed(description="Something went wrong during logo upload. API did not return a logo url."),
                ephemeral=True,
            )
            return

        # Remove old emoji. Discord API doesn't let us update it in place
        old_emoji = await utils.emoji_from_prefix(guild, fdata.prefix)
        if old_emoji:
            log.debug(f"Deleting old franchise emoji: {old_emoji.name}")
            await old_emoji.delete(reason="Updating emoji to new logo")
        else:
            await interaction.followup.send(content=f"Unable to find franchise emoji ({fdata.prefix}). It has not been removed.")

        # Discord Max
        max_emojis = 200 if "ROLE_ICONS" in guild.features else 50
        max_emoji_size = 256000  # 256kb

        # Make sure we have enough emoji slots
        log.debug(f"[{guild.name}] Max Emojis: {max_emojis} Emoji Size: {max_emoji_size}")
        if len(guild.emojis) >= max_emojis:
            await interaction.followup.send(
                embed=ErrorEmbed(
                    title="Logo Upload Error",
                    description=(
                        "Franchise logo was uploaded but guild doesn't have enough emoji slots available.\n\n"
                        f"Guild Emoji Count: {len(guild.emojis)}\n"
                        f"Max Emoji Count: {max_emojis}"
                    ),
                )
            )
            return

        # Validate image size for emoji/icon. Resize to 128x128 if needed.
        log.debug(f"Img Size: {len(logo_bytes)}")
        if len(logo_bytes) >= max_emoji_size:
            log.debug("Image is too large... resizing to 128x128")
            orig_size = len(logo_bytes)
            logo_bytes = await utils.img_to_thumbnail(logo_bytes, 128, 128, "PNG")
            log.debug(f"New Img Size: {len(logo_bytes)}")
            # Final size validation
            if len(logo_bytes) >= max_emoji_size:
                await interaction.followup.send(
                    embed=ErrorEmbed(
                        title="Logo Upload Error",
                        description=(
                            "Franchise logo was uploaded but we were unable to resize it as a guild emoji.\n\n"
                            f"Original Image Size: {orig_size}\n"
                            f"Resized 128x128 Size: {len(logo_bytes)}\n"
                            f"Max Emoji Size: {max_emoji_size}"
                        ),
                    )
                )
                return

        # Update franchise display icon
        icons_allowed = "ROLE_ICONS" in guild.features
        if icons_allowed:
            frole = await utils.franchise_role_from_name(guild, fdata.name)
            if not frole:
                log.error(f"Unable to find franchise role: {fdata.name}")
                await interaction.followup.send(
                    embed=YellowEmbed(
                        title="Logo Updated",
                        description=(
                            "Franchise logo was uploaded but we were unable to find the franchise role in the guild.\n\n"
                            f"Franchise Name: `{fdata.name}`"
                        ),
                    )
                )
                return
            else:
                await frole.edit(display_icon=logo_bytes)
        log.debug("Franchise role display icon was updated.")

        # Validate emoji name
        log.debug(f"Emoji Name: {fdata.prefix}")
        if not await utils.valid_emoji_name(fdata.prefix):
            await interaction.followup.send(
                embed=YellowEmbed(
                    title="Logo Updated",
                    description=(
                        "Franchise logo was uploaded but desired emoji name is invalid. "
                        "Must only contain the following characters. `[a-z0-9_]`.\n\n"
                        f"Emoji Name: `{fdata.prefix}`"
                    ),
                )
            )
            return

        # Recreate emoji
        new_emoji = await guild.create_custom_emoji(name=fdata.prefix, image=logo_bytes, reason=f"{franchise} has a new logo")
        log.debug(f"New franchise emoji: {new_emoji.name}")

        full_logo_url = await self.full_logo_url(guild, result.logo)

        embed = SuccessEmbed(
            title="Logo Updated",
            description=(f"{franchise} logo has been uploaded to the API.\n\nFranchise emoji and display icon have also been updated."),
        )
        embed.add_field(name="Height", value=logo.height, inline=True)
        embed.add_field(name="Width", value=logo.width, inline=True)
        embed.add_field(name="Size", value=logo.size, inline=True)
        embed.add_field(name="Emoji", value=f"`:{fdata.prefix}:`", inline=False)

        url_button = LinkButton(label="Logo Link", url=full_logo_url)
        logo_view = discord.ui.View()
        logo_view.add_item(url_button)

        # Add new logo as thumbnail in embed
        embed.set_thumbnail(url=logo.url)
        await interaction.followup.send(embed=embed, view=logo_view, ephemeral=True)

    @_franchise.command(name="rebrand", description="Rebrand a franchise")
    @app_commands.autocomplete(franchise=FranchiseMixIn.franchise_autocomplete)
    @app_commands.describe(franchise="Franchise to rebrand", override="Admin only override")
    async def _franchise_rebrand(
        self,
        interaction: discord.Interaction,
        franchise: str,
        override: bool = False,
    ):
        guild = interaction.guild
        if not guild:
            return

        # Send modal
        rebrand_modal = FranchiseRebrandModal(timeout=const.MODAL_TIMEOUT)
        await interaction.response.send_modal(rebrand_modal)

        # Fetch franchise and league tier data while user is in modal
        fl = await self.franchises(guild, name=franchise)
        league_tiers = await self.tiers(guild)
        if await rebrand_modal.wait():
            return

        # Validate original franchise exists
        if not fl:
            return await rebrand_modal.interaction.response.send_message(
                embed=ErrorEmbed(description="No franchise found with that name."),
                ephemeral=True,
            )
        if len(fl) > 1:
            return await rebrand_modal.interaction.response.send_message(
                embed=ErrorEmbed(description="Found multiple franchises matching that name... Please be more specific."),
                ephemeral=True,
            )

        fdata = fl.pop()

        if not fdata.id:
            return await rebrand_modal.interaction.response.send_message(
                embed=ErrorEmbed(description="API returned franchise without an ID attached."),
                ephemeral=True,
            )

        if not (fdata.gm and fdata.gm.rsc_name):
            return await rebrand_modal.interaction.response.send_message(
                embed=ErrorEmbed(description="API returned franchise without a GM or GM name."),
                ephemeral=True,
            )

        # Validate type but allow empty tier list
        if not isinstance(fdata.tiers, list):
            return await rebrand_modal.interaction.response.send_message(
                embed=ErrorEmbed(description=f"API returned non-list type for franchise tiers. Franchise ID: {fdata.id}"),
                ephemeral=True,
            )

        # Number of rebranded teams must match number of franchise tiers
        if len(rebrand_modal.teams) != len(fdata.tiers):
            return await rebrand_modal.interaction.response.send_message(
                embed=ErrorEmbed(
                    description=(
                        "Number of team names does not match number of tiers in franchise.\n\n"
                        f"**Tiers:** {len(fdata.tiers)}\n"
                        f"**Team Names:** {len(rebrand_modal.teams)}"
                    )
                ),
                ephemeral=True,
            )

        # Enforce the API length limits before building the models below, which
        # would otherwise raise an unhandled pydantic ValidationError.
        length_errors = rebrand_length_errors(rebrand_modal.prefix, rebrand_modal.teams)
        if length_errors:
            return await rebrand_modal.interaction.response.send_message(
                embed=ErrorEmbed(description="\n".join(length_errors)),
                ephemeral=True,
            )

        # Match teams to tiers. The modal collects names highest tier to lowest, so
        # the franchise tiers have to follow the API's tier position (highest first).
        # `FranchiseTier` carries no position, so it comes from the league tier list.
        tier_positions = {t.id: t.position for t in league_tiers if t.id is not None}
        unknown = [t.name or f"ID {t.id}" for t in fdata.tiers if t.id not in tier_positions]
        if unknown:
            return await rebrand_modal.interaction.response.send_message(
                embed=ErrorEmbed(description=f"Unable to determine tier position for the following tiers: {', '.join(unknown)}"),
                ephemeral=True,
            )

        rebrands = []
        fdata.tiers.sort(key=lambda x: tier_positions[x.id], reverse=True)
        for t in fdata.tiers:
            if t.name and t.id:
                rebrands.append(RebrandTeamDict(name=rebrand_modal.teams.pop(0), tier=t.name, tier_id=t.id))
            else:
                raise RuntimeError("Franchise team has no name or ID.")

        teams = "\n".join(f"- {r['tier']}: {r['name']}" for r in rebrands)
        rebrand_view = ConfirmLayoutView(
            rebrand_modal.interaction,
            title="Rebrand Franchise",
            description=(
                f"Are you sure you want to rebrand **{franchise}** to the following?\n\n"
                f"**Name**: {rebrand_modal.name}\n"
                f"**Prefix**: {rebrand_modal.prefix}\n\n"
                f"**Teams**\n{teams}"
            ),
            working_title="Rebranding Franchise",
            cancelled_description="You have cancelled rebranding this franchise.",
        )
        await rebrand_view.prompt()
        await rebrand_view.wait()

        if not rebrand_view.result:
            return

        # Get franchise role
        frole = await utils.franchise_role_from_name(guild, franchise)
        if not frole:
            log.error(f"Unable to find franchise role for rebrand: {franchise}", guild=guild)
            return await rebrand_modal.interaction.edit_original_response(
                view=ResultView(
                    title="Error", description="Franchise was rebranded but franchise role was not found.", colour=discord.Colour.red()
                )
            )

        # Populate TeamRebrand list with new names and team IDs
        tdetails: list[TeamRebrand] = []
        for r in rebrands:
            tdetails.append(TeamRebrand(tier=r["tier_id"], name=r["name"]))  # noqa: PERF401

        # Rebrand Franchise
        log.debug(f"Rebranding {franchise} to {rebrand_modal.name}")
        rebrand = FranchiseRebrand(
            name=rebrand_modal.name,
            prefix=rebrand_modal.prefix,
            teams=tdetails,
            admin_override=override,
        )
        try:
            new_fdata = await self.rebrand_franchise(guild, id=fdata.id, rebrand=rebrand)
            log.debug(new_fdata)
        except RscException as exc:
            return await rebrand_modal.interaction.edit_original_response(view=api_error_view(exc))

        # Update franchise cache
        if franchise in self._franchise_cache[guild.id]:
            self._franchise_cache[guild.id].remove(franchise)

        if rebrand_modal.name not in self._franchise_cache[guild.id]:
            self._franchise_cache[guild.id].append(rebrand_modal.name)
            self._franchise_cache[guild.id].sort()

        # A rebrand renames every team in the franchise. Refetch the full list
        # rather than patching it: an unfiltered query rebuilds the cache, so the
        # old names go away instead of sitting in autocomplete beside the new
        # ones. The rebrand already succeeded, so a failure here is not fatal.
        try:
            await self.teams(guild)
        except RscException as exc:
            log.warning(f"Unable to refresh team cache after rebranding {franchise}: {exc}", guild=guild)

        # Update transaction channel
        trans_channel = await self.get_franchise_transaction_channel(guild, franchise)
        if trans_channel:
            log.debug(f"Before position: {trans_channel.position}")
            rebrand_fmt = await self.get_franchise_transaction_channel_name(rebrand_modal.name)
            trans_channel = await trans_channel.edit(name=rebrand_fmt)
            if trans_channel.category:
                # Debug print
                log.debug(f"Category Channel Count: {len(trans_channel.category.channels)}")
                for c in trans_channel.category.channels:
                    log.debug(f"Channel: {c.name} Position: {c.position}")

                channels = sorted(trans_channel.category.channels, key=lambda x: x.name)
                min_idx = min(c.position for c in trans_channel.category.channels)
                log.debug(f"Min Index: {min_idx}")
                idx = channels.index(trans_channel) + 1
                log.debug(f"Transaction Channel Index: {idx} ({min_idx + idx})")
                await trans_channel.edit(position=min_idx + idx)
        else:
            await interaction.followup.send(
                content="Unable to find franchise transaction channel. Must be manually updated.",
                ephemeral=True,
            )

        # Update franchise role
        if not new_fdata.gm:
            return await interaction.followup.send(
                content=f"Franchise was rebranded but **{rebrand_modal.name}** has no GM. Franchise role must be renamed manually.",
                ephemeral=True,
            )

        await frole.edit(name=f"{rebrand_modal.name} ({new_fdata.gm.rsc_name})")

        # Update all prefix
        try:
            for m in frole.members:
                name = await utils.remove_prefix(m)
                await m.edit(nick=f"{rebrand_modal.prefix} | {name}")
        except discord.Forbidden as exc:
            await interaction.followup.send(
                content=f"Unable to update nickname {m.mention}: `{exc}`",
                ephemeral=True,
            )

        # Update emoji
        if fdata.prefix:
            emoji = await utils.emoji_from_prefix(guild, prefix=fdata.prefix)
            if emoji:
                await emoji.edit(name=new_fdata.prefix)
            else:
                await interaction.followup.send(
                    content=f"Unable to update franchise emoji. `{fdata.prefix}` not found.",
                    ephemeral=True,
                )

        await rebrand_modal.interaction.edit_original_response(
            view=ResultView(
                title="Franchise Rebranded",
                description=f"**{fdata.name}** has been rebranded to **{rebrand_modal.name}**",
                colour=discord.Colour.green(),
            )
        )

    @_franchise.command(name="delete", description="Delete a franchise")
    @app_commands.describe(franchise="Franchise name")
    @app_commands.autocomplete(franchise=FranchiseMixIn.franchise_autocomplete)
    async def _franchise_delete(
        self,
        interaction: discord.Interaction,
        franchise: str,
    ):
        if not FRANCHISE_DELETE_SUPPORTED:
            await interaction.response.send_message(
                embed=ErrorEmbed(title="Not Implemented", description="Deleting a franchise has not been implemented in the RSC API."),
                ephemeral=True,
            )
            return

        await self._process_franchise_delete(interaction, franchise)

    async def _process_franchise_delete(self, interaction: discord.Interaction, franchise: str):
        """Confirm, delete the franchise in the API, then clean up Discord.

        Unused until the API can delete franchises; see `FRANCHISE_DELETE_SUPPORTED`.
        Releases the franchise's players to free agency, strips the GM's roles and
        prefix, deletes the franchise role, and drops the franchise and its teams
        from the autocomplete caches.
        """
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=True)
        fl = await self.franchises(guild, name=franchise)
        if not fl:
            return await interaction.followup.send(
                embed=ErrorEmbed(description=f"**{franchise}** does not exist."),
                ephemeral=True,
            )
        if len(fl) > 1:
            return await interaction.followup.send(
                embed=ErrorEmbed(description=f"**{franchise}** matches more than one franchise name."),
                ephemeral=True,
            )

        delete_view = ConfirmLayoutView(
            interaction,
            title="Delete Franchise",
            description=f"Are you sure you want to delete the following franchise?\n\n**Name**: {franchise}",
            confirm_label="Delete",
            confirm_style=discord.ButtonStyle.danger,
            colour=discord.Colour.red(),
            working_title="Deleting Franchise",
            cancelled_description="You have cancelled deleting this franchise.",
        )
        await delete_view.prompt()

        if not fl[0].id:
            return await interaction.followup.send(
                embed=ErrorEmbed(description="API did not return a franchise ID attached to franchise data."),
                ephemeral=True,
            )

        # Get detailed information on players
        fdata = await self.franchise_by_id(guild, fl[0].id)
        await delete_view.wait()

        if not delete_view.result:
            return

        if not fdata:
            return await interaction.followup.send(
                embed=ErrorEmbed(description=f"No franchise data returned for ID: {fl[0].id}"),
                ephemeral=True,
            )

        # Validate franchise data
        if not fdata.id:
            return await interaction.followup.send(
                embed=ErrorEmbed(description="API did not return a franchise ID attached to franchise data."),
                ephemeral=True,
            )

        if not fdata.id:
            return await interaction.followup.send(
                embed=ErrorEmbed(description="API did not return a franchise ID attached to franchise data."),
                ephemeral=True,
            )

        # Delete franchise in API
        try:
            await self.delete_franchise(guild, id=fdata.id)
        except RscException as exc:
            await interaction.edit_original_response(view=api_error_view(exc))
            return

        # Update caches. The franchise and its teams are gone, so nothing but a
        # restart would have cleared them from autocomplete. Both are read with
        # `.get()`: the franchise is already deleted, so an unpopulated cache
        # must not abandon the role and free agency work below.
        franchise_cache = self._franchise_cache.get(guild.id, [])
        if fdata.name in franchise_cache:
            franchise_cache.remove(fdata.name)

        team_cache = self._team_cache.get(guild.id, [])
        for t in fdata.teams or []:
            if t.name and t.name in team_cache:
                team_cache.remove(t.name)

        # Roles
        fa_role = await utils.get_free_agent_role(guild)
        gm_role = await utils.get_gm_role(guild)
        former_gm_role = await utils.get_former_gm_role(guild)
        frole = await utils.franchise_role_from_name(guild, fdata.name)

        # Transaction Channel
        tchan = await self._trans_channel(guild)

        # Edit GM
        gm = None
        if fdata.gm and fdata.gm.discord_id:
            gm = guild.get_member(fdata.gm.discord_id)
        if gm:
            await gm.remove_roles(gm_role)
            await gm.add_roles(former_gm_role)

        # Edit roles and prefix
        if fdata.teams:
            for t in fdata.teams:
                tier = t.tier

                if not tier:
                    log.error(f"Team {t.name} in franchise {fdata.name} has no tier assigned. Skipping...", guild=guild)
                    continue
                tier_fa_role = await utils.get_tier_fa_role(guild, tier)

                # Not sure why these types are `list[Player|None] | None`
                if not t.players:
                    continue

                for p in t.players:
                    m = guild.get_member(p.discord_id)
                    if not m:
                        continue

                    await utils.give_fa_prefix(m)
                    await m.add_roles(fa_role, tier_fa_role)
                    if tchan:
                        # The same release card as a cut. The franchise is gone, so there's no GM to name.
                        card = TransactionCard(
                            move=f"RELEASED · {tier}",
                            name=discord.utils.escape_markdown(p.name or m.display_name),
                            summary=f"leaves **{discord.utils.escape_markdown(t.name or 'Unknown team')}** · "
                            f"{discord.utils.escape_markdown(fdata.name)}",
                            player_id=m.id,
                            colour=await utils.tier_color_by_name(guild, tier),
                            banner=utils.transaction_banner(TransactionType.CUT),
                            created_at=discord.utils.utcnow(),
                            logo=await utils.fa_img_path_from_tier(tier, tiny=True),
                        )
                        view, files = card.render()
                        await tchan.send(
                            view=view,
                            files=files,
                            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
                        )

        # Don't give FA prefix to non-playing GM
        if gm and not gm.display_name.startswith("FA |"):
            new_nick = await utils.remove_prefix(gm)
            await gm.edit(nick=new_nick)

        # Delete role
        if frole:
            log.debug(f"Deleting franchise role: {frole.name}")
            await frole.delete(reason="Franchise has been deleted")
        else:
            log.error(f"Unable to find franchise role: {fdata.name}", guild=guild)

        # Send result
        await interaction.edit_original_response(
            view=ResultView(
                title="Franchise Deleted",
                description=f"**{franchise}** has been successfully deleted. All players have been sent to free agency.",
                colour=discord.Colour.green(),
            )
        )

    @_franchise.command(name="create", description="Create a new franchise in the league")
    @app_commands.describe(
        name="Franchise name",
        prefix='Franchise prefix (Ex: "TG")',
        gm="General Manager",
    )
    async def _franchise_create(
        self,
        interaction: discord.Interaction,
        name: str,
        prefix: app_commands.Range[str, 1, 3],
        gm: discord.Member,
    ):
        guild = interaction.guild
        if not guild:
            return

        create_view = ConfirmLayoutView(
            interaction,
            title="Create Franchise",
            description=f"Are you sure you want to create the following franchise?\n\n**Name**: {name}\n**GM**: {gm.mention}",
            working_title="Creating Franchise",
            cancelled_description="You have cancelled creating a new franchise.",
        )
        await create_view.prompt()
        await create_view.wait()

        if not create_view.result:
            return

        # GM role
        gm_role = discord.utils.get(guild.roles, name=const.GM_ROLE)
        if not gm_role:
            return await interaction.edit_original_response(
                view=ResultView(title="Error", description="General Manager role not found in guild.", colour=discord.Colour.red())
            )

        try:
            log.debug(f"Creating franchise: {name}")
            f: Franchise = await self.create_franchise(guild, name, prefix, gm)
        except RscException as exc:
            await interaction.edit_original_response(view=api_error_view(exc))
            return

        # Create franchise role
        if not f.gm:
            await interaction.edit_original_response(
                view=ResultView(
                    title="Error",
                    description=f"Franchise **{name}** was created but the API returned no GM. Franchise role was not created.",
                    colour=discord.Colour.red(),
                )
            )
            return

        frole_name = f"{name} ({f.gm.rsc_name})"
        frole = discord.utils.get(guild.roles, name=frole_name)
        if not frole:
            log.debug(f"Creating new franchise role: {frole_name}")
            frole = await guild.create_role(name=frole_name, reason="New franchise created")
        else:
            log.debug("Franchise role already exists. Reusing it.")

        await gm.add_roles(frole, gm_role)

        # Update GM Prefix
        gm_name = await utils.remove_prefix(gm)
        await gm.edit(nick=f"{prefix} | {gm_name}")

        channel = await self._open_transaction_channel(guild, name, gm)
        await interaction.edit_original_response(
            view=ResultView(
                title="Franchise Created",
                description=f"**Name**: {name}\n**GM**: {gm.mention}\n\n**Transaction Channel**\n{channel}",
                colour=discord.Colour.green(),
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _open_transaction_channel(self, guild: discord.Guild, franchise: str, gm: discord.Member) -> str:
        """Give a new franchise its transaction channel and let the GM in, as the channel sync would.

        The franchise already exists, so a channel that cannot be made is reported to staff, not raised.
        """
        tchannel = await self.get_franchise_transaction_channel(guild, franchise)
        if not tchannel:
            category = transaction_category(guild)
            if category is None:
                return "Not created. No other franchise transaction channels to place it beside. Run `/admin sync transactionchannels`."
            name = await self.get_franchise_transaction_channel_name(franchise)
            try:
                tchannel = await self._create_transaction_channel(guild, category, name, reason="New franchise created")
            except discord.HTTPException as exc:
                log.warning(f"Unable to create transaction channel {name}: {exc}", guild=guild)
                return f"Could not create `{name}`: {exc.text or exc.status}"

        try:
            welcome = await self._grant_gm_access(guild, tchannel, gm, reason="New franchise created")
        except discord.HTTPException as exc:
            log.warning(f"Unable to give {gm.id} access to {tchannel.name}: {exc}", guild=guild)
            return f"{tchannel.mention}\nCould not give the GM access: {exc.text or exc.status}"
        return f"{tchannel.mention}\n{welcome or 'The GM could already see it.'}"

    async def _clear_former_agms(
        self,
        guild: discord.Guild,
        agms: list["FranchiseGM"],
        *,
        agm_role: discord.Role,
        tchannel: discord.TextChannel | None,
        exclude: set[int],
    ) -> tuple[list[discord.Member], list["FranchiseGM"]]:
        """Strip Discord AGM state for members the API just removed.

        `transfer_franchise` clears a franchise's AGMs server side -- an AGM is
        the outgoing GM's appointee, and carrying them over would hand the
        incoming GM a front office they did not pick. The API has no Discord
        side effects at all now, so the bot owns the other half of that.

        Mirrors `/admin agm remove`: the AGM role and the transaction channel
        overwrite go, and nothing else. Franchise role and prefix are roster
        state, which a transfer does not change -- an AGM who is also rostered
        keeps both, and one who is not is left for the operator to look at.

        Returns `(cleared, unresolved)`, where `unresolved` are entries that no
        longer map to a guild member.
        """
        cleared: list[discord.Member] = []
        unresolved: list[FranchiseGM] = []

        for entry in agms:
            if entry.discord_id in exclude:
                continue

            member = guild.get_member(entry.discord_id)
            if not member:
                log.warning(f"Former AGM {entry.discord_id} is no longer in the guild. Skipping.", guild=guild)
                unresolved.append(entry)
                continue

            log.info(f"Clearing AGM discord state for {member.id} after franchise transfer", guild=guild)
            await member.remove_roles(agm_role, reason="Franchise was transferred to a new GM")
            if tchannel:
                await tchannel.set_permissions(member, overwrite=None, reason="Franchise was transferred to a new GM")
            cleared.append(member)

        return cleared, unresolved

    @_franchise.command(name="transfermessage", description="Configure the message posted to a new GM after a transfer")
    async def _franchise_transfer_message(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        current = self.store.settings.get(AdminSettings, guild.id).gm_transfer_message
        modal = GmTransferMessageModal(current, timeout=const.MODAL_TIMEOUT)
        await interaction.response.send_modal(modal)
        if await modal.wait():
            return

        await self.store.settings.update(AdminSettings, guild.id, lambda s: s.replace(gm_transfer_message=modal.gm_msg.value))

    @_franchise.command(name="transfer", description="Transfer ownership of a franchise")
    @app_commands.describe(franchise="Franchise name", gm="General Manager")
    @app_commands.autocomplete(franchise=FranchiseMixIn.franchise_autocomplete)
    async def _franchise_transfer(
        self,
        interaction: discord.Interaction,
        franchise: str,
        gm: discord.Member,
    ):
        guild = interaction.guild
        if not guild:
            return

        transfer_view = ConfirmLayoutView(
            interaction,
            title="Transfer Franchise",
            description=(
                f"Are you sure you want to transfer the following franchise?\n\n**Franchise**: {franchise}\n**New GM**: {gm.mention}"
            ),
            working_title="Transferring Franchise",
            working_description="Please wait while the GM transfer is processed...",
            cancelled_description="You have cancelled transferring franchise.",
        )
        await transfer_view.prompt()
        # Fetch franchise data during view
        fl = await self.franchises(guild, name=franchise)
        await transfer_view.wait()

        if not transfer_view.result:
            return

        async def fail(description: str) -> None:
            await interaction.edit_original_response(
                view=ResultView(title="Error", description=description, colour=discord.Colour.red()),
                allowed_mentions=discord.AllowedMentions.none(),
            )

        if not fl:
            return await fail(f"No franchises found with the name **{franchise}**")
        if len(fl) > 1:
            return await fail(f"Multiple franchises found with the name **{franchise}**")
        log.debug("GM transfer confirmed.")

        fdata = fl.pop()
        if not fdata.id:
            return await fail("API did not return a franchise ID attached to franchise data.")

        # Captured before the transfer: the API clears these server side, so the
        # response can no longer tell us who they were.
        former_agms = list(fdata.agms or [])

        try:
            log.debug(f"Transferring {franchise} to {gm.id}")
            f: Franchise = await self.transfer_franchise(guild, fdata.id, gm)
        except RscException as exc:
            return await interaction.edit_original_response(view=api_error_view(exc))

        # Get franchise role
        frole = await utils.franchise_role_from_name(guild, franchise)
        if not frole:
            return await fail(f"Franchise was transferred to {gm.mention} but franchise role was not found.")

        # Get GM role
        gm_role = await utils.get_gm_role(guild)
        if not gm_role:
            return await fail(f"Franchise was transferred to {gm.mention} but GM role was not found.")

        # Get FA role
        fa_role = await utils.get_free_agent_role(guild)
        if not fa_role:
            return await fail(f"Franchise was transferred to {gm.mention} but FA role was not found.")

        # Get AGM role
        agm_role = await utils.get_agm_role(guild)
        if not agm_role:
            return await fail(f"Franchise was transferred to {gm.mention} but AGM role was not found.")

        # Get captain role
        captain_role = await utils.get_captain_role(guild)
        if not captain_role:
            return await fail(f"Franchise was transferred to {gm.mention} but Captain role was not found.")

        # Update franchise role to new GM
        log.debug("Updating Franchise Role")
        if not f.gm:
            msg = f"Franchise was transferred to {gm.mention} but the API returned no GM. Franchise role must be renamed manually."
            return await fail(msg)

        await frole.edit(name=f"{f.name} ({f.gm.rsc_name})")

        # Remove old franchise role from new GM if it exist
        new_gm_old_frole = await utils.franchise_role_from_disord_member(gm)
        if new_gm_old_frole:
            await gm.remove_roles(new_gm_old_frole)

        # Update new GM roles and name
        log.debug(f"Adding GM role to {gm.id}")
        await gm.add_roles(gm_role, frole, reason="Promoted to GM")
        await gm.remove_roles(fa_role, captain_role, agm_role, reason="Promoted to GM")
        await gm.edit(nick=await utils.format_discord_prefix(gm, prefix=f.prefix))

        # Remove TierFA role if it exists on new GM
        for role in gm.roles:
            log.debug(f"GM Role: {role.name}")
            if role.name.endswith("FA"):
                log.debug(f"Removing new GM tier FA role: {role}")
                await gm.remove_roles(role, reason="Promoted to GM")
                break

        # Get old gm discord reference
        old_gm = None
        if fdata.gm and fdata.gm.discord_id:
            old_gm = guild.get_member(fdata.gm.discord_id)

        # Update old GM roles and name
        if old_gm:
            former_gm_role = await utils.get_former_gm_role(guild)
            if former_gm_role and former_gm_role not in old_gm.roles:
                await old_gm.add_roles(former_gm_role)

            await old_gm.remove_roles(frole, gm_role, captain_role, reason="Removed from GM")
            await old_gm.edit(
                nick=f"FA | {await utils.remove_prefix(old_gm)}",
                reason="Removed from GM",
            )

            # Fetch tier and add tier FA roles
            old_gm_plist = await self.players(guild, discord_id=old_gm.id, limit=1)
            if old_gm_plist:
                old_gm_lp = old_gm_plist.pop(0)
                if old_gm_lp.tier and old_gm_lp.tier.name:
                    await old_gm.add_roles(fa_role, reason="Removed from GM")
                    old_gm_tier = old_gm_lp.tier.name
                    log.debug(f"Old GM Tier: {old_gm_tier}")
                    old_gm_tierfa_role = await utils.get_tier_fa_role(guild, old_gm_tier)
                    log.debug(f"Old GM Tier Role: {old_gm_tierfa_role}")
                    await old_gm.add_roles(old_gm_tierfa_role, reason="Removed from GM")

        tchannel = await self.get_franchise_transaction_channel(guild, franchise)

        # The API dropped the franchise's AGMs as part of the transfer, so clear
        # the matching discord state. The new GM is excluded: their AGM role is
        # already handled above, and their channel overwrite is set below.
        cleared_agms, unresolved_agms = await self._clear_former_agms(
            guild,
            former_agms,
            agm_role=agm_role,
            tchannel=tchannel,
            exclude={gm.id},
        )

        if not tchannel:
            return await fail(
                f"**{franchise}** has been transferred to {gm.mention} but could not find transaction channel. "
                "AGM roles were removed, but their channel permissions must be cleared manually."
            )

        # Update transaction channel permissions
        await tchannel.set_permissions(gm, overwrite=GM_CHANNEL_OVERWRITE)
        if old_gm:
            await tchannel.set_permissions(old_gm, overwrite=None)

        lines = [
            f"**{franchise}** has been transferred to {gm.mention}",
            f"\n**Welcome Message**\n{await self._post_gm_welcome(guild, tchannel, gm)}",
        ]
        # Surface the AGMs, since the incoming GM has to decide who to re-appoint
        # and a non-playing former AGM may still be carrying a franchise prefix.
        if cleared_agms:
            lines += ["\n**AGMs Removed**", *(f"- {m.mention}" for m in cleared_agms)]
        if unresolved_agms:
            lines += ["\n**AGMs Removed (not in server)**", *(f"- `{a.discord_id}` ({a.rsc_name or 'Unknown'})" for a in unresolved_agms)]

        await interaction.edit_original_response(
            view=ResultView(title="Franchise Transferred", description="\n".join(lines), colour=discord.Colour.green()),
            allowed_mentions=discord.AllowedMentions.none(),
        )
