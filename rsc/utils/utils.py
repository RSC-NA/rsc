import asyncio
import io
import logging
import re
from collections.abc import AsyncIterator
from pathlib import Path

import discord
from discord.app_commands import Transform
from PIL import Image
from discord import app_commands
from rscapi.models.franchise import Franchise
from rscapi.models.franchise_list import FranchiseList
from rscapi.models.league_player import LeaguePlayer

from rsc import const
from rsc.abc import RSCMixIn
from rsc.embeds import (
    ErrorEmbed,
    BetterEmbed,
    NotImplementedEmbed,
    OrangeEmbed,
    SuccessEmbed,
)
from rsc.enums import BulkRoleAction, DiscordPermType, DiscordPermValue, TransactionType
from rsc.exceptions import DiscordNameTooLong
from rsc.logs import GuildLogAdapter
from rsc.transactions.writer import write_nickname
from rsc.transformers import GreedyMemberTransformer
from rsc.types import Accolades
from rsc.utils import filters
from rsc.utils.pagify import Pagify
from rsc.utils.views.bulk_role import BulkRoleConfirmView

logger = logging.getLogger("rsc.utils")
log = GuildLogAdapter(logger)

FRANCHISE_ROLE_REGEX = re.compile(r"^\w[\w\s\x27]+?\s\(.+?\)$")
# The emoji `Accolades.__str__` appends to a nickname, and the only ones that may
# be stripped from a name. Kept in that order so the longest run comes off first.
ACCOLADE_EMOJI = (
    const.TROPHY_EMOJI,
    const.STAR_EMOJI,
    const.DEV_LEAGUE_EMOJI,
    const.COOKIE_EMOJI,
    const.COMBINE_CUP_EMOJI,
)
# Franchise prefixes are two or three characters in both leagues ("TQD", "50",
# "<0>"). Allowing more would mangle RSC names that contain their own pipe.
MAX_FRANCHISE_PREFIX_LEN = 3
# Discord's hard cap on a nickname. Enforced here so a name that cannot fit is
# reported instead of bouncing off the discord API as a 400.
NICKNAME_MAX_LENGTH = 32
# /getreactlist bucket for reacting users without a tier role
NO_TIER = "No Tier"
EMOJI_REGEX = re.compile(
    "["
    "\U0001f600-\U0001f64f"  # emoticons
    "\U0001f300-\U0001f5ff"  # symbols & pictographs
    "\U0001f680-\U0001f6ff"  # transport & map symbols
    "\U0001f1e0-\U0001f1ff"  # flags (iOS)
    "\U00002500-\U00002bef"  # chinese char
    "\U00002702-\U000027b0"
    "\U000024c2-\U0001f251"
    "\U0001f926-\U0001f937"
    "\U00010000-\U0010ffff"
    "\u2640-\u2642"
    "\u2600-\u2b55"
    "\u200d"
    "\u23cf"
    "\u23e9"
    "\u231a"
    "\ufe0f"  # dingbats
    "\u3030"
    "]+",
    re.UNICODE,
)


async def valid_emoji_name(name: str) -> bool:
    return bool(re.match("[0-9A-Za-z_]+", name))


async def discord_name_change(member: discord.Member, name: str, prefix: str | None = None) -> str | None:
    """The nickname that gives a member this name and prefix, or `None` when they already show it.

    The member's accolades are kept. Raises `DiscordNameTooLong` when the
    nickname would pass Discord's limit.
    """
    # Accolade emoji in the name are the name's own. Counting them as well would append them again on every rename.
    accolades = (await member_accolades(member)).without(Accolades.counted_in(name))
    final = f"{name} {accolades}".strip()
    if prefix:
        final = f"{prefix} | {name} {accolades}".strip()

    if len(final) > NICKNAME_MAX_LENGTH:
        raise DiscordNameTooLong(member_id=member.id, nickname=final)

    if not final or len(final) < 1:
        raise ValueError(f"Error changing name. Empty or <1 characters: {member.mention}")

    if final == member.display_name:
        log.debug(f"Name is unchanged for {member.id}: {final}", guild=member.guild)
        return None

    return final


async def update_discord_name(member: discord.Member, name: str, prefix: str | None = None) -> None:
    nick = await discord_name_change(member, name, prefix)
    if nick is not None:
        await write_nickname(member, nick)


async def resize_image(img_data: bytes, height: int, width: int, imgtype: str):
    img = Image.open(io.BytesIO(img_data))
    # Image.resize() returns a new image, it does not resize in place.
    img = img.resize((width, height))

    log.debug(f"Image Mode: {img.mode}")
    if img.mode == "RGBA" and imgtype == "JPEG":
        log.debug("Converting RGBA to RGB for JPEG.")
        img = img.convert("RGB")

    with io.BytesIO() as buf:
        img.save(buf, format=imgtype)
        return buf.getvalue()


async def img_to_thumbnail(img_data: bytes, height: int, width: int, imgtype: str):
    img = Image.open(io.BytesIO(img_data))
    # Unlike resize(), thumbnail() is in place. It preserves aspect ratio and
    # only ever shrinks, so the result fits within the box but may not fill it.
    img.thumbnail(size=(width, height))
    with io.BytesIO() as buf:
        img.save(buf, format=imgtype)
        return buf.getvalue()


def escape(text: str, *, mass_mentions: bool = False, formatting: bool = False) -> str:
    """Get text with all mass mentions or markdown escaped.

    Parameters
    ----------
    text : str
        The text to be escaped.
    mass_mentions : `bool`, optional
        Set to :code:`True` to escape mass mentions in the text.
    formatting : `bool`, optional
        Set to :code:`True` to escape any markdown formatting in the text.

    Returns
    -------
    str
        The escaped text.

    """
    if mass_mentions:
        text = text.replace("@everyone", "@\u200beveryone")
        text = text.replace("@here", "@\u200bhere")
    if formatting:
        text = discord.utils.escape_markdown(text)
    return text


async def get_audit_log_reason(
    guild: discord.Guild,
    target: discord.abc.GuildChannel | discord.Member | discord.Role | int,
    action: discord.AuditLogAction,
) -> tuple[discord.User | discord.Member | None, str | None]:
    """Retrieve audit log reason for `discord.AuditLogAction`"""
    perp = None
    reason = None
    target_id = target.id if not isinstance(target, int) else target
    if guild.me.guild_permissions.view_audit_log:
        async for log in guild.audit_logs(limit=5, action=action):
            if not log.target:
                continue
            if log.target.id == target_id:
                perp = log.user
                if log.reason:
                    reason = log.reason
                break
    return perp, reason


async def safe_defer(interaction: discord.Interaction, ephemeral: bool = False) -> bool:
    """Defer an interaction, returning False if discord already discarded it.

    Discord only accepts an acknowledgement within three seconds of the
    interaction firing. If the bot is lagging behind the gateway the token is
    already dead by the time the callback runs, and the deferral comes back as
    a 404 (10062, unknown interaction). Nothing can be sent to the user at that
    point, so the caller should simply stop rather than continue into work whose
    result has nowhere to go.
    """
    try:
        await interaction.response.defer(ephemeral=ephemeral)
    except discord.NotFound:
        cmd = interaction.command.qualified_name if interaction.command else "unknown"
        log.warning(
            f"Interaction for '{cmd}' expired before it could be deferred. (user={interaction.user.id})",
            guild=interaction.guild,
        )
        return False
    except discord.InteractionResponded:
        # Already acknowledged elsewhere (e.g. a modal). Followups still work.
        return True
    return True


