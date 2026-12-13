"""`/dev refreshcache`, driven through discord.py with no Discord connection, against an RSC API on a local port."""

import asyncio
import logging
import shutil
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import asyncpg
import ballchasing
import discord
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pydantic import SecretStr
from sqlalchemy.engine import URL

from rsc.ballchasing import groups
from rsc.bot import DEV_EXTENSION, RSCBot
from rsc.config import BotSettings
from rsc.const import RSC_COG_NAME
from rsc.core import RSC
from rsc.db import GuildSettings
from rsc.llm import rulebook
from rsc.llm.agent.cache import cache_key

from .discord_wire import Card, Wire, connect_wire, deliver_interaction, discord_lists, running_commands, slash_command

OWNER_ID = 1001
MEMBER_ID = 2002
STAFF_ID = 3003
TOKEN = "the-discord-token"

GREEN, RED = discord.Colour.green(), discord.Colour.red()
REFRESHED_FOOTNOTE = (
    "-# Also read again: settings and rulebooks. Dropped until next use: permission checks, LLM tool answers, "
    "Ballchasing groups, the `/reportmatch` link."
)
FAILED_INTRO = "Not everything could be read again. Whatever was not refreshed keeps the value it had."
FAILED_FOOTNOTE = "-# The log has each error in full."


@dataclass(frozen=True)
class Server:
    """A Discord server the bot is in, and the league its settings point at."""

    id: int
    name: str
    league: int = 0
    key: str = ""


OCEAN = Server(22, "Ocean League", league=1, key="ocean-api-key")
DESERT = Server(33, "Desert League", league=2, key="desert-api-key")
# A server nobody has set up. It has no API url, no key and no league.
LOBBY = Server(44, "Lobby")
SPARE_LEAGUE = 3


@dataclass
class League:
    """What the API holds for one league. A test changes it, and a refresh should then show the change."""

    tiers: list[str]
    franchises: list[str]
    teams: list[str]
    seasons: int = 1
    # The staff positions of STAFF_ID, as the API names them.
    positions: list[str] = field(default_factory=list)
    # When set, every read of this league is answered 403 with this message.
    refused: str | None = None
    # Endpoints that answer with rows the client cannot parse.
    garbled: set[str] = field(default_factory=set)


def _error(status: int, code: str, message: str) -> web.Response:
    return web.json_response({"message": message, "extra": {}, "type": "Error", "status_code": status, "code": code}, status=status)


class Api:
    """The RSC API as the bot's real client sees it: list endpoints filtered by `league`."""

    def __init__(self) -> None:
        self.url = ""
        self.leagues: dict[int, League] = {}
        # (endpoint, league) for every request, in the order they arrived.
        self.reads: list[tuple[str, int]] = []
        # While set, every request waits here before it is answered.
        self.hold: asyncio.Event | None = None
        self._in_flight: dict[tuple[str, int], int] = {}
        # The most requests for one endpoint of one league that were in flight together.
        self.peak = 0
        self._arrived = asyncio.Event()

    def routes(self) -> list[web.RouteDef]:
        return [
            web.get(
                "/api/v1/tiers/",
                self._lists("tiers", lambda league: [_tier(n, name, len(league.tiers) - n) for n, name in enumerate(league.tiers)]),
            ),
            web.get(
                "/api/v1/franchises/",
                self._lists("franchises", lambda league: [_franchise(n, name) for n, name in enumerate(league.franchises)]),
            ),
            web.get("/api/v1/teams/", self._lists("teams", lambda league: [_team(n, name) for n, name in enumerate(league.teams)])),
            web.get(
                "/api/v1/seasons/", self._lists("seasons", lambda league: [_season(number) for number in range(1, league.seasons + 1)])
            ),
            web.get(
                "/api/v1/members/{member}/elevated_roles/",
                self._lists("elevated_roles", lambda league: [_position(p) for p in league.positions]),
            ),
        ]

    def _lists(self, endpoint: str, rows: Any) -> Any:
        async def handler(request: web.Request) -> web.Response:
            read = (endpoint, int(request.query["league"]))
            self.reads.append(read)
            self._in_flight[read] = self._in_flight.get(read, 0) + 1
            self.peak = max(self.peak, self._in_flight[read])
            self._arrived.set()
            try:
                if self.hold is not None:
                    await self.hold.wait()
                league = self.leagues[read[1]]
                if league.refused is not None:
                    return _error(403, "permission_denied", league.refused)
                if endpoint in league.garbled:
                    return web.json_response([{"id": "not a number"}])
                return web.json_response(rows(league))
            finally:
                self._in_flight[read] -= 1

        return handler

    async def reading(self) -> None:
        """Wait until a request is in flight. With `hold` set it stays there, so a refresh is then part way through."""
        async with asyncio.timeout(5):
            while not any(self._in_flight.values()):
                self._arrived.clear()
                await self._arrived.wait()


