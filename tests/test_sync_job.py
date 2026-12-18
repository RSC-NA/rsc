from unittest.mock import AsyncMock, MagicMock

import logging
import discord
import pytest

from rsc import const
from rsc.admin.sync_job import (
    FAILURES_SHOWN,
    Failure,
    MissingPlayer,
    SyncAlreadyRunningError,
    SyncHolder,
    SyncJob,
    SyncProgress,
    SyncReport,
    hold_guild,
    summary_card,
)
from rsc.enums import Status
from rsc.transactions.roles import update_free_agent_discord
from rsc.transactions.writer import SyncKind, sync_run

from .sync_fakes import (
    MEMBER_ID,
    STAFF_ID,
    TIERS,
    discord_requests,
    forbidden,
    forget_writes,
    league_player,
    role_names,
    sync_channel,
    sync_guild,
    sync_member,
    view_text,
)

FREE_AGENT_ROLES = {const.LEAGUE_ROLE, const.FREE_AGENT_ROLE, "Premier", "PremierFA"}


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class Crash(BaseException):
    """Stands in for the bot process dying mid-run."""


def free_agents(count: int):
    guild = sync_guild()
    members = []
    for n in range(count):
        member = sync_member(guild, held=[const.DRAFT_ELIGIBLE], nick=f"DE | player{n}")
        member.id = MEMBER_ID + n
        member.mention = f"<@{member.id}>"
        members.append(member)
    return guild, [(m, league_player(Status.FREE_AGENT, name=f"player{n}")) for n, m in enumerate(members)]


async def to_free_agent(member, row):
    await update_free_agent_discord(
        guild=member.guild, player=member, league_player=row, tiers=TIERS, gm_franchise=None, agm_franchise=None
    )


def staff_press(user_id: int = STAFF_ID, *, manage_guild: bool = False) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.user = MagicMock(spec=discord.Member)
    interaction.user.id = user_id
    interaction.user.guild_permissions = discord.Permissions(manage_guild=manage_guild)
    interaction.response.edit_message = AsyncMock()
    interaction.response.send_message = AsyncMock()
    return interaction


async def posted_progress(guild, total: int, clock: Clock, *, dry_run: bool = False):
    starter = MagicMock(spec=discord.Member, id=STAFF_ID, mention=f"<@{STAFF_ID}>")
    progress = SyncProgress(SyncKind.FREE_AGENT, starter, dry_run=dry_run, clock=clock)
    channel = sync_channel(guild)
    assert await progress.post(channel, total)
    return progress, channel


async def run(job, progress=None):
    with sync_run(job.kind, job.guild) as stats:
        return await job.run(stats, progress)


class TestFailureIsolation:
    async def test_a_member_discord_refuses_is_reported_and_the_next_member_is_synced(self):
        guild, targets = free_agents(2)
        (refused, _), (synced, _) = targets
        refused.edit.side_effect = forbidden()

        report = await run(SyncJob(SyncKind.FREE_AGENT, guild, targets, to_free_agent))

        assert role_names(synced) == FREE_AGENT_ROLES
        assert synced.display_name == "FA | player1"
        assert report.failures == (Failure(refused.id, "Discord refused the change. Missing Permissions"),)
        assert report.checked == 2
        assert not report.cancelled

    async def test_a_nickname_discord_refuses_is_listed_with_the_failures(self):
        guild = sync_guild()
        member = sync_member(guild, held=[const.DRAFT_ELIGIBLE], nick="DE | player0", nickname_refused=True)
        targets = [(member, league_player(Status.FREE_AGENT, name="player0"))]

        report = await run(SyncJob(SyncKind.FREE_AGENT, guild, targets, to_free_agent))

        assert role_names(member) == FREE_AGENT_ROLES
        assert [f.member_id for f in report.failures] == [member.id]
        assert "rename" in report.failures[0].reason

    async def test_the_card_turns_red_and_lists_the_failure(self):
        guild, targets = free_agents(2)
        targets[0][0].edit.side_effect = forbidden()

        card = summary_card(await run(SyncJob(SyncKind.FREE_AGENT, guild, targets, to_free_agent)), "<@42>")

        (container,) = card.children
        assert isinstance(container, discord.ui.Container)
        assert container.accent_colour == discord.Colour.red()
        assert f"### Failures (1)\n<@{MEMBER_ID}> Discord refused the change." in view_text(card)


