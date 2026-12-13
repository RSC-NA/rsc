from datetime import UTC, datetime
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from rscapi.models.league_event_list import LeagueEventList

from rsc.db import EventSettings
from rsc.enums import EventAction, EventCategory
from rsc.events.events import EventMixIn
from rsc.events.formatters import MAX_RENDERED_ENTRIES, build_event_card
from rsc.events.handlers import EVENT_HANDLERS
from rsc.events.models import (
    SUPPRESSED_ACTIONS,
    WATERMARK_LAG,
    LeagueEventData,
    plan_batch,
)

NOW = 10_000.0
CREATED = datetime(2026, 12, 1, tzinfo=UTC)


def text(card: discord.ui.Container) -> str:
    """What a reader sees: every text display in the card, top to bottom."""
    return "\n".join(item.content for item in card.walk_children() if isinstance(item, discord.ui.TextDisplay))


def heading(card: discord.ui.Container) -> str:
    return text(card).splitlines()[0].removeprefix("## ")


def evt(event_id: int, **kwargs) -> LeagueEventData:
    kwargs.setdefault("category", EventCategory.TRANSACTION.value)
    kwargs.setdefault("action", EventAction.PLAYER_SIGNED.value)
    return LeagueEventData(id=event_id, **kwargs)


def plan(events, confirmed_id=0, seen_ids=None, history=None, now=NOW, **kwargs):
    return plan_batch(
        events,
        confirmed_id=confirmed_id,
        seen_ids=set() if seen_ids is None else set(seen_ids),
        watermark_history=[] if history is None else history,
        now=now,
        **kwargs,
    )


class TestPlanBatchOrdering:
    def test_sorts_ascending_regardless_of_input_order(self):
        """The poller requests `ordering=id`, but this must not depend on it.

        Ordering is a server-side default that could change; processing order is
        a correctness property of the cursor, so it is enforced here too.
        """
        result = plan([evt(3), evt(1), evt(2)])
        assert [e.id for e in result.to_process] == [1, 2, 3]

    def test_ignores_events_at_or_below_the_watermark(self):
        result = plan([evt(1), evt(2), evt(3)], confirmed_id=2)
        assert [e.id for e in result.to_process] == [3]

    def test_batch_cap_slices_from_the_front(self):
        result = plan([evt(i) for i in range(1, 11)], max_events=4)
        assert [e.id for e in result.to_process] == [1, 2, 3, 4]
        assert result.remaining == 6

    def test_empty_response_is_a_no_op(self):
        result = plan([], confirmed_id=7)
        assert result.to_process == []
        assert result.confirmed_id == 7
        assert result.remaining == 0


class TestPlanBatchDeduplication:
    def test_seen_ids_are_not_reprocessed(self):
        result = plan([evt(1), evt(2), evt(3)], seen_ids={1, 2})
        assert [e.id for e in result.to_process] == [3]

    def test_processed_ids_are_added_to_seen(self):
        result = plan([evt(1), evt(2)])
        assert result.seen_ids == {1, 2}

    def test_seen_ids_are_pruned_once_confirmed(self):
        """Ids at or below the watermark no longer need tracking."""
        history = [(NOW - WATERMARK_LAG - 1, 5)]
        result = plan([], confirmed_id=0, seen_ids={1, 2, 3, 6, 7}, history=history)
        assert result.confirmed_id == 5
        assert result.seen_ids == {6, 7}

    def test_restart_does_not_replay_the_lag_window(self):
        """`seen_ids` is persisted precisely so a restart does not re-post."""
        first = plan([evt(1), evt(2), evt(3)])
        # Same response again on the next tick, watermark not yet matured.
        second = plan(
            [evt(1), evt(2), evt(3)],
            seen_ids=first.seen_ids,
            history=first.watermark_history,
            now=NOW + 30,
        )
        assert second.to_process == []


