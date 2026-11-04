"""Glue between the Discord cog and the agent.

Keeps identity resolution, spend gating and context construction out of the cog
so `llm.py` stays a thin Discord surface.
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

import discord
from openai import AsyncOpenAI

from rsc.db.state.llm_usage import GUILD_BUCKET
from rsc.llm.agent.budget import CooldownTracker, usage_day
from rsc.llm.agent.cache import ToolCache
from rsc.llm.agent.context import AgentContext, UserIdentity
from rsc.llm.agent.format import humanize_status
from rsc.llm.rulebook import load_rulebooks
from rsc.logs import GuildLogAdapter
from rsc.utils.utils import rsc_name_from_member

if TYPE_CHECKING:
    from rsc.abc import RSCMixIn

logger = logging.getLogger("red.rsc.llm.agent.service")
log = GuildLogAdapter(logger)


@dataclass(frozen=True, slots=True)
class BudgetVerdict:
    """Whether a question may proceed, and why not if it may not."""

    allowed: bool
    reason: str = ""
    retry_after: float = 0.0

    @property
    def rate_limited(self) -> bool:
        return self.retry_after > 0


class BudgetError(PermissionError):
    """A question the spend controls turned away.

    Subclasses `PermissionError` so it still reads as "not allowed" at the call
    site, but carries the verdict so a surface can tell the asker *why* and for
    how long. A bare reaction leaves the asker unable to tell a rate limit from
    a bot that is simply broken.
    """

    def __init__(self, verdict: BudgetVerdict) -> None:
        super().__init__(verdict.reason)
        self.reason = verdict.reason
        self.retry_after = verdict.retry_after


def is_budget_exempt(member: discord.Member | discord.User) -> bool:
    """Whether a member is exempt from every spend control.

    Manage Server is the permission that configures these limits in the first
    place, so holding it means the cooldown and both daily caps do not apply.
    """
    if not isinstance(member, discord.Member):
        return False
    return member.guild_permissions.manage_guild


async def resolve_agent_identity(
    cog: "RSCMixIn",
    guild: discord.Guild,
    member: discord.Member | discord.User,
) -> UserIdentity:
    """Map a Discord user onto their league identity.

    Never raises: an unidentified asker still gets an answer, just without
    "my team" style personalisation.
    """
    # The nickname carries a franchise prefix and accolade emoji that are not
    # part of the asker's RSC name, and the model repeats this back at them.
    name = rsc_name_from_member(member) or str(member)
    identity = UserIdentity(name=name, discord_id=member.id)
    if not isinstance(member, discord.Member):
        return identity

    try:
        players = await cog.players(guild, discord_id=member.id, limit=1)
    except Exception as exc:
        log.warning(f"Could not resolve identity for {member.id}: {exc}", guild=guild)
        return identity

    if not players:
        return identity

    player = players[0]
    team = player.team
    identity.name = player.player.name if player.player and player.player.name else name
    identity.team = team.name if team else None
    identity.franchise = team.franchise.name if team and team.franchise else None
    identity.tier = player.tier.name if player.tier else None
    # `str()` on the generated client's enum yields "LeaguePlayerStatusEnum.FA",
    # which the model then repeats back at the asker verbatim.
    identity.status = humanize_status(player.status) if player.status else None
    return identity


async def build_agent_context(
    cog: "RSCMixIn",
    guild: discord.Guild,
    member: discord.Member | discord.User,
    *,
    api_key: str,
    org: str | None,
    surface: str,
    cache: ToolCache,
    now: datetime,
) -> AgentContext:
    """Assemble everything one question needs."""
    # Cheap after the first call; guarded so a cold start still works if the
    # startup warm-up did not run.
    await load_rulebooks()

    identity = await resolve_agent_identity(cog, guild, member)
    ctx = AgentContext(
        cog=cog,
        guild=guild,
        client=AsyncOpenAI(api_key=api_key, organization=org),
        now=now,
        identity=identity,
        surface=surface,
        cache=cache,
    )
    # Resolved once here so tools do not each re-fetch it, and so the season
    # id / number distinction is settled in one place.
    try:
        await ctx.resolve_season()
    except Exception as exc:
        log.warning(f"Could not resolve current season: {exc}", guild=guild)
    return ctx


async def check_budget(
    cog: "RSCMixIn",
    guild: discord.Guild,
    member: discord.Member | discord.User,
    *,
    cooldown: CooldownTracker,
    user_cap: int,
    guild_cap: int,
    now: datetime,
) -> BudgetVerdict:
    """Apply the cooldown and daily caps.

    Members with Manage Server bypass every control. Otherwise elevated members
    bypass the per-user cap but not the guild cap -- staff should not be
    throttled mid-investigation, but nor should they be able to exhaust the
    budget on their own.
    """
    if is_budget_exempt(member):
        return BudgetVerdict(allowed=True)

    retry_after = cooldown.retry_after(guild.id, member.id)
    if retry_after > 0:
        return BudgetVerdict(allowed=False, reason="cooldown", retry_after=retry_after)

    day = usage_day(now)
    guild_used = (await cog.store.llm_usage.today(guild.id, GUILD_BUCKET, day)).count
    if guild_cap and guild_used >= guild_cap:
        return BudgetVerdict(allowed=False, reason="guild_cap")

    privileged = False
    if isinstance(member, discord.Member):
        try:
            privileged = bool(await cog.elevated_positions(guild, member.id))
        except Exception as exc:
            log.warning(f"Could not check elevated roles for {member.id}: {exc}", guild=guild)

    if not privileged and user_cap:
        used = (await cog.store.llm_usage.today(guild.id, member.id, day)).count
        if used >= user_cap:
            return BudgetVerdict(allowed=False, reason="user_cap")

    return BudgetVerdict(allowed=True)


async def record_usage(
    cog: "RSCMixIn",
    guild: discord.Guild,
    user_id: int,
    *,
    tokens: int,
    now: datetime,
) -> None:
    """Increment the per-user and guild-wide counters for today, in one statement."""
    await cog.store.llm_usage.record(guild.id, user_id, usage_day(now), tokens=tokens)


async def usage_today(cog: "RSCMixIn", guild: discord.Guild, user_id: int, now: datetime) -> tuple[int, int]:
    """Questions asked and tokens spent today, for `/llm usage`. `GUILD_BUCKET` is the server total."""
    usage = await cog.store.llm_usage.today(guild.id, user_id, usage_day(now))
    return (usage.count, usage.tokens)