class TestGuildHold:
    def test_a_second_run_in_the_guild_is_refused_and_names_who_started_the_first(self):
        first = SyncHolder(SyncKind.PLAYERS, "<@42>")

        with (
            hold_guild(1, first),
            pytest.raises(SyncAlreadyRunningError) as refused,
            hold_guild(1, SyncHolder(SyncKind.FREE_AGENT, "<@7>")),
        ):
            pass

        assert refused.value.holder is first

    def test_another_guild_is_not_held(self):
        with hold_guild(1, SyncHolder(SyncKind.PLAYERS, "<@42>")), hold_guild(2, SyncHolder(SyncKind.PLAYERS, "<@42>")):
            pass

    def test_the_hold_ends_when_the_run_crashes(self):
        with pytest.raises(Crash), hold_guild(1, SyncHolder(SyncKind.PLAYERS, "<@42>")):
            raise Crash

        with hold_guild(1, SyncHolder(SyncKind.PLAYERS, "<@7>")):
            pass


class TestDryRun:
    async def test_writes_nothing_and_lists_what_a_live_run_would_change(self):
        guild, targets = free_agents(1)
        ((member, _),) = targets

        report = await run(SyncJob(SyncKind.FREE_AGENT, guild, targets, to_free_agent, dry_run=True))

        assert discord_requests(member) == 0
        assert role_names(member) == {const.DRAFT_ELIGIBLE}
        (planned,) = report.planned
        assert set(planned.added) == FREE_AGENT_ROLES
        assert planned.removed == (const.DRAFT_ELIGIBLE,)
        assert (planned.old_nick, planned.nick) == ("DE | player0", "FA | player0")
        assert report.changed == 0

        await run(SyncJob(SyncKind.FREE_AGENT, guild, targets, to_free_agent))
        assert role_names(member) == {const.DRAFT_ELIGIBLE, *planned.added} - set(planned.removed)
        assert member.display_name == planned.nick

    async def test_posts_only_the_card_and_logs_each_change_at_debug(self, caplog):
        guild, targets = free_agents(12)
        clock = Clock()
        progress, channel = await posted_progress(guild, len(targets), clock, dry_run=True)

        with caplog.at_level(logging.DEBUG, logger="rsc.admin.sync_job"):
            report = await run(SyncJob(SyncKind.FREE_AGENT, guild, targets, to_free_agent, dry_run=True, clock=clock), progress)
            await progress.finish(report)

        (card,) = channel.posted
        assert "Nothing was changed. Checked 12 of 12 members." in view_text(card.views[-1])
        assert "**Would change** 12" in view_text(card.views[-1])
        logged = [record.getMessage() for record in caplog.records if record.levelno == logging.DEBUG and "Dry run." in record.getMessage()]
        assert len(logged) == 12
        assert f"Dry run. Member {MEMBER_ID}. Adds " in logged[0]
        assert logged[0].endswith("Removes Draft Eligible. Nickname 'DE | player0' to 'FA | player0'.")
        assert f"Member {MEMBER_ID + 11}." in logged[-1]
        assert sum(discord_requests(m) for m, _ in targets) == 0

    async def test_a_live_run_logs_no_dry_run_line(self, caplog):
        guild, targets = free_agents(2)

        with caplog.at_level(logging.DEBUG, logger="rsc.admin.sync_job"):
            await run(SyncJob(SyncKind.FREE_AGENT, guild, targets, to_free_agent))

        assert [record.getMessage() for record in caplog.records if "Dry run." in record.getMessage()] == []


class TestPlayersNotInTheServer:
    MISSING = (
        MissingPlayer(300, "zed", "Free Agent"),
        MissingPlayer(None, "No Account", "Rostered"),
        MissingPlayer(138778232802508801, "Abe", "Permanent FA (Waiting)"),
    )

    async def _finished(self, missing, *, dry_run: bool):
        guild, targets = free_agents(2)
        clock = Clock()
        progress, channel = await posted_progress(guild, len(targets), clock, dry_run=dry_run)
        job = SyncJob(SyncKind.FREE_AGENT, guild, targets, to_free_agent, dry_run=dry_run, missing=missing, clock=clock)
        await progress.finish(await run(job, progress))
        return channel.posted

    @pytest.mark.parametrize("dry_run", [True, False])
    async def test_a_file_under_the_card_lists_each_player_with_their_discord_id(self, dry_run):
        card, listing = await self._finished(self.MISSING, dry_run=dry_run)

        assert "**Not in this server** 3" in view_text(card.views[-1])
        assert "Not in this server (3)" in view_text(listing.views[-1])
        (attached,) = listing.files
        assert attached.filename == "not-in-server.txt"
        assert f"attachment://{attached.filename}" in str(listing.views[-1].to_components())
        assert attached.fp.read().decode("utf-8").splitlines() == [
            "League players not in this server: 3",
            "",
            "Discord ID          Status                  Name",
            "138778232802508801  Permanent FA (Waiting)  Abe",
            "none                Rostered                No Account",
            "300                 Free Agent              zed",
        ]

    async def test_nothing_follows_the_card_when_every_player_is_in_the_server(self):
        (card,) = await self._finished((), dry_run=False)

        assert "Not in this server" not in view_text(card.views[-1])
        assert card.files == []


