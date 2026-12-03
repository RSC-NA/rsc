from http import HTTPStatus
from unittest.mock import AsyncMock, patch

import pytest
from tests.memory_store import api_bot
from rscapi.exceptions import ApiException
from rscapi.models.error_code_enum import ErrorCodeEnum
from tests.utils import NO_SIGNUP_SEASON_BODY, api_error, api_exception, raw_api_exception

from rsc.embeds import ApiExceptionErrorEmbed, EmbedLimits
from rsc.exceptions import (
    ApiError,
    ConflictError,
    LeagueNotConfigured,
    MemberBannedError,
    NotFoundError,
    RscException,
    ServerError,
    SignupsClosedError,
    error_detail_lines,
)
from rsc.leagues.leagues import LeagueMixIn


def _league_mixin(guild_id: int) -> LeagueMixIn:
    saved = LeagueMixIn.__abstractmethods__
    LeagueMixIn.__abstractmethods__ = frozenset()
    try:
        m = object.__new__(LeagueMixIn)
    finally:
        LeagueMixIn.__abstractmethods__ = saved
    m.bot = api_bot(guild_id)
    return m


class TestApiClientBoundary:
    async def test_api_failure_reaches_the_caller_with_the_server_message(self, mock_guild):
        mixin = _league_mixin(mock_guild.id)
        mock_api = AsyncMock()
        mock_api.leagues_list.side_effect = api_exception(404, "League not found", code=ErrorCodeEnum.NOT_FOUND)

        with (
            patch("rsc.api.ApiClient"),
            patch("rsc.leagues.leagues.LeaguesApi", return_value=mock_api),
            pytest.raises(NotFoundError) as caught,
        ):
            await mixin.leagues(mock_guild)

        assert caught.value.status == 404
        assert caught.value.message == "League not found"
        assert isinstance(caught.value.__cause__, ApiException)

    async def test_other_exceptions_pass_through_unchanged(self, mock_guild):
        mixin = _league_mixin(mock_guild.id)
        mock_api = AsyncMock()
        mock_api.leagues_list.side_effect = TimeoutError()

        with (
            patch("rsc.api.ApiClient"),
            patch("rsc.leagues.leagues.LeaguesApi", return_value=mock_api),
            pytest.raises(TimeoutError),
        ):
            await mixin.leagues(mock_guild)


class TestFromException:
    @pytest.mark.parametrize(
        ("status", "code", "expected"),
        [
            (405, ErrorCodeEnum.SIGNUPS_CLOSED, SignupsClosedError),
            (404, ErrorCodeEnum.NOT_FOUND, NotFoundError),
            (409, ErrorCodeEnum.INTENT_CONFLICT, ConflictError),
            (500, ErrorCodeEnum.SERVER_ERROR, ServerError),
            (503, ErrorCodeEnum.SERVICE_UNAVAILABLE, ServerError),
            (400, ErrorCodeEnum.CUT_MIN_MATCH_DAYS, ApiError),
            (403, ErrorCodeEnum.MEMBER_BANNED, MemberBannedError),
            (409, ErrorCodeEnum.MEMBER_ALREADY_BANNED, ConflictError),
            (409, ErrorCodeEnum.MEMBER_NOT_BANNED, ConflictError),
        ],
    )
    def test_picks_the_most_specific_class(self, status, code, expected):
        assert type(api_error(status, code=code)) is expected

    def test_member_banned_keeps_the_server_notice(self):
        notice = "This account is banned from league play until January 5, 2027."
        error = api_error(403, notice, code=ErrorCodeEnum.MEMBER_BANNED)

        assert isinstance(error, MemberBannedError)
        assert error.message == notice

    def test_no_signup_season_is_both_signups_closed_and_not_found(self):
        error = ApiError.from_exception(raw_api_exception(404, NO_SIGNUP_SEASON_BODY))

        assert isinstance(error, SignupsClosedError)
        assert isinstance(error, NotFoundError)
        assert error.code is ErrorCodeEnum.NO_SIGNUP_SEASON
        assert error.status == 404
        assert error.message == "Signups are closed. No upcoming season is currently accepting signups."

    @pytest.mark.parametrize(
        "exc",
        [
            api_exception(404, "Not found.", code=ErrorCodeEnum.NOT_FOUND),
            raw_api_exception(404, '{"message": "Not found.", "extra": {}, "type": "NotFound", "status_code": 404}'),
        ],
        ids=["not_found", "no code"],
    )
    def test_any_other_404_is_not_signups_closed(self, exc):
        error = ApiError.from_exception(exc)

        assert isinstance(error, NotFoundError)
        assert not isinstance(error, SignupsClosedError)

    def test_a_refused_signup_action_is_signups_closed_but_not_a_missing_record(self):
        error = api_error(405, "Signups are closed", code=ErrorCodeEnum.SIGNUPS_CLOSED)

        assert isinstance(error, SignupsClosedError)
        assert not isinstance(error, NotFoundError)

    def test_keeps_the_envelope(self):
        exc = api_error(
            400,
            "Player X cannot be cut until 2 match days have passed.",
            code=ErrorCodeEnum.CUT_MIN_MATCH_DAYS,
            extra={"remaining_match_days": 2},
        )

        assert exc.status == 400
        assert exc.message == "Player X cannot be cut until 2 match days have passed."
        assert exc.code is ErrorCodeEnum.CUT_MIN_MATCH_DAYS
        assert exc.extra == {"remaining_match_days": 2}
        assert str(exc) == "[400] cut_min_match_days: Player X cannot be cut until 2 match days have passed.\n**remaining_match_days:** 2"

    def test_nested_validation_errors_parse(self):
        exc = api_error(400, "Validation Error", code=ErrorCodeEnum.VALIDATION_ERROR, extra={"fields": {"name": ["required"]}})

        assert exc.extra == {"fields": {"name": ["required"]}}

    @pytest.mark.parametrize(
        ("status", "body", "expected"),
        [
            (502, "<html><body>502 Bad Gateway</body></html>", ServerError),
            (503, "", ServerError),
            (404, '{"message": "Not found.", "extra": {}, "type": "NotFound", "status_code": 404}', NotFoundError),
        ],
        ids=["html", "empty", "envelope without code"],
    )
    def test_body_that_is_not_the_envelope_falls_back_to_status_and_http_reason(self, status, body, expected):
        error = ApiError.from_exception(raw_api_exception(status, body))

        assert type(error) is expected
        assert error.message == HTTPStatus(status).phrase
        assert error.code is None

    def test_every_api_error_is_an_rsc_exception(self):
        assert isinstance(api_error(409), RscException)