class TestPlanBatchWatermark:
    def test_watermark_does_not_advance_before_the_lag_elapses(self):
        result = plan([evt(1), evt(2), evt(3)])
        assert result.confirmed_id == 0
        assert result.watermark_history == [(NOW, 3)]

    def test_watermark_advances_once_the_observation_matures(self):
        history = [(NOW - WATERMARK_LAG - 1, 3)]
        result = plan([], confirmed_id=0, seen_ids={1, 2, 3}, history=history)
        assert result.confirmed_id == 3
        assert result.watermark_history == []

    def test_late_committing_lower_id_is_still_processed(self):
        """The bug the whole design exists to prevent.

        Postgres allocates sequence values before commit, so a transaction
        holding ids 500-600 can commit *after* 601 is already visible. A naive
        max(id) cursor would jump to 601 and lose 500-600 forever.
        """
        # Poll 1: only the higher id has committed.
        first = plan([evt(601)])
        assert [e.id for e in first.to_process] == [601]
        # The watermark stays put, so id__gt does not skip past the gap.
        assert first.confirmed_id == 0

        # Poll 2, moments later: the big transaction commits.
        second = plan(
            [evt(500), evt(601)],
            confirmed_id=first.confirmed_id,
            seen_ids=first.seen_ids,
            history=first.watermark_history,
            now=NOW + 30,
        )
        assert [e.id for e in second.to_process] == [500]

    def test_capped_batch_never_confirms_past_what_was_processed(self):
        """The frontier must not run ahead of the events actually handled."""
        result = plan([evt(i) for i in range(1, 21)], max_events=5, now=NOW)
        assert result.watermark_history == [(NOW, 5)]

        # Even after maturing, it only advances to the 5th event.
        matured = plan(
            [],
            confirmed_id=0,
            seen_ids=result.seen_ids,
            history=[(NOW - WATERMARK_LAG - 1, 5)],
        )
        assert matured.confirmed_id == 5

    def test_watermark_never_moves_backwards(self):
        history = [(NOW - WATERMARK_LAG - 1, 3)]
        result = plan([], confirmed_id=10, history=history)
        assert result.confirmed_id == 10

    def test_no_candidate_recorded_when_nothing_is_new(self):
        result = plan([evt(1)], confirmed_id=5)
        assert result.watermark_history == []
        assert result.confirmed_id == 5

    def test_drains_a_backlog_across_ticks(self):
        events = [evt(i) for i in range(1, 13)]
        confirmed, seen, history, now = 0, set(), [], NOW
        processed = []

        for _ in range(4):
            result = plan_batch(
                events,
                confirmed_id=confirmed,
                seen_ids=seen,
                watermark_history=history,
                now=now,
                max_events=5,
            )
            processed.extend(e.id for e in result.to_process)
            confirmed, seen, history = result.confirmed_id, result.seen_ids, result.watermark_history
            now += 30

        assert processed == list(range(1, 13))


class TestLeagueEventData:
    def test_known_enums_parse(self):
        event = evt(1, category="TRN", action="WCW")
        assert event.event_category is EventCategory.TRANSACTION
        assert event.event_action is EventAction.WAIVER_CLAIM_WON

    def test_unknown_enums_degrade_to_none(self):
        """Client drift must not raise. It renders as a generic card."""
        event = evt(1, category="ZZZ", action="QQQ")
        assert event.event_category is None
        assert event.event_action is None

    def test_from_api_normalizes_enums_to_plain_str(self):
        """Filters compare against config values, which are plain strings."""
        event = LeagueEventData.from_api(
            LeagueEventList(
                id=1,
                league=1,
                category="TRN",
                action="PTR",
                severity="INF",
                actor=None,
                object_id=None,
                payload=None,
                is_public=True,
                created_at=CREATED,
            )
        )
        assert event is not None
        assert type(event.category) is str
        assert event.category == "TRN"


