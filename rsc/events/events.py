import asyncio
import logging
import random
import time
from collections.abc import Sequence
from datetime import UTC, datetime

import discord
from discord.ext import tasks
from discord import app_commands
from rscapi import IntegrationsApi

from rsc.abc import RSCMixIn
from rsc.checks import bot_owner_required
from rsc.const import API_TIMEOUT
from rsc.db import EventSettings
from rsc.db.state.event_cursor import Cursor
from rsc.embeds import ApiExceptionErrorEmbed, BlueEmbed, ErrorEmbed, SuccessEmbed
from rsc.enums import EventAction, EventCategory
from rsc.events.formatters import (
    backlog_summary_card,
    build_event_card,
    recovered_card,
    unhealthy_card,
)
from rsc.events.handlers import EVENT_HANDLERS
from rsc.events.models import (
    EVENT_LOOP_TICK,
    FAILURE_ALERT_THRESHOLD,
    MAX_BACKLOG,
    MAX_BACKOFF,
    MAX_EVENTS_PER_TICK,
    MAX_MESSAGE_COMPONENTS,
    MAX_MESSAGE_TEXT,
    MAX_WINDOW_LIMIT,
    SUPPRESSED_ACTIONS,
    BatchPlan,
    EventPage,
    EventPollState,
    LeagueEventData,
    plan_batch,
)
from rsc.events.views import ConfirmCursorView, EventFilterView
from rsc.exceptions import RscException
from rsc.logs import GuildLogAdapter
from rsc.settings import RSCSettingsMixIn

logger = logging.getLogger("rsc.events")
log = GuildLogAdapter(logger)

MIN_INTERVAL = 30
MAX_INTERVAL = 3600
SEND_PACING_DELAY = 1.0

EventChannel = discord.TextChannel | discord.Thread
#: League event cards go out as Components V2 views; other features still report embeds here.
EventMessage = discord.Embed | discord.ui.LayoutView


class PermanentSendError(Exception):
    """The log channel is unusable and retrying will not help."""