async def not_implemented(interaction: discord.Interaction, followup: bool = False):
    if followup:
        await interaction.followup.send(embed=NotImplementedEmbed(), ephemeral=True)
    else:
        await interaction.response.send_message(embed=NotImplementedEmbed(), ephemeral=True)


async def get_devleague_role(guild: discord.Guild) -> discord.Role:
    r = discord.utils.get(guild.roles, name=const.DEV_LEAGUE_ROLE)
    if not r:
        log.error(f"[{guild.name}] Expected role does not exist: {const.DEV_LEAGUE_ROLE}")
        raise ValueError(f"[{guild.name}] Expected role does not exist: {const.DEV_LEAGUE_ROLE}")
    return r


async def get_draft_eligible_role(guild: discord.Guild) -> discord.Role:
    r = discord.utils.get(guild.roles, name=const.DRAFT_ELIGIBLE)
    if not r:
        log.error(f"[{guild.name}] Expected role does not exist: {const.DRAFT_ELIGIBLE}")
        raise ValueError(f"[{guild.name}] Expected role does not exist: {const.DRAFT_ELIGIBLE}")
    return r


async def get_permfa_waiting_role(guild: discord.Guild) -> discord.Role:
    r = discord.utils.get(guild.roles, name=const.PERM_FA_WAITING_ROLE)
    if not r:
        log.error(f"[{guild.name}] Expected role does not exist: {const.PERM_FA_WAITING_ROLE}")
        raise ValueError(f"[{guild.name}] Expected role does not exist: {const.PERM_FA_WAITING_ROLE}")
    return r


async def get_ir_role(guild: discord.Guild) -> discord.Role:
    r = discord.utils.get(guild.roles, name=const.IR_ROLE)
    if not r:
        log.error(f"[{guild.name}] Expected role does not exist: {const.IR_ROLE}")
        raise ValueError(f"[{guild.name}] Expected role does not exist: {const.IR_ROLE}")
    return r


async def get_muted_role(guild: discord.Guild) -> discord.Role:
    r = discord.utils.get(guild.roles, name=const.MUTED_ROLE)
    if not r:
        log.error(f"[{guild.name}] Expected role does not exist: {const.MUTED_ROLE}")
        raise ValueError(f"[{guild.name}] Expected role does not exist: {const.MUTED_ROLE}")
    return r


async def get_captain_role(guild: discord.Guild) -> discord.Role:
    r = discord.utils.get(guild.roles, name=const.CAPTAIN_ROLE)
    if not r:
        log.error(f"[{guild.name}] Expected role does not exist: {const.CAPTAIN_ROLE}")
        raise ValueError(f"[{guild.name}] Expected role does not exist: {const.CAPTAIN_ROLE}")
    return r


async def get_former_player_role(guild: discord.Guild) -> discord.Role:
    r = discord.utils.get(guild.roles, name=const.FORMER_PLAYER_ROLE)
    if not r:
        log.error(f"[{guild.name}] Expected role does not exist: {const.FORMER_PLAYER_ROLE}")
        raise ValueError(f"[{guild.name}] Expected role does not exist: {const.FORMER_PLAYER_ROLE}")
    return r


async def get_spectator_role(guild: discord.Guild) -> discord.Role:
    r = discord.utils.get(guild.roles, name=const.SPECTATOR_ROLE)
    if not r:
        log.error(f"[{guild.name}] Expected role does not exist: {const.SPECTATOR_ROLE}")
        raise ValueError(f"[{guild.name}] Expected role does not exist: {const.SPECTATOR_ROLE}")
    return r


async def get_league_role(guild: discord.Guild) -> discord.Role:
    r = discord.utils.get(guild.roles, name=const.LEAGUE_ROLE)
    if not r:
        log.error(f"[{guild.name}] Expected role does not exist: {const.LEAGUE_ROLE}")
        raise ValueError(f"[{guild.name}] Expected role does not exist: {const.LEAGUE_ROLE}")
    return r


async def get_free_agent_role(guild: discord.Guild) -> discord.Role:
    r = discord.utils.get(guild.roles, name=const.FREE_AGENT_ROLE)
    if not r:
        log.error(f"[{guild.name}] Expected role does not exist: {const.FREE_AGENT_ROLE}")
        raise ValueError(f"[{guild.name}] Expected role does not exist: {const.FREE_AGENT_ROLE}")
    return r


async def get_permfa_role(guild: discord.Guild) -> discord.Role:
    r = discord.utils.get(guild.roles, name=const.PERM_FA_ROLE)
    if not r:
        log.error(f"[{guild.name}] Expected role does not exist: {const.PERM_FA_ROLE}")
        raise ValueError(f"[{guild.name}] Expected role does not exist: {const.PERM_FA_ROLE}")
    return r


async def get_gm_role(guild: discord.Guild) -> discord.Role:
    r = discord.utils.get(guild.roles, name=const.GM_ROLE)
    if not r:
        log.error(f"[{guild.name}] Expected role does not exist: {const.GM_ROLE}")
        raise ValueError(f"[{guild.name}] Expected role does not exist: {const.GM_ROLE}")
    return r


async def get_agm_role(guild: discord.Guild) -> discord.Role:
    r = discord.utils.get(guild.roles, name=const.AGM_ROLE)
    if not r:
        log.error(f"[{guild.name}] Expected role does not exist: {const.AGM_ROLE}")
        raise ValueError(f"[{guild.name}] Expected role does not exist: {const.AGM_ROLE}")
    return r


async def get_subbed_out_role(guild: discord.Guild) -> discord.Role:
    r = discord.utils.get(guild.roles, name=const.SUBBED_OUT_ROLE)
    if not r:
        log.error(f"[{guild.name}] Expected role does not exist: {const.SUBBED_OUT_ROLE}")
        raise ValueError(f"[{guild.name}] Expected role does not exist: {const.SUBBED_OUT_ROLE}")
    return r


async def get_former_gm_role(guild: discord.Guild) -> discord.Role:
    r = discord.utils.get(guild.roles, name=const.FORMER_GM_ROLE)
    if not r:
        log.error(f"[{guild.name}] Expected role does not exist: {const.FORMER_GM_ROLE}")
        raise ValueError(f"[{guild.name}] Expected role does not exist: {const.FORMER_GM_ROLE}")
    return r


def strip_franchise_prefix(name: str) -> str:
    """Drop a "TQD | " style franchise prefix from a display name.

    Unlike `remove_prefix`, this does not assume the first segment *is* a
    prefix. 53 RSC names contain a pipe of their own ("Santiago | Kreiker",
    "Pure | Rugged!"), and splitting those blindly hands back half a name. Every
    franchise prefix in the API is two or three characters with no whitespace,
    as are the bot's own "FA |" and "DE |", so a longer segment is left alone.
    """
    prefix, separator, remainder = name.partition(" | ")
    if not separator:
        return name.strip()
    candidate = prefix.strip()
    if len(candidate) > MAX_FRANCHISE_PREFIX_LEN or any(char.isspace() for char in candidate):
        return name.strip()
    return remainder.strip()