class TestCancel:
    async def test_the_run_stops_before_the_next_member_and_the_card_says_how_far_it_got(self):
        guild, targets = free_agents(3)
        clock = Clock()
        progress, channel = await posted_progress(guild, len(targets), clock)

        async def pressed_during_first(member, row):
            await to_free_agent(member, row)
            await progress.cancel(staff_press())

        report = await run(SyncJob(SyncKind.FREE_AGENT, guild, targets, pressed_during_first, clock=clock), progress)
        await progress.finish(report)

        assert [discord_requests(m) for m, _ in targets] == [1, 0, 0]
        assert report.cancelled
        card = channel.posted[0].views[-1]
        assert "Cancelled. Checked 1 of 3 members." in view_text(card)
        (container,) = card.children
        assert isinstance(container, discord.ui.Container)
        assert container.accent_colour == discord.Colour.red()

    async def test_only_the_starter_or_a_server_manager_can_cancel(self):
        guild, targets = free_agents(1)
        progress, _ = await posted_progress(guild, len(targets), Clock())

        bystander = staff_press(user_id=7)
        await progress.cancel(bystander)
        assert not progress.cancelled
        bystander.response.send_message.assert_awaited_once()

        await progress.cancel(staff_press(user_id=7, manage_guild=True))
        assert progress.cancelled


class TestRunAfterACrash:
    async def test_converges_without_writing_a_member_twice(self):
        guild, targets = free_agents(3)
        (first, _), (second, _), (third, _) = targets

        async def dies_at_second(member, row):
            if member is second:
                raise Crash
            await to_free_agent(member, row)

        with pytest.raises(Crash), hold_guild(guild.id, SyncHolder(SyncKind.FREE_AGENT, "<@42>")):
            await run(SyncJob(SyncKind.FREE_AGENT, guild, targets, dies_at_second))
        assert [discord_requests(m) for m, _ in targets] == [1, 0, 0]
        for member, _ in targets:
            forget_writes(member)

        with hold_guild(guild.id, SyncHolder(SyncKind.FREE_AGENT, "<@42>")):
            report = await run(SyncJob(SyncKind.FREE_AGENT, guild, targets, to_free_agent))

        assert [discord_requests(m) for m, _ in targets] == [0, 1, 1]
        assert report.changed == 2
        assert all(role_names(m) == FREE_AGENT_ROLES for m in (first, second, third))

        for member, _ in targets:
            forget_writes(member)
        again = await run(SyncJob(SyncKind.FREE_AGENT, guild, targets, to_free_agent))
        assert sum(discord_requests(m) for m, _ in targets) == 0
        assert again.changed == 0


class TestProgress:
    async def test_the_message_is_edited_at_most_once_per_interval(self):
        guild, targets = free_agents(100)
        clock = Clock()
        progress, channel = await posted_progress(guild, len(targets), clock)
        edited_at = []

        async def one_second_each(member, row):
            clock.now += 1.0
            await to_free_agent(member, row)

        channel_message = channel.posted[0]
        channel_message.edit.side_effect = lambda **_kwargs: edited_at.append(clock.now)
        await run(SyncJob(SyncKind.FREE_AGENT, guild, targets, one_second_each, clock=clock), progress)

        assert edited_at == [15.0, 30.0, 45.0, 60.0, 75.0, 90.0]

    async def test_a_run_past_the_interaction_token_still_posts_its_card(self):
        """The progress message is a channel message, so it outlives the 15 minute interaction token."""
        guild, targets = free_agents(2)
        clock = Clock()
        progress, channel = await posted_progress(guild, len(targets), clock)

        async def sixteen_minutes_each(member, row):
            clock.now += 16 * 60
            await to_free_agent(member, row)

        report = await run(SyncJob(SyncKind.FREE_AGENT, guild, targets, sixteen_minutes_each, clock=clock), progress)
        await progress.finish(report)

        assert "Finished. Checked 2 of 2 members." in view_text(channel.posted[0].views[-1])
        assert "**Took** 32m 0s" in view_text(channel.posted[0].views[-1])


class TestSummaryCard:
    def test_twenty_failures_fit_in_one_message(self):
        report = SyncReport(
            kind=SyncKind.NONPLAYING,
            dry_run=False,
            cancelled=False,
            checked=999,
            total=999,
            missing=tuple(MissingPlayer(10**17 + n, f"gone{n}", "Rostered") for n in range(12)),
            changed=900,
            requests=901,
            failures=tuple(Failure(10**18 + n, "x" * 500) for n in range(FAILURES_SHOWN + 5)),
            planned=(),
            elapsed_s=3600,
        )

        text = view_text(summary_card(report, "<@123456789012345678>"))

        assert len(text) < 4000
        assert "...and 5 more in the bot log." in text