class TestFormatters:
    def test_unknown_action_renders_generically(self):
        """Falls back to the category label and flags that the bot is behind."""
        card = build_event_card(evt(1, action="QQQ", payload={"a": 1}))
        assert heading(card) == "Transaction Event"
        assert "Unrecognized action QQQ. The bot may need an update." in text(card)

    def test_fully_unknown_event_still_renders(self):
        card = build_event_card(evt(1, category="ZZZ", action="QQQ", payload={"a": 1}))
        assert heading(card) == "League Event"
        assert "ZZZ" in text(card)

    def test_waiver_claim_renders_its_payload(self):
        event = evt(
            1,
            action=EventAction.WAIVER_CLAIM_WON.value,
            payload={
                "waiver_claim": {
                    "player_name": "somebody",
                    "franchise_name": "Some Franchise",
                    "tier_name": "Elite",
                    "outcome": "won",
                }
            },
        )
        card = build_event_card(event)
        assert heading(card) == "Waiver Claim Won"
        lines = text(card).splitlines()
        assert "**Player** somebody" in lines
        assert "**Franchise** Some Franchise" in lines
        assert "**Tier** Elite" in lines
        assert "**Outcome** won" in lines
        assert card.accent_colour == discord.Colour.green()

    def test_malformed_payload_falls_back_instead_of_raising(self):
        event = evt(1, action=EventAction.WAIVER_CLAIM_WON.value, payload="not a dict")
        card = build_event_card(event)
        assert heading(card) == "Waiver Claim Won"
        assert "not a dict" in text(card)

    def test_payload_markdown_is_escaped(self):
        event = evt(
            1,
            action=EventAction.WAIVER_CLAIM_WON.value,
            payload={"waiver_claim": {"player_name": "**@everyone**"}},
        )
        assert "**Player** \\*\\*@everyone\\*\\*" in text(build_event_card(event)).splitlines()

    def test_generic_payload_reads_as_lines_not_json(self):
        """The old embed dumped the whole payload as JSON. Scalars are the readable part."""
        card = build_event_card(evt(1, payload={"player_name": "somebody", "salary": 14.5, "tier": None}))
        lines = text(card).splitlines()

        assert "**Player name** somebody" in lines
        assert "**Salary** 14.5" in lines
        assert "**Tier** none" in lines
        assert "{" not in text(card)

    def test_generic_nested_values_share_one_json_block(self):
        card = build_event_card(evt(1, payload={"name": "x", "transaction": {"id": 88}, "ids": [1, 2]}))
        body = text(card)

        assert body.count("```json") == 1
        assert '"transaction"' in body
        assert '"ids"' in body
        assert "**Name** x" in body.splitlines()

    def test_payload_cannot_close_the_code_block(self):
        card = build_event_card(evt(1, payload={"nested": {"note": "```\n@everyone"}}))
        assert text(card).count("```") == 2

    @pytest.mark.parametrize("action", list(EventAction))
    def test_every_action_renders(self, action: EventAction):
        """No action may raise, including ones with no dedicated formatter."""
        card = build_event_card(evt(1, action=action.value, payload={"k": "v"}))
        assert heading(card) == action.full_name
        assert "**K** v" in text(card).splitlines()

    @pytest.mark.parametrize(
        ("severity", "colour"),
        [
            ("INF", discord.Colour.blue()),
            ("WRN", discord.Colour.yellow()),
            ("ERR", discord.Colour.red()),
            ("CRT", discord.Colour.dark_red()),
        ],
    )
    def test_severity_drives_accent_colour(self, severity: str, colour: discord.Colour):
        card = build_event_card(evt(1, category="SYS", action="MPF", severity=severity))
        assert card.accent_colour == colour

    def test_severity_overrides_a_formatter_colour(self):
        """A failed waiver claim must not render green just because it was 'won'."""
        event = evt(
            1,
            action=EventAction.WAIVER_CLAIM_WON.value,
            severity="CRT",
            payload={"waiver_claim": {"player_name": "somebody"}},
        )
        assert build_event_card(event).accent_colour == discord.Colour.dark_red()

    def test_subtitle_names_severity_category_and_id(self):
        card = build_event_card(evt(42, category="SYS", action="TKF", severity="ERR", payload={"task": "mmr_pull"}))
        assert heading(card) == "Task Failed"
        assert "-# Error · System · Event 42" in text(card).splitlines()

    def test_info_severity_is_not_shown(self):
        assert "-# Transaction · Event 42" in text(build_event_card(evt(42, severity="INF"))).splitlines()

    def test_footer_names_actor_object_scope_and_visibility(self):
        event = LeagueEventData(
            id=1,
            league=None,
            category="SYS",
            action="MPF",
            severity="ERR",
            actor_name="Some Admin",
            actor_discord_id=123,
            object_id=77,
            is_public=False,
        )
        assert text(build_event_card(event)).splitlines()[-1] == "-# By Some Admin (<@123>) · Object 77 · Global · Private"

    def test_system_actor_gets_no_footer(self):
        card = build_event_card(evt(1, league=3, payload={"a": 1}))
        assert "By " not in text(card)
        assert not text(card).splitlines()[-1].startswith("-#")

    def test_unknown_severity_is_shown_raw(self):
        card = build_event_card(evt(1, severity="ZZZ"))
        assert text(card).splitlines()[1].startswith("-# ZZZ · ")
        assert card.accent_colour == discord.Colour.blue()