def strip_trailing_accolades(name: str) -> str:
    """Drop the accolade emoji the bot appends to a nickname.

    Only from the end, and only the `Accolades` emoji. Nine RSC names carry one
    of those emoji as part of the name itself, and 379 contain something
    `EMOJI_REGEX` matches -- its ranges cover CJK and the styled latin alphabets
    as well, so those names strip to nothing at all. A general emoji sweep is not
    safe here.
    """
    result = name.strip()
    while True:
        for emoji in ACCOLADE_EMOJI:
            if result.endswith(emoji):
                result = result.removesuffix(emoji).strip()
                break
        else:
            return result


def rsc_name_from_display_name(name: str) -> str:
    """An RSC name as the API stores it, recovered from a Discord display name.

    The bot writes nicknames as `f"{prefix} | {name} {accolades}"`, so both ends
    have to come off before the result will match `rsc_name` in the API. Neither
    step is reversible with certainty: a two or three character segment before a
    pipe is indistinguishable from a real prefix (15 RSC names lose one this
    way), so treat the result as a search term rather than a key. A Discord id
    is exact where one is available.
    """
    stripped = strip_trailing_accolades(strip_franchise_prefix(name))
    # A nickname of nothing but a prefix and accolades leaves no name to return.
    # An empty string is the more dangerous answer: as a filter it matches every
    # player in the league rather than none.
    return stripped or name.strip()


def rsc_name_from_member(member: discord.Member | discord.User) -> str:
    """The RSC name a guild member's nickname implies."""
    return rsc_name_from_display_name(member.display_name)


def name_for_rename(display_name: str) -> str:
    """The name to rewrite a nickname with when the API has none: the nickname without its prefix and trailing accolades.

    Unlike `rsc_name_from_display_name`, this never returns the prefix. A nickname
    that is only a prefix and accolades gives the accolades as the name, which
    `discord_name_change` does not count again.
    """
    without_prefix = strip_franchise_prefix(display_name)
    return strip_trailing_accolades(without_prefix) or without_prefix


async def remove_prefix(member: discord.Member) -> str:
    """Remove team prefix from guild members display name"""
    result = member.display_name.split(" | ", maxsplit=1)
    if not result:
        raise ValueError(f"Unable to remove prefix from {member.display_name}")
    elif len(result) == 1:
        return result[0].strip()  # No prefix found
    else:
        return result[1].strip()


async def get_prefix(member: discord.Member) -> str | None:
    """Get team prefix from guild members display name"""
    result = member.display_name.split(" | ", maxsplit=1)
    if not result:
        raise ValueError(f"Error parsing prefix from {member.display_name}")
    elif len(result) == 1:
        return None  # No prefix found
    else:
        return result[0].strip()


async def give_fa_prefix(member: discord.Member):
    new_nick = f"FA | {await remove_prefix(member)}"
    await member.edit(nick=new_nick)


async def has_gm_role(member: discord.Member) -> bool:
    """Check if user has General Manager role in guild"""
    return any(role.name == const.GM_ROLE for role in member.roles)


async def member_from_rsc_name(guild: discord.Guild, name: str) -> discord.Member | None:
    """Get guild member by rsc name ("nickm"). Not recommended."""
    for m in guild.members:
        try:
            n = await remove_prefix(m)
            if n.startswith(name):
                return m
        except ValueError:
            """Handle former player or spectator"""
            if n.startswith(name):
                return m
            continue
    return None


async def get_gm_by_role(franchise_role: discord.Role) -> discord.Member | None:
    """Get GM from guild franchise role"""
    for member in franchise_role.members:
        if await has_gm_role(member):
            return member
    return None


async def role_by_name(guild: discord.Guild, name: str) -> discord.Role | None:
    """Get a guild discord role by name"""
    return discord.utils.get(guild.roles, name=name)


async def franchise_role_from_name(guild: discord.Guild, franchise_name: str) -> discord.Role | None:
    """Get guild franchise role from franchise name (Ex: "The Garden")"""
    for role in guild.roles:
        if role.name.lower().startswith(franchise_name.lower()):
            return role
    return None


async def fa_img_from_tier(tier: str, tiny: bool = False) -> discord.File | None:
    root = Path(__file__).parent.parent
    if tiny:  # noqa: SIM108
        img_path = root / f"resources/FA/64x64/{tier}FA_64x64.png"
    else:
        img_path = root / f"resources/FA/{tier}FA.png"

    if img_path.is_file():
        return discord.File(img_path)

    return None


async def fa_img_path_from_tier(tier: str, tiny: bool = False) -> Path | None:
    root = Path(__file__).parent.parent
    if tiny:  # noqa: SIM108
        img_path = root / f"resources/FA/64x64/{tier}FA_64x64.png"
    else:
        img_path = root / f"resources/FA/{tier}FA.png"

    if img_path.is_file():
        return img_path

    return None


# A temporary contract ending has no transaction type of its own
CONTRACT_EXPIRED_BANNER = Path(__file__).parent.parent / "resources/transactions/card/ContractExpired.png"

# The trade announcement's header. Unpadded, since it sits above the franchise cards and spans their width.
TRADE_BANNER = Path(__file__).parent.parent / "resources/transactions/Trade.png"


def transaction_banner(action: TransactionType) -> Path:
    """The banner image for a transaction card, padded to ~70% of the card's width (scripts/make_card_banners.py)."""
    root = Path(__file__).parent.parent / "resources/transactions/card"
    match action:
        # A cut off Inactive Reserve, or a ban's roster release, is still a release.
        case TransactionType.CUT | TransactionType.IR_CUT | TransactionType.BAN:
            return root / "Released.png"
        case TransactionType.PICKUP:
            return root / "Signed.png"
        case TransactionType.RESIGN:
            return root / "Resigned.png"
        case TransactionType.SUBSTITUTION:
            return root / "Subbed.png"
        case TransactionType.TEMP_FA:
            return root / "Subbed.png"
        # The trade card's header: "TRADE", where the old embed's banner said "TRADED"
        case TransactionType.TRADE | TransactionType.PLAYER_TRADE:
            return root / "Trade.png"
        case TransactionType.RETIRE:
            return root / "Retired.png"
        case TransactionType.INACTIVE_RESERVE:
            return root / "InactiveReserve.png"
        case TransactionType.IR_RETURN:
            return root / "InactiveReserve.png"
        case _:
            raise NotImplementedError


async def franchise_role_from_league_player(guild: discord.Guild, player: LeaguePlayer) -> discord.Role:
    """Return a franchise discord.Role from `LeaguePlayer` object"""
    if not (player.team and player.team.franchise):
        raise AttributeError(f"{player.player.name} LeaguePlayer object has no team or franchise data.")

    # The franchise role name embeds the GM name, so a franchise between GMs has
    # no role name to look up.
    if not player.team.franchise.gm:
        raise AttributeError(f"Franchise {player.team.franchise.name} has no GM. Unable to determine franchise role name.")

    rname = f"{player.team.franchise.name} ({player.team.franchise.gm.rsc_name})"
    r = discord.utils.get(guild.roles, name=rname)
    if not r:
        log.error(f"[{guild.name}] Expected franchise role does not exist: {rname}")
        raise ValueError(f"[{guild.name}] Expected franchise role does not exist: {rname}")
    return r


ROLE_RENAME_WAIT = 5


