"""Tests for connection notifications in app/max_listener.py."""

import asyncio
import pytest
from datetime import datetime
from unittest.mock import AsyncMock, call, patch

from app.max_listener import create_max_client


def _make_client(sender=None):
    if sender is None:
        sender = AsyncMock()
        sender.send.return_value = True
    return create_max_client(
        max_token="tok",
        max_device_id="dev",
        sender=sender,
    ), sender


# ---------------------------------------------------------------------------
# on_disconnect throttle logic
# ---------------------------------------------------------------------------

class TestDisconnectThrottle:
    """Tests for disconnect notification rate-limiting."""

    async def test_first_disconnect_sends_immediately(self):
        client, sender = _make_client()
        await client._on_disconnect_cb()
        sender.send.assert_called_once()

    async def test_second_disconnect_suppressed_within_1_hour(self):
        client, sender = _make_client()

        t0 = datetime(2026, 4, 5, 10, 0, 0)
        t1 = datetime(2026, 4, 5, 10, 30, 0)  # 30 min later

        with patch("app.max_listener.datetime") as mock_dt:
            mock_dt.now.return_value = t0
            await client._on_disconnect_cb()

            mock_dt.now.return_value = t1
            sender.send.reset_mock()
            await client._on_disconnect_cb()

        sender.send.assert_not_called()

    async def test_second_disconnect_sends_after_1_hour(self):
        client, sender = _make_client()

        t0 = datetime(2026, 4, 5, 10, 0, 0)
        t1 = datetime(2026, 4, 5, 11, 0, 1)  # 1 hour + 1 sec later

        with patch("app.max_listener.datetime") as mock_dt:
            mock_dt.now.return_value = t0
            await client._on_disconnect_cb()

            mock_dt.now.return_value = t1
            sender.send.reset_mock()
            await client._on_disconnect_cb()

        sender.send.assert_called_once()

    async def test_third_disconnect_suppressed_within_3_hours(self):
        client, sender = _make_client()

        t0 = datetime(2026, 4, 5, 10, 0, 0)
        t1 = datetime(2026, 4, 5, 11, 0, 1)  # +1h: 2nd notification
        t2 = datetime(2026, 4, 5, 12, 0, 0)  # +1h after 2nd: suppressed

        with patch("app.max_listener.datetime") as mock_dt:
            mock_dt.now.return_value = t0
            await client._on_disconnect_cb()

            mock_dt.now.return_value = t1
            await client._on_disconnect_cb()

            mock_dt.now.return_value = t2
            sender.send.reset_mock()
            await client._on_disconnect_cb()

        sender.send.assert_not_called()

    async def test_third_disconnect_sends_after_3_hours(self):
        client, sender = _make_client()

        t0 = datetime(2026, 4, 5, 10, 0, 0)
        t1 = datetime(2026, 4, 5, 11, 0, 1)  # 2nd notification
        t2 = datetime(2026, 4, 5, 14, 0, 2)  # +3h after 2nd: 3rd notification

        with patch("app.max_listener.datetime") as mock_dt:
            mock_dt.now.return_value = t0
            await client._on_disconnect_cb()

            mock_dt.now.return_value = t1
            await client._on_disconnect_cb()

            mock_dt.now.return_value = t2
            sender.send.reset_mock()
            await client._on_disconnect_cb()

        sender.send.assert_called_once()

    async def test_fourth_disconnect_suppressed_within_24_hours(self):
        client, sender = _make_client()

        t0 = datetime(2026, 4, 5, 10, 0, 0)
        t1 = datetime(2026, 4, 5, 11, 0, 1)   # 2nd notification
        t2 = datetime(2026, 4, 5, 14, 0, 2)   # 3rd notification
        t3 = datetime(2026, 4, 5, 20, 0, 0)   # 6h later: suppressed

        with patch("app.max_listener.datetime") as mock_dt:
            mock_dt.now.return_value = t0
            await client._on_disconnect_cb()
            mock_dt.now.return_value = t1
            await client._on_disconnect_cb()
            mock_dt.now.return_value = t2
            await client._on_disconnect_cb()

            mock_dt.now.return_value = t3
            sender.send.reset_mock()
            await client._on_disconnect_cb()

        sender.send.assert_not_called()

    async def test_fourth_disconnect_sends_after_24_hours(self):
        client, sender = _make_client()

        t0 = datetime(2026, 4, 5, 10, 0, 0)
        t1 = datetime(2026, 4, 5, 11, 0, 1)
        t2 = datetime(2026, 4, 5, 14, 0, 2)
        t3 = datetime(2026, 4, 6, 14, 0, 3)   # +24h after 3rd: sends

        with patch("app.max_listener.datetime") as mock_dt:
            mock_dt.now.return_value = t0
            await client._on_disconnect_cb()
            mock_dt.now.return_value = t1
            await client._on_disconnect_cb()
            mock_dt.now.return_value = t2
            await client._on_disconnect_cb()

            mock_dt.now.return_value = t3
            sender.send.reset_mock()
            await client._on_disconnect_cb()

        sender.send.assert_called_once()


# ---------------------------------------------------------------------------
# on_ready reconnect notification
# ---------------------------------------------------------------------------