class TestSystemTaskCards:
    """`MTS`/`TVF`/`PSF`/`MPF`/`TKF` from the nightly task (web-rsc-website #263)."""

    MTS_PAYLOAD: ClassVar[dict] = {
        "task": "nightly_mmr_pull",
        "task_id": "c0ffee12-3456-7890-abcd-ef0123456789",
        "stage": "epic_validation",
        "failure_count": 512,
        "attempted": 2308,
        "by_error": [
            {"error_type": "InvalidPlayer", "count": 400, "tracker_ids": [9535, 17655, 17635]},
            {"error_type": "MissingDisplayName", "count": 112, "tracker_ids": [17636, 17646]},
        ],
    }

    @staticmethod
    def sys(action: str, payload: object, severity: str = "WRN") -> LeagueEventData:
        return LeagueEventData(id=1, league=None, category="SYS", action=action, severity=severity, payload=payload, is_public=False)

    def test_renders_the_real_skip_summary(self):
        card = build_event_card(self.sys("MTS", self.MTS_PAYLOAD))
        body = text(card)
        lines = body.splitlines()

        assert heading(card) == "MMR Tracker Skipped"
        assert "**512** of **2,308** lookups skipped in **Epic validation** (22%)" in lines
        assert "**InvalidPlayer** · 400" in lines
        assert "-# Trackers 9535, 17655, 17635" in lines
        assert "**MissingDisplayName** · 112" in lines
        assert lines[-1] == "-# nightly\\_mmr\\_pull · Task c0ffee12 · Global · Private"
        # The point of the redesign: no payload dump.
        assert "{" not in body
        assert '"error_type"' not in body
        assert "Payload" not in body

    def test_skip_summary_without_attempted(self):
        payload = dict(self.MTS_PAYLOAD, stage="mmr_pull", failure_count=1234, attempted=None)
        assert "**1,234** trackers skipped in **MMR pull**" in text(build_event_card(self.sys("MTS", payload))).splitlines()

    def test_error_group_without_examples_has_no_tracker_line(self):
        payload = dict(self.MTS_PAYLOAD, by_error=[{"error_type": "InvalidPlayer", "count": 3, "tracker_ids": []}])
        assert "Trackers" not in text(build_event_card(self.sys("MTS", payload)))

    def test_caps_error_groups(self):
        groups = [{"error_type": f"Error{i}", "count": 50 - i, "tracker_ids": [i]} for i in range(12)]
        body = text(build_event_card(self.sys("MTS", dict(self.MTS_PAYLOAD, by_error=groups))))

        assert "**Error7** · 43" in body
        assert "Error8" not in body
        assert "-# 4 more error types" in body.splitlines()

    def test_unknown_stage_is_humanised(self):
        payload = dict(self.MTS_PAYLOAD, stage="discord_sync")
        assert "in **Discord sync**" in text(build_event_card(self.sys("MTS", payload)))

    def test_validation_outage_reads_as_an_outage(self):
        payload = dict(self.MTS_PAYLOAD, failure_count=2201)
        card = build_event_card(self.sys("TVF", payload, severity="CRT"))
        body = text(card)

        assert heading(card) == "Tracker Validation Failed"
        assert "**2,201** of **2,308** lookups skipped in **Epic validation** (95%)" in body
        assert "Orbit outage" in body
        assert card.accent_colour == discord.Colour.dark_red()

    def test_skip_summary_does_not_claim_an_outage(self):
        assert "outage" not in text(build_event_card(self.sys("MTS", self.MTS_PAYLOAD)))

    @pytest.mark.parametrize(
        ("action", "stage", "label"),
        [("TVF", "epic_validation", "Epic validation"), ("PSF", "platform_id_sync", "Platform ID sync"), ("MPF", "mmr_pull", "MMR pull")],
    )
    def test_stage_failure(self, action: str, stage: str, label: str):
        traceback = "\n".join(f"line {i}" for i in range(200))
        payload = {
            "task": "nightly_mmr_pull",
            "task_id": "4ae8e6d0-6fe8-4947-adc0-6a55ee989993",
            "stage": stage,
            "error_type": "ReadTimeout",
            "error": "Read timed out.",
            "traceback": traceback,
        }
        lines = text(build_event_card(self.sys(action, payload, severity="ERR"))).splitlines()

        assert f"**ReadTimeout** in **{label}**" in lines
        assert "Read timed out." in lines
        assert "```py" in lines
        # The end of the traceback is where the error is.
        assert "line 199" in lines
        assert "line 187" not in lines
        assert lines[-1] == "-# nightly\\_mmr\\_pull · Task 4ae8e6d0 · Global · Private"

    def test_task_failure_has_no_stage(self):
        payload = {"task": "nightly_mmr_pull", "task_id": "abc", "error_type": "KeyError", "error": "'x'", "traceback": "boom"}
        assert "**KeyError**" in text(build_event_card(self.sys("TKF", payload, severity="ERR"))).splitlines()

    def test_unrecognised_shape_falls_back_to_generic(self):
        lines = text(build_event_card(self.sys("MPF", {"task": "nightly_mmr_pull", "total": 3}))).splitlines()
        assert "**Task** nightly\\_mmr\\_pull" in lines
        assert "**Total** 3" in lines

    @pytest.mark.parametrize("payload", [None, "junk", {"by_error": [None, "x", {"count": "many"}]}, {"error": {"nested": True}}], ids=repr)
    def test_malformed_payload_does_not_raise(self, payload):
        assert heading(build_event_card(self.sys("MTS", payload))) == "MMR Tracker Skipped"