def _tier(number: int, name: str, position: int) -> Any:
    return {"id": number, "name": name, "position": position}


def _franchise(number: int, name: str) -> Any:
    return {
        "id": number,
        "name": name,
        "prefix": name[:3].upper(),
        "gm": None,
        "agms": [],
        "league": 1,
        "tiers": [],
        "active": True,
        "teams": [],
        "logo": None,
    }


def _team(number: int, name: str) -> Any:
    return {
        "id": number,
        "team_season_id": number,
        "name": name,
        "franchise": {"id": 0, "gm": None, "name": "A franchise"},
        "tier": _tier(0, "A tier", 1),
    }


def _season(number: int) -> Any:
    dates = ("start_date", "end_date", "preseason_start_date", "regular_season_start", "regular_season_end", "signup_close", "signups_open", "draft_date")
    return {
        "id": 100 + number,
        "number": number,
        "league": {"id": 1, "name": "A league"},
        "season_tier_data": [],
        "current": False,
    } | dict.fromkeys(dates)


def _position(name: str) -> Any:
    return {
        "id": 1,
        "member": {"rsc_id": "RSC000001", "discord_id": STAFF_ID},
        "league": {"id": 1, "name": "A league", "guild_id": 1},
        "position": name,
        "arbiter": False,
        "project_role": "staff",
        "franchise_id": None,
    }


def _guild(server: Server) -> Any:
    """What the gateway sends for a server when the bot connects."""
    everyone = {
        "id": str(server.id),
        "name": "@everyone",
        "permissions": "0",
        "position": 0,
        "color": 0,
        "hoist": False,
        "mentionable": False,
    }
    return {
        "id": str(server.id),
        "name": server.name,
        "owner_id": str(OWNER_ID),
        "member_count": 0,
        "roles": [everyone],
        "channels": [],
        "members": [],
    }


def _dsn(url: URL) -> str:
    return url.render_as_string(hide_password=False)


def _settings(database_url: str, tmp_path) -> BotSettings:
    return BotSettings(
        discord_token=SecretStr(TOKEN),
        database_url=SecretStr(database_url),
        owner_ids=frozenset({OWNER_ID}),
        web_host="127.0.0.1",
        web_port=0,
        state_directory=tmp_path,
        _env_file=None,
    )


@pytest.fixture
async def api():
    api = Api()
    api.leagues = {
        OCEAN.league: League(
            tiers=["Premier", "Elite"], franchises=["Sharks", "Whales"], teams=["Fins", "Flukes"], seasons=2, positions=["Numbers"]
        ),
        DESERT.league: League(tiers=["Master"], franchises=["Camels"], teams=["Dunes"]),
        SPARE_LEAGUE: League(tiers=["Spare tier"], franchises=["Spare franchise"], teams=["Spare team"]),
    }
    app = web.Application()
    app.add_routes(api.routes())
    async with TestServer(app) as server:
        api.url = str(server.make_url("/api/v1"))
        yield api


async def _join(bot: RSCBot, api: Api, server: Server) -> None:
    """Put the bot in a server, with the settings an owner would have saved there."""
    bot._connection._add_guild_from_data(_guild(server))
    if server.key:
        await bot.store.settings.update(
            GuildSettings, server.id, lambda s: s.replace(api_url=api.url, api_key=server.key, league=server.league)
        )


@pytest.fixture
async def bot(migrated_url, api, tmp_path):
    """A bot in three servers, taken through its real startup: the cog loads, and then a ready fills the caches."""
    bot = RSCBot(_settings(_dsn(migrated_url), tmp_path))
    async with bot:
        await bot.setup_hook()
        for server in (OCEAN, DESERT, LOBBY):
            await _join(bot, api, server)
        await _cog(bot).on_ready()
        yield bot


