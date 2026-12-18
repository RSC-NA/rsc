"""A sync that renames a member keeps the accolades they show, however many times it runs.

The sync writes `f"{prefix} | {name} {accolades}"` and counts the accolades off
the nickname it replaces. Accolade emoji that are part of the name are not
accolades, or every sync would append them again.
"""

from rscapi.models.franchise_gm import FranchiseGM

from rsc import const
from rsc.enums import Status
from rsc.transactions.roles import update_league_player_discord

from .sync_fakes import MEMBER_ID, TIERS, franchise_list, league_player, sync_guild, sync_member

TROPHY = const.TROPHY_EMOJI
STAR = const.STAR_EMOJI


async def sync_twice(nick: str, **kwargs) -> list[str]:
    member = sync_member(sync_guild(), held=[const.LEAGUE_ROLE], nick=nick)
    seen = []
    for _ in range(2):
        await update_league_player_discord(guild=member.guild, player=member, tiers=TIERS, **kwargs)
        seen.append(member.display_name)
    return seen


async def test_a_free_agent_keeps_one_trophy():
    seen = await sync_twice(f"OCE | nickm {TROPHY}", league_player=league_player(Status.FREE_AGENT), gm_franchise=None, agm_franchise=None)

    assert seen == [f"FA | nickm {TROPHY}"] * 2


async def test_accolade_emoji_in_an_rsc_name_are_not_appended_again():
    name = f"{STAR}Jaden_6{STAR}"

    seen = await sync_twice(
        f"FA | {name} {TROPHY}", league_player=league_player(Status.FREE_AGENT, name=name), gm_franchise=None, agm_franchise=None
    )

    assert seen == [f"FA | {name} {TROPHY}"] * 2


async def test_an_agm_named_from_their_nickname_keeps_one_trophy():
    """The API had no name for this AGM, so the sync reads it off the nickname,
    which only loses accolades from the end."""
    gm = FranchiseGM(rsc_name="someone", discord_id=7)
    franchise = franchise_list("The Ocean", "OCE", gm, [FranchiseGM(rsc_name="", discord_id=MEMBER_ID)])

    for nick in (f"OCE | nickm {TROPHY} (sub)", f"OCE | nickm {TROPHY}\ufe0f"):
        seen = await sync_twice(nick, league_player=None, gm_franchise=None, agm_franchise=franchise)

        assert [name.count(TROPHY) for name in seen] == [1, 1], seen


async def test_an_agm_whose_nickname_is_only_a_prefix_and_accolades_gets_one_prefix():
    gm = FranchiseGM(rsc_name="someone", discord_id=7)
    franchise = franchise_list("The Ocean", "OCE", gm, [FranchiseGM(rsc_name="", discord_id=MEMBER_ID)])

    for nick in (f"OCE | {TROPHY}", f"DES | {TROPHY}"):
        seen = await sync_twice(nick, league_player=None, gm_franchise=None, agm_franchise=franchise)

        assert seen == [f"OCE | {TROPHY}"] * 2
