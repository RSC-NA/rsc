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
    """Apply the cooldown and daily caps, and reserve the question when it may proceed.

    Members with Manage Server bypass every control. Otherwise elevated members
    bypass the per-user cap but not the guild cap -- staff should not be
    throttled mid-investigation, but nor should they be able to exhaust the
    budget on their own.

    The reservation counts the question against both caps before the agent runs,
    so questions asked together cannot all pass a cap that has one slot left. It
    is the last step, so a refused question reserves nothing. The caller gives it
    back with `release_usage` when the agent fails.
    """
    day = usage_day(now)
    if is_budget_exempt(member):
        await cog.store.llm_usage.reserve(guild.id, member.id, day, guild_cap=None, user_cap=None)
        return BudgetVerdict(allowed=True)

    retry_after = cooldown.retry_after(guild.id, member.id)
    if retry_after > 0:
        return BudgetVerdict(allowed=False, reason="cooldown", retry_after=retry_after)

    privileged = False
    if isinstance(member, discord.Member):
        try:
            privileged = bool(await cog.elevated_positions(guild, member.id))
        except Exception as exc:
            log.warning(f"Could not check elevated roles for {member.id}: {exc}", guild=guild)

    refused = await cog.store.llm_usage.reserve(guild.id, member.id, day, guild_cap=guild_cap, user_cap=None if privileged else user_cap)
    if refused:
        return BudgetVerdict(allowed=False, reason=refused.value)
    return BudgetVerdict(allowed=True)


async def release_usage(cog: "RSCMixIn", guild: discord.Guild, user_id: int, *, now: datetime) -> None:
    """Give back the question `check_budget` reserved, for an answer that never arrived."""
    await cog.store.llm_usage.release(guild.id, user_id, usage_day(now))


async def record_tokens(cog: "RSCMixIn", guild: discord.Guild, user_id: int, *, tokens: int, now: datetime) -> None:
    """Add an answer's tokens to the per-user and guild-wide rows of its reserved question."""
    await cog.store.llm_usage.add_tokens(guild.id, user_id, usage_day(now), tokens)


async def usage_today(cog: "RSCMixIn", guild: discord.Guild, user_id: int, now: datetime) -> tuple[int, int]:
    """Questions asked and tokens spent today, for `/llm usage`. `GUILD_BUCKET` is the server total."""
    usage = await cog.store.llm_usage.today(guild.id, user_id, usage_day(now))
    return (usage.count, usage.tokens)
