from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from tests.memory_store import api_bot
from rsc.exceptions import RscException
from rsc.trackers.trackers import TrackerMixIn

from .utils import api_error, api_exception, command_callback

GUILD_ID = 395806681994493964


def _create_mixin(**attrs):
    saved = TrackerMixIn.__abstractmethods__
    TrackerMixIn.__abstractmethods__ = frozenset()
    try:
        m = object.__new__(TrackerMixIn)
    finally:
        TrackerMixIn.__abstractmethods__ = saved
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


class TestTrackersApi:
    async def test_returns_trackers(self, mock_guild):
        resp = MagicMock()
        resp.results = [MagicMock()]
        mixin = _create_mixin(bot=api_bot(mock_guild.id))

        with patch("rsc.api.ApiClient") as mock_client:
            mock_api = AsyncMock()
            mock_api.tracker_links_list.return_value = resp
            mock_client.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
            mock_client.return_value.__aexit__ = AsyncMock(return_value=False)
            with patch("rsc.trackers.trackers.TrackerLinksApi", return_value=mock_api):
                result = await mixin.trackers(mock_guild)

        assert len(result) == 1

    async def test_raises_rsc_exception(self, mock_guild):
        mixin = _create_mixin(bot=api_bot(mock_guild.id))

        with patch("rsc.api.ApiClient") as mock_client:
            mock_api = AsyncMock()
            mock_api.tracker_links_list.side_effect = api_exception(500, "Error")
            mock_client.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
            mock_client.return_value.__aexit__ = AsyncMock(return_value=False)
            with patch("rsc.trackers.trackers.TrackerLinksApi", return_value=mock_api), pytest.raises(RscException):
                await mixin.trackers(mock_guild)

    async def test_accepts_member_player(self, mock_guild, mock_member):
        resp = MagicMock()
        resp.results = []
        mixin = _create_mixin(bot=api_bot(mock_guild.id))

        with patch("rsc.api.ApiClient") as mock_client:
            mock_api = AsyncMock()
            mock_api.tracker_links_list.return_value = resp
            mock_client.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
            mock_client.return_value.__aexit__ = AsyncMock(return_value=False)
            with patch("rsc.trackers.trackers.TrackerLinksApi", return_value=mock_api):
                await mixin.trackers(mock_guild, player=mock_member)

        call_kwargs = mock_api.tracker_links_list.call_args[1]
        assert call_kwargs["discord_id"] == mock_member.id

    async def test_accepts_int_player(self, mock_guild):
        resp = MagicMock()
        resp.results = []
        mixin = _create_mixin(bot=api_bot(mock_guild.id))

        with patch("rsc.api.ApiClient") as mock_client:
            mock_api = AsyncMock()
            mock_api.tracker_links_list.return_value = resp
            mock_client.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
            mock_client.return_value.__aexit__ = AsyncMock(return_value=False)
            with patch("rsc.trackers.trackers.TrackerLinksApi", return_value=mock_api):
                await mixin.trackers(mock_guild, player=12345)

        call_kwargs = mock_api.tracker_links_list.call_args[1]
        assert call_kwargs["discord_id"] == 12345


class TestTrackerStatsApi:
    async def test_returns_stats(self, mock_guild):
        stats = [MagicMock()]
        mixin = _create_mixin(bot=api_bot(mock_guild.id))

        with patch("rsc.api.ApiClient") as mock_client:
            mock_api = AsyncMock()
            mock_api.tracker_links_links_stats_list.return_value = stats
            mock_client.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
            mock_client.return_value.__aexit__ = AsyncMock(return_value=False)
            with patch("rsc.trackers.trackers.TrackerLinksApi", return_value=mock_api):
                result = await mixin.tracker_stats(mock_guild)

        assert len(result) == 1


class TestNextTrackerApi:
    async def test_returns_trackers(self, mock_guild):
        trackers = [MagicMock()]
        mixin = _create_mixin(bot=api_bot(mock_guild.id))

        with patch("rsc.api.ApiClient") as mock_client:
            mock_api = AsyncMock()
            mock_api.tracker_links_next_list.return_value = trackers
            mock_client.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
            mock_client.return_value.__aexit__ = AsyncMock(return_value=False)
            with patch("rsc.trackers.trackers.TrackerLinksApi", return_value=mock_api):
                result = await mixin.next_tracker(mock_guild)

        assert len(result) == 1


class TestAddTrackerApi:
    async def test_adds_tracker(self, mock_guild, mock_member):
        created = MagicMock()
        mixin = _create_mixin(bot=api_bot(mock_guild.id))

        with patch("rsc.api.ApiClient") as mock_client:
            mock_api = AsyncMock()
            mock_api.tracker_links_create.return_value = created
            mock_client.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
            mock_client.return_value.__aexit__ = AsyncMock(return_value=False)
            with patch("rsc.trackers.trackers.TrackerLinksApi", return_value=mock_api):
                result = await mixin.add_tracker(mock_guild, player=mock_member, tracker="https://tracker.gg/1")

        assert result is created


