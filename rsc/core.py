import asyncio
import itertools
import logging
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import aiofiles
from aiohttp import web
import discord
import pytz
import validators
from discord import app_commands
from discord.ext import commands
from rsc.bot import CacheRefresh, GuildRefresh, RSCBot

from rsc.abc import CompositeMetaClass
from rsc.admin.agm import AdminAGMMixIn
from rsc.admin.audit import AdminAuditMixIn
from rsc.admin.franchise import AdminFranchiseMixIn
from rsc.admin.inactivity import AdminInactivityMixIn
from rsc.admin.intents import AdminIntentsMixIn
from rsc.admin.retire import AdminRetireMixIn
from rsc.admin.match import AdminMatchMixIn
from rsc.admin.members import AdminMembersMixIn
from rsc.admin.permfa_poll import AdminPermFAPollMixIn
from rsc.admin.stats import AdminStatsMixIn
from rsc.admin.sync import AdminSyncMixIn
from rsc.admin.views import ActivityCheckDMButton, IntentDMButton, PermFAPollButton
from rsc.combines.guide import ReplayLocationButton
from rsc.ballchasing import BallchasingMixIn
from rsc.combines import CombineMixIn
from rsc.combines.runner import CombinesLeague
from rsc.developer import DeveloperMixIn
from rsc.devleague import DevLeagueMixIn
from rsc.devleague.runner import DevLeague
from rsc.checks import bot_owner_required
from rsc.db import GuildSettings
from rsc.const import DEFAULT_MODMAIL_BOT_ID, LIVE_EMOJI_NAME, MODAL_TIMEOUT
from rsc.embeds import BlueEmbed, ErrorEmbed, SuccessEmbed
from rsc.enums import LogLevel
from rsc.events import EventMixIn
from rsc.extras import ExtrasMixIn
from rsc.franchises import FranchiseMixIn
from rsc.freeagents import FreeAgentMixIn
from rsc.health import HEALTH_PATH, QuietHealthAccessLogger, healthz
from rsc.leagues import LeagueMixIn
from rsc.llm import LLMMixIn
from rsc.llm.rulebook import load_rulebooks
from rsc.lobbies.runner import LobbyRunner
from rsc.logs import GuildLogAdapter
from rsc.matches import MatchMixIn
from rsc.matches.views import MatchRefreshButton
from rsc.members import MemberMixIn
from rsc.members.views import PlayerCardButton, PlayerInfoButton, PlayerTeamButton, PlayerTrackersButton
from rsc.moderator import ModeratorMixIn, ThreadMixIn
from rsc.numbers import NumberMixIn
from rsc.seasons import SeasonsMixIn
from rsc.settings import RSCSettingsMixIn
from rsc.stats import StatsMixIn
from rsc.teams import TeamMixIn
from rsc.tiers import TierMixIn
from rsc.trackers import TrackerMixIn
from rsc.transactions import TransactionMixIn
from rsc.utils import UtilsMixIn
from rsc.utils.dm import DMHelper
from rsc.utils.trophy import TrophyMixIn
from rsc.views import LeagueSelectView, RSCSetupModal
from rsc.welcome import WelcomeMixIn

if TYPE_CHECKING:
    from collections.abc import Awaitable, Sized

logger = logging.getLogger("rsc.core")
log = GuildLogAdapter(logger)

LIVE_EMOJI_PATH = Path(__file__).parent / "resources" / "emoji" / "live.gif"


# Persistent buttons, answered by custom_id template after a restart. Registered on the bot, not the cog.
DYNAMIC_ITEMS = (
    IntentDMButton,
    ActivityCheckDMButton,
    PermFAPollButton,
    PlayerCardButton,
    PlayerInfoButton,
    PlayerTeamButton,
    PlayerTrackersButton,
    ReplayLocationButton,
    MatchRefreshButton,
)