async def rename_role(bot: discord.Client, role: discord.Role, name: str, *, reason: str | None = None) -> None:
    """Rename a role, then wait until the guild's role cache shows the new name.

    `Role.edit` leaves `guild.roles` alone until Discord's role update event
    arrives, and the role sync finds a franchise role by its name.
    """
    renamed = asyncio.ensure_future(
        bot.wait_for(
            "guild_role_update",
            check=lambda _before, after: after.id == role.id and after.name == name,
            timeout=ROLE_RENAME_WAIT,
        )
    )
    try:
        await role.edit(name=name, reason=reason)
        cached = role.guild.get_role(role.id)
        if cached and cached.name == name:
            return
        await renamed
    except TimeoutError:
        log.warning(f"Role {role.id} was renamed to {name}, but no role update event arrived within {ROLE_RENAME_WAIT}s.")
    finally:
        renamed.cancel()


async def franchise_role_from_model(guild: discord.Guild, franchise: Franchise | FranchiseList) -> discord.Role:
    """Return a franchise discord.Role from `LeaguePlayer` object"""
    if not franchise.gm:
        raise AttributeError(f"{franchise.name} has no GM data.")

    rname = f"{franchise.name} ({franchise.gm.rsc_name})"
    r = discord.utils.get(guild.roles, name=rname)
    if not r:
        log.error(f"[{guild.name}] Expected franchise role does not exist: {rname}")
        raise ValueError(f"[{guild.name}] Expected franchise role does not exist: {rname}")
    return r


async def tier_color_by_name(guild: discord.Guild, name: str) -> discord.Color:
    """Return tier color from role (Defaults to blue if not found)"""
    tier_role = discord.utils.get(guild.roles, name=name)
    if tier_role:
        return tier_role.color
    return discord.Color.blue()


async def is_guild_interaction(interaction: discord.Interaction) -> bool:
    """Check if interaction was sent from guild. Mostly for type issues since guild_only exists"""
    return bool(interaction.guild)


async def get_tier_role(guild: discord.Guild, name: str) -> discord.Role:
    """Return discord.Role for a tier"""
    r = discord.utils.get(guild.roles, name=name)
    if not r:
        log.error(f"[{guild.name}] Expected tier role does not exist: {name}")
        raise ValueError(f"[{guild.name}] Expected tier role does not exist: {name}")
    return r


async def get_tier_fa_role(guild: discord.Guild, name: str) -> discord.Role:
    """Return FA discord.Role for a tier"""
    r = discord.utils.get(guild.roles, name=f"{name}FA")
    if not r:
        log.error(f"[{guild.name}] Expected tier FA role does not exist: {name}FA")
        raise ValueError(f"[{guild.name}] Expected tier FA role does not exist: {name}FA")
    return r


async def franchise_role_from_disord_member(
    member: discord.Member,
) -> discord.Role | None:
    for r in member.roles:
        if FRANCHISE_ROLE_REGEX.match(r.name):
            return r
    return None


async def franchise_role_list_from_disord_member(
    member: discord.Member,
) -> list[discord.Role]:
    result = []
    for r in member.roles:
        if FRANCHISE_ROLE_REGEX.match(r.name):
            result.append(r)  # noqa: PERF401
    return result


async def emoji_from_prefix(guild: discord.Guild, prefix: str) -> discord.Emoji | None:
    return discord.utils.get(guild.emojis, name=prefix)


async def format_discord_prefix(member: discord.Member, prefix: str) -> str:
    accolades = await member_accolades(member)
    no_pfx = await remove_prefix(member)
    name = await strip_discord_accolades(no_pfx)
    if prefix:  # noqa: SIM108
        new_nick = f"{prefix} | {name} {accolades}".strip()
    else:
        new_nick = f"{name} {accolades}".strip()
    return new_nick


async def strip_discord_accolades(value: str) -> str:
    final = value.replace(const.TROPHY_EMOJI, "")
    final = final.replace(const.STAR_EMOJI, "")
    final = final.replace(const.DEV_LEAGUE_EMOJI, "")
    final = final.replace(const.COOKIE_EMOJI, "")
    final = final.replace(const.COMBINE_CUP_EMOJI, "")
    return final.strip()


async def member_accolades(member: discord.Member) -> Accolades:
    return Accolades.counted_in(member.display_name)


async def remove_emoji(member: discord.Member | str) -> str:
    m_str = member.display_name if isinstance(member, discord.Member) else member
    return re.sub(EMOJI_REGEX, "", m_str)


async def fix_tracker_url(url: str) -> str:
    if "tracker.network/profile" in url:
        url = url.replace("tracker.network/profile", "tracker.network/rocket-league/profile")
        url = url.replace("profile/ps/", "profile/psn/")
        url = url.replace("profile/xbox/", "profile/xbl/")
    return url


async def async_iter_gather(result: AsyncIterator) -> list:
    """Gather async iterator into list and return"""
    return [r async for r in result]