class TestRmTrackerApi:
    async def test_removes_tracker(self, mock_guild):
        mixin = _create_mixin(bot=api_bot(mock_guild.id))

        with patch("rsc.api.ApiClient") as mock_client:
            mock_api = AsyncMock()
            mock_api.tracker_links_destroy.return_value = None
            mock_client.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
            mock_client.return_value.__aexit__ = AsyncMock(return_value=False)
            with patch("rsc.trackers.trackers.TrackerLinksApi", return_value=mock_api):
                await mixin.rm_tracker(mock_guild, tracker_id=5)

        mock_api.tracker_links_destroy.assert_awaited_once_with(5)


class TestUnlinkTrackerApi:
    async def test_unlinks_tracker(self, mock_guild, mock_member, mock_executor):
        unlinked = MagicMock()
        mixin = _create_mixin(bot=api_bot(mock_guild.id))

        with patch("rsc.api.ApiClient") as mock_client:
            mock_api = AsyncMock()
            mock_api.tracker_links_unlink_create.return_value = unlinked
            mock_client.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
            mock_client.return_value.__aexit__ = AsyncMock(return_value=False)
            with patch("rsc.trackers.trackers.TrackerLinksApi", return_value=mock_api):
                result = await mixin.unlink_tracker(mock_guild, tracker_id=5, player=mock_member, executor=mock_executor)

        assert result is unlinked


class TestLinkTrackerApi:
    async def test_links_tracker(self, mock_guild, mock_member, mock_executor):
        linked = MagicMock()
        mixin = _create_mixin(bot=api_bot(mock_guild.id))

        with patch("rsc.api.ApiClient") as mock_client:
            mock_api = AsyncMock()
            mock_api.tracker_links_link_create.return_value = linked
            mock_client.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
            mock_client.return_value.__aexit__ = AsyncMock(return_value=False)
            with patch("rsc.trackers.trackers.TrackerLinksApi", return_value=mock_api):
                result = await mixin.link_tracker(mock_guild, tracker_id=5, player=mock_member, executor=mock_executor)

        assert result is linked


class TestFetchTrackerByIdApi:
    async def test_fetches_tracker(self, mock_guild):
        tracker = MagicMock()
        tracker.id = 42
        mixin = _create_mixin(bot=api_bot(mock_guild.id))

        with patch("rsc.api.ApiClient") as mock_client:
            mock_api = AsyncMock()
            mock_api.tracker_links_retrieve.return_value = tracker
            mock_client.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
            mock_client.return_value.__aexit__ = AsyncMock(return_value=False)
            with patch("rsc.trackers.trackers.TrackerLinksApi", return_value=mock_api):
                result = await mixin.fetch_tracker_by_id(mock_guild, tracker_id=42)

        assert result.id == 42


class TestMigrateTrackerPullsApi:
    async def test_migrates_pulls(self, mock_guild):
        migrated = MagicMock()
        mixin = _create_mixin(bot=api_bot(mock_guild.id))

        with patch("rsc.api.ApiClient") as mock_client:
            mock_api = AsyncMock()
            mock_api.tracker_links_migrate_pulls_create.return_value = migrated
            mock_client.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
            mock_client.return_value.__aexit__ = AsyncMock(return_value=False)
            with patch("rsc.trackers.trackers.TrackerLinksApi", return_value=mock_api):
                result = await mixin.migrate_tracker_pulls(mock_guild, source=1, dest=2)

        assert result is migrated


class TestAccountsCommand:
    """`/accounts` used to fall through to an unbound `trackers` after reporting an API error."""

    async def test_api_error_is_reported_once(self, mock_guild):
        exc = api_error(500, "Error")
        mixin = _create_mixin(trackers=AsyncMock(side_effect=exc))
        interaction = MagicMock()
        interaction.guild = mock_guild
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        await command_callback(TrackerMixIn._accounts)(mixin, interaction, MagicMock())

        interaction.followup.send.assert_awaited_once()


class TestMonitoringCommandsActiveOnly:
    """`/trackers old` and `/trackers recent` report on the pull queue, which only serves active members."""

    @pytest.mark.parametrize("command", [TrackerMixIn._trackers_old, TrackerMixIn._trackers_recent_pull])
    async def test_requests_active_members_only(self, mock_guild, mock_member, command):
        resp = MagicMock()
        resp.results = []
        resp.next = None
        mixin = _create_mixin(bot=api_bot(mock_guild.id), timezone=AsyncMock(return_value=ZoneInfo("UTC")))
        interaction = MagicMock()
        interaction.guild = mock_guild
        interaction.user = mock_member
        mock_member.guild_permissions.manage_guild = True
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        with patch("rsc.api.ApiClient") as mock_client:
            mock_api = AsyncMock()
            mock_api.tracker_links_list.return_value = resp
            mock_client.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
            mock_client.return_value.__aexit__ = AsyncMock(return_value=False)
            with patch("rsc.trackers.trackers.TrackerLinksApi", return_value=mock_api):
                await command_callback(command)(mixin, interaction)

        assert mock_api.tracker_links_list.await_args.kwargs["is_active"] is True