def _cog(bot: RSCBot) -> RSC:
    cog = bot.get_cog(RSC_COG_NAME)
    assert isinstance(cog, RSC)
    return cog


def _guild_of(bot: RSCBot, server: Server) -> discord.Guild:
    guild = bot.get_guild(server.id)
    assert guild is not None
    return guild


def _refresh(user_id: int = OWNER_ID) -> Any:
    return slash_command("dev", "refreshcache", user_id=user_id)


async def _offered(bot: RSCBot, wire: Wire, name: str, subcommand: str | None = None, *, option: str, server: Server) -> list[str]:
    """What autocomplete offers a member of `server` who has typed nothing yet into `option` of `/name [subcommand]`."""
    payload = slash_command(name, subcommand, user_id=MEMBER_ID, options={option: ""}, guild_permissions=discord.Permissions.none())
    payload |= {"type": 4, "guild_id": str(server.id)}
    options = payload["data"]["options"][0]["options"] if subcommand else payload["data"]["options"]
    options[0]["focused"] = True
    # Not deliver_interaction, which would also wait for a refresh that a test is holding part way.
    others = running_commands()
    bot._connection.parse_interaction_create(payload)
    await asyncio.wait(running_commands() - others)
    return [choice["name"] for choice in wire.to("/callback")[-1].message["choices"]]


async def _names(bot: RSCBot, wire: Wire, server: Server) -> dict[str, list[str]]:
    """The tier, franchise and team names the bot holds for a server, as three commands offer them."""
    return {
        "tiers": await _offered(bot, wire, "freeagents", option="tier", server=server),
        "franchises": await _offered(bot, wire, "teams", "franchise", option="franchise", server=server),
        "teams": await _offered(bot, wire, "roster", option="team", server=server),
    }


OCEAN_AT_START = {"tiers": ["Premier", "Elite"], "franchises": ["Sharks", "Whales"], "teams": ["Fins", "Flukes"]}
DESERT_AT_START = {"tiers": ["Master"], "franchises": ["Camels"], "teams": ["Dunes"]}
OCEAN_BLOCK = "**Ocean League**\n2 tiers · 2 franchises · 2 teams · 2 seasons"
DESERT_BLOCK = "**Desert League**\n1 tier · 1 franchise · 1 team · 1 season"
LOBBY_BLOCK = "**Lobby**\nNothing to load. This server has not set an API url and key."