class TestTrackerConflictFormatter:
    """`TMF`/`TLC` - the operational events an admin has to act on by hand.

    Payloads here mirror the emitters in the website's `tasks/tasks/numbers.py`,
    `trackers/views/admin.py` and `trackers/views/spider.py`.
    """

    @staticmethod
    def merge_failure(**overrides) -> dict:
        entry = {
            "group_type": "link",
            "group_key": "https://rocketleague.tracker.network/rocket-league/profile/psn/Spiral-ParaDoxx/overview",
            "tracker_ids": [10165, 16768],
            "error": "Member IDs do not match for all trackers. Cannot merge. Trackers: 16768, 10165",
            "error_type": "TrackerError",
        }
        entry.update(overrides)
        return entry

    @staticmethod
    def tmf(payload: object) -> LeagueEventData:
        return LeagueEventData(id=240, league=None, category="SYS", action="TMF", severity="ERR", payload=payload, is_public=False)

    @staticmethod
    def tlc(payload: dict) -> LeagueEventData:
        return LeagueEventData(id=239, league=None, category="SYS", action="TLC", severity="ERR", payload=payload, is_public=False)

    def test_renders_the_real_nightly_payload(self):
        """Verbatim from event 240, the one that went unannounced."""
        card = build_event_card(
            self.tmf(
                {
                    "task": "nightly_mmr_pull",
                    "stage": "duplicate_merge",
                    "task_id": "4ae8e6d0-6fe8-4947-adc0-6a55ee989993",
                    "failures": [
                        self.merge_failure(),
                        self.merge_failure(
                            group_key="https://rocketleague.tracker.network/rocket-league/profile/xbl/Bensam13/overview",
                            tracker_ids=[4968, 15365],
                            error="Member IDs do not match for all trackers. Cannot merge. Trackers: 15365, 4968",
                        ),
                    ],
                    "truncated": False,
                    "total_pulls": 5409,
                    "merged_count": 0,
                    "failure_count": 2,
                    "total_trackers": 6539,
                    "normalized_count": 0,
                }
            )
        )

        assert heading(card) == "Tracker Merge Failed"
        body = text(card)
        lines = body.splitlines()
        # The two failures are the point of the event, not the counters.
        assert "**Failure 1**" in lines
        assert "**Failure 2**" in lines
        assert "Bensam13" in body
        assert "Spiral-ParaDoxx" in body
        assert "Trackers: 10165, 16768" in lines
        # escape_markdown escapes the underscores - payload text is untrusted.
        assert "**Failures** 2 · **Source** nightly\\_mmr\\_pull · **Stage** Duplicate merge · **Merged** 0 · **Normalized** 0" in lines

    def test_uses_the_server_count_not_the_slice(self):
        """The emitter caps the list at 25, so len() understates a large run."""
        payload = {"failures": [self.merge_failure()], "failure_count": 40, "truncated": True}
        assert "**Failures** 40" in text(build_event_card(self.tmf(payload)))

    def test_reports_both_kinds_of_omission(self):
        """`truncated` is the API dropping entries; the slice is this card doing
        it. Reporting one would make an incomplete event look complete."""
        payload = {"failures": [self.merge_failure() for _ in range(25)], "failure_count": 40, "truncated": True}
        lines = text(build_event_card(self.tmf(payload))).splitlines()

        assert "-# 35 more not shown. The API truncated this list." in lines

    def test_no_note_when_everything_is_shown(self):
        payload = {"failures": [self.merge_failure()], "failure_count": 1, "truncated": False}
        body = text(build_event_card(self.tmf(payload)))

        assert "not shown" not in body
        assert "truncated" not in body

    def test_caps_rendered_entries(self):
        payload = {"failures": [self.merge_failure() for _ in range(25)], "failure_count": 25}
        lines = text(build_event_card(self.tmf(payload))).splitlines()

        assert sum(1 for line in lines if line.startswith("**Failure ")) == MAX_RENDERED_ENTRIES

    def test_link_conflict_renders_its_own_shape(self):
        """`TLC` carries `conflicts`, not `failures`."""
        card = build_event_card(
            self.tlc(
                {
                    "task": "nightly_mmr_pull",
                    "stage": "link_spider",
                    "conflict_count": 1,
                    "conflicts": [
                        {
                            "member_id": 555,
                            "epic_tracker_id": 111,
                            "platform": "steam",
                            "platform_id": "76561198000000000",
                            "name": "somebody",
                            "existing_tracker_id": 222,
                            "existing_member_id": 777,
                        }
                    ],
                    "truncated": False,
                }
            )
        )

        assert heading(card) == "Tracker Link Conflict"
        lines = text(card).splitlines()
        assert "Linked accounts are already held by another member and were not created." in lines
        assert "**Conflicts** 1 · **Source** nightly\\_mmr\\_pull · **Stage** Link spider" in lines
        # Both sides of the conflict have to be present to action it.
        assert "\n".join(lines[lines.index("**Conflict 1**") + 1 :][:3]) == (
            "Account: steam / 76561198000000000\nClaimed by member 777 (tracker 222)\nSpidered for member 555 from tracker 111"
        )

    @staticmethod
    def signup_conflict(**overrides) -> dict:
        entry = {
            "platform": "EPIC",
            "platform_id": "TSG_KingRaven",
            "link": "https://rocketleague.tracker.network/rocket-league/profile/epic/TSG_KingRaven/overview",
            "member_id": 901,
            "member_discord_id": 600000000000000001,
            "member_rsc_name": "Lucas_",
            "existing_tracker_id": 5210,
            "existing_member_id": 412,
            "existing_discord_id": 287364591028374528,
            "existing_rsc_name": "KingRaven",
        }
        entry.update(overrides)
        return entry

    def test_signup_entry_names_both_players_and_the_link(self):
        card = build_event_card(
            self.tlc(
                {
                    "stage": "signup",
                    "source": "website_signup",
                    "conflict_count": 1,
                    "truncated": False,
                    "conflicts": [self.signup_conflict()],
                }
            )
        )

        assert heading(card) == "Tracker Link Conflict"
        assert (
            "Tracker links given at sign-up are already held by another member and were not created.\n"
            "**Conflicts** 1 · **Source** website\\_signup · **Stage** Sign-up\n"
            "**Conflict 1**\n"
            "Account: EPIC / TSG\\_KingRaven\n"
            "Link: https://rocketleague.tracker.network/rocket-league/profile/epic/TSG_KingRaven/overview\n"
            "Claimed by KingRaven (287364591028374528) · tracker 5210\n"
            "Signing up: Lucas\\_ (600000000000000001)"
        ) in text(card)

    def test_signup_entry_against_an_unowned_tracker(self):
        conflict = self.signup_conflict(existing_member_id=None, existing_discord_id=None, existing_rsc_name=None)
        card = build_event_card(self.tlc({"stage": "signup", "source": "api_signup", "conflict_count": 1, "conflicts": [conflict]}))

        assert "Claimed by none · tracker 5210" in text(card).splitlines()

    def test_null_existing_ids_render_as_none(self):
        """A conflicting row can be an unclaimed orphan."""
        card = build_event_card(
            self.tlc(
                {
                    "conflicts": [
                        {
                            "member_id": 555,
                            "epic_tracker_id": 111,
                            "platform": "steam",
                            "platform_id": "abc",
                            "name": "somebody",
                            "existing_tracker_id": None,
                            "existing_member_id": None,
                        }
                    ],
                    "conflict_count": 1,
                }
            )
        )

        assert "Claimed by member none (tracker none)" in text(card).splitlines()

    def test_missing_entries_falls_back_to_generic(self):
        card = build_event_card(self.tmf({"task": "nightly_mmr_pull", "failure_count": 0}))

        assert heading(card) == "Tracker Merge Failed"
        assert "**Failure count** 0" in text(card).splitlines()

    def test_malformed_payload_does_not_raise(self):
        assert heading(build_event_card(self.tmf("not a dict"))) == "Tracker Merge Failed"
        assert heading(build_event_card(self.tlc({"conflicts": "not a list"}))) == "Tracker Link Conflict"
        assert heading(build_event_card(self.tmf({"failures": [None, "junk"]}))) == "Tracker Merge Failed"

    def test_payload_text_is_escaped(self):
        """Untrusted JSON on its way to a Discord message."""
        card = build_event_card(self.tmf({"failures": [self.merge_failure(group_key="**bold**")], "failure_count": 1}))

        assert "link: \\*\\*bold\\*\\*" in text(card).splitlines()


