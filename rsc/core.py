import asyncio
import itertools
import logging
import os
from pathlib import Path
from zoneinfo import ZoneInfo

import aiofiles
from aiohttp import web
from aiohttp_retry import ExponentialRetry
import discord
import pytz
import validators
from pydantic import ValidationError
from redbot.core import Config, app_commands, commands
from redbot.core.bot import Red
from rscapi import ApiClient, Configuration

from rsc.abc import CompositeMetaClass
from rsc.exceptions import ApiError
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
from rsc.db import BallchasingSettings, DatabaseConfig, GuildSettings, Store
from rsc.const import API_RETRIES, API_RETRY_EXCEPTIONS, DEFAULT_MODMAIL_BOT_ID, LIVE_EMOJI_NAME, MODAL_TIMEOUT
from rsc.embeds import BlueEmbed, ErrorEmbed, SuccessEmbed
from rsc.enums import LogLevel
from rsc.events import EventMixIn
from rsc.extras import ExtrasMixIn
from rsc.franchises import FranchiseMixIn
from rsc.freeagents import FreeAgentMixIn
from rsc.leagues import LeagueMixIn
from rsc.llm import LLMMixIn
from rsc.llm.rulebook import load_rulebooks
from rsc.lobbies.runner import LobbyRunner
from rsc.logs import GuildLogAdapter
from rsc.matches import MatchMixIn
from rsc.matches.views import MatchRefreshButton
from rsc.members import MemberMixIn
from rsc.members.views import PlayerInfoButton, PlayerTrackersButton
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

logger = logging.getLogger("red.rsc.core")
log = GuildLogAdapter(logger)

LIVE_EMOJI_PATH = Path(__file__).parent / "resources" / "emoji" / "live.gif"

HIDDEN_COMMANDS = ["feet"]

defaults_guild = {
    "ApiKey": None,
    "ApiUrl": None,
    "League": None,
    "ModmailBot": None,
    "TimeZone": "UTC",
}


# Persistent buttons, answered by custom_id template after a restart. Registered on the bot, not the cog.
DYNAMIC_ITEMS = (
    IntentDMButton,
    ActivityCheckDMButton,
    PermFAPollButton,
    PlayerInfoButton,
    PlayerTrackersButton,
    ReplayLocationButton,
    MatchRefreshButton,
)