class TestRefresh:
    async def test_startup_fills_the_caches_the_tests_then_change(self, bot, monkeypatch):
        wire = connect_wire(bot, monkeypatch)

        assert await _names(bot, wire, OCEAN) == OCEAN_AT_START
        assert await _names(bot, wire, DESERT) == DESERT_AT_START

    async def test_an_owner_refreshes_and_commands_offer_what_the_api_now_holds(self, bot, api, monkeypatch):
        wire = connect_wire(bot, monkeypatch)
        api.leagues[OCEAN.league] = League(
            tiers=["Premier", "Master", "Elite"], franchises=["Orcas"], teams=["Fins", "Pods", "Tails"], seasons=3
        )

        await deliver_interaction(bot, _refresh())

        (deferred,) = wire.to("/callback")
        assert not discord.MessageFlags._from_value(deferred.message.get("flags", 0)).ephemeral
        (reply,) = wire.to("/webhooks/")
        assert reply.card == Card(
            title="Caches refreshed",
            body=(
                "The bot read its caches again for **3 servers**.",
                f"**Ocean League**\n3 tiers · 1 franchise · 3 teams · 3 seasons\n\n{DESERT_BLOCK}\n\n{LOBBY_BLOCK}",
                REFRESHED_FOOTNOTE,
            ),
            colour=GREEN,
            ephemeral=False,
        )
        assert await _names(bot, wire, OCEAN) == {
            "tiers": ["Premier", "Master", "Elite"],
            "franchises": ["Orcas"],
            "teams": ["Fins", "Pods", "Tails"],
        }
        assert await _names(bot, wire, DESERT) == DESERT_AT_START

    async def test_while_a_refresh_runs_commands_still_offer_the_names_from_before_it(self, bot, api, monkeypatch):
        wire = connect_wire(bot, monkeypatch)
        api.leagues[OCEAN.league] = League(tiers=["Changed"], franchises=["Changed"], teams=["Changed"])
        api.hold = asyncio.Event()
        bot._connection.parse_interaction_create(_refresh())
        await api.reading()
        refresh = running_commands()

        during = await _names(bot, wire, OCEAN)
        api.hold.set()
        await asyncio.wait(refresh)

        assert during == OCEAN_AT_START
        assert (await _names(bot, wire, OCEAN))["tiers"] == ["Changed"]

    async def test_a_non_owner_is_refused_and_nothing_is_read(self, bot, api, monkeypatch):
        wire = connect_wire(bot, monkeypatch)
        api.leagues[OCEAN.league].tiers = ["Changed"]
        api.reads.clear()

        await deliver_interaction(bot, _refresh(MEMBER_ID))

        (reply,) = wire.sent
        assert reply.message["content"] == "You are not permitted to use this command."
        assert reply.message["flags"] == discord.MessageFlags(ephemeral=True).value
        assert api.reads == []
        assert await _names(bot, wire, OCEAN) == OCEAN_AT_START

    async def test_a_server_that_fails_keeps_its_names_and_the_card_is_red_with_the_reason(self, bot, api, monkeypatch):
        wire = connect_wire(bot, monkeypatch)
        api.leagues[OCEAN.league].tiers = ["Premier"]
        api.leagues[DESERT.league] = League(
            tiers=["Gone"], franchises=["Gone"], teams=["Gone"], refused="This key may not read the league."
        )

        await deliver_interaction(bot, _refresh())

        (reply,) = wire.to("/webhooks/")
        assert reply.card == Card(
            title="Cache refresh failed",
            body=(
                FAILED_INTRO,
                (
                    "**Desert League** failed\nNot refreshed: tiers, franchises, teams, seasons\n"
                    "> ApiError: [403] permission\\_denied: This key may not read the league.\n\n"
                    f"**Ocean League**\n1 tier · 2 franchises · 2 teams · 2 seasons\n\n{LOBBY_BLOCK}"
                ),
                FAILED_FOOTNOTE,
            ),
            colour=RED,
            ephemeral=False,
        )
        assert await _names(bot, wire, DESERT) == DESERT_AT_START
        assert (await _names(bot, wire, OCEAN))["tiers"] == ["Premier"]

    async def test_one_read_that_fails_leaves_that_cache_alone_and_the_others_load(self, bot, api, monkeypatch):
        wire = connect_wire(bot, monkeypatch)
        api.leagues[DESERT.league] = League(tiers=["Master", "Elite"], franchises=["Camels", "Foxes"], teams=["Oasis"], garbled={"teams"})

        await deliver_interaction(bot, _refresh())

        (reply,) = wire.to("/webhooks/")
        desert, _, _ = reply.card.body[1].split("\n\n")
        title, loaded, not_refreshed, _ = desert.split("\n")
        assert (reply.card.title, reply.card.colour) == ("Cache refresh failed", RED)
        assert (title, loaded, not_refreshed) == ("**Desert League** failed", "2 tiers · 2 franchises · 1 season", "Not refreshed: teams")
        assert await _names(bot, wire, DESERT) == {"tiers": ["Master", "Elite"], "franchises": ["Camels", "Foxes"], "teams": ["Dunes"]}

    async def test_no_secret_reaches_the_card(self, bot, api, monkeypatch):
        wire = connect_wire(bot, monkeypatch)
        api.leagues[DESERT.league].refused = f"{DESERT.key} is not the key for this league, and {TOKEN} is not one either."

        await deliver_interaction(bot, _refresh())

        (reply,) = wire.to("/webhooks/")
        assert (
            "> ApiError: [403] permission\\_denied: [redacted] is not the key for this league, and [redacted] is not one either."
            in reply.card.body[1]
        )
        assert DESERT.key not in str(reply.body)
        assert TOKEN not in str(reply.body)

    async def test_an_error_that_holds_a_mention_pings_nobody(self, bot, api, monkeypatch):
        wire = connect_wire(bot, monkeypatch)
        api.leagues[DESERT.league].refused = f"Ask <@{OWNER_ID}> or @everyone for a key."

        await deliver_interaction(bot, _refresh())

        (reply,) = wire.to("/webhooks/")
        assert f"<@{OWNER_ID}>" in reply.card.body[1]
        assert reply.message["allowed_mentions"] == {"parse": []}

    async def test_a_card_for_more_servers_than_fit_shows_the_failed_ones_and_counts_the_rest(self, bot, api, monkeypatch):
        wire = connect_wire(bot, monkeypatch)
        api.leagues[DESERT.league].refused = "No. " * 100
        for number in range(40):
            await _join(
                bot, api, Server(500 + number, f"A server with quite a long name, number {number}", league=OCEAN.league, key="another-key")
            )

        await deliver_interaction(bot, _refresh())

        (reply,) = wire.to("/webhooks/")
        listing = reply.card.body[1]
        assert listing.startswith("**Desert League** failed\n")
        assert sum(map(len, reply.card.body)) + len(reply.card.title) < 4000
        shown = listing.count("**") // 2
        assert listing.endswith(f"\n\n-# And {43 - shown} more. The log names every server.")
        assert 10 < shown < 43

    async def test_a_second_refresh_while_one_runs_is_told_so_and_reads_nothing(self, bot, api, monkeypatch):
        wire = connect_wire(bot, monkeypatch)
        api.reads.clear()
        api.hold = asyncio.Event()
        bot._connection.parse_interaction_create(_refresh())
        await api.reading()
        first = running_commands()

        bot._connection.parse_interaction_create(_refresh())
        _, second = await wire.wait_for("/callback", count=2)
        api.hold.set()
        await asyncio.wait(first)

        assert second.card == Card(
            title="Already refreshing",
            body=("A cache refresh is running. Its own message shows the result.",),
            colour=RED,
            ephemeral=True,
        )
        assert len(wire.to("/webhooks/")) == 1
        assert api.reads.count(("tiers", OCEAN.league)) == 1

    async def test_a_ready_that_arrives_during_a_refresh_waits_for_it(self, bot, api, monkeypatch):
        connect_wire(bot, monkeypatch)
        api.reads.clear()
        api.hold = asyncio.Event()
        bot._connection.parse_interaction_create(_refresh())
        await api.reading()

        ready = asyncio.create_task(_cog(bot).on_ready())
        # Long enough for the ready to reach the API on this machine, if nothing made it wait.
        await asyncio.sleep(0.3)
        held = list(api.reads)
        api.hold.set()
        await asyncio.wait({ready, *running_commands()})

        assert held.count(("tiers", OCEAN.league)) == 1
        assert api.reads.count(("tiers", OCEAN.league)) == 2
        assert api.peak == 1

    async def test_the_log_says_who_refreshed_and_what_each_server_loaded(self, bot, api, monkeypatch, caplog):
        connect_wire(bot, monkeypatch)
        api.leagues[DESERT.league].refused = "No."

        with caplog.at_level(logging.INFO, logger="rsc.dev"):
            await deliver_interaction(bot, _refresh())

        assert [record.getMessage() for record in caplog.records if record.name == "rsc.dev"] == [
            f"Cache refresh started by user {OWNER_ID}.",
            (
                f"Cache refresh for user {OWNER_ID} finished with failures. Servers: "
                "Ocean League loaded 2 tiers, 2 franchises, 2 teams, 2 seasons; "
                "Desert League failed (tiers, franchises, teams, seasons); "
                "Lobby loaded nothing."
            ),
        ]

    async def test_a_clean_refresh_is_logged_as_finished(self, bot, monkeypatch, caplog):
        connect_wire(bot, monkeypatch)

        with caplog.at_level(logging.INFO, logger="rsc.dev"):
            await deliver_interaction(bot, _refresh())

        _, finished = (record.getMessage() for record in caplog.records if record.name == "rsc.dev")
        assert finished.startswith(f"Cache refresh for user {OWNER_ID} finished. Servers: Ocean League loaded 2 tiers")


