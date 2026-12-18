"""Tests for app/max_listener.py — pure helper functions."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import lz4.block
import msgpack
import pytest

from app.max_client import MaxClient, OpCode, decode_frame

from app.max_listener import _human_size, _guess_media_kind, _send_attach, _send_photo_album, create_max_client


# ---------------------------------------------------------------------------
# _human_size
# ---------------------------------------------------------------------------

class TestHumanSize:
    """Tests for the _human_size byte-formatter."""

    # Byte range (< 1024)
    def test_zero_bytes(self):
        assert _human_size(0) == "0 Б"

    def test_single_byte(self):
        assert _human_size(1) == "1 Б"

    def test_max_bytes(self):
        assert _human_size(1023) == "1023 Б"

    # Kilobyte range (1024 – 1024²-1)
    def test_exact_one_kb(self):
        assert _human_size(1024) == "1.0 КБ"

    def test_fractional_kb(self):
        assert _human_size(1536) == "1.5 КБ"

    def test_large_kb(self):
        assert _human_size(1023 * 1024) == "1023.0 КБ"

    # Megabyte range
    def test_exact_one_mb(self):
        assert _human_size(1024 ** 2) == "1.0 МБ"

    def test_fractional_mb(self):
        assert _human_size(int(2.5 * 1024 ** 2)) == "2.5 МБ"

    def test_large_mb(self):
        assert _human_size(500 * 1024 ** 2) == "500.0 МБ"

    # Gigabyte range
    def test_exact_one_gb(self):
        assert _human_size(1024 ** 3) == "1.0 ГБ"

    def test_fractional_gb(self):
        assert _human_size(int(1.5 * 1024 ** 3)) == "1.5 ГБ"

    # Terabyte range (overflow past ГБ loop)
    def test_terabyte(self):
        result = _human_size(1024 ** 4)
        assert "ТБ" in result

    def test_large_terabyte(self):
        result = _human_size(5 * 1024 ** 4)
        assert result.startswith("5")
        assert "ТБ" in result

    # Return type
    def test_returns_string(self):
        assert isinstance(_human_size(42), str)


# ---------------------------------------------------------------------------
# _guess_media_kind
# ---------------------------------------------------------------------------

class TestGuessMediaKind:
    """Tests for the filename-to-media-kind classifier."""

    # Photo extensions
    def test_jpg_is_photo(self):
        assert _guess_media_kind("image.jpg") == "photo"

    def test_jpeg_is_photo(self):
        assert _guess_media_kind("photo.jpeg") == "photo"

    def test_png_is_photo(self):
        assert _guess_media_kind("screenshot.png") == "photo"

    def test_gif_is_photo(self):
        assert _guess_media_kind("anim.gif") == "photo"

    def test_webp_is_photo(self):
        assert _guess_media_kind("sticker.webp") == "photo"

    def test_bmp_is_photo(self):
        assert _guess_media_kind("old.bmp") == "photo"

    # Video extensions
    def test_mp4_is_video(self):
        assert _guess_media_kind("clip.mp4") == "video"

    def test_mov_is_video(self):
        assert _guess_media_kind("recording.mov") == "video"

    def test_avi_is_video(self):
        assert _guess_media_kind("video.avi") == "video"

    def test_mkv_is_video(self):
        assert _guess_media_kind("movie.mkv") == "video"

    def test_webm_is_video(self):
        assert _guess_media_kind("stream.webm") == "video"

    # Document / unknown extensions
    def test_pdf_is_document(self):
        assert _guess_media_kind("report.pdf") == "document"

    def test_zip_is_document(self):
        assert _guess_media_kind("archive.zip") == "document"

    def test_docx_is_document(self):
        assert _guess_media_kind("contract.docx") == "document"

    def test_txt_is_document(self):
        assert _guess_media_kind("notes.txt") == "document"

    def test_no_extension_is_document(self):
        assert _guess_media_kind("README") == "document"

    def test_empty_string_is_document(self):
        assert _guess_media_kind("") == "document"

    # Case-insensitivity
    def test_uppercase_jpg_is_photo(self):
        assert _guess_media_kind("PHOTO.JPG") == "photo"

    def test_mixed_case_mp4_is_video(self):
        assert _guess_media_kind("Video.MP4") == "video"

    def test_mixed_case_png_is_photo(self):
        assert _guess_media_kind("Image.PNG") == "photo"

    # Paths with directories
    def test_full_path_jpg(self):
        assert _guess_media_kind("/tmp/uploads/img.jpg") == "photo"

    def test_full_path_mp4(self):
        assert _guess_media_kind("/home/user/videos/clip.mp4") == "video"

    # Extension appearing in the middle of filename should not trigger false match
    def test_mp4_in_name_not_extension_is_document(self):
        assert _guess_media_kind("mp4_notes.txt") == "document"


# ---------------------------------------------------------------------------
# _send_attach — POLL handling
# ---------------------------------------------------------------------------

class TestSendAttachPoll:
    """Tests for the POLL branch of _send_attach."""

    def _make_sender(self):
        sender = MagicMock()
        sender.send_poll = AsyncMock()
        sender.send = AsyncMock()
        return sender

    @pytest.mark.asyncio
    async def test_poll_with_enough_options_is_forwarded_as_poll(self):
        sender = self._make_sender()
        attach = {
            "_type": "POLL",
            "title": "Любимый цвет?",
            "answers": [{"text": "Красный"}, {"text": "Синий"}],
        }

        result = await _send_attach(attach, client=MagicMock(), sender=sender, header_text="hdr", chat_id=1, message_id=1)

        assert result is True
        sender.send_poll.assert_awaited_once()
        sender.send.assert_not_called()
        _, options = sender.send_poll.await_args.args[:2]
        assert options == ["Красный", "Синий"]

    @pytest.mark.asyncio
    async def test_poll_with_less_than_two_options_falls_back_to_text(self):
        sender = self._make_sender()
        attach = {"_type": "POLL", "title": "Опрос", "answers": [{"text": "Единственный"}]}

        result = await _send_attach(attach, client=MagicMock(), sender=sender, header_text="hdr", chat_id=1, message_id=1)

        assert result is True
        sender.send_poll.assert_not_called()
        sender.send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_poll_with_no_answers_key_falls_back_to_text(self):
        sender = self._make_sender()
        attach = {"_type": "POLL", "title": "Опрос"}

        result = await _send_attach(attach, client=MagicMock(), sender=sender, header_text="hdr", chat_id=1, message_id=1)

        assert result is True
        sender.send_poll.assert_not_called()
        sender.send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_poll_ignores_answers_without_text(self):
        sender = self._make_sender()
        attach = {
            "_type": "POLL",
            "title": "Опрос",
            "answers": [{"text": "Да"}, {}, {"text": "Нет"}, {"text": ""}],
        }

        await _send_attach(attach, client=MagicMock(), sender=sender, header_text="hdr", chat_id=1, message_id=1)

        _, options = sender.send_poll.await_args.args[:2]
        assert options == ["Да", "Нет"]


# ---------------------------------------------------------------------------
# _send_attach — VIDEO handling
# ---------------------------------------------------------------------------

class TestSendAttachVideo:
    """Tests for the VIDEO branch of _send_attach."""

    @pytest.mark.parametrize("video_token", [None, "fixture-video-token"])
    async def test_video_request_encodes_exact_64_bit_ids(self, video_token):
        client = MaxClient(token="dummy-test-token", device_id="fixture-device")
        client._ws = MagicMock(closed=False)
        client.download_file = AsyncMock(return_value=b"fixture-video")
        sender = self._make_sender()
        requests = []
        video_url = "https://example.invalid/video"
        message_id = (1 << 63) - 1
        video_id = (1 << 53) + 1
        chat_id = -(1 << 63)
        message = client._parse_message({"chatId": str(chat_id), "message": {"id": message_id}})
        attach = {"_type": "VIDEO", "videoId": str(video_id), "token": video_token}

        async def receive_request(frame):
            body = frame[10:]
            if frame[6]:
                body = lz4.block.decompress(body, uncompressed_size=len(body) * frame[6])
            requests.append((int.from_bytes(frame[4:6], "big"), msgpack.unpackb(body, raw=False)))
            asyncio.create_task(client._handle({
                "opcode": OpCode.GET_VIDEO_URL,
                "seq": int.from_bytes(frame[2:4], "big", signed=True),
                "cmd": 1,
                "payload": {"MP4_720": video_url},
            }))

        client._ws.send_bytes = AsyncMock(side_effect=receive_request)
        assert await _send_attach(attach, client, sender, "hdr", message.chat_id, message.message_id)

        expected = {"chatId": chat_id, "videoId": video_id, "messageId": message_id}
        if video_token is not None:
            expected["token"] = video_token
        assert requests == [(OpCode.GET_VIDEO_URL, expected)]
        assert all(type(requests[0][1][key]) is int for key in ("chatId", "videoId", "messageId"))
        sender.send_video.assert_awaited_once()

    @pytest.mark.parametrize("bad_message_id", ["invalid", str(1 << 63), 1.5])
    async def test_invalid_video_lookup_uses_fallback(self, bad_message_id):
        client = self._make_client()
        sender = self._make_sender()
        attach = {"_type": "VIDEO", "videoId": 31}
        assert await _send_attach(attach, client, sender, "hdr", 1, bad_message_id)
        client.cmd.assert_not_awaited()
        sender.send.assert_awaited_once()

    def _make_client(self, cmd_response=None):
        client = MagicMock()
        client.cmd = AsyncMock(return_value=cmd_response or {})
        client.download_file = AsyncMock(return_value=b"video-bytes")
        return client

    def _make_sender(self, send_video_ok=True):
        sender = MagicMock()
        sender.send_video = AsyncMock(return_value=send_video_ok)
        sender.send_photo = AsyncMock()
        sender.send = AsyncMock()
        return sender

    @pytest.mark.asyncio
    async def test_video_downloaded_and_sent_successfully(self):
        client = self._make_client({"MP4_720": "https://ok.ru/video720.mp4"})
        sender = self._make_sender(send_video_ok=True)
        attach = {"_type": "VIDEO", "videoId": "31", "token": "tok"}

        result = await _send_attach(attach, client=client, sender=sender, header_text="hdr", chat_id=1, message_id=2)

        assert result is True
        sender.send_video.assert_awaited_once()
        sender.send_photo.assert_not_called()
        sender.send.assert_not_called()

    @pytest.mark.asyncio
    async def test_download_uses_omit_origin(self):
        client = self._make_client({"MP4_720": "https://ok.ru/video720.mp4"})
        sender = self._make_sender()
        attach = {"_type": "VIDEO", "videoId": "31"}

        await _send_attach(attach, client=client, sender=sender, header_text="hdr", chat_id=1, message_id=2)

        client.download_file.assert_awaited_once_with("https://ok.ru/video720.mp4", omit_origin=True)

    @pytest.mark.asyncio
    async def test_prefers_highest_available_resolution(self):
        client = self._make_client({
            "MP4_144": "https://ok.ru/144.mp4",
            "MP4_1080": "https://ok.ru/1080.mp4",
            "MP4_480": "https://ok.ru/480.mp4",
        })
        sender = self._make_sender()
        attach = {"_type": "VIDEO", "videoId": "31"}

        await _send_attach(attach, client=client, sender=sender, header_text="hdr", chat_id=1, message_id=2)

        client.download_file.assert_awaited_once_with("https://ok.ru/1080.mp4", omit_origin=True)

    @pytest.mark.asyncio
    async def test_falls_back_to_thumbnail_when_telegram_upload_fails(self):
        client = self._make_client({"MP4_720": "https://ok.ru/video720.mp4"})
        sender = self._make_sender(send_video_ok=False)
        attach = {"_type": "VIDEO", "videoId": "31", "thumbnail": "https://max.ru/thumb.jpg"}

        result = await _send_attach(attach, client=client, sender=sender, header_text="hdr", chat_id=1, message_id=2)

        assert result is True
        sender.send_video.assert_awaited_once()
        sender.send_photo.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_falls_back_to_thumbnail_when_download_fails(self):
        client = self._make_client({"MP4_720": "https://ok.ru/video720.mp4"})

        async def download_file(url, omit_origin=False):
            return None if omit_origin else b"thumb-bytes"

        client.download_file = AsyncMock(side_effect=download_file)
        sender = self._make_sender()
        attach = {"_type": "VIDEO", "videoId": "31", "thumbnail": "https://max.ru/thumb.jpg"}

        result = await _send_attach(attach, client=client, sender=sender, header_text="hdr", chat_id=1, message_id=2)

        assert result is True
        sender.send_video.assert_not_called()
        sender.send_photo.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_falls_back_to_thumbnail_when_no_url_in_response(self):
        client = self._make_client({})
        sender = self._make_sender()
        attach = {"_type": "VIDEO", "videoId": "31", "thumbnail": "https://max.ru/thumb.jpg"}

        result = await _send_attach(attach, client=client, sender=sender, header_text="hdr", chat_id=1, message_id=2)

        assert result is True
        sender.send_video.assert_not_called()
        sender.send_photo.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_skips_video_url_lookup_without_video_id(self):
        client = self._make_client({"MP4_720": "https://ok.ru/video720.mp4"})
        sender = self._make_sender()
        attach = {"_type": "VIDEO", "thumbnail": "https://max.ru/thumb.jpg"}

        result = await _send_attach(attach, client=client, sender=sender, header_text="hdr", chat_id=1, message_id=2)

        assert result is True
        client.cmd.assert_not_called()
        sender.send_photo.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_thumbnail_and_no_video_falls_back_to_text(self):
        client = self._make_client({})
        client.download_file = AsyncMock(return_value=None)
        sender = self._make_sender()
        attach = {"_type": "VIDEO", "videoId": "31"}

        result = await _send_attach(attach, client=client, sender=sender, header_text="hdr", chat_id=1, message_id=2)

        assert result is True
        sender.send_video.assert_not_called()
        sender.send_photo.assert_not_called()
        sender.send.assert_awaited_once()


# ---------------------------------------------------------------------------
# create_max_client — proxy_url wiring
# ---------------------------------------------------------------------------

class TestCreateMaxClientProxy:
    def test_proxy_url_passed_to_max_client(self):
        client = create_max_client(
            "tok", "dev", sender=MagicMock(), proxy_url="socks5://127.0.0.1:1080"
        )
        assert client.proxy_url == "socks5://127.0.0.1:1080"

    def test_proxy_url_defaults_to_none(self):
        client = create_max_client("tok", "dev", sender=MagicMock())
        assert client.proxy_url is None

    def test_exclude_chat_ids_passed_to_max_client(self):
        client = create_max_client("tok", "dev", sender=MagicMock(), exclude_chat_ids="1,2")
        assert client.exclude_chat_ids == [1, 2]

    def test_exclude_chat_ids_defaults_to_empty(self):
        client = create_max_client("tok", "dev", sender=MagicMock())
        assert client.exclude_chat_ids == []


@pytest.mark.parametrize("chat_title, chat_filter, sender_id, with_reply, expected_header", [
    ("Канал <новости>", "-8", None, False, "💬 <b>Канал &lt;новости&gt;</b>"),
    (None, None, None, False, "💬 <b>-8</b>"),
    ("Группа", None, 2, False, "💬 <b>Группа</b> | Алиса"),
    (None, None, "2", True, "✉ <b>Алиса</b>\n↩ <b>Ответ на Борис</b>"),
])
async def test_incoming_contact_lookup_preserves_message(
    chat_title, chat_filter, sender_id, with_reply, expected_header,
):
    sender = AsyncMock()
    client = create_max_client("dummy-token", "fixture-device", sender, max_chat_ids=chat_filter)
    client.download_file = AsyncMock(return_value=b"fixture photo")
    contact_requests = []
    contact_names = {2: "Алиса", 3: "Борис"}

    async def send_frame(frame):
        request = decode_frame(frame)
        opcode, seq, payload = request["opcode"], request["seq"], request["payload"]
        assert opcode == OpCode.CONTACT_GET
        contact_requests.append(payload)
        ids = payload["contactIds"]
        if any(type(contact_id) is not int for contact_id in ids):
            _queue_contact_reply(client, {
                "opcode": opcode, "seq": seq, "cmd": 3, "payload": {"error": "proto.payload"},
            })
            return
        _queue_contact_reply(client, {
            "opcode": opcode, "seq": seq, "cmd": 1,
            "payload": {"contacts": [{"id": str(contact_id), "name": contact_names[contact_id]}
                                     for contact_id in ids]},
        })

    client._ws = MagicMock(closed=False, send_bytes=AsyncMock(side_effect=send_frame))
    chat = {"id": -8, "type": "DIALOG" if with_reply else "CHAT"}
    if chat_title:
        chat["title"] = chat_title
    await client._on_ready_cb({"chats": [chat]})
    message = {
        "id": 10,
        "text": "текст <сообщения>",
        "attaches": [{"_type": "PHOTO", "url": "https://example.invalid/photo"}],
    }
    if sender_id is not None:
        message["sender"] = sender_id
    if with_reply:
        message["link"] = {"type": "REPLY", "message": {"sender": 3, "text": "цитата <текст>"}}

    parsed = client._parse_message({"chatId": -8, "message": message})
    assert parsed is not None
    await client._on_message_cb(parsed)

    expected_requests = [] if sender_id is None else [{"contactIds": [2]}]
    if with_reply:
        expected_requests.append({"contactIds": [3]})
    assert contact_requests == expected_requests
    quote = "<blockquote>цитата &lt;текст&gt;\n</blockquote>" if with_reply else ""
    sender.send_photo.assert_awaited_once_with(
        b"fixture photo", caption=f"{expected_header}\n{quote}текст &lt;сообщения&gt;",
        reply_markup=None,
    )


async def test_contact_lookup_mixed_batch_and_empty_batch_on_wire():
    large_id = (1 << 53) + 1
    invalid = [None, True, False, 1.5, "", "1e3", " 2", "0", 0, [], {}, 1 << 63, -(1 << 63) - 1]
    client = create_max_client("dummy-token", "fixture-device", AsyncMock())
    requests = []

    async def send_frame(frame):
        request = decode_frame(frame)
        opcode, seq, payload = request["opcode"], request["seq"], request["payload"]
        requests.append((opcode, payload))
        _queue_contact_reply(client, {"opcode": opcode, "seq": seq, "cmd": 1, "payload": {"contacts": []}})

    client._ws = MagicMock(closed=False, send_bytes=AsyncMock(side_effect=send_frame))
    await client.fetch_contacts([None, str(large_id), *invalid, (1 << 63) - 1, -(1 << 63)])
    assert await client.fetch_contacts(invalid) == {}
    assert await client.fetch_contacts([]) == {}

    assert requests == [(OpCode.CONTACT_GET, {"contactIds": [large_id, (1 << 63) - 1, -(1 << 63)]})]
    assert all(type(contact_id) is int for contact_id in requests[0][1]["contactIds"])

    requests.clear()
    await client._on_ready_cb({
        "chats": [{"id": -8, "participants": {str(large_id): 0, "0": 0, "invalid": 0, str(1 << 63): 0}}],
    })
    assert requests == [(OpCode.CONTACT_GET, {"contactIds": [large_id]})]


async def test_reply_without_senders_keeps_text_and_quote():
    sender = AsyncMock()
    client = create_max_client("dummy-token", "fixture-device", sender)
    client._ws = MagicMock(closed=False, send_bytes=AsyncMock())
    await client._on_ready_cb({"chats": [{"id": -8, "title": "Канал"}]})
    sender.send.reset_mock()

    parsed = client._parse_message({"chatId": -8, "message": {
        "id": 10, "sender": None, "text": "текст",
        "link": {
            "type": "REPLY", "chatName": "Другой <канал>",
            "message": {"sender": None, "text": "цитата"},
        },
    }})
    assert parsed is not None
    await client._on_message_cb(parsed)

    client._ws.send_bytes.assert_not_awaited()
    sender.send.assert_awaited_once_with(
        "💬 <b>Канал</b>\n↩ <b>Ответ на Другой &lt;канал&gt;</b>\n<blockquote>цитата\n</blockquote>текст",
        reply_markup=None,
    )


async def test_reply_uses_link_sender_when_inner_sender_is_missing():
    sender = AsyncMock()
    client = create_max_client("dummy-token", "fixture-device", sender)
    contact_requests = []

    async def send_frame(frame):
        request = decode_frame(frame)
        contact_requests.append(request["payload"])
        _queue_contact_reply(client, {
            "opcode": request["opcode"], "seq": request["seq"], "cmd": 1,
            "payload": {"contacts": [{"id": "2", "name": "Алиса"}]},
        })

    client._ws = MagicMock(closed=False, send_bytes=AsyncMock(side_effect=send_frame))
    await client._on_ready_cb({"chats": [{"id": -8, "title": "Канал"}]})
    sender.send.reset_mock()

    parsed = client._parse_message({"chatId": -8, "message": {
        "id": 10, "sender": None, "text": "текст",
        "link": {
            "type": "REPLY", "sender": 2,
            "message": {"sender": None, "text": "цитата"},
        },
    }})
    assert parsed is not None
    await client._on_message_cb(parsed)

    assert contact_requests == [{"contactIds": [2]}]
    sender.send.assert_awaited_once_with(
        "💬 <b>Канал</b>\n↩ <b>Ответ на Алиса</b>\n<blockquote>цитата\n</blockquote>текст",
        reply_markup=None,
    )


# ---------------------------------------------------------------------------
# _send_photo_album — media group handling
# ---------------------------------------------------------------------------

class TestSendPhotoAlbum:
    """Tests for sending multiple PHOTO attachments as a Telegram album."""

    def _make_client(self):
        client = MagicMock()
        client.download_file = AsyncMock(return_value=b"photo-bytes")
        return client

    def _make_sender(self, album_ok=True):
        sender = MagicMock()
        sender.send_photo_album = AsyncMock(return_value=album_ok)
        sender.send_photo = AsyncMock()
        sender.send = AsyncMock()
        return sender

    @pytest.mark.asyncio
    async def test_album_sent_as_single_media_group(self):
        client = self._make_client()
        sender = self._make_sender()
        attaches = [{"_type": "PHOTO", "url": f"https://example.invalid/p{i}"} for i in range(3)]

        assert await _send_photo_album(attaches, "hdr", "cap", client, sender) is True

        sender.send_photo_album.assert_awaited_once_with(
            [b"photo-bytes"] * 3, caption="hdr\ncap", reply_markup=None,
        )
        sender.send_photo.assert_not_called()
        sender.send.assert_not_called()

    @pytest.mark.asyncio
    async def test_failed_downloads_reported_after_album(self):
        client = self._make_client()

        async def download_file(url, omit_origin=False):
            return None if url.endswith("p1") else b"photo-bytes"

        client.download_file = AsyncMock(side_effect=download_file)
        sender = self._make_sender()
        attaches = [{"_type": "PHOTO", "url": f"https://example.invalid/p{i}"} for i in range(3)]

        assert await _send_photo_album(attaches, "hdr", "cap", client, sender) is True

        sender.send_photo_album.assert_awaited_once_with(
            [b"photo-bytes", b"photo-bytes"], caption="hdr\ncap", reply_markup=None,
        )
        sender.send.assert_awaited_once()
        assert "1 фото альбома" in sender.send.await_args.args[0]

    @pytest.mark.asyncio
    async def test_album_failure_falls_back(self):
        client = self._make_client()
        sender = self._make_sender(album_ok=False)
        attaches = [{"_type": "PHOTO", "url": f"https://example.invalid/p{i}"} for i in range(2)]

        assert await _send_photo_album(attaches, "hdr", "cap", client, sender) is False

    @pytest.mark.asyncio
    async def test_all_downloads_failed_returns_false(self):
        client = self._make_client()
        client.download_file = AsyncMock(return_value=None)
        sender = self._make_sender()
        attaches = [{"_type": "PHOTO", "url": "https://example.invalid/p0"}] * 2

        assert await _send_photo_album(attaches, "hdr", "cap", client, sender) is False
        sender.send_photo_album.assert_not_called()

    @pytest.mark.asyncio
    async def test_single_photo_or_mixed_types_not_an_album(self):
        client = self._make_client()
        sender = self._make_sender()

        assert await _send_photo_album(
            [{"_type": "PHOTO", "url": "u"}], "hdr", "cap", client, sender) is False
        assert await _send_photo_album(
            [{"_type": "PHOTO", "url": "u"}, {"_type": "FILE", "name": "f"}],
            "hdr", "cap", client, sender) is False

        sender.send_photo_album.assert_not_called()


async def _deliver_message(attaches, text=""):
    sender = AsyncMock()
    client = create_max_client("dummy-token", "fixture-device", sender)
    client._ws = MagicMock(closed=False, send_bytes=AsyncMock())
    client.download_file = AsyncMock(return_value=b"fixture photo")
    await client._on_ready_cb({"chats": [{"id": -8, "title": "Канал"}]})
    sender.send_photo_album = AsyncMock(return_value=True)
    sender.send_photo = AsyncMock()
    sender.send.reset_mock()

    parsed = client._parse_message({"chatId": -8, "message": {
        "id": 10, "sender": None, "text": text, "attaches": attaches,
    }})
    assert parsed is not None
    await client._on_message_cb(parsed)
    return sender


async def test_multiple_photos_delivered_as_album():
    sender = await _deliver_message(
        [{"_type": "PHOTO", "url": f"https://example.invalid/p{i}"} for i in range(3)],
        text="текст",
    )

    sender.send_photo_album.assert_awaited_once()
    kwargs = sender.send_photo_album.await_args.kwargs
    assert len(sender.send_photo_album.await_args.args[0]) == 3
    assert kwargs["caption"].endswith("текст")
    sender.send_photo.assert_not_called()
    sender.send.assert_not_called()


async def test_single_photo_still_sent_individually():
    sender = await _deliver_message([{"_type": "PHOTO", "url": "https://example.invalid/p0"}])

    sender.send_photo_album.assert_not_called()
    sender.send_photo.assert_awaited_once()


async def test_mixed_attach_types_not_grouped():
    sender = await _deliver_message([
        {"_type": "PHOTO", "url": "https://example.invalid/p0"},
        {"_type": "FILE", "name": "doc.pdf", "size": 10},
    ])

    sender.send_photo_album.assert_not_called()
    sender.send_photo.assert_awaited_once()


def _queue_contact_reply(client, reply):
    # Upstream registers the response waiter after send_bytes returns.
    asyncio.create_task(client._handle(reply))