def worst_case_cards() -> list[discord.ui.Container]:
    """The largest payload each card shape can be handed, markdown-heavy so escaping doubles it."""
    noisy = "*_`|~" * 400
    tmf = LeagueEventData(
        id=1,
        category="SYS",
        action="TMF",
        severity="ERR",
        actor_name=noisy,
        actor_discord_id=1,
        object_id=1,
        is_public=False,
        payload={
            "task": noisy,
            "stage": noisy,
            "failures": [TestTrackerConflictFormatter.merge_failure(error=noisy, group_key=noisy, error_type=noisy) for _ in range(25)],
            "failure_count": 25,
            "truncated": True,
        },
    )
    mts = LeagueEventData(
        id=2,
        category="SYS",
        action="MTS",
        severity="WRN",
        payload={
            "task": noisy,
            "task_id": noisy,
            "stage": noisy,
            "failure_count": 10**9,
            "attempted": 10**9,
            "by_error": [{"error_type": noisy, "count": 10**9, "tracker_ids": [noisy] * 50} for _ in range(50)],
        },
    )
    mpf = LeagueEventData(
        id=3,
        category="SYS",
        action="MPF",
        severity="ERR",
        payload={
            "task": noisy,
            "task_id": noisy,
            "stage": noisy,
            "error_type": noisy,
            "error": noisy * 10,
            "traceback": "\n".join(f"```{noisy}" for _ in range(200)),
        },
    )
    generic = LeagueEventData(
        id=4,
        category=noisy,
        action=noisy,
        severity=noisy,
        actor_name=noisy,
        actor_discord_id=1,
        payload={**{f"{noisy}{i}": noisy for i in range(30)}, "blob": {"x": "```" * 40_000}},
    )
    return [build_event_card(event) for event in (tmf, mts, mpf, generic)]