class TestWhatElseIsReadAgain:
    async def test_settings_another_program_wrote_are_used_at_once(self, bot, migrated_url, monkeypatch):
        wire = connect_wire(bot, monkeypatch)
        database = await asyncpg.connect(_dsn(migrated_url.set(drivername="postgresql")))
        try:
            await database.execute(
                "UPDATE guild_settings SET doc = doc || $1::jsonb WHERE guild_id = $2 AND kind = 'guild'",
                f'{{"league": {SPARE_LEAGUE}}}',
                OCEAN.id,
            )
        finally:
            await database.close()

        await deliver_interaction(bot, _refresh())

        assert await _names(bot, wire, OCEAN) == {"tiers": ["Spare tier"], "franchises": ["Spare franchise"], "teams": ["Spare team"]}

    async def test_an_edited_rule_file_is_parsed_again(self, bot, monkeypatch, tmp_path):
        connect_wire(bot, monkeypatch)
        book = next(book for book, name in rulebook.RULEBOOK_FILES.items() if name == "Behavioral Rules.md")
        rules = shutil.copytree(rulebook.RULES_PATH, tmp_path / "rules")
        behaviour = rules / "Behavioral Rules.md"
        behaviour.write_text(
            behaviour.read_text(encoding="utf-8").replace("1.1.5 Speak English.", "1.1.5 Speak English to the zebracorn."), encoding="utf-8"
        )
        try:
            with monkeypatch.context() as patch:
                patch.setattr(rulebook, "RULES_PATH", rules)
                before = rulebook.render_rule(book, "1.1.5")

                await deliver_interaction(bot, _refresh())

                after = rulebook.render_rule(book, "1.1.5")
        finally:
            await rulebook.load_rulebooks(force=True)

        assert before is not None and "zebracorn" not in before
        assert after is not None and "zebracorn" in after

    async def test_rule_files_that_cannot_be_read_turn_the_card_red_and_the_old_rules_still_answer(self, bot, api, monkeypatch, tmp_path):
        wire = connect_wire(bot, monkeypatch)
        api.leagues[OCEAN.league].tiers = ["Premier"]
        book = next(iter(rulebook.RULEBOOK_FILES))
        monkeypatch.setattr(rulebook, "RULES_PATH", tmp_path / "no-rules-here")

        await deliver_interaction(bot, _refresh())

        (reply,) = wire.to("/webhooks/")
        shared, ocean, _, _ = reply.card.body[1].split("\n\n")
        assert (reply.card.title, reply.card.colour) == ("Cache refresh failed", RED)
        assert shared.startswith("**Shared by every server** failed\nNot refreshed: rulebooks\n> FileNotFoundError: ")
        assert ocean == "**Ocean League**\n1 tier · 2 franchises · 2 teams · 2 seasons"
        assert rulebook.render_book(book)

    async def test_settings_that_cannot_be_read_turn_the_card_red_and_the_servers_still_refresh(self, bot, api, monkeypatch):
        wire = connect_wire(bot, monkeypatch)
        api.leagues[OCEAN.league].tiers = ["Premier"]

        async def database_is_down() -> None:
            raise ConnectionRefusedError("the database is down")

        monkeypatch.setattr(bot.store.settings, "refresh", database_is_down)

        await deliver_interaction(bot, _refresh())

        (reply,) = wire.to("/webhooks/")
        shared, ocean, _, _ = reply.card.body[1].split("\n\n")
        assert (reply.card.title, reply.card.colour) == ("Cache refresh failed", RED)
        assert shared == "**Shared by every server** failed\nNot refreshed: settings\n> ConnectionRefusedError: the database is down"
        assert ocean == "**Ocean League**\n1 tier · 2 franchises · 2 teams · 2 seasons"

    async def test_the_live_emoji_is_found_when_startup_could_not_find_it(self, bot, monkeypatch):
        connect_wire(bot, monkeypatch)
        before = _cog(bot).live_emoji()

        await deliver_interaction(bot, _refresh())

        assert before == ""
        assert _cog(bot).live_emoji() == "<a:live:900>"