class RSC(
    AdminAGMMixIn,
    AdminAuditMixIn,
    AdminFranchiseMixIn,
    AdminInactivityMixIn,
    AdminIntentsMixIn,
    AdminMatchMixIn,
    AdminMembersMixIn,
    AdminPermFAPollMixIn,
    AdminRetireMixIn,
    AdminStatsMixIn,
    AdminSyncMixIn,
    BallchasingMixIn,
    CombineMixIn,
    DeveloperMixIn,
    DevLeagueMixIn,
    EventMixIn,
    ExtrasMixIn,
    FranchiseMixIn,
    FreeAgentMixIn,
    LeagueMixIn,
    LLMMixIn,
    MatchMixIn,
    MemberMixIn,
    ModeratorMixIn,
    NumberMixIn,
    SeasonsMixIn,
    StatsMixIn,
    TeamMixIn,
    ThreadMixIn,
    TierMixIn,
    TrackerMixIn,
    TransactionMixIn,
    TrophyMixIn,
    UtilsMixIn,
    WelcomeMixIn,
    RSCSettingsMixIn,
    commands.Cog,
    metaclass=CompositeMetaClass,
):
    def __init__(self, bot: RSCBot):
        self.bot = bot
        # The bot owns the store. It starts it before this cog loads and closes it after the cog unloads.
        self.store = bot.store

        # Web runner state. Assigned by start_webapp(), which is idempotent.
        self._web_runner = None
        self._web_site = None

        # setup() runs from both cog_load() and on_ready(). Serialize it so a
        # reconnect firing mid-setup cannot interleave with the first run.
        self._setup_lock = asyncio.Lock()

        # Resolved by prepare_application_emojis()
        self._live_emoji: discord.Emoji | None = None

        # The one rate-limited DM queue every feature shares. A second queue would
        # double the send rate, so time-sensitive DMs are queued as urgent instead.
        self._dm_helper = DMHelper()
        self._dm_helper.start()

        # Combines and Dev League lobbies, started and torn down by the website's webhooks
        self._combines_runner = LobbyRunner(self, CombinesLeague(self))
        self._devleague_runner = LobbyRunner(self, DevLeague(self))

        super().__init__()
        log.info("RSC Bot has been started.")

    # Setup

    async def cog_load(self):
        """Follow settings changes and prepare the caches. The bot has already started the store."""
        log.debug("In cog_load()")
        try:
            await self.setup()
        except ExceptionGroup as eg:
            for err in eg.exceptions:
                log.exception(f"Error in cog_load(): {err}", exc_info=err)

    async def cog_unload(self):
        """Cancel task loops on unload to avoid multiple tasks"""
        log.info("Cancelling task loops due to cog_unload()")
        self.expire_sub_contract_loop.cancel()
        self.expire_free_agent_checkins_loop.cancel()
        self.sync_discord_roles.cancel()
        # tasks.Loop.__get__ hands each cog instance its own copy, so a reloaded
        # cog sees is_running() == False and would start a second poller against
        # the same cursor. Cancelling here is mandatory, not tidiness.
        self.rsc_events_loop.cancel()
        self.retire_audit_loop.cancel()
        # One-shot close timers. Re-armed from the database by the next setup().
        self.cancel_permfa_poll_timers()
        # Registered on the bot, not the cog, so they outlive a reload. The next
        # setup() replaces them only if the template is unchanged. Remove them so an
        # edited template cannot leave the old class answering old buttons.
        self.bot.remove_dynamic_items(*DYNAMIC_ITEMS)
        # Discard rather than drain. Draining sends one DM per `rate` seconds, so a
        # large queued batch would block the reload for many minutes.
        await self._dm_helper.stop(drain=False)
        # Queued lobbies are dropped. The website sends every game again on the next press.
        await self._combines_runner.stop()
        await self._devleague_runner.stop()
        # The root logger outlives the cog, so a reload would otherwise stack a
        # second recorder beside the old one.
        logging.getLogger().removeHandler(self._exception_recorder)
        if self._web_runner is not None:
            await self._web_runner.cleanup()
            self._web_runner = None
            self._web_site = None

    async def setup(self):
        """Start the web listener, register the persistent buttons and fill the caches. Requires API configuration"""
        async with self._setup_lock:
            log.info("Preparing API connector and local caches")

            # Start runners
            await self.start_webapp()

            # Intent to Play, activity check and PermFA poll DM buttons, plus the
            # public /playerinfo card buttons and Refresh on the /match pending card.
            #
            # Registered once globally, not per guild and not per message. The guild
            # and season (or poll, or team) live in the custom_id and are matched by
            # regex, so buttons keep dispatching after a restart instead of dying.
            self.bot.add_dynamic_items(*DYNAMIC_ITEMS)

            await self._prepare_caches()
            log.info("Finished preparing caches.")

    async def refresh_caches(self) -> CacheRefresh:
        """Read every cache again while the bot runs. `/dev refreshcache` reaches this through `RSCBot.refresh_caches()`.

        A setup that is running finishes first, and a ready that arrives meanwhile
        waits, so two fills never run at once.
        """
        async with self._setup_lock:
            failures: dict[str, BaseException] = {}
            try:
                # The store's own sweep would see a change within seconds. Reading now lets the fill below use it.
                await self.store.settings.refresh()
            except Exception as exc:
                log.error(f"Could not read the settings again: {exc!r}", exc_info=exc)
                failures["settings"] = exc
            filled = await self._prepare_caches()
            for server in filled.guilds:
                if not server.failures:
                    self._forget_lazy_caches(server.guild)
            return CacheRefresh({**failures, **filled.failures}, filled.guilds)

    def _forget_lazy_caches(self, guild: discord.Guild) -> None:
        """Empty the caches that fill on first use, so the next use reads its source again."""
        self.invalidate_elevated_role_cache(guild)
        self._reportmatch_mentions.pop(guild.id, None)
        self._llm_tool_cache.forget(guild.id)

    async def _prepare_caches(self) -> CacheRefresh:
        """Fill every cache from its source, and say what loaded and what failed.

        It runs on load and again on every ready, so each step must be safe on a bot
        that is answering commands: it builds the new value and then replaces the old
        one, and a step that fails leaves the old value where it was.
        """
        failures: dict[str, BaseException] = {}
        await self.prepare_application_emojis()

        # Parsed off the event loop, and before the first rules question so it does
        # not wait on it. Every run parses the files again, which is how a refresh
        # picks up an edited rule. It takes about 20 ms. Failure is not fatal: the
        # agent keeps the index it has, or builds one on the first question.
        try:
            await load_rulebooks(force=True)
        except OSError as exc:
            log.error(f"Could not load rulebooks: {exc}", exc_info=exc)
            failures["rulebooks"] = exc

        # Guilds share no state, so prepare them concurrently instead of
        # paying the sum of their round trips. return_exceptions keeps one
        # guild's failure from aborting the others.
        guilds = list(self.bot.guilds)
        results = await asyncio.gather(
            *(self._setup_guild(guild) for guild in guilds),
            return_exceptions=True,
        )
        prepared: list[GuildRefresh] = []
        for guild, result in zip(guilds, results, strict=True):
            if isinstance(result, BaseException):
                log.error(
                    f"Unhandled error preparing guild: {result!r}",
                    exc_info=result,
                    guild=guild,
                )
                result = GuildRefresh(guild, {}, {"setup": result})
            prepared.append(result)
        return CacheRefresh(failures, tuple(prepared))

    async def prepare_application_emojis(self):
        """Resolve the bot's application emojis, uploading the LIVE dot if it's missing.

        Application emojis belong to the bot, not a guild, so they work in every
        server and in DMs. A miss is cosmetic: `live_emoji()` falls back to "", so
        this logs and moves on rather than failing setup. Before login the
        application ID isn't known yet, and setup() runs again on_ready.
        """
        if self._live_emoji is not None:
            return

        try:
            emoji = discord.utils.get(await self.bot.fetch_application_emojis(), name=LIVE_EMOJI_NAME)
            if emoji is None:
                async with aiofiles.open(LIVE_EMOJI_PATH, mode="rb") as fd:
                    image = await fd.read()
                emoji = await self.bot.create_application_emoji(name=LIVE_EMOJI_NAME, image=image)
                log.info(f"Uploaded the {LIVE_EMOJI_NAME!r} application emoji")
        except discord.MissingApplicationID:
            log.debug("Application ID not known yet. Resolving application emojis on ready.")
            return
        except (discord.HTTPException, OSError) as exc:
            log.warning(f"Unable to resolve the {LIVE_EMOJI_NAME!r} application emoji: {exc}")
            return

        self._live_emoji = emoji

    def live_emoji(self) -> str:
        """The animated LIVE dot as message markup, or "" when it isn't available."""
        return str(self._live_emoji) if self._live_emoji else ""

    async def _setup_guild(self, guild: discord.Guild) -> GuildRefresh:
        """Prepare the API configuration and caches for a single guild."""
        log.debug("Preparing RSC API configuration", guild=guild)
        has_api = self.bot.api.has_api(guild.id)
        if not has_api:
            log.warning("RSC API key or url has not been configured!", guild=guild)
            log.debug("Guild has no API configuration. Skipping API caches.", guild=guild)

        # tiers/franchises/teams/setup_persistent_activity_check raise for a guild
        # with no league, so such a guild must not reach them.
        has_league = has_api and self.bot.api.has_league(guild.id)
        if has_api and not has_league:
            log.warning("RSC API league has not been configured!", guild=guild)
            log.warning("Guild has no league configured. Skipping league caches.", guild=guild)

        log.debug("Preparing caches", guild=guild)
        # Reads the store only, so it runs for every guild regardless of
        # API configuration. Closes polls that expired while we were down.
        steps: dict[str, Awaitable[Sized | None]] = {"PermFA poll timers": self.setup_permfa_poll_timers(guild)}
        if has_league:
            steps |= {
                "tiers": self.tiers(guild),
                "franchises": self.franchises(guild),
                "teams": self.teams(guild),
                "seasons": self.load_season_cache(guild),
                "activity check": self.setup_persistent_activity_check(guild),
            }
        # Every step runs to its end, so one read that fails does not stop the caches beside it from loading.
        results = await asyncio.gather(*steps.values(), return_exceptions=True)

        counts: dict[str, int] = {}
        failures: dict[str, BaseException] = {}
        for step, result in zip(steps, results, strict=True):
            if isinstance(result, BaseException):
                log.error(f"Setup Error: {step}: {result!r}", exc_info=result, guild=guild)
                failures[step] = result
            elif result is not None:
                counts[step] = len(result)
        unset = None if has_league else "a league" if has_api else "an API url and key"
        return GuildRefresh(guild, counts, failures, unset)

    # Listeners

    @commands.Cog.listener()
    async def on_ready(self):
        """
        Perform initial bot setup on ready. This event ensures we are connected to guilds first.

        Does NOT trigger on Cog reload.
        """
        log.debug("In on_ready()")
        try:
            await self.setup()
        except ExceptionGroup as exc:
            for e in exc.exceptions:
                log.exception(f"Error: {e}", exc_info=e)

    async def start_webapp(self):
        # setup() re-runs on every on_ready(), including gateway reconnects.
        # Rebinding would raise "address already in use" and orphan the runner
        # that actually owns the listening socket, so cog_unload() would then
        # clean up the wrong one and leak the port across reloads.
        if self._web_runner is not None:
            log.debug("Web App is already running")
            return

        log.debug("Starting Web App")

        self._web_app = web.Application()

        # Combines
        self._web_app.router.add_post("/combines_match", self._combines_runner.start_game)
        self._web_app.router.add_post("/combines_event", self._combines_runner.handle_event)
        self._web_app.router.add_get("/combines_open", self._combines_runner.list_open)

        # Dev League
        self._web_app.router.add_post("/devleague_match", self._devleague_runner.start_game)
        self._web_app.router.add_post("/devleague_event", self._devleague_runner.handle_event)
        self._web_app.router.add_get("/devleague_open", self._devleague_runner.list_open)

        self._web_app.router.add_post("/league_player_update", self.league_player_update_handler)

        self._web_app.router.add_get(HEALTH_PATH, healthz(self.bot.is_ready, self.bot.store.ping))

        # Runner and Site
        runner = web.AppRunner(self._web_app, access_log_class=QuietHealthAccessLogger)
        await runner.setup()
        host, port = self.bot.settings.web_host, self.bot.settings.web_port
        site = web.TCPSite(runner, host, port)

        try:
            # Awaited rather than fired into a task. A bind failure used to
            # surface only as "Task exception was never retrieved" at GC time.
            await site.start()
        except OSError as exc:
            # Non-fatal. The webhook endpoints are dead, but the guild caches
            # below are what the bot needs to be usable in Discord.
            log.error(f"Unable to bind web app to {host}:{port}: {exc}")
            await runner.cleanup()
            return

        self._web_runner = runner
        self._web_site = site

    # Autocomplete

    async def command_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        cmds = self.walk_app_commands()

        if not isinstance(interaction.user, discord.Member):
            return []

        if not current:
            return [app_commands.Choice(name=c.qualified_name, value=c.qualified_name) for c in itertools.islice(cmds, 25)]

        choices = []
        for c in cmds:
            if c.default_permissions and (interaction.user.guild_permissions & c.default_permissions).value == 0:
                continue
            elif current.lower() in c.qualified_name.lower():
                choices.append(app_commands.Choice(name=c.qualified_name, value=c.qualified_name))
            if len(choices) == 25:
                return choices
        return choices

    async def timezone_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        if not current:
            return [app_commands.Choice(name=tz, value=tz) for tz in pytz.common_timezones[:25]]

        return [app_commands.Choice(name=tz, value=tz) for tz in pytz.common_timezones if current.lower() in tz.lower()]

    # Settings
    #
    # The `/rsc` group itself lives on RSCSettingsMixIn so feature mixins can
    # nest sub groups under it without importing this module (which imports
    # every mixin). The commands still live here; CogMeta walks the full MRO.

    @RSCSettingsMixIn.rsc_settings.command(name="key", description="Configure the RSC API key.")
    @bot_owner_required()
    @app_commands.describe(key="RSC API key")
    async def _rsc_set_key(self, interaction: discord.Interaction, key: str):
        if not interaction.guild:
            return

        await self.store.settings.update(GuildSettings, interaction.guild.id, lambda s: s.replace(api_key=key))
        await interaction.response.send_message(
            embed=SuccessEmbed(
                description="RSC API key has been successfully configured.",
            ),
            ephemeral=True,
        )

    @RSCSettingsMixIn.rsc_settings.command(name="url", description="Configure the RSC API web address.")
    @bot_owner_required()
    @app_commands.describe(url="Base web address of the RSC API")
    async def _rsc_set_url(self, interaction: discord.Interaction, url: str):
        if not interaction.guild:
            return

        await self.store.settings.update(GuildSettings, interaction.guild.id, lambda s: s.replace(api_url=url))
        await interaction.response.send_message(
            embed=SuccessEmbed(
                description="RSC API url has been successfully configured.",
            ),
            ephemeral=True,
        )

    @RSCSettingsMixIn.rsc_settings.command(name="disconnect", description="Clear the RSC API key and web address for this server.")
    @bot_owner_required()
    async def _rsc_disconnect(self, interaction: discord.Interaction):
        if not interaction.guild:
            return

        await self.store.settings.update(GuildSettings, interaction.guild.id, lambda s: s.replace(api_key=None, api_url=None))
        await interaction.response.send_message(
            embed=SuccessEmbed(
                description=(
                    "RSC API key and web address have been cleared. "
                    "The bot will make no RSC API calls in this server until `/rsc setup` runs again."
                ),
            ),
            ephemeral=True,
        )

    @RSCSettingsMixIn.rsc_settings.command(name="modmailbot", description="Configure the ModMail bot players are directed to.")
    @bot_owner_required()
    @app_commands.describe(member="The ModMail bot's Discord account")
    async def _rsc_set_modmail_bot(self, interaction: discord.Interaction, member: discord.Member | discord.User):
        if not interaction.guild:
            return

        await self.store.settings.update(
            GuildSettings, interaction.guild.id, lambda s: s.replace(modmail_bot=member.id if member else None)
        )
        await interaction.response.send_message(
            embed=SuccessEmbed(
                description=f"ModMail bot has been set to {member.mention}",
            ),
            ephemeral=True,
        )

    @RSCSettingsMixIn.rsc_settings.command(name="settings", description="Display the current RSC API settings.")
    @bot_owner_required()
    async def _rsc_settings(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        settings = self.store.settings.get(GuildSettings, guild.id)
        key = "Configured" if settings.api_key else "Not Configured"
        url = settings.api_url or "Not Configured"
        tz = settings.time_zone.key

        modmail_id = await self._get_modmail_bot(guild)
        modmail_str = f"<@{modmail_id}>"
        if not settings.modmail_bot:
            modmail_str = f"{modmail_str} (default)"

        league_str = "Not Configured"
        if self.bot.api.has_api(guild.id) and self.bot.api.has_league(guild.id):
            league = await self.league(guild)
            if league:
                league_str = league.name
        elif settings.league:
            league_str = f"{settings.league} (API not configured)"

        settings_embed = discord.Embed(
            title="RSC API Settings",
            description="Current RSC configuration.",
            color=discord.Color.blue(),
        )
        settings_embed.add_field(name="API Key", value=key, inline=False)
        settings_embed.add_field(name="API URL", value=url, inline=False)
        settings_embed.add_field(name="League", value=league_str, inline=False)
        settings_embed.add_field(name="ModMail Bot", value=modmail_str, inline=False)
        settings_embed.add_field(name="Time Zone", value=tz, inline=False)
        await interaction.response.send_message(embed=settings_embed, ephemeral=True)

    @RSCSettingsMixIn.rsc_settings.command(name="league", description="Set the league this guild correlates to in the API")
    @bot_owner_required()
    async def _rsc_league(self, interaction: discord.Interaction):
        if not interaction.guild:
            return None

        leagues = await self.leagues(interaction.guild)
        log.debug(leagues)
        league_view = LeagueSelectView(interaction=interaction, leagues=leagues)
        await league_view.prompt()
        await league_view.wait()

        if league_view.result:
            await self.store.settings.update(GuildSettings, interaction.guild.id, lambda s: s.replace(league=league_view.result))
            league_name = next(x.name for x in leagues if x.id == league_view.result)
            await interaction.edit_original_response(
                embed=SuccessEmbed(description=f"Configured the server league to **{league_name}**"),
            )

    @RSCSettingsMixIn.rsc_settings.command(name="setup", description="Perform some basic first time setup for the server")
    @bot_owner_required()
    async def _rsc_setup(self, interaction: discord.Interaction):
        if not interaction.guild:
            return

        setup_modal = RSCSetupModal(timeout=MODAL_TIMEOUT)
        await interaction.response.send_modal(setup_modal)
        if await setup_modal.wait():
            return
        setup_modal.stop()

        if not (setup_modal.url and setup_modal.key):
            await interaction.response.send_message(
                embed=ErrorEmbed(description="You must provide a valid URL and API key."),
                ephemeral=True,
            )
            return

        # Validate URL
        if not validators.url(setup_modal.url.value):
            await interaction.followup.send(
                embed=ErrorEmbed(
                    description=(f'The URL provided is invalid: **{setup_modal.url.value}**\n\nDid you remember to include **"https://"**?')
                ),
                ephemeral=True,
            )
            return

        await self.store.settings.update(GuildSettings, interaction.guild.id, lambda s: s.replace(api_url=setup_modal.url.value))
        await self.store.settings.update(GuildSettings, interaction.guild.id, lambda s: s.replace(api_key=setup_modal.key.value))
        await interaction.followup.send(embed=SuccessEmbed(description="Successfully configured RSC API key and url"))

    @RSCSettingsMixIn.rsc_settings.command(name="timezone", description="Set the desired time zone for the guild")
    @app_commands.describe(timezone="Common time zone string (Ex: America/New_York)")
    @app_commands.autocomplete(timezone=timezone_autocomplete)
    @bot_owner_required()
    async def _rsc_timezone(self, interaction: discord.Interaction, timezone: str):
        if not interaction.guild:
            return

        if timezone not in pytz.common_timezones:
            await interaction.response.send_message(
                embed=ErrorEmbed(description=f"Invalid time zone provided: **{timezone}**"),
                ephemeral=True,
            )
            return

        await self.store.settings.update(GuildSettings, interaction.guild.id, lambda s: s.replace(time_zone=timezone))
        await interaction.response.send_message(
            embed=SuccessEmbed(description=f"Time zone set to **{timezone}**"),
            ephemeral=True,
        )

    @RSCSettingsMixIn.rsc_settings.command(
        name="loglevel",
        description="Modify the log level of the bot (Development Feature)",
    )
    @bot_owner_required()
    @app_commands.describe(level="Log level to set")
    async def _rsc_dev_loglevel(self, interaction: discord.Interaction, level: LogLevel):
        rsc_logger = logging.getLogger("rsc")
        old, new = rsc_logger.getEffectiveLevel(), logging.getLevelNamesMapping()[level]

        def record() -> None:
            text = f"Log level changed from {logging.getLevelName(old)} to {level} by user {interaction.user.id}."
            log.log(max(logging.INFO, min(old, new)), text)

        # Written while the more talkative of the two levels is in force, at a level it lets through, so the change is always on record.
        if old <= new:
            record()
        rsc_logger.setLevel(level)
        if old > new:
            record()
        await interaction.response.send_message(f"Logging level is now **{level}**", ephemeral=True)

    # Non-Group Commands

    @app_commands.command(name="whatami", description="What am I?")
    async def _whatami(self, interaction: discord.Interaction):
        embed = BlueEmbed(
            title="What Am I?",
            description=(
                "I am a discord bot created to operate Rocket Soccar Confederation (RSC) discord servers.\n\n"
                "I was designed and written by <@!138778232802508801>."
            ),
        )
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="help", description="Display help for RSC Bot or a specific command.")
    @app_commands.describe(command="Display help for a specific command.")
    @app_commands.autocomplete(command=command_autocomplete)
    @app_commands.guild_only
    async def _help_cmd(self, interaction: discord.Interaction, command: str | None):
        guild = interaction.guild
        if not (guild and isinstance(interaction.user, discord.Member)):
            return

        cmds = self.get_app_commands()
        if not command:
            embeds = []
            groups: list[discord.app_commands.Group] = []
            cmd_list: list[discord.app_commands.Command] = []
            for cmd in cmds:
                if cmd.default_permissions and (interaction.user.guild_permissions & cmd.default_permissions).value == 0:
                    log.debug(f"Insufficient Perms for help: {cmd.name}", guild=guild)
                    continue

                # Custom role permission validation
                if cmd.name.lower() == "ballchasing":
                    stats_role = await self._get_bc_manager_role(guild)
                    if (stats_role and stats_role in interaction.user.roles) or interaction.user.guild_permissions.manage_guild:
                        if isinstance(cmd, discord.app_commands.Group):
                            groups.append(cmd)
                        else:
                            cmd_list.append(cmd)
                    continue

                if isinstance(cmd, discord.app_commands.Group):
                    groups.append(cmd)
                else:
                    cmd_list.append(cmd)

            groups.sort(key=lambda x: x.name)
            cmd_list.sort(key=lambda x: x.name)

            # Build Group Embeds
            group_desc = "List of group commands available to you.\n\n"
            gembed = BlueEmbed(title="RSC Command Groups")
            for g in groups:
                group_desc += f"**/{g.name}** - {g.description}\n"
            gembed.description = group_desc
            embeds.append(gembed)

            # Build Non-Group Command Embeds
            cmd_desc = "List of individual commands available to you.\n\n"
            cmdembed = BlueEmbed(title="RSC Non-Group Commands")
            for c in cmd_list:
                cmd_desc += f"**/{c.name}** - {c.description}\n"
            cmdembed.description = cmd_desc

            if guild.icon:
                gembed.set_thumbnail(url=guild.icon.url)
                cmdembed.set_thumbnail(url=guild.icon.url)
            embeds.append(cmdembed)

            await interaction.response.send_message(embeds=embeds, ephemeral=True)
        else:
            cmd = None
            for c in self.walk_app_commands():
                if c.qualified_name == command:
                    log.debug(f"Qualified Name: {c.qualified_name}", guild=guild)
                    cmd = c

            if not cmd:
                await interaction.response.send_message(f"**{command}** is not a valid command name.", ephemeral=True)
                return

            desc = ""
            embed = BlueEmbed()
            if isinstance(cmd, discord.app_commands.Group):
                embed.title = f"{cmd.qualified_name.title()} Command Group Help"
                for c in cmd.walk_commands():
                    desc += f"**/{c.qualified_name}** - {c.description}\n"
            else:
                embed.title = f"{cmd.qualified_name.title()} Command Help"
                desc = f"**Command:** /{cmd.qualified_name}\n**Description:** {cmd.description}\n"
                if cmd.parameters:
                    desc += "\n__**Parameters**__\n\n"
                    for p in cmd.parameters:
                        desc += f"**{p.name}** - {p.description}\n"
            embed.description = desc

            if guild.icon:
                embed.set_thumbnail(url=guild.icon.url)

            await interaction.response.send_message(embed=embed)

    # Functions

    async def timezone(self, guild: discord.Guild) -> ZoneInfo:
        """Returns server timezone as ZoneInfo object for use in datetime objects"""
        return self.store.settings.get(GuildSettings, guild.id).time_zone

    async def _get_modmail_bot(self, guild: discord.Guild) -> int:
        """ModMail bot discord ID. Falls back to `DEFAULT_MODMAIL_BOT_ID` if unconfigured."""
        return self.store.settings.get(GuildSettings, guild.id).modmail_bot or DEFAULT_MODMAIL_BOT_ID
