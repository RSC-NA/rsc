"""Post, DM and finish the lobby card for combines and Dev League matches.

Both runners use these. Each lobby's card and message ids are kept in the
`LobbyBook` of its system, keyed by lobby id, so teardown can redraw the channel
post and every player's DM as Final, even after a restart.
"""

import logging
from datetime import datetime
from typing import TYPE_CHECKING

import discord

from rsc.combines.models import CombinesLobby
from rsc.combines.views import LobbyCard, LobbyScore
from rsc.db.state.lobbies import LobbyBook, LobbyDm, LobbyKind, LobbyRecord, LobbyTeam
from rsc.utils.dm import DMOutcome

if TYPE_CHECKING:
    from rsc.abc import RSCMixIn

log = logging.getLogger("red.rsc.combines.lobby")

# Every player named on the card is pinged; nothing else is
LOBBY_MENTIONS = discord.AllowedMentions(everyone=False, roles=False, users=True)


def lobby_card(
    guild: discord.Guild,
    lobby: CombinesLobby,
    *,
    kind: LobbyKind,
    channels: list[discord.VoiceChannel],
    match_url: str,
    started_at: datetime,
) -> LobbyCard:
    def players(team: list) -> tuple[str, ...]:
        return tuple(
            m.mention if p.discord_id and (m := guild.get_member(p.discord_id)) else discord.utils.escape_markdown(p.label) for p in team
        )

    home_vc, away_vc = channels
    return LobbyCard(
        kind=kind,
        lobby_id=lobby.id,
        tier=lobby.tier,
        lobby_name=lobby.lobby_user,
        lobby_pass=lobby.lobby_pass,
        home=players(lobby.home),
        away=players(lobby.away),
        lobby_maker=discord.utils.escape_markdown(lobby.home[0].label) if lobby.home else None,
        home_vc_url=home_vc.jump_url,
        away_vc_url=away_vc.jump_url,
        match_url=match_url,
        started_at=started_at,
    )


async def post_lobby(
    cog: "RSCMixIn",
    guild: discord.Guild,
    lobby: CombinesLobby,
    card: LobbyCard,
    channel: discord.TextChannel,
    book: LobbyBook[LobbyCard],
    active: set[tuple[int, int]],
) -> discord.Message:
    """Send the card to `channel`, remember it, and queue a DM copy for each player."""
    msg = await channel.send(view=card.render(live_emoji=cog.live_emoji()), allowed_mentions=LOBBY_MENTIONS)

    # The executor is a player who can read the lobby from the combines API, to fetch the final score
    executor_id = next((p.discord_id for p in [*lobby.home, *lobby.away] if p.discord_id), None)
    await book.save(guild.id, LobbyRecord(card, channel.id, msg.id, executor_id))

    key = (guild.id, card.lobby_id)
    for team, roster in ((LobbyTeam.HOME, lobby.home), (LobbyTeam.AWAY, lobby.away)):
        for index, player in enumerate(roster):
            member = guild.get_member(player.discord_id) if player.discord_id else None
            if not member:
                continue
            makes_lobby = team is LobbyTeam.HOME and index == 0
            # Urgent, so a mass DM already running doesn't hold back the lobby details
            await cog._dm_helper.enqueue(
                member,
                view=card.render(live_emoji=cog.live_emoji(), viewer=team, viewer_makes_lobby=makes_lobby),
                precheck=_still_active(active, key),
                on_result=_record_dm(book, guild.id, card, team),
                urgent=True,
            )
    return msg


def _still_active(active: set[tuple[int, int]], key: tuple[int, int]):
    async def check() -> bool:
        # A DM still queued when the match ends would only show stale lobby details
        return key in active

    return check


def _record_dm(book: LobbyBook[LobbyCard], guild_id: int, card: LobbyCard, team: LobbyTeam):
    async def record(outcome: DMOutcome, msg: discord.Message | None) -> None:
        if outcome is not DMOutcome.SENT or msg is None:
            return
        if await book.record_dm(guild_id, card.lobby_id, LobbyDm(msg.channel.id, msg.id, team)):
            return
        # The match ended while this DM was in flight, so it missed teardown's edit
        try:
            await msg.edit(view=card.render(viewer=team, final=True))
        except discord.HTTPException as exc:
            log.debug(f"Unable to mark a late lobby DM final: {exc}")

    return record


async def finish_lobby(
    cog: "RSCMixIn",
    book: LobbyBook[LobbyCard],
    guild_id: int,
    entry: LobbyRecord[LobbyCard],
    score: LobbyScore | None,
) -> None:
    """Forget the lobby, then redraw the channel post and every DM as Final."""
    card = entry.card
    # DMs sent since `entry` was loaded must be edited too, so take the list `finish` returns
    finished = await book.finish(guild_id, card.lobby_id)
    dms = finished.dms if finished else entry.dms

    channel = cog.bot.get_partial_messageable(entry.channel_id)
    try:
        await channel.get_partial_message(entry.message_id).edit(view=card.render(final=True, score=score))
    except discord.HTTPException as exc:
        log.warning(f"Unable to mark lobby {card.lobby_id} final: {exc}")

    for sent in dms:
        dm = cog.bot.get_partial_messageable(sent.channel_id, type=discord.ChannelType.private)
        try:
            await dm.get_partial_message(sent.message_id).edit(view=card.render(viewer=sent.team, final=True, score=score))
        except discord.HTTPException as exc:
            log.debug(f"Unable to mark a lobby {card.lobby_id} DM final: {exc}")