class TestWhatIsLookedUpAgainOnNextUse:
    """These fill on first use and are otherwise kept for minutes or for good. A refresh empties them for a server that refreshed."""

    async def _staff_positions(self, bot: RSCBot, server: Server) -> frozenset[str]:
        return await _cog(bot).elevated_positions(_guild_of(bot, server), STAFF_ID)

    async def test_a_permission_check_asks_the_api_again(self, bot, api, monkeypatch):
        connect_wire(bot, monkeypatch)
        held = await self._staff_positions(bot, OCEAN)
        api.leagues[OCEAN.league].positions = []
        remembered = await self._staff_positions(bot, OCEAN)

        await deliver_interaction(bot, _refresh())

        assert (held, remembered) == ({"NUMS"}, {"NUMS"})
        assert await self._staff_positions(bot, OCEAN) == frozenset()

    async def test_a_server_that_fails_keeps_its_permission_answers(self, bot, api, monkeypatch):
        connect_wire(bot, monkeypatch)
        await self._staff_positions(bot, OCEAN)
        api.leagues[OCEAN.league].refused = "No."

        await deliver_interaction(bot, _refresh())

        assert await self._staff_positions(bot, OCEAN) == {"NUMS"}

    async def test_the_reportmatch_link_is_looked_up_again(self, bot, monkeypatch):
        wire = connect_wire(bot, monkeypatch)
        guild = _guild_of(bot, OCEAN)
        unsynced = await _cog(bot).reportmatch_mention(guild)
        wire.commands = discord_lists("reportmatch")
        remembered = await _cog(bot).reportmatch_mention(guild)

        await deliver_interaction(bot, _refresh())

        assert (unsynced, remembered) == ("`/reportmatch`", "`/reportmatch`")
        assert await _cog(bot).reportmatch_mention(guild) == "</reportmatch:1>"

    async def test_an_llm_tool_answer_is_fetched_again(self, bot, monkeypatch):
        connect_wire(bot, monkeypatch)
        answers = iter(["old tiers", "new tiers", "newer tiers"])

        async def fetch() -> str:
            return next(answers)

        async def tool_answer(server: Server) -> str:
            return await _cog(bot)._llm_tool_cache.get_or_fetch(cache_key(server.id, "list_tiers", {}), fetch)

        first, remembered = await tool_answer(OCEAN), await tool_answer(OCEAN)

        await deliver_interaction(bot, _refresh())

        assert (first, remembered) == ("old tiers", "old tiers")
        assert await tool_answer(OCEAN) == "new tiers"

    async def test_a_ballchasing_group_is_searched_for_again(self, bot, monkeypatch):
        connect_wire(bot, monkeypatch)
        on_ballchasing = {"Match Day 01": "old-group"}

        async def get_groups(group: str, name: str | None):
            for group_name, group_id in on_ballchasing.items():
                yield SimpleNamespace(name=group_name, id=group_id)

        # Building the client opens no connection. Only its listing of groups is replaced.
        client = ballchasing.Api(auth_key="not-a-key")
        monkeypatch.setattr(client, "get_groups", get_groups)

        async def match_group() -> str:
            cache = _cog(bot)._bc_group_cache.setdefault(OCEAN.id, {})
            return await groups.find_or_create_group(client, name="Match Day 01", parent="top", cache=cache)

        first = await match_group()
        on_ballchasing["Match Day 01"] = "new-group"
        remembered = await match_group()

        await deliver_interaction(bot, _refresh())

        assert (first, remembered) == ("old-group", "old-group")
        assert await match_group() == "new-group"


class TestWithoutTheCog:
    async def test_a_bot_with_only_the_dev_commands_says_there_is_nothing_to_refresh(self, tmp_path, monkeypatch, caplog):
        bot = RSCBot(_settings("postgresql://offline.invalid/offline", tmp_path))
        async with bot:
            await bot.load_extension(DEV_EXTENSION)
            wire = connect_wire(bot, monkeypatch)

            with caplog.at_level(logging.INFO, logger="rsc.dev"):
                await deliver_interaction(bot, _refresh())

        (reply,) = wire.to("/webhooks/")
        assert reply.card == Card(
            title="Nothing to refresh",
            body=(
                "The RSC cog is not loaded, so the bot holds no caches. Only the `/dev` commands are running.",
                "Fix the cog and restart the bot. The log from the last start says why it did not load.",
            ),
            colour=RED,
            ephemeral=False,
        )
        assert caplog.records[-1].getMessage() == f"Cache refresh for user {OWNER_ID} did nothing. The RSC cog is not loaded."