class TestReconnectNotification:
    """Tests for 'connection restored' notification on reconnect."""

    async def test_startup_notification_sent_on_first_connect(self):
        client, sender = _make_client()
        snapshot = {"profile": {"id": 1, "names": []}, "chats": []}
        await client._on_ready_cb(snapshot)
        sender.send.assert_called_once()
        assert "подключён" in sender.send.call_args[0][0]

    async def test_startup_notification_includes_chat_count(self):
        client, sender = _make_client()
        snapshot = {
            "profile": {"id": 1, "names": []},
            "chats": [
                {"id": 100, "type": "GROUP", "title": "Chat A", "participants": {}},
                {"id": 101, "type": "GROUP", "title": "Chat B", "participants": {}},
            ],
        }
        await client._on_ready_cb(snapshot)
        assert "2" in sender.send.call_args[0][0]

    async def test_ready_without_disconnect_does_not_send_restored(self):
        client, sender = _make_client()
        snapshot = {"profile": {"id": 1, "names": []}, "chats": []}
        await client._on_ready_cb(snapshot)
        sender.send.reset_mock()

        await client._on_ready_cb(snapshot)

        sender.send.assert_not_awaited()

    async def test_warning_and_recovery_are_sent_in_order_only_once(self):
        client, sender = _make_client()
        snapshot = {"profile": {"id": 1}, "chats": []}
        await client._on_ready_cb(snapshot)
        sender.send.reset_mock()

        await client._on_disconnect_cb()
        await client._on_ready_cb(snapshot)
        await client._on_ready_cb(snapshot)

        warning, recovery = sender.send.await_args_list
        assert "потеряно" in warning.args[0]
        assert "восстановлено" in recovery.args[0]

    async def test_throttled_disconnect_still_backfills_without_recovery_notice(self):
        client, sender = _make_client()
        snapshot = {"profile": {"id": 1}, "chats": []}
        client.fetch_history = AsyncMock(return_value=[])
        await client._on_ready_cb(snapshot)

        with patch("app.max_listener.datetime") as clock:
            clock.now.return_value = datetime(2026, 4, 5, 10, 0)
            await client._on_disconnect_cb()
            await client._on_ready_cb(snapshot)
            sender.send.reset_mock()
            client.fetch_history.reset_mock()

            clock.now.return_value = datetime(2026, 4, 5, 10, 30)
            with patch("app.max_listener.time.time", return_value=100):
                await client._on_disconnect_cb()
            await client._on_ready_cb(snapshot)

        sender.send.assert_not_awaited()
        client.fetch_history.assert_awaited_once_with(0, 95_000)

    async def test_failed_warning_does_not_send_restored(self):
        client, sender = _make_client()
        snapshot = {"profile": {"id": 1}, "chats": []}
        await client._on_ready_cb(snapshot)
        sender.send.return_value = False
        await client._on_disconnect_cb()
        sender.send.reset_mock()
        sender.send.return_value = True

        await client._on_ready_cb(snapshot)

        sender.send.assert_not_awaited()

    async def test_failed_recovery_leaves_warning_pending(self):
        client, sender = _make_client()
        snapshot = {"profile": {"id": 1}, "chats": []}
        await client._on_ready_cb(snapshot)
        await client._on_disconnect_cb()
        sender.send.reset_mock()
        sender.send.side_effect = [False, True]

        await client._on_ready_cb(snapshot)
        await client._on_ready_cb(snapshot)
        await client._on_ready_cb(snapshot)

        first_attempt, retry = sender.send.await_args_list
        assert first_attempt == retry
        assert "восстановлено" in retry.args[0]

    async def test_startup_after_warning_reports_recovery(self):
        client, sender = _make_client()
        await client._on_disconnect_cb()
        sender.send.reset_mock()

        await client._on_ready_cb({"profile": {"id": 1}, "chats": []})

        sender.send.assert_awaited_once()
        assert "восстановлено" in sender.send.await_args.args[0]

    async def test_reconnect_backfill_respects_filters_and_deduplicates_live_messages(self):
        sender = AsyncMock()
        client = create_max_client("tok", "dev", sender, max_chat_ids="-1,-2", max_ignore_chat_ids="-2,0")
        first = {"id": "live", "text": "Already delivered", "time": 96_000}
        missed = {"id": "missed", "text": "Lost on reconnect", "time": 101_000}
        client.fetch_history = AsyncMock(return_value=[first, missed])
        received = AsyncMock()
        client.on_message(received)
        snapshot = {"profile": {"contact": {"id": 10}}, "chats": []}

        await client._on_ready_cb(snapshot)
        client.fetch_history.assert_not_called()
        client.dispatch_message({"chatId": -1, "message": first})
        await asyncio.sleep(0)
        with patch("app.max_listener.time.time", return_value=100):
            await client._on_disconnect_cb()
        with patch("app.max_listener.time.time", return_value=105):
            await client._on_disconnect_cb()
        await client._on_ready_cb(snapshot)
        await asyncio.sleep(0)

        assert client.fetch_history.await_args_list == [call(-1, 95_000)]
        assert [item.args[0].message_id for item in received.await_args_list] == ["live", "missed"]