class EventMixIn(RSCMixIn):
    """Polls the RSC API `/integrations/events/` feed and mirrors it into Discord.

    Each processed event is also re-broadcast as a `rsc_league_event` bot event
    carrying a `LeagueEventData`, so other features can react without touching
    the poller. Register side effects in `EVENT_HANDLERS`.
    """

    def __init__(self):
        log.debug("Initializing EventMixIn")
        self._event_state: dict[int, EventPollState] = {}
        super().__init__()

        if not self.rsc_events_loop.is_running():
            self.rsc_events_loop.start()

    # Tasks

    @tasks.loop(seconds=EVENT_LOOP_TICK)
    async def rsc_events_loop(self):
        """Base tick. Each guild polls on its own configured interval."""
        for guild in list(self.bot.guilds):
            state = self._event_state.setdefault(guild.id, EventPollState())
            now = time.monotonic()
            if now < state.next_due or now < state.next_retry:
                continue

            try:
                await self.poll_league_events(guild, state)
            except Exception as exc:
                # tasks.Loop only tolerates a handful of network errors before it
                # stops permanently, and ApiError/ValidationError
                # are not among them. Contain every failure to the guild it came
                # from so one bad guild cannot kill the loop.
                await self._record_failure(guild, state, exc)
            finally:
                interval = self.store.settings.get(EventSettings, guild.id).interval
                state.next_due = time.monotonic() + interval

    @rsc_events_loop.before_loop
    async def before_rsc_events_loop(self):
        await self.bot.wait_until_ready()
        # Stagger guilds so a reload does not fire every unbounded fetch at once.
        for guild in list(self.bot.guilds):
            interval = self.store.settings.get(EventSettings, guild.id).interval
            state = self._event_state.setdefault(guild.id, EventPollState())
            state.next_due = time.monotonic() + random.uniform(0, interval)  # noqa: S311

    @rsc_events_loop.error
    async def rsc_events_loop_error(self, exc: BaseException):
        """Backstop. A loop that raises out of `_loop` never restarts on its own."""
        logger.error("League event loop crashed. Restarting.", exc_info=exc)
        self.rsc_events_loop.restart()

    # Poller

    async def poll_league_events(self, guild: discord.Guild, state: EventPollState):
        """Fetch, process, and persist one poll for a single guild."""
        cfg = self.store.settings.get(EventSettings, guild.id)
        if not cfg.enabled:
            return
        if not (self.bot.api.has_api(guild.id) and self.bot.api.has_league(guild.id)):
            return

        state.last_poll = datetime.now(UTC)
        cursor = await self.store.event_cursors.get(guild.id)
        if cursor is None:
            await self._bootstrap_cursor(guild)
            state.consecutive_failures = 0
            state.last_success = datetime.now(UTC)
            return

        confirmed_id = cursor.confirmed_id
        seen_ids = set(cursor.seen_ids)

        # The window starts at the lagged watermark, so its oldest entries are
        # the ids already handled and awaiting confirmation. Ask for enough rows
        # to clear those and still surface a full batch of new ones.
        limit = min(len(seen_ids) + MAX_EVENTS_PER_TICK, MAX_WINDOW_LIMIT)

        page = await self.fetch_league_events(
            guild,
            id__gt=confirmed_id,
            limit=limit,
            include_global=cfg.include_global,
        )

        if page.count > MAX_BACKLOG:
            await self._skip_backlog(guild, state, page.count, cursor)
            return

        plan = plan_batch(
            page.events,
            confirmed_id=confirmed_id,
            seen_ids=seen_ids,
            watermark_history=state.watermark_history,
            now=time.monotonic(),
            max_events=MAX_EVENTS_PER_TICK,
        )
        state.watermark_history = plan.watermark_history

        league = self.bot.api.find_league_id(guild.id)

        processed = 0
        in_scope = []
        for event in plan.to_process:
            # Every event in the batch is consumed by the cursor, in scope or not.
            # Skipping one here means "not ours to act on", never "not yet read" -
            # re-reading it on the next tick would wedge the watermark forever.
            processed += 1
            if not EventMixIn._in_scope(event, league):
                log.debug("Ignoring event %d from league %s", event.id, event.league, guild=guild)
                continue
            in_scope.append(event)
            # Dispatch is fire-and-forget. The display filters below do not apply
            # to it - only scope does, and that is already decided.
            self.bot.dispatch("rsc_league_event", guild, event)
            await self._run_handler(guild, event)

        cards = [build_event_card(e) for e in in_scope if EventMixIn._passes_filter(e, cfg)]
        if cards:
            await self._try_post_cards(guild, cards)

        # One write per tick, and only when something actually moved, so an idle
        # guild polling every 60s does not write at all.
        #
        # Note this persists AFTER the whole batch, so a crash or cog reload
        # partway through re-runs every handler in the batch on restart. Handlers
        # are expected to be idempotent for that reason - see the announced trades
        # claim in rsc.transactions.trade_announce.
        if plan.confirmed_id != confirmed_id or cursor.seen_ids != plan.seen_ids or processed:
            await self._persist_poll(guild, cursor, plan, processed)

        state.processed_since_start += processed
        state.consecutive_failures = 0
        state.last_error = None
        state.last_success = datetime.now(UTC)

        if state.alerted:
            state.alerted = False
            await self._try_post_cards(guild, [recovered_card()])

        if plan.remaining:
            log.debug("%d events remain queued for next tick", plan.remaining, guild=guild)

    async def _skip_backlog(self, guild: discord.Guild, state: EventPollState, count: int, cursor: Cursor):
        """Jump the cursor past an oversized backlog instead of draining it.

        Deliberately lossy, and the same decision bootstrap makes: posting
        hundreds of cards would rate limit the channel for an hour and bury
        anything useful. The events remain retrievable via `/rsc events replay`.
        """
        low = cursor.confirmed_id
        cfg = self.store.settings.get(EventSettings, guild.id)
        newest = await self.newest_league_event(guild, include_global=cfg.include_global)
        if newest is None:
            # count said there was a backlog, so an empty feed means the window
            # moved underneath us. Leave the cursor alone and retry next tick.
            log.warning("Backlog of %d reported but the feed is empty. Skipping.", count, guild=guild)
            return

        log.warning(
            "Oversized league event backlog (%d). Skipping to id %d without posting individually.",
            count,
            newest.id,
            guild=guild,
        )

        await self.store.event_cursors.move(
            guild.id,
            confirmed_id=newest.id,
            confirmed_created_at=newest.created_at or cursor.confirmed_created_at,
        )
        state.watermark_history.clear()

        await self._try_post_cards(guild, [backlog_summary_card(count, low, newest.id)])

        state.consecutive_failures = 0
        state.last_error = None
        state.last_success = datetime.now(UTC)

    async def _bootstrap_cursor(self, guild: discord.Guild):
        """Seed a fresh cursor from the newest event without processing anything.

        A single `ordering=-id&limit=1` lookup, so it costs the same whether the
        feed holds ten events or a million.
        """
        newest = await self.newest_league_event(
            guild,
            include_global=self.store.settings.get(EventSettings, guild.id).include_global,
        )
        # The cursor row is stored even on an empty feed, so bootstrap does not run again.
        await self.store.event_cursors.move(
            guild.id,
            confirmed_id=newest.id if newest else 0,
            confirmed_created_at=(newest.created_at if newest else None) or datetime.now(UTC),
        )
        log.info(
            "Bootstrapped league event cursor at id %d (skipped backlog)",
            newest.id if newest else 0,
            guild=guild,
        )

    async def _persist_poll(self, guild: discord.Guild, cursor: Cursor, plan: BatchPlan, processed: int):
        """Save the poll's result in one statement, unless the cursor moved since it was read."""
        confirmed_at = cursor.confirmed_created_at
        newest_at = max((e.created_at for e in plan.to_process if e.created_at), default=None)
        if newest_at and (confirmed_at is None or newest_at > confirmed_at):
            confirmed_at = newest_at

        saved = await self.store.event_cursors.advance(
            guild.id,
            expect=cursor,
            confirmed_id=plan.confirmed_id,
            confirmed_created_at=confirmed_at,
            seen_ids=frozenset(plan.seen_ids),
            processed=processed,
        )
        if saved is None:
            log.info("League event cursor moved during the poll. The next tick replays the batch.", guild=guild)

    async def _run_handler(self, guild: discord.Guild, event: LeagueEventData):
        action = event.event_action
        handler = EVENT_HANDLERS.get(action) if action else None
        if handler is None:
            return
        try:
            await handler(self, guild, event)
        except Exception as exc:
            # A handler must never block the cursor or the rest of the batch.
            log.exception("Handler for %s failed on event %d", event.action, event.id, exc_info=exc, guild=guild)

    async def _record_failure(self, guild: discord.Guild, state: EventPollState, exc: BaseException):
        state.consecutive_failures += 1
        state.last_error = f"{type(exc).__name__}: {exc}"
        state.next_retry = time.monotonic() + min(
            EVENT_LOOP_TICK * (2**state.consecutive_failures),
            MAX_BACKOFF,
        )
        log.warning(
            "League event poll failed (%d consecutive): %s",
            state.consecutive_failures,
            state.last_error,
            guild=guild,
        )

        if state.consecutive_failures >= FAILURE_ALERT_THRESHOLD and not state.alerted:
            state.alerted = True
            try:
                await self._post_messages(guild, self._pack_cards([unhealthy_card(state.consecutive_failures, state.last_error)]))
            except Exception as send_exc:
                # Never let a failed health alert replace the failure it reports.
                log.warning("Could not post unhealthy alert: %s", send_exc, guild=guild)

    @staticmethod
    def _in_scope(event: LeagueEventData, league: int | None) -> bool:
        """Whether this guild should act on `event` at all.

        Distinct from `_passes_filter`, which is display only. `include_global`
        widens the query from `league=<id>` to `guild_id=<guild>`, and that is an
        inner join on `league.guild_id` - so any *other* league sharing this
        guild comes back too. Those events must not reach dispatch or a handler:
        a sibling league's `PTR` would otherwise announce a foreign trade into
        this guild's transaction channel.

        Global events (`league is None`) are in scope by definition. They are the
        reason `include_global` exists.

        `league is None` means the guild has no league configured, which is a
        setup error already logged by `_setup_guild`. Scope everything in
        rather than silently dropping the whole feed.
        """
        if league is None or event.league is None:
            return True
        return event.league == league

    @staticmethod
    def _passes_filter(event: LeagueEventData, settings: EventSettings) -> bool:
        """Client side only. Never push these to the API.

        `category`/`action` accept a single value server side, and filtering
        there means the highest visible id never reaches the true max, stalling
        the watermark behind every excluded event.
        """
        if event.event_action in SUPPRESSED_ACTIONS:
            return False
        if not event.is_public and not settings.include_private:
            return False

        categories, actions, severities = settings.category_filter, settings.action_filter, settings.severity_filter

        if categories and event.category not in categories:
            return False
        if actions and event.action not in actions:
            return False
        # An event with no severity is only excluded by an explicit filter, never
        # by omission, so older events keep flowing if the field is ever dropped.
        return not (severities and event.severity is not None and event.severity not in severities)

    # Discord output

    async def _post_messages(self, guild: discord.Guild, messages: Sequence[EventMessage]):
        """Send messages to the log channel, paced to stay inside rate limits.

        Does nothing when no channel is configured, which is the documented
        "not set up yet" behaviour.

        Failure handling is split deliberately. A transient error propagates so
        the caller leaves the cursor alone and retries next tick. A permanent one
        (missing perms, channel deleted) clears the channel configuration and
        raises `PermanentSendError`, which the caller swallows so the cursor
        still advances instead of wedging forever.
        """
        channel = await self._get_event_channel(guild)
        if not channel:
            return

        # payload is untrusted API JSON. Never let it ping anyone.
        no_pings = discord.AllowedMentions.none()
        for idx, message in enumerate(messages):
            try:
                if isinstance(message, discord.ui.LayoutView):
                    await channel.send(view=message, allowed_mentions=no_pings)
                else:
                    await channel.send(embed=message, allowed_mentions=no_pings)
            except discord.Forbidden:
                log.error("Missing permissions in event log channel. Clearing configuration.", guild=guild)
                await self.store.settings.update(EventSettings, guild.id, lambda s: s.replace(channel=None))
                raise PermanentSendError("Missing permissions in event log channel") from None
            except discord.NotFound:
                log.error("Event log channel no longer exists. Clearing configuration.", guild=guild)
                await self.store.settings.update(EventSettings, guild.id, lambda s: s.replace(channel=None))
                raise PermanentSendError("Event log channel no longer exists") from None

            # Pace multi-message batches. The per channel send bucket is roughly
            # 5 requests / 5 seconds. Nothing to wait for after the last one.
            if idx < len(messages) - 1:
                await asyncio.sleep(SEND_PACING_DELAY)

    async def _try_post_messages(self, guild: discord.Guild, messages: Sequence[EventMessage]):
        """`_post_messages` but permanent failures do not stop the cursor."""
        try:
            await self._post_messages(guild, messages)
        except PermanentSendError as exc:
            log.warning("Dropped %d event log message(s): %s", len(messages), exc, guild=guild)

    async def _try_post_cards(self, guild: discord.Guild, cards: Sequence[discord.ui.Container]):
        await self._try_post_messages(guild, self._pack_cards(cards))

    async def _try_post_embeds(self, guild: discord.Guild, embeds: Sequence[discord.Embed]):
        """For other features that report plain embeds to this channel, one message each."""
        await self._try_post_messages(guild, embeds)

    @staticmethod
    def _pack_cards(cards: Sequence[discord.ui.Container]) -> list[discord.ui.LayoutView]:
        """Pack cards into as few Components V2 messages as Discord's limits allow."""
        views: list[discord.ui.LayoutView] = []
        for card in cards:
            # Counted the way LayoutView counts: the container plus every nested item.
            size = 1 + sum(1 for _ in card.walk_children())
            if (
                not views
                or views[-1].total_children_count + size > MAX_MESSAGE_COMPONENTS
                or views[-1].content_length() + card.content_length() > MAX_MESSAGE_TEXT
            ):
                views.append(discord.ui.LayoutView(timeout=None))
            views[-1].add_item(card)
        return views

    # Group

    _rsc_events = app_commands.Group(
        name="events",
        description="RSC API league event integration",
        parent=RSCSettingsMixIn.rsc_settings,
        guild_only=True,
    )

    @_rsc_events.command(name="settings", description="Display the current league event integration settings.")
    @bot_owner_required()
    async def _rsc_events_settings(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        cfg = self.store.settings.get(EventSettings, guild.id)
        channel = await self._get_event_channel(guild)

        embed = BlueEmbed(
            title="League Event Settings",
            description="Configuration for the RSC API league event poller.",
        )
        embed.add_field(name="Enabled", value=str(cfg.enabled), inline=True)
        embed.add_field(name="Interval", value=f"{cfg.interval}s", inline=True)
        embed.add_field(name="Post Private", value=str(cfg.include_private), inline=True)
        embed.add_field(name="Include Global", value=str(cfg.include_global), inline=True)
        embed.add_field(name="Log Channel", value=channel.mention if channel else "None", inline=False)
        embed.add_field(name="Categories", value=EventFilterView.summary(sorted(cfg.category_filter)), inline=False)
        embed.add_field(name="Actions", value=EventFilterView.summary(sorted(cfg.action_filter)), inline=False)
        embed.add_field(name="Severities", value=EventFilterView.summary(sorted(cfg.severity_filter)), inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @_rsc_events.command(name="status", description="Display league event poller health and cursor position.")
    @bot_owner_required()
    async def _rsc_events_status(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        cursor = await self.store.event_cursors.get(guild.id)
        state = self._event_state.get(guild.id)

        embed = BlueEmbed(title="League Event Poller Status")
        embed.add_field(name="Loop Running", value=str(self.rsc_events_loop.is_running()), inline=True)
        embed.add_field(name="Enabled", value=str(self.store.settings.get(EventSettings, guild.id).enabled), inline=True)
        embed.add_field(name="Confirmed Event ID", value=str(cursor.confirmed_id if cursor else 0), inline=True)

        confirmed_at = cursor.confirmed_created_at if cursor else None
        embed.add_field(
            name="Latest Event Time",
            value=discord.utils.format_dt(confirmed_at, style="R") if confirmed_at else "Never",
            inline=True,
        )
        embed.add_field(name="Pending Dedup IDs", value=str(len(cursor.seen_ids) if cursor else 0), inline=True)
        embed.add_field(name="Lifetime Processed", value=str(cursor.total_processed if cursor else 0), inline=True)

        if state:
            embed.add_field(
                name="Last Poll",
                value=discord.utils.format_dt(state.last_poll, style="R") if state.last_poll else "Never",
                inline=True,
            )
            embed.add_field(
                name="Last Success",
                value=discord.utils.format_dt(state.last_success, style="R") if state.last_success else "Never",
                inline=True,
            )
            embed.add_field(name="Consecutive Failures", value=str(state.consecutive_failures), inline=True)
            embed.add_field(name="Processed Since Start", value=str(state.processed_since_start), inline=True)
            if state.last_error:
                embed.add_field(name="Last Error", value=f"```{state.last_error[:1000]}```", inline=False)
        else:
            embed.add_field(name="Runtime State", value="Not yet polled", inline=False)

        await interaction.response.send_message(embed=embed, ephemeral=True)

    @_rsc_events.command(name="replay", description="Re-render a single league event. Does not move the cursor.")
    @bot_owner_required()
    @app_commands.describe(
        id="Event ID to fetch from the API",
        post="Send to the configured event log channel instead of replying privately",
    )
    async def _rsc_events_replay(self, interaction: discord.Interaction, id: int, post: bool = False):
        guild = interaction.guild
        if not guild:
            return

        await interaction.response.defer(ephemeral=True)
        try:
            event = await self.league_event(guild, id)
        except RscException as exc:
            return await interaction.followup.send(embed=ApiExceptionErrorEmbed(exc), ephemeral=True)

        if not event:
            return await interaction.followup.send(
                embed=ErrorEmbed(description=f"Event **{id}** could not be parsed."),
                ephemeral=True,
            )

        view = discord.ui.LayoutView(timeout=None)
        view.add_item(build_event_card(event))
        no_pings = discord.AllowedMentions.none()
        if not post:
            return await interaction.followup.send(view=view, ephemeral=True, allowed_mentions=no_pings)

        channel = await self._get_event_channel(guild)
        if not channel:
            return await interaction.followup.send(
                embed=ErrorEmbed(description="No event log channel is configured."),
                ephemeral=True,
            )

        try:
            await channel.send(view=view, allowed_mentions=no_pings)
        except discord.HTTPException as exc:
            return await interaction.followup.send(
                embed=ErrorEmbed(description=f"Unable to post to {channel.mention}: {exc}"),
                ephemeral=True,
            )

        return await interaction.followup.send(
            embed=SuccessEmbed(description=f"Event **{id}** posted to {channel.mention}"),
            ephemeral=True,
        )

    @_rsc_events.command(name="toggle", description="Toggle the league event poller on or off.")
    @bot_owner_required()
    async def _rsc_events_toggle(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        status = self.store.settings.get(EventSettings, guild.id).enabled
        status ^= True
        await self.store.settings.update(EventSettings, guild.id, lambda s: s.replace(enabled=status))
        result = "**enabled**" if status else "**disabled**"
        await interaction.response.send_message(
            embed=SuccessEmbed(description=f"League event polling has been {result}."),
            ephemeral=True,
        )

    @_rsc_events.command(name="channel", description="Set the channel league events are logged to.")
    @app_commands.describe(channel="Text channel or thread to post league events in")
    @bot_owner_required()
    async def _rsc_events_channel(self, interaction: discord.Interaction, channel: EventChannel):
        guild = interaction.guild
        if not guild:
            return

        await self.store.settings.update(EventSettings, guild.id, lambda s: s.replace(channel=channel.id if channel else None))

        embed = SuccessEmbed(description=f"League event log channel set to {channel.mention}")
        perms = channel.permissions_for(guild.me)
        missing = [name for name, ok in (("Send Messages", perms.send_messages), ("Embed Links", perms.embed_links)) if not ok]
        if missing:
            embed.add_field(name="\N{WARNING SIGN} Missing Permissions", value=", ".join(missing), inline=False)

        await interaction.response.send_message(embed=embed, ephemeral=True)

    @_rsc_events.command(name="interval", description="Set how often the league event poller runs.")
    @app_commands.describe(seconds=f"Poll interval in seconds ({MIN_INTERVAL}-{MAX_INTERVAL})")
    @bot_owner_required()
    async def _rsc_events_interval(
        self,
        interaction: discord.Interaction,
        seconds: app_commands.Range[int, MIN_INTERVAL, MAX_INTERVAL],
    ):
        guild = interaction.guild
        if not guild:
            return

        await self.store.settings.update(EventSettings, guild.id, lambda s: s.replace(interval=seconds))
        if state := self._event_state.get(guild.id):
            state.next_due = time.monotonic() + seconds

        await interaction.response.send_message(
            embed=SuccessEmbed(description=f"League event poll interval set to **{seconds}** seconds."),
            ephemeral=True,
        )

    @_rsc_events.command(name="private", description="Toggle posting non-public league events to the log channel.")
    @bot_owner_required()
    async def _rsc_events_private(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        status = self.store.settings.get(EventSettings, guild.id).include_private
        status ^= True
        await self.store.settings.update(EventSettings, guild.id, lambda s: s.replace(include_private=status))
        result = "**posted**" if status else "**not posted**"
        await interaction.response.send_message(
            embed=SuccessEmbed(
                description=(
                    f"Private league events are now {result} to the log channel.\n\n"
                    "The bot acts on private events either way, for example syncing a banned member's roles. "
                    "It only sees them if the configured API key has admin privileges."
                )
            ),
            ephemeral=True,
        )

    @_rsc_events.command(name="global", description="Toggle logging of league events not scoped to any league.")
    @bot_owner_required()
    async def _rsc_events_global(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        status = self.store.settings.get(EventSettings, guild.id).include_global
        status ^= True
        await self.store.settings.update(EventSettings, guild.id, lambda s: s.replace(include_global=status))
        result = "**included**" if status else "**excluded**"
        await interaction.response.send_message(
            embed=SuccessEmbed(
                description=(
                    f"Global league events are now {result}.\n\n"
                    "Global events have no league, for example a failure in the nightly MMR pull. "
                    "They are only visible to a superuser API key, and every guild with this "
                    "enabled will log its own copy of them."
                )
            ),
            ephemeral=True,
        )

    @_rsc_events.command(name="cursor", description="Manually move the league event cursor.")
    @app_commands.describe(id="Event ID to resume from. Events at or below this are treated as processed.")
    @bot_owner_required()
    async def _rsc_events_cursor(self, interaction: discord.Interaction, id: app_commands.Range[int, 0, None]):
        guild = interaction.guild
        if not guild:
            return

        cursor = await self.store.event_cursors.get(guild.id)

        view = ConfirmCursorView(interaction=interaction, current=cursor.confirmed_id if cursor else 0, target=id)
        await view.prompt()
        await view.wait()

        if not view.result:
            return

        # Unconditional, so a poll in flight loses its persist instead of undoing this move.
        await self.store.event_cursors.move(guild.id, confirmed_id=id, confirmed_created_at=datetime.now(UTC))
        if state := self._event_state.get(guild.id):
            state.watermark_history.clear()

        await interaction.edit_original_response(
            embed=SuccessEmbed(description=f"League event cursor set to **{id}**."),
            view=None,
        )

    @_rsc_events.command(name="filter", description="Choose which league events are posted to the log channel.")
    @bot_owner_required()
    async def _rsc_events_filter(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        cfg = self.store.settings.get(EventSettings, guild.id)

        async def save(categories: list[str], actions: list[str], severities: list[str]):
            await self.store.settings.update(
                EventSettings,
                guild.id,
                lambda s: s.replace(category_filter=categories, action_filter=actions, severity_filter=severities),
            )

        view = EventFilterView(
            interaction=interaction,
            categories=sorted(cfg.category_filter),
            actions=sorted(cfg.action_filter),
            severities=sorted(cfg.severity_filter),
            on_save=save,
        )
        await view.prompt()

    # Settings

    async def _get_event_channel(self, guild: discord.Guild) -> EventChannel | None:
        cid = self.store.settings.get(EventSettings, guild.id).channel
        if not cid:
            return None
        channel = guild.get_channel_or_thread(cid)
        if not isinstance(channel, discord.TextChannel | discord.Thread):
            return None
        return channel

    # API

    async def fetch_league_events(
        self,
        guild: discord.Guild,
        *,
        id__gt: int,
        limit: int,
        include_global: bool = False,
    ) -> EventPage:
        """Fetch the oldest slice of unprocessed events, in ascending id order.

        One request. `ordering=id` plus an `id__gt` cursor makes this drift-free
        by construction: new events always append past the end of the window, so
        unlike offset paging over a newest-first list there is nothing that can
        shift a row out of the page before it is read.

        `count` on the envelope is the size of the whole backlog above the
        cursor, not of this slice, so an oversized backlog is detectable without
        downloading it.

        Every read that feeds the cursor (this, and `newest_league_event` for
        bootstrap and the backlog skip) leaves `is_public` unset, so all of
        them see the same id set: every event the API key may see, private
        included. Handlers need private events (a ban is private), and a
        visibility that followed a guild setting would change the visible id
        set whenever the setting flipped, shifting ids underneath the cursor.
        Whether a private event is posted is decided later, in
        `_passes_filter`. The set still follows the key's privilege level, so
        a key without admin rights sees public events only.

        Deliberately does NOT narrow by `category`/`action`/`severity`, even
        though the API now supports `__in` for each. Those are display filters:
        every event is dispatched internally regardless of what gets posted to
        Discord, so the poller has to see all of them.
        """
        return await self._request_events(
            guild,
            ordering="id",
            id__gt=id__gt,
            limit=limit,
            include_global=include_global,
        )

    async def newest_league_event(
        self,
        guild: discord.Guild,
        *,
        include_global: bool = False,
    ) -> LeagueEventData | None:
        """Return the single newest event, or None if the feed is empty.

        Used to seed a fresh cursor and to jump past an oversized backlog.
        `ordering=-id&limit=1` makes that a constant-cost lookup.
        """
        page = await self._request_events(
            guild,
            ordering="-id",
            id__gt=None,
            limit=1,
            include_global=include_global,
        )
        return page.events[0] if page.events else None

    async def _request_events(
        self,
        guild: discord.Guild,
        *,
        ordering: str,
        id__gt: int | None,
        limit: int,
        include_global: bool,
    ) -> EventPage:
        """Single request against the events feed."""
        # Global events (league is null) cannot be reached through `league=`,
        # which is an inner join. They need guild scoping plus an explicit
        # opt-in, and the API only honours it for superuser keys.
        league: int | None = None
        guild_id: int | None = None
        global_scope: bool | None = None
        if include_global:
            guild_id = guild.id
            global_scope = True
        else:
            league = self.bot.api.league_id(guild.id)

        async with self.bot.api.client(guild.id) as client:
            api = IntegrationsApi(client)
            page = await api.integrations_events_list(
                ordering=ordering,
                id__gt=id__gt,
                limit=limit,
                is_public=None,
                league=league,
                guild_id=guild_id,
                include_global=global_scope,
                _request_timeout=API_TIMEOUT,
            )

        events = []
        for raw in page.results:
            event = LeagueEventData.from_api(raw)
            if event is None:
                # The id is the cursor and cannot be substituted.
                log.warning("Skipping league event with no id", guild=guild)
                continue
            events.append(event)

        return EventPage(events=events, count=page.count)

    async def league_event(self, guild: discord.Guild, event_id: int) -> LeagueEventData | None:
        """Fetch a single league event by id."""
        async with self.bot.api.client(guild.id) as client:
            api = IntegrationsApi(client)
            event = await api.integrations_events_retrieve(id=event_id, _request_timeout=API_TIMEOUT)
        return LeagueEventData.from_api(event)


# Re-exported for convenience so consumers of the dispatched event do not need
# to reach into rsc.events.models / rsc.enums directly.
__all__ = ["EventAction", "EventCategory", "EventMixIn", "LeagueEventData"]