def _database_config() -> DatabaseConfig:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not set. The RSC cog keeps its settings in PostgreSQL, so Red needs it in its environment.")
    return DatabaseConfig(url)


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
    def __init__(self, bot: Red):
        self.bot = bot
        self.store = Store.create(_database_config())
        self.config = Config.get_conf(self, identifier=6349109713, force_registration=True)

        self.config.register_guild(**defaults_guild)

        # Define state of API connection
        self._api_conf: dict[int, Configuration] = {}
        # Long lived API clients, keyed by guild. See api_client().
        self._api_clients: dict[int, ApiClient] = {}
        # Cache the league associated with each guild
        self._league: dict[int, int] = {}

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
        """Perform initial bot setup on Cog reload"""
        log.debug("In cog_load()")
        # Before setup() and before Red adds the cog's listeners, so no settings read finds an empty cache.
        await self.store.start()
        self.store.settings.subscribe(GuildSettings, self._guild_settings_changed)
        self.store.settings.subscribe(BallchasingSettings, self._ballchasing_settings_changed)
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
        # One-shot close timers. Re-armed from Config by the next setup().
        self.cancel_permfa_poll_timers()
        # Registered on the bot, not the cog, so they outlive a reload. The next
        # setup() replaces them only if the template is unchanged. Remove them so an
        # edited template cannot leave the old class answering old buttons.
        self.bot.remove_dynamic_items(*DYNAMIC_ITEMS)
        # Discard rather than drain. Draining sends one DM per `rate` seconds, so a
        # large queued batch would block the reload for many minutes.
        await self._dm_helper.stop(drain=False)
        # The root logger outlives the cog, so a reload would otherwise stack a
        # second recorder beside the old one.
        logging.getLogger().removeHandler(self._exception_recorder)
        await self.close_ballchasing_sessions()
        await self.close_api_clients()
        if self._web_runner is not None:
            await self._web_runner.cleanup()
            self._web_runner = None
            self._web_site = None
        await self.store.close()

    async def setup(self):
        """Prepare the bot API and caches. Requires API configuration"""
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

            await self.prepare_application_emojis()

            # Per guild setup.
            #
            # Guilds share no state, so prepare them concurrently instead of
            # paying the sum of their round trips. return_exceptions keeps one
            # guild's failure from aborting the others -- previously an error
            # type outside the except* handlers below unwound the whole loop and
            # every remaining guild was silently left with empty caches.
            # Parse the rulebooks once, off the event loop, so the first rules
            # question does not wait on it. Failure is not fatal: the agent
            # rebuilds lazily, it just pays the cost on that first question.
            try:
                await load_rulebooks()
            except OSError as exc:
                log.error(f"Could not load rulebooks: {exc}", exc_info=exc)

            guilds = list(self.bot.guilds)
            results = await asyncio.gather(
                *(self._setup_guild(guild) for guild in guilds),
                return_exceptions=True,
            )
            for guild, result in zip(guilds, results, strict=True):
                if isinstance(result, BaseException):
                    log.error(
                        f"Unhandled error preparing guild: {result!r}",
                        exc_info=result,
                        guild=guild,
                    )
            log.info("Finished preparing caches.")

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

    async def _setup_guild(self, guild: discord.Guild):
        """Prepare the API configuration and caches for a single guild."""
        log.debug("Preparing RSC API configuration", guild=guild)
        await self.prepare_api(guild)

        has_api = bool(self._api_conf.get(guild.id))
        if has_api:
            await self.prepare_league(guild)
        else:
            log.debug("Guild has no API configuration. Skipping API caches.", guild=guild)

        # tiers/franchises/teams/setup_persistent_activity_check index _league
        # directly rather than using .get(), so a guild with no league must not
        # reach them.
        has_league = has_api and bool(self._league.get(guild.id))
        if has_api and not has_league:
            log.warning("Guild has no league configured. Skipping league caches.", guild=guild)

        log.debug("Preparing caches", guild=guild)
        try:
            async with asyncio.TaskGroup() as tg:
                # Reads Config only, so it runs for every guild regardless of
                # API configuration. This used to live in the FA loop's
                # before_loop hook, which looped over all guilds unconditionally.
                tg.create_task(self._populate_free_agent_cache(guild))
                # Also Config only. Closes polls that expired while we were down.
                tg.create_task(self.setup_permfa_poll_timers(guild))
                if has_api:
                    tg.create_task(self.prepare_ballchasing(guild))
                if has_league:
                    tg.create_task(self.tiers(guild))
                    tg.create_task(self.franchises(guild))
                    tg.create_task(self.teams(guild))
                    tg.create_task(self.prepare_season_cache(guild))
                    tg.create_task(self.setup_persistent_activity_check(guild))
        except* ApiError as eg:
            for err in eg.exceptions:
                log.exception(f"Setup Error: {err}", exc_info=err, guild=guild)
        except* ValidationError as eg:
            for verr in eg.exceptions:
                log.exception(f"*ValidationError: {verr!r}", exc_info=verr, guild=guild)
        except* Exception as eg:
            for exc in eg.exceptions:
                log.exception(f"Setup Error: {exc!r}", exc_info=exc, guild=guild)

    async def _guild_settings_changed(self, guild_id: int, settings: GuildSettings):
        """Rebuild the API configuration and the league cache, whether a command or a script changed them."""
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return
        if settings.api_url and settings.api_key:
            await self.prepare_api(guild)
        if settings.league:
            self._league[guild_id] = settings.league

    async def prepare_league(self, guild: discord.Guild):
        league = await self._get_league(guild)
        if league:
            self._league[guild.id] = league
        else:
            log.warning("RSC API league has not been configured!", guild=guild)

    async def prepare_api(self, guild: discord.Guild):
        url = await self._get_api_url(guild)
        key = await self._get_api_key(guild)
        if url and key:
            # setup() re-runs on every on_ready(). Invalidating unconditionally
            # closes the session under in-flight requests, and a caller already
            # holding the popped client would lazily open a session that
            # close_api_clients() can no longer reach.
            current = self._api_conf.get(guild.id)
            if current is not None and current.host == url and current.api_key.get("Api-Key") == key:
                log.debug("RSC API already configured", guild=guild)
                return

            # The cached client is bound to the old Configuration. Both
            # _set_api_key() and _set_api_url() funnel through here, so this is
            # the only invalidation point required.
            stale = self._api_clients.pop(guild.id, None)
            if stale is not None:
                try:
                    await stale.close()
                except Exception as exc:
                    log.warning(f"Error closing stale API client: {exc}", guild=guild)

            self._api_conf[guild.id] = Configuration(
                host=url,
                api_key={"Api-Key": key},
                api_key_prefix={"Api-Key": "Api-Key"},
                # Built explicitly rather than passing a bare int. rscapi's int
                # path leaves `exceptions` empty, which retries 5xx responses
                # but re-raises the stale-socket errors that connection reuse
                # makes possible. retry_all_server_errors stays on by default.
                #
                # ALLOW_RETRY_METHODS excludes POST, so no transaction is ever
                # replayed regardless of what is listed here.
                retries=ExponentialRetry(
                    attempts=API_RETRIES,
                    exceptions=set(API_RETRY_EXCEPTIONS),
                ),
            )
        else:
            log.warning("RSC API key or url has not been configured!", guild=guild)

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

        # Dev League
        self._web_app.router.add_post("/devleague_match", self._devleague_runner.start_game)
        self._web_app.router.add_post("/devleague_event", self._devleague_runner.handle_event)

        self._web_app.router.add_post("/league_player_update", self.league_player_update_handler)

        # Runner and Site
        runner = web.AppRunner(self._web_app)
        await runner.setup()
        site = web.TCPSite(runner, "localhost", 8008)

        try:
            # Awaited rather than fired into a task. A bind failure used to
            # surface only as "Task exception was never retrieved" at GC time.
            await site.start()
        except OSError as exc:
            # Non-fatal. The webhook endpoints are dead, but the guild caches
            # below are what the bot needs to be usable in Discord.
            log.error(f"Unable to bind web app to localhost:8008: {exc}")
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
            return [
                app_commands.Choice(name=c.qualified_name, value=c.qualified_name)
                for c in itertools.islice(cmds, 25)
                if c not in HIDDEN_COMMANDS
            ]

        choices = []
        for c in cmds:
            if c.default_permissions and (interaction.user.guild_permissions & c.default_permissions).value == 0:
                continue
            elif current.lower() in c.qualified_name.lower() and c.name not in HIDDEN_COMMANDS:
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
    async def _rsc_set_key(self, interaction: discord.Interaction, key: str):
        if not interaction.guild:
            return

        await self._set_api_key(interaction.guild, key)
        await interaction.response.send_message(
            embed=SuccessEmbed(
                description="RSC API key has been successfully configured.",
            ),
            ephemeral=True,
        )

    @RSCSettingsMixIn.rsc_settings.command(name="url", description="Configure the RSC API web address.")
    @bot_owner_required()
    async def _rsc_set_url(self, interaction: discord.Interaction, url: str):
        if not interaction.guild:
            return

        await self._set_api_url(interaction.guild, url)
        await interaction.response.send_message(
            embed=SuccessEmbed(
                description="RSC API url has been successfully configured.",
            ),
            ephemeral=True,
        )

    @RSCSettingsMixIn.rsc_settings.command(name="modmailbot", description="Configure the ModMail bot players are directed to.")
    @bot_owner_required()
    async def _rsc_set_modmail_bot(self, interaction: discord.Interaction, member: discord.Member | discord.User):
        if not interaction.guild:
            return

        await self._set_modmail_bot(interaction.guild, member)
        await interaction.response.send_message(
            embed=SuccessEmbed(
                description=f"ModMail bot has been set to {member.mention}",
            ),
            ephemeral=True,
        )

    @RSCSettingsMixIn.rsc_settings.command(name="settings", description="Display the current RSC API settings.")
    async def _rsc_settings(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return

        key = "Configured" if await self._get_api_key(guild) else "Not Configured"
        url = await self._get_api_url(guild) or "Not Configured"
        tz = await self._get_timezone(guild)

        modmail_id = await self._get_modmail_bot(guild)
        modmail_str = f"<@{modmail_id}>"
        if not await self.config.guild(guild).ModmailBot():
            modmail_str = f"{modmail_str} (default)"

        # Find league name if it is configured/exists
        league = None
        if self._league[guild.id]:
            league = await self.league(guild)

        league_str = "Not Configured"
        if league:
            league_str = league.name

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
            await self._set_league(interaction.guild, league_view.result)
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

        await self._set_api_url(interaction.guild, setup_modal.url.value)
        await self._set_api_key(interaction.guild, setup_modal.key.value)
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

        await self._set_timezone(interaction.guild, timezone)
        await interaction.response.send_message(
            embed=SuccessEmbed(description=f"Time zone set to **{timezone}**"),
            ephemeral=True,
        )

    @RSCSettingsMixIn.rsc_settings.command(
        name="loglevel",
        description="Modify the log level of the bot (Development Feature)",
    )
    @bot_owner_required()
    async def _rsc_dev_loglevel(self, interaction: discord.Interaction, level: LogLevel):
        logging.getLogger("red.rsc").setLevel(level)
        logging.getLogger("ballchasing").setLevel(level)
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

    @app_commands.command(name="help", description="Display a help for RSC Bot or a specific command.")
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

                # super secret tech
                if cmd.name.lower() == "feet":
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
                if c.name == "feet":
                    continue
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
        return ZoneInfo(await self._get_timezone(guild))

    # Config

    async def _set_api_key(self, guild: discord.Guild, key: str):
        await self.config.guild(guild).ApiKey.set(key)
        if await self._get_api_url(guild):
            await self.prepare_api(guild)

    async def _get_api_key(self, guild: discord.Guild) -> str | None:
        return await self.config.guild(guild).ApiKey()

    async def _set_api_url(self, guild: discord.Guild, url: str):
        await self.config.guild(guild).ApiUrl.set(url)
        if await self._get_api_key(guild):
            await self.prepare_api(guild)

    async def _get_api_url(self, guild: discord.Guild) -> str | None:
        return await self.config.guild(guild).ApiUrl()

    async def _set_league(self, guild: discord.Guild, league: int):
        await self.config.guild(guild).League.set(league)
        self._league[guild.id] = league

    async def _get_league(self, guild: discord.Guild) -> int | None:
        return await self.config.guild(guild).League()

    async def _set_timezone(self, guild: discord.Guild, tz: str):
        await self.config.guild(guild).TimeZone.set(tz)

    async def _get_timezone(self, guild: discord.Guild) -> str:
        """Default: UTC"""
        return await self.config.guild(guild).TimeZone()

    async def _set_modmail_bot(self, guild: discord.Guild, member: discord.Member | discord.User | None):
        await self.config.guild(guild).ModmailBot.set(member.id if member else None)

    async def _get_modmail_bot(self, guild: discord.Guild) -> int:
        """ModMail bot discord ID. Falls back to `DEFAULT_MODMAIL_BOT_ID` if unconfigured."""
        return await self.config.guild(guild).ModmailBot() or DEFAULT_MODMAIL_BOT_ID