class TestApiExceptionErrorEmbed:
    def test_shows_the_server_message_and_status(self):
        embed = ApiExceptionErrorEmbed(api_error(404, "League not found"))

        assert embed.description == "League not found"
        assert {f.name: f.value for f in embed.fields} == {"Status": "404", "Type": "NotFoundError"}

    def test_lists_extra_details(self):
        embed = ApiExceptionErrorEmbed(api_error(400, "Cut rejected", extra={"tier": "Elite"}))

        assert embed.description == "Cut rejected\n\n**tier:** Elite"

    def test_non_api_error_has_no_status(self):
        embed = ApiExceptionErrorEmbed(LeagueNotConfigured())

        assert embed.description == "An unknown error occurred..."
        assert [f.name for f in embed.fields] == ["Type"]

    def test_validation_error_reads_as_sentences_not_a_dict(self):
        # The payload from issue #64: the repr's escaped newlines turned into slashes in the autolinked URL
        message = (
            "Tracker link already exists for another player: "
            "https://rocketleague.tracker.network/rocket-league/profile/epic/TSG_KingRaven/overview\n\nContact an admin."
        )
        exc = api_error(400, "Validation Error", code=ErrorCodeEnum.VALIDATION_ERROR, extra={"fields": {"non_field_errors": [message]}})

        embed = ApiExceptionErrorEmbed(exc)

        assert embed.description == (
            "Validation Error\n\n"
            "Tracker link already exists for another player: "
            "https://rocketleague.tracker.network/rocket-league/profile/epic/TSG_KingRaven/overview\n\nContact an admin."
        )

    def test_nested_field_errors_name_the_field_path(self):
        exc = api_error(
            400,
            "Validation Error",
            code=ErrorCodeEnum.VALIDATION_ERROR,
            extra={"fields": {"players": {"1": {"discord_id": ["A valid integer is required."]}}, "notes": ["Too long."]}},
        )

        embed = ApiExceptionErrorEmbed(exc)

        assert embed.description == "Validation Error\n\n**players.1.discord_id:** A valid integer is required.\n**notes:** Too long."

    def test_a_long_list_of_errors_stops_at_the_description_limit_and_counts_the_rest(self):
        rows = {str(i): {"discord_id": [f"Row {i} needs a valid discord ID. " + "x" * 80]} for i in range(200)}
        exc = api_error(400, "Validation Error", code=ErrorCodeEnum.VALIDATION_ERROR, extra={"fields": rows})

        description = ApiExceptionErrorEmbed(exc).description

        assert description is not None
        assert len(description) <= EmbedLimits.Description
        shown = description.count("needs a valid discord ID")
        assert 0 < shown < 200
        assert description.endswith(f"\n…and {200 - shown} more")


class TestErrorDetailLines:
    def test_form_level_messages_have_no_key(self):
        assert error_detail_lines({"fields": {"__all__": ["Pick one team."], "non_field_errors": ["Season is closed."]}}) == [
            "Pick one team.",
            "Season is closed.",
        ]

    def test_each_message_on_a_field_gets_its_own_line(self):
        assert error_detail_lines({"fields": {"name": ["This field is required.", "Too short."]}}) == [
            "**name:** This field is required.",
            "**name:** Too short.",
        ]

    @pytest.mark.parametrize(
        "rows",
        [
            [{}, {"discord_id": ["A valid integer is required."]}],
            {"1": {"discord_id": ["A valid integer is required."]}},
            {1: {"discord_id": ["A valid integer is required."]}},
        ],
        ids=["list", "string index", "int index"],
    )
    def test_many_rows_name_the_failing_row(self, rows):
        assert error_detail_lines({"fields": {"players": rows}}) == ["**players.1.discord_id:** A valid integer is required."]

    def test_a_nested_serializer_form_error_names_the_serializer(self):
        assert error_detail_lines({"fields": {"trade": {"non_field_errors": ["Imbalanced."]}}}) == ["**trade:** Imbalanced."]

    def test_a_top_level_list_detail_is_plain_lines(self):
        assert error_detail_lines({"fields": ["Something is wrong."]}) == ["Something is wrong."]

    def test_server_attached_values_read_as_key_and_value(self):
        extra = {"code": "lopsided_trade", "valuation": {"gap_rounds": 1.5, "picks": [3, 7]}, "note": None}

        assert error_detail_lines(extra) == [
            "**code:** lopsided_trade",
            "**valuation.gap_rounds:** 1.5",
            "**valuation.picks:** 3, 7",
        ]

    def test_line_breaks_stay_and_extra_blank_lines_collapse(self):
        assert error_detail_lines({"fields": {"non_field_errors": ["First.  \n\n\n\nContact an admin.\n\n"]}}) == [
            "First.\n\nContact an admin."
        ]

    def test_no_extra_has_no_lines(self):
        assert error_detail_lines({}) == []