def assert_fits_one_message(view: discord.ui.LayoutView) -> None:
    """Discord's Components V2 limits: 40 components including nested ones, 4000 characters of text."""
    assert view.total_children_count <= 40
    assert view.content_length() <= 4000


class TestCardSize:
    def test_real_skip_summary_fits_one_message(self):
        card = build_event_card(TestSystemTaskCards.sys("MTS", TestSystemTaskCards.MTS_PAYLOAD))
        views = EventMixIn._pack_cards([card])

        assert len(views) == 1
        assert_fits_one_message(views[0])

    @pytest.mark.parametrize("index", range(4), ids=["TMF", "MTS", "MPF", "generic"])
    def test_worst_case_card_fits_one_message_alone(self, index: int):
        views = EventMixIn._pack_cards([worst_case_cards()[index]])

        assert len(views) == 1
        assert_fits_one_message(views[0])


class TestCardPacking:
    def test_worst_case_cards_pack_within_the_limits(self):
        cards = [card for _ in range(7) for card in worst_case_cards()][:25]
        views = EventMixIn._pack_cards(cards)

        for view in views:
            assert_fits_one_message(view)
        assert [c for view in views for c in view.children] == cards

    def test_small_cards_share_a_message(self):
        cards = [build_event_card(evt(i)) for i in range(5)]
        views = EventMixIn._pack_cards(cards)

        assert len(views) == 1
        assert views[0].children == cards

    def test_component_cap_starts_a_new_message(self):
        """Each of these cards is 6 components, so six fill 36 and a seventh would pass 40."""
        cards = [build_event_card(evt(i, actor_name="a", payload={"a": 1, "b": {"c": 1}})) for i in range(11)]
        views = EventMixIn._pack_cards(cards)

        assert [len(v.children) for v in views] == [6, 5]
        for view in views:
            assert_fits_one_message(view)

    def test_empty_input_produces_no_messages(self):
        assert EventMixIn._pack_cards([]) == []

    async def test_cards_post_as_views_with_pings_disabled(self):
        channel = MagicMock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        cog = MagicMock()
        cog._get_event_channel = AsyncMock(return_value=channel)
        cog._pack_cards = EventMixIn._pack_cards
        cog._post_messages = lambda guild, messages: EventMixIn._post_messages(cog, guild, messages)
        cog._try_post_messages = lambda guild, messages: EventMixIn._try_post_messages(cog, guild, messages)

        with patch("rsc.events.events.asyncio.sleep", AsyncMock()):
            await EventMixIn._try_post_cards(cog, MagicMock(spec=discord.Guild), worst_case_cards())

        assert channel.send.await_count >= 2
        for call in channel.send.await_args_list:
            assert call.kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
            assert_fits_one_message(call.kwargs["view"])


