"""The bot itself. `RSCBot` owns the database store and the API service, and loads the commands."""

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Protocol, runtime_checkable

import discord
from discord.ext import commands

from rsc import bootguard
from rsc.api import ApiService
from rsc.config import BotSettings
from rsc.const import RSC_COG_NAME
from rsc.db import DatabaseConfig, Store
from rsc.logsetup import LogFiles
from rsc.tree import SYNCED_COMMANDS, RSCTree, command_list_hash
from rsc.update import SyncRecord, Updater, scrub

log = logging.getLogger("rsc.bot")

# The owner's maintenance commands. Loaded first and kept apart from the feature cog,
# so they still answer when the cog fails to load.
DEV_EXTENSION = "rsc.dev"
COG_EXTENSION = "rsc.cog"
# How long a startup sync may wait on Discord before the log says so.
SYNC_SLOW_AFTER = 10.0
# Holds the hash of the command list Discord was last sent, in the state directory.
SYNCED_HASH_FILE = "synced_commands.sha256"
# Discord accepts one replacement of the command list a minute. A second one inside that minute is
# not refused. discord.py holds it back until the minute is up, and logs that only at DEBUG.
SYNC_INTERVAL = timedelta(seconds=60)


@dataclass(frozen=True, slots=True)
class SyncResult:
    """What a sync did to Discord's command list. Names are top-level commands, sorted."""

    registered: tuple[str, ...]
    added: tuple[str, ...]
    removed: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class GuildRefresh:
    """What filling the caches did for one server. Whatever is named in `failures` keeps the value it had."""

    guild: discord.Guild
    # Each league cache that loaded, and how many entries it was given.
    counts: Mapping[str, int]
    # Each step that failed, and the error that stopped it.
    failures: Mapping[str, BaseException]
    # What the server has not set, when that is why no league cache was read.
    unset: str | None = None


@dataclass(frozen=True, slots=True)
class CacheRefresh:
    """What filling the caches did: the parts every server shares, then each server."""

    failures: Mapping[str, BaseException]
    guilds: tuple[GuildRefresh, ...]


@runtime_checkable
class CacheOwner(Protocol):
    """What holds the caches, which is the RSC cog. The bot finds it by name, so `rsc.dev` never imports it."""

    async def refresh_caches(self) -> CacheRefresh: ...


class SyncRefusedError(Exception):
    """A sync would have removed commands from Discord, so nothing was sent. The message says why."""


def bot_intents() -> discord.Intents:
    """The default intents plus the three privileged ones.

    `/userinfo` and `/serverinfo` read presences and voice states, and the member cache needs
    `members`. Each privileged intent also has to be switched on in the developer portal.
    """
    intents = discord.Intents.default()
    intents.members = True
    intents.message_content = True
    intents.presences = True
    return intents


