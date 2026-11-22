from unittest.mock import AsyncMock

import pytest

from app.max_client import MaxMessage, OpCode
from app.max_listener import _send_attach


@pytest.mark.parametrize("chat_id", [0, -10])
async def test_video_resolves_signed_url_and_stays_in_topic(chat_id):
    client = AsyncMock()
    sender = AsyncMock()
    url = "https://video.example.com/signed"
    client.cmd.return_value = {"MP4_480": url}
    client.download_file.return_value = b"mp4"
    sender.send_video.return_value = True
    thread_id = None if chat_id == 0 else 321

    assert await _send_attach(
        {"_type": "VIDEO", "videoId": 23, "token": "test"},
        client, sender, "Header", thread_id=thread_id,
        msg=MaxMessage(chat_id=chat_id, message_id="88"),
    )

    client.cmd.assert_awaited_once_with(OpCode.GET_VIDEO_URL, {
        "chatId": chat_id, "videoId": 23, "messageId": "88", "token": "test",
    })
    client.download_file.assert_awaited_once_with(url, omit_origin=True)
    sender.send_video.assert_awaited_once_with(b"mp4", caption="Header", message_thread_id=thread_id)
    sender.send_photo.assert_not_called()


async def test_failed_video_falls_back_to_thumbnail_in_same_topic():
    client = AsyncMock()
    sender = AsyncMock()
    client.cmd.return_value = {"MP4_720": "https://example.com/video"}
    client.download_file.side_effect = [b"video", b"thumbnail"]
    sender.send_video.return_value = False

    await _send_attach(
        {"_type": "VIDEO", "videoId": 23, "thumbnail": "https://example.com/thumb"},
        client, sender, "Header", thread_id=321, msg=MaxMessage(chat_id=-10, message_id="88"),
    )

    assert sender.send_photo.await_args.args == (b"thumbnail",)
    assert sender.send_photo.await_args.kwargs["message_thread_id"] == 321


async def test_file_has_url_fallback_and_poll_stays_in_topic():
    client = AsyncMock()
    sender = AsyncMock()
    url = "https://example.com/document"
    client.cmd.return_value = {"url": url}
    client.download_file.return_value = b"file"
    msg = MaxMessage(chat_id=-10, message_id="88")

    await _send_attach(
        {"_type": "FILE", "fileId": 24, "name": "test.pdf"},
        client, sender, "Header", thread_id=321, msg=msg,
    )
    await _send_attach(
        {"_type": "POLL", "title": "Question?", "answers": [{"text": "Yes"}, {"text": "No"}]},
        client, sender, "Header", thread_id=321, msg=msg,
    )

    client.cmd.assert_awaited_once_with(OpCode.GET_FILE_URL, {
        "chatId": -10, "fileId": 24, "messageId": "88",
    })
    sender.send_document.assert_awaited_once_with(
        b"file", caption="Header", filename="test.pdf", message_thread_id=321,
    )
    sender.send_poll.assert_awaited_once_with("Question?", ["Yes", "No"], message_thread_id=321)