class TestFilters:
    """Filters are display only and compare against config values, not names."""

    @staticmethod
    def check(event: LeagueEventData, categories=None, actions=None, severities=None, include_private=False) -> bool:
        return EventMixIn._passes_filter(
            event,
            EventSettings(
                category_filter=categories or (),
                action_filter=actions or (),
                severity_filter=severities or (),
                include_private=include_private,
            ),
        )

    def test_empty_filters_allow_everything(self):
        assert self.check(evt(1))

    def test_category_filter_matches_on_value(self):
        assert self.check(evt(1, category="TRN"), categories=["TRN"])
        assert not self.check(evt(1, category="ANN"), categories=["TRN"])

    def test_action_filter_matches_on_value(self):
        assert self.check(evt(1, action="PSG"), actions=["PSG"])
        assert not self.check(evt(1, action="PCT"), actions=["PSG"])

    def test_enum_names_do_not_match(self):
        """Storing names instead of values would silently never match."""
        assert not self.check(evt(1, category="TRN"), categories=["TRANSACTION"])

    def test_both_filters_must_pass(self):
        event = evt(1, category="TRN", action="PSG")
        assert not self.check(event, categories=["TRN"], actions=["PCT"])

    def test_severity_filter_matches_on_value(self):
        assert self.check(evt(1, severity="ERR"), severities=["ERR", "CRT"])
        assert not self.check(evt(1, severity="INF"), severities=["ERR", "CRT"])

    def test_missing_severity_is_not_excluded_by_a_filter(self):
        """Omission must not drop an event; only an explicit mismatch does."""
        assert self.check(evt(1, severity=None), severities=["ERR"])

    def test_suppressed_action_never_reaches_the_channel(self):
        """`PTR` is announced by rsc.transactions.trade_announce, not logged here."""
        assert not self.check(evt(1, action="PTR"))

    def test_private_event_is_posted_only_when_included(self):
        assert not self.check(evt(1, is_public=False))
        assert self.check(evt(1, is_public=False), include_private=True)

    def test_public_event_ignores_the_private_setting(self):
        assert self.check(evt(1, is_public=True))
        assert self.check(evt(1, is_public=True), include_private=True)

    def test_suppression_beats_an_explicit_allow(self):
        """Selecting it in /rsc events filter must not resurrect the card."""
        assert not self.check(evt(1, action="PTR"), actions=["PTR"])

    def test_only_the_suppressed_actions_are_dropped(self):
        for action in EventAction:
            if action in SUPPRESSED_ACTIONS:
                continue
            assert self.check(evt(1, action=action.value)), action


class TestMemberBannedHandler:
    """A ban made anywhere, the website included, must move the member's roles to match."""

    @staticmethod
    async def run(payload, present: bool = True):
        member = MagicMock(spec=discord.Member)
        guild = MagicMock(spec=discord.Guild)
        guild.get_member = MagicMock(side_effect=lambda discord_id: member if present and discord_id == 111 else None)
        cog = MagicMock()
        cog._best_effort_sync_member = AsyncMock()
        event = evt(1, category=EventCategory.OBJECT.value, action=EventAction.MEMBER_BANNED.value, payload=payload)

        await EVENT_HANDLERS[EventAction.MEMBER_BANNED](cog, guild, event)
        return cog._best_effort_sync_member, guild, member

    async def test_member_in_the_server_is_synced(self):
        sync, guild, member = await self.run({"member_id": 9, "discord_id": 111, "kind": "LG", "banned_league_player_ids": [4]})

        sync.assert_awaited_once_with(guild, member)

    async def test_member_banned_event_never_announces_a_release(self):
        """`/admin members ban` posts the release cards itself, so the event that follows must not post them again."""
        member = MagicMock(spec=discord.Member)
        guild = MagicMock(spec=discord.Guild)
        guild.get_member = MagicMock(return_value=member)
        channel = MagicMock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        cog = MagicMock()
        cog._best_effort_sync_member = AsyncMock()
        cog.build_transaction_card = AsyncMock()
        cog.announce_transaction = AsyncMock()
        cog._trans_channel = AsyncMock(return_value=channel)
        event = evt(1, category=EventCategory.OBJECT.value, action=EventAction.MEMBER_BANNED.value, payload={"discord_id": 111})

        await EVENT_HANDLERS[EventAction.MEMBER_BANNED](cog, guild, event)

        cog._best_effort_sync_member.assert_awaited_once_with(guild, member)
        cog.build_transaction_card.assert_not_called()
        cog.announce_transaction.assert_not_called()
        channel.send.assert_not_called()

    async def test_member_who_left_the_server_is_skipped(self):
        sync, _guild, _member = await self.run({"discord_id": 111}, present=False)

        sync.assert_not_awaited()

    @pytest.mark.parametrize("payload", [None, [], "111", {}, {"discord_id": "111"}, {"discord_id": True}], ids=repr)
    async def test_malformed_payload_is_ignored(self, payload):
        sync, guild, _member = await self.run(payload)

        sync.assert_not_awaited()
        guild.get_member.assert_not_called()