class UtilsMixIn(RSCMixIn):
    def __init__(self):
        log.debug("Initializing UtilsMixIn")

        super().__init__()

    @app_commands.command(
        name="getreactlist",
        description="Get a list of users who reacted to a message",
    )
    @app_commands.describe(
        channel="Channel containing the message",
        message_id="The discord message ID to fetch reacts from",
        filter="Only list users who reacted with this emoji",
        by_tier="Group users by their tier role (Default: False)",
    )
    @app_commands.guild_only
    async def _react_list_ctx_menu(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        message_id: str,
        filter: str | None = None,
        by_tier: bool = False,
    ):
        try:
            msgid = int(message_id)
        except ValueError:
            return await interaction.response.send_message(content="Message ID must be a valid integer.", ephemeral=True)

        msg = await channel.fetch_message(msgid)
        if not msg:
            return await interaction.response.send_message(content=f"Message {message_id} not found.", ephemeral=True)

        if not msg.reactions:
            return await interaction.response.send_message(content=f"Message {message_id} has no reactions.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)

        if by_tier:
            reactions = [r for r in msg.reactions if not filter or r.emoji == filter.strip()]
            if not reactions:
                return await interaction.followup.send(content=f"No matching reactions for filter: {filter}", ephemeral=True)
            return await self._send_react_list_by_tier(interaction, reactions)

        fmt_msg: dict[discord.Reaction, str] = {}
        for r in msg.reactions:
            if filter and r.emoji != filter.strip():
                log.debug(f"Skipping reaction {r.emoji}. (Filter: {filter})")
                continue
            log.debug(f"Reaction: {r}")
            fmt_msg[r] = ""
            async for user in r.users():
                fmt_msg[r] += f"{user.id}:{user.display_name}\n"

        if not fmt_msg:
            return await interaction.followup.send(content=f"No matching reactions for filter: {filter}", ephemeral=True)

        for r, fmt in fmt_msg.items():
            if len(fmt) > 1950:
                paged_msg = Pagify(text=fmt, page_length=1950)
                for idx, page in enumerate(paged_msg):
                    await interaction.followup.send(
                        content=f"{r.emoji} - Count {r.count} (Page {idx + 1})\n\n```\n{page}\n```",
                        ephemeral=True,
                    )
            else:
                await interaction.followup.send(content=f"{r.emoji} - Count {r.count}\n\n```\n{fmt}```\n", ephemeral=True)

    async def _send_react_list_by_tier(self, interaction: discord.Interaction, reactions: list[discord.Reaction]) -> None:
        """Send reacting users grouped by tier, one message per tier"""
        guild = interaction.guild
        if not guild:
            return

        # Tier roles share the tier's name, so matching on roles costs one API
        # call instead of a league player lookup for every reacting user.
        tier_roles: list[discord.Role] = []
        for t in await self.tiers(guild):
            role = discord.utils.get(guild.roles, name=t.name)
            if not role:
                await interaction.followup.send(content=f"{t.name} does not have a role in the guild.", ephemeral=True)
                return
            tier_roles.append(role)

        # Ordered by tier position with unmatched users last. Users who left
        # the guild come back as `discord.User` and have no roles to match.
        grouped: dict[str, dict[discord.Reaction, list[str]]] = {r.name: {} for r in tier_roles}
        grouped[NO_TIER] = {}
        for r in reactions:
            async for user in r.users():
                tier = NO_TIER
                if isinstance(user, discord.Member):
                    tier = next((t.name for t in tier_roles if user.get_role(t.id)), NO_TIER)
                grouped[tier].setdefault(r, []).append(f"{user.id}:{user.display_name}")

        for tier, by_reaction in grouped.items():
            if not by_reaction:
                continue

            # Pages are capped well under 2000 so the tier header and code
            # fences always fit alongside one.
            header = f"**{tier}**\n"
            content = header
            for r, users in by_reaction.items():
                pages = list(Pagify(text="\n".join(users), page_length=1900))
                for idx, page in enumerate(pages):
                    page_num = f" (Page {idx + 1})" if len(pages) > 1 else ""
                    block = f"{r.emoji} - Count {len(users)}{page_num}\n```\n{page}\n```\n"
                    if len(content) + len(block) > 2000:
                        await interaction.followup.send(content=content, ephemeral=True)
                        content = header
                    content += block
            await interaction.followup.send(content=content, ephemeral=True)

    @app_commands.command(
        name="getmassid",
        description="Mass lookup version of /getid.",
    )
    @app_commands.describe(members="Space delimited list of any string or ID that could identify a user.")
    @app_commands.guild_only
    async def _getmassid(
        self,
        interaction: discord.Interaction,
        members: Transform[list[discord.Member], GreedyMemberTransformer],
    ):
        """Get the discord ID of a user"""
        desc = "```\n"
        for m in members:
            desc += f"{m.display_name}:{m.name}:{m.id}\n"
        desc += "```"

        await interaction.response.send_message(content=desc, ephemeral=True)

    @app_commands.command(
        name="getid",
        description="Lookup discord member account identifiers",
    )
    @app_commands.describe(member="RSC Discord Member")
    @app_commands.guild_only
    async def _getid(self, interaction: discord.Interaction, member: discord.Member):
        """Get the discord ID of a user"""
        await interaction.response.send_message(
            content=f"`{member.display_name}:{member.name}:{member.id}`",
            ephemeral=True,
        )

    @app_commands.command(
        name="userinfo",
        description="Display discord user information for a user",
    )
    @app_commands.describe(member="RSC Discord Member (Optional)")
    @app_commands.guild_only
    async def _userinfo(self, interaction: discord.Interaction, member: discord.Member | None = None):
        """Show information about a member.

        This includes fields for status, discord join date, server
        join date, voice state and previous usernames/global display names/nicknames.

        If the member has no roles, previous usernames, global display names, or server nicknames,
        these fields will be omitted.
        """
        guild = interaction.guild
        if not guild:
            return

        if not member:
            if not isinstance(interaction.user, discord.Member):
                return
            member = interaction.user

        # A member that arrives with an interaction is built from the interaction's payload,
        # which carries no presence, so it always reads as offline with no activity. The
        # cached member has both.
        member = guild.get_member(member.id) or member

        roles = member.roles[-1:0:-1]

        joined_at = member.joined_at
        voice_state = member.voice
        member_number = sorted(guild.members, key=lambda m: m.joined_at or interaction.created_at).index(member) + 1

        created_on = f"{discord.utils.format_dt(member.created_at)}\n{discord.utils.format_dt(member.created_at, 'R')}"
        if joined_at is not None:
            joined_on = f"{discord.utils.format_dt(joined_at)}\n{discord.utils.format_dt(joined_at, 'R')}"
        else:
            joined_on = "Unknown"

        if any(a.type is discord.ActivityType.streaming for a in member.activities):
            statusemoji = "\N{LARGE PURPLE CIRCLE}"
        elif member.status.name == "online":
            statusemoji = "\N{LARGE GREEN CIRCLE}"
        elif member.status.name == "offline":
            statusemoji = "\N{MEDIUM WHITE CIRCLE}\N{VARIATION SELECTOR-16}"
        elif member.status.name == "dnd":
            statusemoji = "\N{LARGE RED CIRCLE}"
        elif member.status.name == "idle":
            statusemoji = "\N{LARGE ORANGE CIRCLE}"
        activity = f"Chilling in {member.status} status"
        status_string = self.get_status_string(member)

        if roles:
            role_str = ", ".join([x.mention for x in roles])
            # 400 BAD REQUEST (error code: 50035): Invalid Form Body
            # In embed.fields.2.value: Must be 1024 or fewer in length.
            if len(role_str) > 1024:
                # Alternative string building time.
                # This is not the most optimal, but if you're hitting this, you are losing more time
                # to every single check running on users than the occasional user info invoke
                # We don't start by building this way, since the number of times we hit this should be
                # infinitesimally small compared to when we don't across all uses of the bot.
                continuation_string = "and {numeric_number} more roles not displayed due to embed limits."
                available_length = 1024 - len(continuation_string)  # do not attempt to tweak, i18n

                role_chunks = []
                remaining_roles = 0

                for r in roles:
                    chunk = f"{r.mention}, "
                    chunk_size = len(chunk)

                    if chunk_size < available_length:
                        available_length -= chunk_size
                        role_chunks.append(chunk)
                    else:
                        remaining_roles += 1

                role_chunks.append(continuation_string.format(numeric_number=remaining_roles))

                role_str = "".join(role_chunks)

        else:
            role_str = None

        data = discord.Embed(description=status_string or activity, colour=member.colour)

        data.add_field(name="Joined Discord on", value=created_on)
        data.add_field(name="Joined this server on", value=joined_on)
        if role_str is not None:
            data.add_field(name="Roles" if len(roles) > 1 else "Role", value=role_str, inline=False)

        if voice_state and voice_state.channel:
            data.add_field(
                name="Current voice channel",
                value=f"{voice_state.channel.mention} ID: {voice_state.channel.id}",
                inline=False,
            )
        data.set_footer(text=f"Member #{member_number} | User ID: {member.id}")

        name = str(member)
        name = f"{name} ~ {member.nick}" if member.nick else name
        name = filters.filter_invites(name)

        avatar = member.display_avatar.replace(static_format="png")
        data.set_author(name=f"{statusemoji} {name}", url=avatar)
        data.set_thumbnail(url=avatar)

        await interaction.response.send_message(embed=data)

    @app_commands.command(
        name="serverinfo",
        description="Display information about the discord server",
    )
    @app_commands.describe(details="Increase verbosity")
    @app_commands.guild_only
    async def _serverinfo(self, interaction: discord.Interaction, details: bool = False):
        """
        Show server information.

        `details`: Shows more information when set to `True`.
        Default to False.
        """
        if not interaction.guild:
            return

        guild = interaction.guild
        created_at = "Created on {date_and_time}. That's {relative_time}!".format(
            date_and_time=discord.utils.format_dt(guild.created_at),
            relative_time=discord.utils.format_dt(guild.created_at, "R"),
        )
        online = str(len([m.status for m in guild.members if m.status != discord.Status.offline]))
        total_users = guild.member_count and str(guild.member_count)
        text_channels = str(len(guild.text_channels))
        voice_channels = str(len(guild.voice_channels))
        stage_channels = str(len(guild.stage_channels))
        if not details:
            data = OrangeEmbed(description=created_at)
            data.add_field(
                name="Users online",
                value=f"{online}/{total_users}" if total_users else "Not available",
            )
            data.add_field(name="Text Channels", value=text_channels)
            data.add_field(name="Voice Channels", value=voice_channels)
            data.add_field(name="Roles", value=str(len(guild.roles)))
            data.add_field(name="Owner", value=str(guild.owner))
            if interaction.command:
                data.set_footer(
                    text=f"Server ID: {guild.id!s}" + f"  •  Use /{interaction.command.name} details for more info on the server."
                )
            else:
                data.set_footer(text=f"Server ID: {guild.id!s}")

            if guild.icon:
                data.set_author(name=guild.name, url=guild.icon)
                data.set_thumbnail(url=guild.icon)
            else:
                data.set_author(name=guild.name)
        else:

            def _size(num: float):
                for unit in ["B", "KB", "MB", "GB", "TB", "PB", "EB", "ZB"]:
                    if abs(num) < 1024.0:
                        return f"{num:.1f}{unit}"
                    num /= 1024.0
                return f"{num:.1f}YB"

            def _bitsize(num: float):
                for unit in ["B", "KB", "MB", "GB", "TB", "PB", "EB", "ZB"]:
                    if abs(num) < 1000.0:
                        return f"{num:.1f}{unit}"
                    num /= 1000.0
                return f"{num:.1f}YB"

            shard_info = f"\nShard ID: **{guild.shard_id + 1!s}/{self.bot.shard_count!s}**" if self.bot.shard_count > 1 else ""
            # Logic from: https://github.com/TrustyJAID/Trusty-cogs/blob/master/serverstats/serverstats.py#L159
            online_stats = {
                "Humans: ": lambda x: not x.bot,
                " • Bots: ": lambda x: x.bot,
                "\N{LARGE GREEN CIRCLE}": lambda x: x.status is discord.Status.online,
                "\N{LARGE ORANGE CIRCLE}": lambda x: x.status is discord.Status.idle,
                "\N{LARGE RED CIRCLE}": lambda x: x.status is discord.Status.do_not_disturb,
                "\N{MEDIUM WHITE CIRCLE}\N{VARIATION SELECTOR-16}": lambda x: x.status is discord.Status.offline,
                "\N{LARGE PURPLE CIRCLE}": lambda x: any(a.type is discord.ActivityType.streaming for a in x.activities),
                "\N{MOBILE PHONE}": lambda x: x.is_on_mobile(),
            }
            member_msg = f"Users online: **{online}/{total_users}**\n"
            count = 1
            for emoji, value in online_stats.items():
                try:
                    num = len([m for m in guild.members if value(m)])
                except Exception as error:
                    print(error)
                    continue
                else:
                    member_msg += f"{emoji} **{num}** " + ("\n" if count % 2 == 0 else "")
                count += 1

            verif = {
                "none": "0 - None",
                "low": "1 - Low",
                "medium": "2 - Medium",
                "high": "3 - High",
                "highest": "4 - Highest",
            }

            joined_on = None
            if guild.me.joined_at and interaction.created_at:
                joined_on = "{bot_name} joined this server on {bot_join}. That's over {since_join} days ago!".format(
                    bot_name=guild.me.display_name,
                    bot_join=guild.me.joined_at.strftime("%d %b %Y %H:%M:%S"),
                    since_join=str((interaction.created_at - guild.me.joined_at).days),
                )

            data = OrangeEmbed(
                description=(f"{guild.description}\n\n" if guild.description else "") + created_at,
            )
            data.set_author(
                name=guild.name,
                icon_url=(
                    "https://cdn.discordapp.com/emojis/457879292152381443.png"
                    if "VERIFIED" in guild.features
                    else ("https://cdn.discordapp.com/emojis/508929941610430464.png" if "PARTNERED" in guild.features else None)
                ),
            )
            if guild.icon:
                data.set_thumbnail(url=guild.icon)
            data.add_field(name="Members:", value=member_msg)
            data.add_field(
                name="Channels:",
                value=(
                    "\N{SPEECH BALLOON} Text: {text}\n"
                    "\N{SPEAKER WITH THREE SOUND WAVES} Voice: {voice}\n"
                    "\N{STUDIO MICROPHONE} Stage: {stage}\n"
                    ":cat2: Categories: {categories}\n"
                    ":heavy_equals_sign: Total: {total}"
                ).format(
                    text=f"**{text_channels}**",
                    voice=f"**{voice_channels}**",
                    stage=f"**{stage_channels}**",
                    categories=f"**{len(guild.categories)}**",
                    total=f"**{len(guild.channels)}**",
                ),
            )
            data.add_field(
                name="Utility:",
                value=("Owner: {owner}\nVerif. level: {verif}\nServer ID: {id}{shard_info}").format(
                    owner=f"**{guild.owner}**",
                    verif=f"**{verif[str(guild.verification_level)]}**",
                    id=f"**{guild.id}**",
                    shard_info=shard_info,
                ),
                inline=False,
            )
            data.add_field(
                name="Misc:",
                value=(
                    "AFK channel: {afk_chan}\nAFK timeout: **{afk_timeout}**\nCustom emojis: **{emoji_count}**\nRoles: **{role_count}**"
                ).format(
                    afk_chan=guild.afk_channel or "**Not set**",
                    afk_timeout=guild.afk_timeout,
                    emoji_count=len(guild.emojis),
                    role_count=len(guild.roles),
                ),
                inline=False,
            )

            excluded_features = {
                # available to everyone since forum channels private beta
                "THREE_DAY_THREAD_ARCHIVE",
                "SEVEN_DAY_THREAD_ARCHIVE",
                # rolled out to everyone already
                "NEW_THREAD_PERMISSIONS",
                "TEXT_IN_VOICE_ENABLED",
                "THREADS_ENABLED",
                # available to everyone sometime after forum channel release
                "PRIVATE_THREADS",
            }
            custom_feature_names = {
                "VANITY_URL": "Vanity URL",
                "VIP_REGIONS": "VIP regions",
            }
            features = sorted(guild.features)
            if "COMMUNITY" in features:
                features.remove("NEWS")
            feature_names = [
                custom_feature_names.get(feature, " ".join(feature.split("_")).capitalize())
                for feature in features
                if feature not in excluded_features
            ]
            if guild.features:
                data.add_field(
                    name="Server features:",
                    value="\n".join(f"\N{WHITE HEAVY CHECK MARK} {feature}" for feature in feature_names),
                )

            if guild.premium_tier != 0:
                nitro_boost = (
                    f"Tier {guild.premium_tier} with {guild.premium_subscription_count} boosts\n"
                    f"File size limit: **{_size(guild.filesize_limit)}**\n"
                    f"Emoji limit: **{guild.emoji_limit}**\n"
                    f"VCs max bitrate: **{_bitsize(guild.bitrate_limit)}**"
                )
                data.add_field(name="Nitro Boost:", value=nitro_boost)
            if guild.splash:
                data.set_image(url=guild.splash.replace(format="png"))
            data.set_footer(text=joined_on)

        await interaction.response.send_message(embed=data)

    @app_commands.command(
        name="getallwithrole",
        description="Get all users with the specified role(s). (Max 4 roles)",
    )
    @app_commands.guild_only
    @app_commands.describe(
        role="Role to list the members of",
        role2="Only list members who also have this role",
        role3="Only list members who also have this role",
        role4="Only list members who also have this role",
    )
    async def _getallwithrole(
        self,
        interaction: discord.Interaction,
        role: discord.Role,
        role2: discord.Role | None = None,
        role3: discord.Role | None = None,
        role4: discord.Role | None = None,
    ):
        await interaction.response.defer(ephemeral=True)
        desc = f"Role(s): {role.mention}"
        if not (role2 or role3):
            results = role.members
        else:
            members = set(role.members)
            if role2:
                members = members.intersection(role2.members)
                desc += f", {role2.mention}"
            if role3:
                members = members.intersection(role3.members)
                desc += f", {role3.mention}"
            if role4:
                members = members.intersection(role4.members)
                desc += f", {role4.mention}"
            results = sorted(members, key=lambda x: x.display_name)

        # Create embed
        embed = BetterEmbed(
            title="Matching Members",
            description=desc,
            color=discord.Color.blue(),
        )
        embed.add_field(name="Player", value="\n".join([r.mention for r in results]), inline=True)
        embed.add_field(name="Username", value="\n".join([r.name for r in results]), inline=True)
        embed.add_field(
            name="Discord ID",
            value="\n".join([str(r.id) for r in results]),
            inline=True,
        )
        embed.set_footer(text=f"Found {len(results)} matching player(s).")

        # Check limits on embed length
        if embed.exceeds_limits():
            msg = "\n".join([f"{p.display_name}:{p.name}:{p.id}" for p in results])
            if len(msg) > 2000:
                paged_msg = Pagify(text=msg)
                log.debug(f"Paged Msg: {paged_msg}")
                for page in paged_msg:
                    await interaction.followup.send(
                        content=f"```\n{page}\n```",
                        ephemeral=True,
                    )
            else:
                await interaction.followup.send(f"```\n{msg}\n```", ephemeral=True)
        else:
            await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="addrole", description="Add a role to the specified user")
    @app_commands.describe(role="Discord role to add", member="Player discord name")
    @app_commands.checks.has_permissions(manage_roles=True)
    @app_commands.checks.bot_has_permissions(manage_roles=True)
    @app_commands.guild_only
    @app_commands.default_permissions(manage_roles=True)
    async def _addrole(
        self,
        interaction: discord.Interaction,
        role: discord.Role,
        member: discord.Member,
    ):
        executor = interaction.user
        guild = interaction.guild

        if not (guild and isinstance(executor, discord.Member)):
            return

        try:
            if role.permissions > executor.guild_permissions and executor.id != const.NICKM_ID:
                return await interaction.response.send_message(
                    embed=ErrorEmbed(description="You cannot add a role that is higher than your own.")
                )

            admin_role = discord.utils.get(guild.roles, name=const.ADMIN_ROLE)
            if not admin_role:
                return await interaction.response.send_message(embed=ErrorEmbed(description="Error, unable to find admin role."))

            if role.position >= admin_role.position and executor.id != const.NICKM_ID:
                return await interaction.response.send_message(embed=ErrorEmbed(description="Yeah right nerd. nickm has been notified."))

            if not await safe_defer(interaction, ephemeral=True):
                return

            await member.add_roles(role)
            await interaction.followup.send(
                embed=SuccessEmbed(description=f"Added {role.mention} role to {member.mention}"),
                ephemeral=True,
            )
        except discord.Forbidden as exc:
            await interaction.followup.send(
                embed=ErrorEmbed(description=f"Unable to add {role.mention} role to {member.mention}: {exc.text}"),
                ephemeral=True,
            )

    @app_commands.command(name="bulkaddrole", description="Add a role to a list of user(s) or another role")
    @app_commands.describe(
        role="Discord role to add",
        members='Space delimited discord IDs to apply role. (Example: "138778232802508801 352600418062303244")',
        to_role="Add the role to everyone in this role. (Optional)",
    )
    @app_commands.guild_only
    @app_commands.checks.bot_has_permissions(manage_roles=True)
    @app_commands.checks.has_permissions(manage_roles=True)
    @app_commands.default_permissions(manage_roles=True)
    async def _bulkaddrole_cmd(
        self,
        interaction: discord.Interaction,
        role: discord.Role,
        members: Transform[list[discord.Member], GreedyMemberTransformer] | None = None,
        to_role: discord.Role | None = None,
    ):
        if members:
            mlist = members
        elif to_role:
            mlist = to_role.members
        else:
            await interaction.response.send_message(
                embed=ErrorEmbed(description="You must specify a list of members or a destination role."),
                ephemeral=True,
            )
            return

        count = len(mlist)
        bulk_view = BulkRoleConfirmView(interaction, action=BulkRoleAction.ADD, role=role, count=count)
        await bulk_view.prompt()
        await bulk_view.wait()

        if not bulk_view.result:
            return

        executor = interaction.user
        guild = interaction.guild

        if not (guild and isinstance(executor, discord.Member)):
            return

        failed = []
        for m in mlist:
            if role.permissions > executor.guild_permissions:
                return await interaction.response.send_message(
                    embed=ErrorEmbed(description="You cannot add a role that is higher than your own.")
                )

            admin_role = discord.utils.get(guild.roles, name=const.ADMIN_ROLE)
            if not admin_role:
                return await interaction.response.send_message(embed=ErrorEmbed(description="Error, unable to find admin role."))

            if role.position >= admin_role.position:
                return await interaction.response.send_message(embed=ErrorEmbed(description="Yeah right nerd. nickm has been notified."))

            try:
                await m.add_roles(role)
            except discord.Forbidden:
                failed.append(m)

        embed = SuccessEmbed(description=f"Applied {role.mention} to **{count - len(failed)}/{count}** users(s).")
        if failed:
            embed.add_field(
                name="Failed",
                value="\n".join([f.mention for f in failed]),
                inline=False,
            )
        await interaction.edit_original_response(embed=embed, view=None)

    @app_commands.command(name="removerole", description="Remove a role from the specified user")
    @app_commands.describe(role="Discord role to remove", member="Player discord name")
    @app_commands.checks.has_permissions(manage_roles=True)
    @app_commands.checks.bot_has_permissions(manage_roles=True)
    @app_commands.guild_only
    @app_commands.default_permissions(manage_roles=True)
    async def _removerole(
        self,
        interaction: discord.Interaction,
        role: discord.Role,
        member: discord.Member,
    ):
        executor = interaction.user
        guild = interaction.guild

        if not (guild and isinstance(executor, discord.Member)):
            return

        try:
            if role.permissions > executor.guild_permissions and executor.id != const.NICKM_ID:
                return await interaction.response.send_message(
                    embed=ErrorEmbed(description="You cannot remove a role that is higher than your own.")
                )

            admin_role = discord.utils.get(guild.roles, name=const.ADMIN_ROLE)
            if not admin_role:
                return await interaction.response.send_message(embed=ErrorEmbed(description="Error, unable to find admin role."))

            if role.position >= admin_role.position and executor.id != const.NICKM_ID:
                return await interaction.response.send_message(embed=ErrorEmbed(description="Yeah right nerd. nickm has been notified."))

            if not await safe_defer(interaction, ephemeral=True):
                return

            await member.remove_roles(role)
            await interaction.followup.send(
                embed=SuccessEmbed(description=f"Removed {role.mention} role to {member.mention}"),
                ephemeral=True,
            )
        except discord.Forbidden as exc:
            await interaction.followup.send(
                embed=ErrorEmbed(description=f"Unable to remove {role.mention} role to {member.mention}: {exc.text}"),
                ephemeral=True,
            )

    @app_commands.command(name="bulkremoverole", description="Remove a role from a list of user(s)")
    @app_commands.describe(
        role="Discord role to remove",
        members='Space delimited discord IDs to remove role. (Example: "138778232802508801 352600418062303244")',
    )
    @app_commands.checks.has_permissions(manage_roles=True)
    @app_commands.checks.bot_has_permissions(manage_roles=True)
    @app_commands.guild_only
    @app_commands.default_permissions(manage_roles=True)
    async def _bulkremoverole(
        self,
        interaction: discord.Interaction,
        role: discord.Role,
        members: Transform[list[discord.Member], GreedyMemberTransformer] | None,
    ):
        executor = interaction.user
        guild = interaction.guild

        if not (guild and isinstance(executor, discord.Member)):
            return

        count = len(members) if members else len(role.members)

        bulk_view = BulkRoleConfirmView(interaction, action=BulkRoleAction.REMOVE, role=role, count=count)
        await bulk_view.prompt()
        await bulk_view.wait()

        if not bulk_view.result:
            return

        mlist = members or role.members

        failed = []
        for m in mlist:
            if role.permissions > executor.guild_permissions:
                return await interaction.response.send_message(
                    ErrorEmbed(description="You cannot remove a role that is higher than your own.")
                )

            admin_role = discord.utils.get(guild.roles, name=const.ADMIN_ROLE)
            if not admin_role:
                return await interaction.response.send_message(embed=ErrorEmbed(description="Error, unable to find admin role."))

            if role.position >= admin_role.position:
                return await interaction.response.send_message(embed=ErrorEmbed(description="Yeah right nerd. nickm has been notified."))

            try:
                await m.remove_roles(role)
            except discord.Forbidden:
                failed.append(m)

        embed = SuccessEmbed(description=f"Removed {role.mention} from **{count - len(failed)}/{count}** users(s).")
        if failed:
            embed.add_field(
                name="Failed",
                value="\n".join([f.mention for f in failed]),
                inline=False,
            )
        await interaction.edit_original_response(embed=embed, view=None)

    @app_commands.command(
        name="setchannelperm",
        description="Modify channel permissions for a role or member",
    )
    @app_commands.describe(
        channel="Channel to modify permissions",
        target="Member or role",
        permission="Permission to modify",
        value="Value of permission (Allow/Inherit/Deny)",
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.checks.bot_has_permissions(manage_guild=True)
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only
    async def _util_set_channel_perms_cmd(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        target: discord.Member | discord.Role,
        permission: DiscordPermType,
        value: DiscordPermValue,
    ):
        # discord.py types this as the `abc.User` protocol, whose writable `bot` attribute
        # `Member` (a read-only property) cannot satisfy. It accepts a Member at runtime.
        perms = channel.overwrites_for(target)  # ty: ignore[invalid-argument-type]
        if permission not in perms.VALID_NAMES:
            return await interaction.response.send_message(
                embed=ErrorEmbed(description=f"Invalid permission type: `{permission}`"),
                ephemeral=True,
            )

        match value:
            case DiscordPermValue.ALLOW:
                setattr(perms, permission, True)
            case DiscordPermValue.DENY:
                setattr(perms, permission, False)
            case DiscordPermValue.INHERIT:
                setattr(perms, permission, None)

        await channel.set_permissions(target, overwrite=perms)
        return await interaction.response.send_message(
            embed=SuccessEmbed(
                title="Permissions Updated",
                description=(
                    f"Permissions have been changed for {target.mention}\n\n"
                    f"Channel: {channel.mention}\n"
                    f"Permission: `{permission}`\n"
                    f"Value: `{value}`"
                ),
            ),
            ephemeral=True,
        )

    def handle_custom(self, user: discord.Member):
        a = [c for c in user.activities if c.type == discord.ActivityType.custom]
        if not a:
            return None, discord.ActivityType.custom
        activity = a[0]
        if not isinstance(activity, discord.CustomActivity):
            return None, discord.ActivityType.custom
        c_status = None
        if not activity.name and not activity.emoji:
            return None, discord.ActivityType.custom
        elif activity.name and activity.emoji:
            c_status = f"Custom: {activity.emoji} {activity.name}"
        elif activity.emoji:
            c_status = f"Custom: {activity.emoji}"
        elif activity.name:
            c_status = f"Custom: {activity.name}"
        return c_status, discord.ActivityType.custom

    def handle_playing(self, user: discord.Member):
        p_acts = [c for c in user.activities if c.type == discord.ActivityType.playing]
        if not p_acts:
            return None, discord.ActivityType.playing
        p_act = p_acts[0]
        act = f"Playing: {p_act.name}"
        return act, discord.ActivityType.playing

    def handle_streaming(self, user: discord.Member):
        s_acts = [c for c in user.activities if c.type == discord.ActivityType.streaming]
        if not s_acts:
            return None, discord.ActivityType.streaming
        s_act = s_acts[0]
        if isinstance(s_act, discord.Streaming) and s_act.name:
            act = "Streaming: [{name}{sep}{game}]({url})".format(
                name=discord.utils.escape_markdown(s_act.name),
                sep=" | " if s_act.game else "",
                game=discord.utils.escape_markdown(s_act.game) if s_act.game else "",
                url=s_act.url,
            )
        else:
            act = f"Streaming: {s_act.name}"
        return act, discord.ActivityType.streaming

    def handle_listening(self, user: discord.Member):
        l_acts = [c for c in user.activities if c.type == discord.ActivityType.listening]
        if not l_acts:
            return None, discord.ActivityType.listening
        l_act = l_acts[0]
        if isinstance(l_act, discord.Spotify):
            act = "Listening: [{title}{sep}{artist}]({url})".format(
                title=discord.utils.escape_markdown(l_act.title),
                sep=" | " if l_act.artist else "",
                artist=(discord.utils.escape_markdown(l_act.artist) if l_act.artist else ""),
                url=f"https://open.spotify.com/track/{l_act.track_id}",
            )
        else:
            act = f"Listening: {l_act.name}"
        return act, discord.ActivityType.listening

    def handle_watching(self, user: discord.Member):
        w_acts = [c for c in user.activities if c.type == discord.ActivityType.watching]
        if not w_acts:
            return None, discord.ActivityType.watching
        w_act = w_acts[0]
        act = f"Watching: {w_act.name}"
        return act, discord.ActivityType.watching

    def handle_competing(self, user: discord.Member):
        w_acts = [c for c in user.activities if c.type == discord.ActivityType.competing]
        if not w_acts:
            return None, discord.ActivityType.competing
        w_act = w_acts[0]
        act = f"Competing in: {w_act.name}"
        return act, discord.ActivityType.competing

    def get_status_string(self, user: discord.Member):
        string = ""
        for a in [
            self.handle_custom(user),
            self.handle_playing(user),
            self.handle_listening(user),
            self.handle_streaming(user),
            self.handle_watching(user),
            self.handle_competing(user),
        ]:
            status_string, _status_type = a
            if status_string is None:
                continue
            string += f"{status_string}\n"
        return string
