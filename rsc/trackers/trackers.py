import logging
from collections.abc import AsyncIterator
from datetime import datetime, timedelta

import discord
from discord import app_commands
from rscapi import TrackerIDInput, TrackerLinksApi
from rscapi.models.paginated_tracker_link_list import PaginatedTrackerLinkList
from rscapi.models.tracker_create_input import TrackerCreateInput
from rscapi.models.tracker_link import TrackerLink
from rscapi.models.tracker_link_linking import TrackerLinkLinking
from rscapi.models.tracker_link_stats import TrackerLinkStats

from rsc.abc import RSCMixIn
from rsc.checks import elevated_role_required
from rsc.embeds import (
    ApiExceptionErrorEmbed,
    BlueEmbed,
    ErrorEmbed,
    SuccessEmbed,
    YellowEmbed,
)
from rsc.enums import StaffPositions, TrackerLinksStatus
from rsc.exceptions import RscException, TrackerLinkConflictError
from rsc.members.views.player_info import PlayerCardButton, PlayerTeamButton, PlayerTrackersButton
from rsc.trackers.views import send_tracker_conflict, tracker_accounts_card, tracker_added_card, tracker_list_card
from rsc.pagination import API_MAX_PAGE_SIZE, check_page_limit, iter_pages

log = logging.getLogger("rsc.trackers")

# Elevated roles permitted to manage RSC tracker links
TRACKER_POSITIONS = (
    StaffPositions.ADMIN,
    StaffPositions.NUMBERS,
    StaffPositions.NUMBERS_HEAD,
)