class RSCBot(commands.AutoShardedBot):
    def __init__(
        self,
        settings: BotSettings,
        *,
        log_files: LogFiles | None = None,
        sync_on_start: bool = False,
        updater: Updater | None = None,
    ) -> None:
        # The bot has no voice features. discord.py reads these two switches in Client.__init__ and
        # otherwise warns on every start that PyNaCl and davey are missing.
        discord.VoiceClient.warn_nacl = False
        discord.VoiceClient.warn_dave = False
        super().__init__(
            # Never consulted, because on_message() below does not parse commands. It is a required argument.
            command_prefix=commands.when_mentioned,
            help_command=None,
            intents=bot_intents(),
            # A send that passes its own AllowedMentions is merged with this, so one that
            # only says `users=True` still cannot ping @everyone or a role.
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False),
            owner_ids=settings.owner_ids,
            tree_cls=RSCTree,
        )
        self.settings = settings
        # None when the process runs without log files, as tests and the preflight do.
        self.log_files = log_files
        # None when the process may not change the code it runs from, as in tests and the preflight.
        # Only `python -m rsc` passes one, for the checkout it started from.
        self.updater = updater
        self.store = Store.create(DatabaseConfig(settings.database_url.get_secret_value()))
        self.api = ApiService(self.store.settings)
        self._sync_on_start = sync_on_start
        # The sync a `--sync` start runs in the background. None on a normal start.
        self.startup_sync: asyncio.Task[None] | None = None
        self._closing: asyncio.Task[None] | None = None
        self._last_sync: datetime | None = None

    async def setup_hook(self) -> None:
        await self.store.start()
        try:
            await self.load_commands()
        except commands.ExtensionError as exc:
            if DEV_EXTENSION not in self.extensions:
                raise
            if await self._roll_back_update(exc):
                log.exception("The RSC cog failed to load on the updated code. The update was rolled back and the bot is stopping.")
                raise
            # Red also stayed up without the cog. The owner can then fix it from Discord.
            log.exception("The RSC cog failed to load. The bot is running with only the /dev commands.")
        if self._sync_on_start:
            # Not awaited. Discord can take most of a minute to answer, and the bot connects meanwhile.
            self.startup_sync = asyncio.create_task(self._sync_at_startup(), name="rsc-startup-sync")

    async def _roll_back_update(self, error: commands.ExtensionError) -> bool:
        """Undo the update this start belongs to, if there is one. The cog loaded before it, so waiting for more starts is pointless."""
        if self.updater is None:
            return False
        reason = scrub(f"The RSC cog failed to load. {error}", self.updater.secrets)
        return await asyncio.to_thread(
            bootguard.roll_back_failed_start, self.updater.state_dir, self.updater.repo, reason, self.updater.find_tools
        )

    async def _sync_at_startup(self) -> None:
        log.info("Syncing the commands with Discord in the background.")
        slow = asyncio.get_running_loop().call_later(
            SYNC_SLOW_AFTER,
            log.warning,
            f"Discord has not answered the command sync after {SYNC_SLOW_AFTER:g} s. It is slow or is rate limiting the request. "
            "The bot is otherwise running, and the sync is still waiting.",
        )
        try:
            await self.sync_commands()
        except SyncRefusedError as exc:
            log.error(f"Not synced. {exc}")
        except Exception as exc:
            log.error(f"The command sync failed. {type(exc).__name__}: {exc}")
        finally:
            slow.cancel()

    async def load_commands(self) -> None:
        """Load the dev commands, then the RSC cog. Raises `commands.ExtensionError` if either fails."""
        await self.load_extension(DEV_EXTENSION)
        await self.load_extension(COG_EXTENSION)

    async def sync_commands(self) -> SyncResult:
        """Register the tree's commands with Discord. Returns what Discord lists now and what changed.

        A sync replaces Discord's whole list. With the RSC cog not loaded the tree holds only
        `/dev`, and sending that would delete every other command for every member, so it is refused.
        """
        missing = SYNCED_COMMANDS - {command.name for command in self.tree.get_commands()}
        if missing:
            raise SyncRefusedError(
                f"{len(missing)} commands are not loaded, and a sync now would remove them from Discord. "
                "Fix the RSC cog and restart the bot first."
            )
        # Discord answers a sync with the new list only, so the old one is read first.
        before = {command.name for command in await self.tree.fetch_commands()}
        after = {command.name for command in await self.tree.sync()}
        self._last_sync = datetime.now(UTC)
        result = SyncResult(
            registered=tuple(sorted(after)),
            added=tuple(sorted(after - before)),
            removed=tuple(sorted(before - after)),
        )
        log.info(
            f"Synced {len(result.registered)} commands with Discord. "
            f"Added: {', '.join(result.added) or 'none'}. Removed: {', '.join(result.removed) or 'none'}."
        )
        try:
            bootguard.write_private(self.settings.state_directory / SYNCED_HASH_FILE, command_list_hash(self.tree))
        except OSError as exc:
            log.warning(f"The sync could not be recorded in {self.settings.state_directory} ({exc.strerror}).")
        return result

    async def refresh_caches(self) -> CacheRefresh | None:
        """Read every cache the RSC cog holds again. None when the cog is not loaded, so there is nothing to read."""
        cog = self.get_cog(RSC_COG_NAME)
        return await cog.refresh_caches() if isinstance(cog, CacheOwner) else None

    def sync_held_until(self) -> datetime | None:
        """When Discord will take the next sync, if this process synced less than a minute ago. None when it will go at once."""
        if self._last_sync is None:
            return None
        ready = self._last_sync + SYNC_INTERVAL
        return ready if ready > datetime.now(UTC) else None

    def sync_record(self) -> SyncRecord:
        """Whether the commands loaded now are the ones Discord was last sent."""
        try:
            synced = (self.settings.state_directory / SYNCED_HASH_FILE).read_text(encoding="utf-8").strip()
        except OSError:
            return SyncRecord.UNKNOWN
        return SyncRecord.CURRENT if synced == command_list_hash(self.tree) else SyncRecord.STALE

    async def is_owner(self, user: discord.abc.User | discord.User | discord.Member, /) -> bool:
        """Whether `user` is in `OWNER_IDS`. Discord is never asked, so a member of the application's team is not an owner."""
        return user.id in self.settings.owner_ids

    async def on_message(self, message: discord.Message, /) -> None:
        """Do nothing with a message. The bot has no prefix commands, so none is ever parsed as one.

        Cog listeners still receive every message. This only replaces the default handler, which
        would treat a mention followed by text as a command and log an error when none matched.
        """

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc_value: BaseException | None, traceback: TracebackType | None
    ) -> None:
        # discord.py waits here only for its own part of a close that someone else started, which ends
        # before the API clients and the pool are closed. Wait for all of it.
        await self.close()

    async def close(self) -> None:
        """Close the bot once, however many callers ask, and return to each only when it is closed.

        `/dev update` closes the bot from the command's task. The gateway connection ends part way
        through that, and the entry point then leaves `async with bot`. It must wait there for the
        whole close and not exit under it, or the command's task is cancelled while the pool is closing.
        """
        if self._closing is None:
            self._closing = asyncio.create_task(self._close())
        # Shielded, so a caller that is cancelled does not cancel the close for the others.
        await asyncio.shield(self._closing)

    async def _close(self) -> None:
        if self.startup_sync is not None:
            self.startup_sync.cancel()
            await asyncio.wait({self.startup_sync})
        # Unloads the extensions first, so cog_unload() still has the store and the API.
        await super().close()
        await self.api.close()
        await self.store.close()