class TrackerMixIn(RSCMixIn):
    def __init__(self):
        log.debug("Initializing TrackersMixIn")
        super().__init__()

    # Top Level Groups

    _trackers = app_commands.Group(name="trackers", description="RSC Player Tracker Links", guild_only=True)

    # App Commands

    @_trackers.command(name="add", description="Add a new player tracker")
    @app_commands.describe(player="RSC Discord Member", tracker="Rocket League tracker link")
    @elevated_role_required(*TRACKER_POSITIONS)
    async def _trackers_add_cmd(self, interaction: discord.Interaction, player: discord.Member, tracker: str):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=False)

        try:
            added = await self.add_tracker(guild, player, tracker)
        except TrackerLinkConflictError as exc:
            return await send_tracker_conflict(interaction, self.bot.api, exc, outcome=f"Not added to <@{player.id}>.")
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=False)

        view = await tracker_added_card(player_id=player.id, tracker=added)
        await interaction.followup.send(view=view, ephemeral=False, allowed_mentions=discord.AllowedMentions.none())

    @_trackers.command(name="list", description="List the trackers")
    @app_commands.describe(player="RSC Discord Member")
    @elevated_role_required(*TRACKER_POSITIONS)
    async def _trackers_list(self, interaction: discord.Interaction, player: discord.Member):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=False)
        try:
            trackers = await self.trackers(guild, player=player.id)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=False)

        view = await tracker_list_card(player_id=player.id, trackers=trackers, avatar_url=player.display_avatar.url)
        await interaction.followup.send(view=view, ephemeral=False, allowed_mentions=discord.AllowedMentions.none())

    @_trackers.command(name="link", description="Link a tracker to a player")
    @app_commands.describe(tracker_id="Tracker API ID", player="RSC Discord Member")
    @elevated_role_required(*TRACKER_POSITIONS)
    async def _trackers_link_cmd(self, interaction: discord.Interaction, tracker_id: int, player: discord.Member):
        guild = interaction.guild
        if not (guild and isinstance(interaction.user, discord.Member)):
            return

        await interaction.response.defer(ephemeral=False)
        try:
            tracker = await self.fetch_tracker_by_id(guild, tracker_id)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=False)

        # Verify tracker exists
        if not tracker:
            return await interaction.followup.send(embed=ErrorEmbed(description=f"Tracker {tracker_id} does not exist."), ephemeral=False)

        try:
            tracker = await self.link_tracker(guild, tracker_id, player, interaction.user)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=False)

        embed = SuccessEmbed(title="Tracker Linked", description=f"Linked tracker {tracker_id} from {player.mention}")
        await interaction.followup.send(embed=embed, ephemeral=False)

    @_trackers.command(name="unlink", description="Unlink a tracker from player")
    @app_commands.describe(tracker_id="Tracker API ID", player="RSC Discord Member")
    @elevated_role_required(*TRACKER_POSITIONS)
    async def _trackers_unlink_cmd(self, interaction: discord.Interaction, tracker_id: int, player: discord.Member):
        guild = interaction.guild
        if not (guild and isinstance(interaction.user, discord.Member)):
            return

        await interaction.response.defer(ephemeral=False)
        try:
            tracker = await self.fetch_tracker_by_id(guild, tracker_id)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=False)

        # Verify tracker exists
        if not tracker:
            return await interaction.followup.send(embed=ErrorEmbed(description=f"Tracker {tracker_id} does not exist."), ephemeral=False)

        try:
            tracker = await self.unlink_tracker(guild, tracker_id, player, interaction.user)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=False)

        embed = SuccessEmbed(title="Tracker Unlinked", description=f"Unlinked tracker {tracker_id} from {player.mention}")
        await interaction.followup.send(embed=embed, ephemeral=False)

    @_trackers.command(name="delete", description="Delete a tracker (Must have zero MMR pulls)")
    @app_commands.describe(tracker_id="Tracker API ID")
    @elevated_role_required(*TRACKER_POSITIONS)
    async def _trackers_delete_cmd(self, interaction: discord.Interaction, tracker_id: int):
        guild = interaction.guild
        if not (guild and isinstance(interaction.user, discord.Member)):
            return

        await interaction.response.defer(ephemeral=False)
        try:
            tracker = await self.fetch_tracker_by_id(guild, tracker_id)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=False)

        # Verify tracker exists
        if not tracker:
            return await interaction.followup.send(embed=ErrorEmbed(description=f"Tracker {tracker_id} does not exist."), ephemeral=False)

        # Prevent deleting tracker with pulls
        if tracker.pulls and tracker.pulls > 0:
            return await interaction.followup.send(
                embed=ErrorEmbed(description=f"Tracker {tracker_id} has {tracker.pulls} pulls. Must unlink instead."),
                ephemeral=False,
            )

        try:
            await self.rm_tracker(guild, tracker_id)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=False)

        embed = SuccessEmbed(title="Tracker Deleted", description=f"Deleted tracker ID {tracker_id}.")
        await interaction.followup.send(embed=embed, ephemeral=False)

    @_trackers.command(name="recent", description="Show most recent RL tracker pulls")
    @app_commands.describe(status="Tracker status to query (Default: Pulled)")
    @elevated_role_required(*TRACKER_POSITIONS)
    async def _trackers_recent_pull(
        self,
        interaction: discord.Interaction,
        status: TrackerLinksStatus = TrackerLinksStatus.PULLED,
    ):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=False)
        try:
            trackers = [t async for t in self.paged_trackers(guild, status, is_active=True)]
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=False)

        trackers.sort(key=lambda x: x.last_updated.timestamp() if x.last_updated else 0, reverse=True)

        dates = []
        for x in trackers:
            date_fmt = str(x.last_updated.date()) if x.last_updated else "None"
            dates.append(date_fmt)

        embed = YellowEmbed(
            title="Recent Trackers",
            description=f"List of most recent tracker updates.\n\nStatus: **{status}**",
        )
        embed.add_field(
            name="RSC ID",
            value="\n".join([str(x.rscid) for x in trackers[:25]]),
            inline=True,
        )
        embed.add_field(
            name="Name",
            value="\n".join([str(x.member_name) for x in trackers[:25]]),
            inline=True,
        )
        embed.add_field(
            name="Date",
            value="\n".join(dates[:25]),
            inline=True,
        )
        await interaction.followup.send(embed=embed, ephemeral=False)

    @_trackers.command(name="stats", description="Display RSC tracker link stats")
    @elevated_role_required(*TRACKER_POSITIONS)
    async def _trackers_stats(
        self,
        interaction: discord.Interaction,
    ):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=False)
        try:
            stats = await self.tracker_stats(guild)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=False)

        embed = YellowEmbed(
            title="RSC Tracker Stats",
        )
        embed.add_field(
            name="Status",
            value="\n".join(TrackerLinksStatus(s.status).full_name for s in stats),
            inline=True,
        )
        embed.add_field(
            name="Count",
            value="\n".join(str(s.count) for s in stats),
            inline=True,
        )
        await interaction.followup.send(embed=embed, ephemeral=False)

    @_trackers.command(name="old", description="Display number of outdated RSC tracker links")
    @app_commands.describe(
        status="Tracker status to query (Default: Pulled)",
        days="Number of days since last update (Default: 90)",
    )
    @elevated_role_required(*TRACKER_POSITIONS)
    async def _trackers_old(
        self,
        interaction: discord.Interaction,
        status: TrackerLinksStatus = TrackerLinksStatus.PULLED,
        days: int = 90,
    ):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer()

        tz = await self.timezone(guild)
        date_cutoff = datetime.now(tz) - timedelta(days=days)

        log.debug(f"Getting tracker data older than {date_cutoff.date()}")
        try:
            trackers = [t async for t in self.paged_trackers(guild, status, is_active=True)]
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=False)

        log.debug("Removing recently updated trackers")
        old_trackers = []
        for t in trackers:
            if not t.last_updated:
                old_trackers.append(t)
                continue

            if t.last_updated.date() < date_cutoff.date():
                old_trackers.append(t)
        log.debug("Finished iterating tracker list")

        embed = YellowEmbed(
            title="Outdated RSC Trackers",
            description=(
                f"Found **{len(old_trackers)}/{len(trackers)} {status.name}** trackers have not been updated since **{date_cutoff.date()}**"
            ),
        )
        await interaction.followup.send(embed=embed)

    @_trackers.command(name="merge", description="Merge tracker pulls")
    @app_commands.describe(source="Source tracker ID", dest="Destination tracker ID")
    @elevated_role_required(*TRACKER_POSITIONS)
    async def _trackers_merge_cmd(
        self,
        interaction: discord.Interaction,
        source: int,
        dest: int,
    ):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=False)
        try:
            await self.migrate_tracker_pulls(guild, source, dest)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=False)

        embed = SuccessEmbed(title="RSC Tracker Stats", description=f"Merged trackers pull from {source} into {dest}.")
        await interaction.followup.send(embed=embed, ephemeral=False)

    @_trackers.command(name="byid", description="Get information on a tracker ID")
    @app_commands.describe(tracker_id="Tracker ID to query")
    @elevated_role_required(*TRACKER_POSITIONS)
    async def _trackers_byid_cmd(
        self,
        interaction: discord.Interaction,
        tracker_id: int,
    ):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=False)
        try:
            tracker = await self.fetch_tracker_by_id(guild, tracker_id)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=False)

        if not tracker:
            return await interaction.followup.send(
                embed=YellowEmbed(description=f"No tracker found with ID **{tracker_id}**"),
                ephemeral=False,
            )

        member = tracker.member
        player_name = discord.utils.escape_markdown(member.rsc_name or "N/A") if member else "N/A"
        discord_id = member.discord_id if member else None
        # Name and ID stay as plain text in case the client cannot resolve the mention
        player = f"<@{discord_id}> · {player_name}" if discord_id else player_name

        description = (
            f"**Player:** {player}\n"
            f"**Discord ID:** {discord_id or 'N/A'}\n\n"
            f"- **Platform:** {tracker.platform.value if tracker.platform else 'N/A'}\n"
            f"- **Platform Name:** {discord.utils.escape_markdown(tracker.name) if tracker.name else 'N/A'}\n"
            f"- **Platform ID:** {tracker.platform_id}\n"
            f"- **Link:** [Tracker Link]({tracker.link})\n"
            f"- **Status:** {TrackerLinksStatus(tracker.status).full_name}\n"
            f"- **Last Updated:** {tracker.last_updated or 'Never'}"
        )
        embed = BlueEmbed(
            title=f"RSC Tracker ID: {tracker_id}",
            description=description,
        )
        if not discord_id:
            return await interaction.followup.send(embed=embed, ephemeral=False)

        view = discord.ui.View(timeout=None)
        for button in (PlayerCardButton(discord_id), PlayerTeamButton(discord_id), PlayerTrackersButton(discord_id)):
            view.add_item(button)
        await interaction.followup.send(embed=embed, view=view, ephemeral=False, allowed_mentions=discord.AllowedMentions.none())

    # Non-Group Commands

    @app_commands.command(
        name="accounts",
        description="Display rocket league accounts associated with a player",
    )
    @app_commands.describe(player="RSC Discord Member")
    @app_commands.guild_only
    async def _accounts(self, interaction: discord.Interaction, player: discord.Member):
        if not interaction.guild:
            return

        await interaction.response.defer(ephemeral=False)
        try:
            trackers = await self.trackers(interaction.guild, player=player.id)
        except RscException as exc:
            await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc))
            return

        view = await tracker_accounts_card(
            mention=player.mention,
            trackers=trackers,
            avatar_url=player.display_avatar.url,
        )
        # Names the player without pinging them, as the old embed did
        await interaction.followup.send(view=view, ephemeral=False, allowed_mentions=discord.AllowedMentions.none())

    # Functions

    # API

    async def trackers(
        self,
        guild: discord.Guild,
        status: TrackerLinksStatus | None = None,
        player: discord.Member | int | None = None,
        name: str | None = None,
        limit: int = 0,
        offset: int = 0,
    ) -> list[TrackerLink]:
        """Fetch RSC tracker data"""
        check_page_limit(limit, caller="trackers()")
        player_id = None
        if isinstance(player, discord.Member):
            player_id = player.id
        elif isinstance(player, int):
            player_id = player

        async with self.bot.api.client(guild.id) as client:
            api = TrackerLinksApi(client)
            status_filter = str(status) if status else None
            trackers = await api.tracker_links_list(
                status=status_filter,
                discord_id=player_id,
                member_name=name,
                limit=limit,
                offset=offset,
            )
            return trackers.results

    async def paged_trackers(
        self,
        guild: discord.Guild,
        status: TrackerLinksStatus | None = None,
        player: discord.Member | int | None = None,
        name: str | None = None,
        is_active: bool | None = None,
        per_page: int = API_MAX_PAGE_SIZE,
    ) -> AsyncIterator[TrackerLink]:
        """Every tracker matching the filters. `trackers()` alone returns a single page.

        `is_active` None returns every member's trackers; True or False narrows to active or inactive members.
        """
        player_id = None
        if isinstance(player, discord.Member):
            player_id = player.id
        elif isinstance(player, int):
            player_id = player

        async with self.bot.api.client(guild.id) as client:
            api = TrackerLinksApi(client)

            async def fetch(limit: int, offset: int) -> PaginatedTrackerLinkList:
                return await api.tracker_links_list(
                    status=str(status) if status else None,
                    discord_id=player_id,
                    member_name=name,
                    is_active=is_active,
                    limit=limit,
                    offset=offset,
                )

            async for tracker in iter_pages(fetch, per_page=per_page):
                yield tracker

    async def tracker_stats(
        self,
        guild: discord.Guild,
    ) -> list[TrackerLinkStats]:
        """Fetch RSC Tracker Stats"""
        async with self.bot.api.client(guild.id) as client:
            api = TrackerLinksApi(client)
            return await api.tracker_links_links_stats_list()

    async def next_tracker(
        self,
        guild: discord.Guild,
        limit: int = 25,
    ) -> list[TrackerLink]:
        """Get list of trackers ready to be updated"""
        async with self.bot.api.client(guild.id) as client:
            api = TrackerLinksApi(client)
            return await api.tracker_links_next_list(limit=limit)

    async def add_tracker(
        self,
        guild: discord.Guild,
        player: discord.Member,
        tracker: str,
    ) -> TrackerLink:
        """Add a tracker to a user"""
        async with self.bot.api.client(guild.id) as client:
            api = TrackerLinksApi(client)
            data = TrackerCreateInput(link=tracker, discord_id=player.id)
            log.debug(
                "add_tracker request params guild_id=%s player_id=%s tracker=%s",
                guild.id,
                player.id,
                tracker,
            )
            log.debug("add_tracker payload=%s", data)
            return await api.tracker_links_create(data)

    async def rm_tracker(
        self,
        guild: discord.Guild,
        tracker_id: int,
    ) -> None:
        """Delete a tracker"""
        async with self.bot.api.client(guild.id) as client:
            api = TrackerLinksApi(client)
            log.debug(f"Tracker Delete: {tracker_id}")
            return await api.tracker_links_destroy(tracker_id)

    async def unlink_tracker(
        self,
        guild: discord.Guild,
        tracker_id: int,
        player: discord.Member,
        executor: discord.Member,
    ) -> TrackerLink:
        """Unlink a tracker from a user"""
        async with self.bot.api.client(guild.id) as client:
            api = TrackerLinksApi(client)
            data = TrackerLinkLinking(member=player.id, executor=executor.id)
            log.debug(f"Tracker Unlink: {tracker_id} (Member: {player})")
            return await api.tracker_links_unlink_create(tracker_id, data)

    async def link_tracker(
        self,
        guild: discord.Guild,
        tracker_id: int,
        player: discord.Member,
        executor: discord.Member,
    ) -> TrackerLink:
        """Unlink a tracker from a user"""
        async with self.bot.api.client(guild.id) as client:
            api = TrackerLinksApi(client)
            data = TrackerLinkLinking(member=player.id, executor=executor.id)
            log.debug(f"Tracker Link: {tracker_id} (Member: {player})")
            return await api.tracker_links_link_create(tracker_id, data)

    async def fetch_tracker_by_id(
        self,
        guild: discord.Guild,
        tracker_id: int,
    ) -> TrackerLink:
        """Fetch a Tracker Link by API ID"""
        async with self.bot.api.client(guild.id) as client:
            api = TrackerLinksApi(client)
            log.debug(f"Fetch Tracker ID: {tracker_id}")
            return await api.tracker_links_retrieve(tracker_id)

    async def migrate_tracker_pulls(
        self,
        guild: discord.Guild,
        source: int,
        dest: int,
    ) -> TrackerLink:
        """Fetch a Tracker Link by API ID"""
        async with self.bot.api.client(guild.id) as client:
            api = TrackerLinksApi(client)
            log.debug(f"Merging {source} pulls into {dest}")
            data = TrackerIDInput(tracker_id=source)
            return await api.tracker_links_migrate_pulls_create(id=dest, tracker_id_input=data)
