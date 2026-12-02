"""Tests for app/tg_handler.py."""

import asyncio

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.tg_handler import (
    PENDING_REPLY_KEY,
    PENDING_REPLY_LABEL_KEY,
    _on_cancel,
    _on_media_reply,
    _on_reply_button,
    _on_text_reply,
    build_tg_app,
    stop_media_groups,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_context(user_data=None, bot_data=None):
    ctx = MagicMock()
    ctx.user_data = user_data if user_data is not None else {}
    ctx.bot_data = bot_data if bot_data is not None else {}
    return ctx


def _make_callback_query(data: str, message_text: str = "Line1\nLine2"):
    query = AsyncMock()
    query.data = data
    query.message = MagicMock()
    query.message.text = message_text
    query.message.caption = None
    query.message.reply_text = AsyncMock()
    return query


def _make_update_with_query(query, chat_id: int = -100):
    update = MagicMock()
    update.callback_query = query
    update.effective_chat = MagicMock()
    update.effective_chat.id = chat_id
    update.effective_user = MagicMock()
    update.effective_user.id = chat_id
    return update


def _make_message_update(text: str, chat_type: str = "private", user_name: str = "Alice"):
    import telegram.constants
    update = MagicMock()
    update.message = MagicMock()
    update.message.text = text
    update.message.chat = MagicMock()
    update.message.chat.type = chat_type
    update.message.from_user = MagicMock()
    update.message.from_user.full_name = user_name
    update.message.reply_text = AsyncMock()
    return update


# ---------------------------------------------------------------------------
# _on_reply_button
# ---------------------------------------------------------------------------

class TestOnReplyButton:
    @pytest.mark.asyncio
    async def test_stores_pending_reply_chat_id(self):
        query = _make_callback_query("reply:42")
        update = _make_update_with_query(query)
        ctx = _make_context(bot_data={"allowed_chat_id": -100})

        await _on_reply_button(update, ctx)

        assert ctx.user_data[PENDING_REPLY_KEY] == 42

    @pytest.mark.asyncio
    async def test_stores_label_from_first_line(self):
        query = _make_callback_query("reply:42", message_text="First line\nSecond line")
        update = _make_update_with_query(query)
        ctx = _make_context(bot_data={"allowed_chat_id": -100})

        await _on_reply_button(update, ctx)

        assert ctx.user_data[PENDING_REPLY_LABEL_KEY] == "First line"

    @pytest.mark.asyncio
    async def test_ignores_non_reply_callback(self):
        query = _make_callback_query("something_else")
        update = _make_update_with_query(query)
        ctx = _make_context(bot_data={"allowed_chat_id": -100})

        await _on_reply_button(update, ctx)

        assert PENDING_REPLY_KEY not in ctx.user_data

    @pytest.mark.asyncio
    async def test_ignores_unauthorized_chat(self):
        query = _make_callback_query("reply:42")
        update = _make_update_with_query(query, chat_id=9999)
        ctx = _make_context(bot_data={"allowed_chat_id": -100})

        await _on_reply_button(update, ctx)

        assert PENDING_REPLY_KEY not in ctx.user_data

    @pytest.mark.asyncio
    async def test_chat_id_fallback_to_string_if_not_int(self):
        query = _make_callback_query("reply:notanint")
        update = _make_update_with_query(query)
        ctx = _make_context(bot_data={"allowed_chat_id": -100})

        await _on_reply_button(update, ctx)

        assert ctx.user_data[PENDING_REPLY_KEY] == "notanint"

    @pytest.mark.asyncio
    async def test_prompts_user_to_write_reply(self):
        query = _make_callback_query("reply:42", message_text="Hello")
        update = _make_update_with_query(query)
        ctx = _make_context(bot_data={"allowed_chat_id": -100})

        await _on_reply_button(update, ctx)

        query.message.reply_text.assert_called_once()


# ---------------------------------------------------------------------------
# _on_cancel
# ---------------------------------------------------------------------------

class TestOnCancel:
    @pytest.mark.asyncio
    async def test_clears_pending_reply(self):
        update = MagicMock()
        update.message = MagicMock()
        update.message.reply_text = AsyncMock()
        ctx = _make_context(user_data={
            PENDING_REPLY_KEY: 42,
            PENDING_REPLY_LABEL_KEY: "label",
        })

        await _on_cancel(update, ctx)

        assert PENDING_REPLY_KEY not in ctx.user_data
        assert PENDING_REPLY_LABEL_KEY not in ctx.user_data

    @pytest.mark.asyncio
    async def test_responds_when_no_pending_reply(self):
        update = MagicMock()
        update.message = MagicMock()
        update.message.reply_text = AsyncMock()
        ctx = _make_context()

        await _on_cancel(update, ctx)

        update.message.reply_text.assert_called_once()


# ---------------------------------------------------------------------------
# _on_text_reply — regression: elements must be defined for DM chats (issue #7)
# ---------------------------------------------------------------------------

class TestOnTextReply:
    @pytest.mark.asyncio
    async def test_sends_to_max_in_private_chat(self):
        """Regression: NameError on 'elements' must not occur in private/DM chats."""
        max_client = MagicMock()
        max_client.send_message = AsyncMock(return_value={"ok": True})

        update = _make_message_update("Hello", chat_type="private")
        ctx = _make_context(
            user_data={PENDING_REPLY_KEY: 42, PENDING_REPLY_LABEL_KEY: "Chat"},
            bot_data={"max_client": max_client},
        )

        await _on_text_reply(update, ctx)

        max_client.send_message.assert_called_once_with(42, "Hello", [])

    @pytest.mark.asyncio
    async def test_sends_to_max_in_group_chat_with_sender_prefix(self):
        max_client = MagicMock()
        max_client.send_message = AsyncMock(return_value={"ok": True})

        update = _make_message_update("Hello", chat_type="group", user_name="Bob")
        ctx = _make_context(
            user_data={PENDING_REPLY_KEY: 55, PENDING_REPLY_LABEL_KEY: "Group"},
            bot_data={"max_client": max_client},
        )

        await _on_text_reply(update, ctx)

        call_args = max_client.send_message.call_args
        sent_text = call_args[0][1]
        sent_elements = call_args[0][2]
        assert "Bob" in sent_text
        assert sent_elements != []

    @pytest.mark.asyncio
    async def test_sends_to_max_in_supergroup_chat_with_sender_prefix(self):
        max_client = MagicMock()
        max_client.send_message = AsyncMock(return_value={"ok": True})

        update = _make_message_update("Hi", chat_type="supergroup", user_name="Carol")
        ctx = _make_context(
            user_data={PENDING_REPLY_KEY: 77, PENDING_REPLY_LABEL_KEY: "Supergroup"},
            bot_data={"max_client": max_client},
        )

        await _on_text_reply(update, ctx)

        call_args = max_client.send_message.call_args
        sent_text = call_args[0][1]
        assert "Carol" in sent_text

    @pytest.mark.asyncio
    async def test_does_nothing_without_pending_reply(self):
        max_client = MagicMock()
        max_client.send_message = AsyncMock()

        update = _make_message_update("Hello")
        ctx = _make_context(bot_data={"max_client": max_client})

        await _on_text_reply(update, ctx)

        max_client.send_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_clears_pending_state_after_send(self):
        max_client = MagicMock()
        max_client.send_message = AsyncMock(return_value={"ok": True})

        update = _make_message_update("Hello")
        ctx = _make_context(
            user_data={PENDING_REPLY_KEY: 42, PENDING_REPLY_LABEL_KEY: "label"},
            bot_data={"max_client": max_client},
        )

        await _on_text_reply(update, ctx)

        assert PENDING_REPLY_KEY not in ctx.user_data
        assert PENDING_REPLY_LABEL_KEY not in ctx.user_data

    @pytest.mark.asyncio
    async def test_replies_ok_on_success(self):
        max_client = MagicMock()
        max_client.send_message = AsyncMock(return_value={"ok": True})

        update = _make_message_update("Hi", chat_type="private")
        ctx = _make_context(
            user_data={PENDING_REPLY_KEY: 1, PENDING_REPLY_LABEL_KEY: "X"},
            bot_data={"max_client": max_client},
        )

        await _on_text_reply(update, ctx)

        update.message.reply_text.assert_called_once()
        args = update.message.reply_text.call_args[0][0]
        assert "✅" in args

    @pytest.mark.asyncio
    async def test_replies_warning_when_max_client_missing(self):
        update = _make_message_update("Hello")
        ctx = _make_context(
            user_data={PENDING_REPLY_KEY: 42, PENDING_REPLY_LABEL_KEY: "label"},
            bot_data={},
        )

        await _on_text_reply(update, ctx)

        update.message.reply_text.assert_called_once()
        args = update.message.reply_text.call_args[0][0]
        assert "⚠️" in args

    @pytest.mark.asyncio
    async def test_replies_warning_on_send_failure(self):
        max_client = MagicMock()
        max_client.send_message = AsyncMock(return_value=None)

        update = _make_message_update("Hello", chat_type="private")
        ctx = _make_context(
            user_data={PENDING_REPLY_KEY: 42, PENDING_REPLY_LABEL_KEY: "label"},
            bot_data={"max_client": max_client},
        )

        await _on_text_reply(update, ctx)

        args = update.message.reply_text.call_args[0][0]
        assert "⚠️" in args

    @pytest.mark.asyncio
    async def test_replies_warning_on_exception(self):
        max_client = MagicMock()
        max_client.send_message = AsyncMock(side_effect=RuntimeError("boom"))

        update = _make_message_update("Hello", chat_type="private")
        ctx = _make_context(
            user_data={PENDING_REPLY_KEY: 42, PENDING_REPLY_LABEL_KEY: "label"},
            bot_data={"max_client": max_client},
        )

        await _on_text_reply(update, ctx)

        args = update.message.reply_text.call_args[0][0]
        assert "⚠️" in args


    @pytest.mark.asyncio
    async def test_escapes_html_in_success_label(self):
        max_client = MagicMock()
        max_client.send_message = AsyncMock(return_value={"ok": True})

        update = _make_message_update("Hi", chat_type="private")
        ctx = _make_context(
            user_data={PENDING_REPLY_KEY: 1, PENDING_REPLY_LABEL_KEY: "<b>evil</b>"},
            bot_data={"max_client": max_client},
        )

        await _on_text_reply(update, ctx)

        args = update.message.reply_text.call_args[0][0]
        assert '<b>evil</b>' not in args
        assert '&lt;b&gt;evil&lt;/b&gt;' in args


# ---------------------------------------------------------------------------
# build_tg_app — base_url wiring
# ---------------------------------------------------------------------------

class TestBuildTgAppBaseUrl:
    def test_base_url_configured_when_set(self):
        with patch("app.tg_handler.Application") as application_cls:
            token_builder = application_cls.builder.return_value.token.return_value
            build_tg_app("tok", MagicMock(), "123", base_url="http://localhost:8081")

        token_builder.base_url.assert_called_once_with("http://localhost:8081/bot")
        token_builder.base_url.return_value.base_file_url.assert_called_once_with(
            "http://localhost:8081/file/bot"
        )

    def test_base_url_not_touched_when_unset(self):
        with patch("app.tg_handler.Application") as application_cls:
            token_builder = application_cls.builder.return_value.token.return_value
            build_tg_app("tok", MagicMock(), "123")

        token_builder.base_url.assert_not_called()


# ---------------------------------------------------------------------------
# _on_media_reply
# ---------------------------------------------------------------------------

def _make_media_update(kind: str = "photo", caption: str = "", chat_type: str = "private",
                       user_name: str = "Alice", file_name: str | None = None,
                       data: bytes = b"filebytes"):
    """Telegram update carrying one attachment of the given kind."""
    update = MagicMock()
    update.message = MagicMock()
    update.message.media_group_id = None
    update.message.caption = caption
    update.message.chat = MagicMock()
    update.message.chat.type = chat_type
    update.message.from_user = MagicMock()
    update.message.from_user.full_name = user_name
    update.message.reply_text = AsyncMock()

    # Every media slot is empty unless this update carries that kind.
    for slot in ("photo", "document", "video", "voice", "audio", "animation"):
        setattr(update.message, slot, None)

    tg_file = MagicMock()
    tg_file.download_as_bytearray = AsyncMock(return_value=bytearray(data))
    obj = MagicMock()
    obj.get_file = AsyncMock(return_value=tg_file)
    if file_name is not None:
        obj.file_name = file_name

    if kind == "photo":
        update.message.photo = [MagicMock(), obj]  # largest resolution is last
    else:
        setattr(update.message, kind, obj)
    return update


def _make_max_client(attach=None, send_ok=True):
    client = MagicMock()
    client.upload_file = AsyncMock(return_value=attach if attach is not None else {
        "_type": "FILE", "fileId": "fid", "token": "tok", "name": "photo.jpg", "size": 9,
    })
    client.send_message = AsyncMock(return_value={"ok": True} if send_ok else {})
    return client


class TestOnMediaReply:
    @pytest.mark.asyncio
    async def test_photo_uploaded_and_sent(self):
        max_client = _make_max_client()
        update = _make_media_update("photo")
        ctx = _make_context(
            user_data={PENDING_REPLY_KEY: 42, PENDING_REPLY_LABEL_KEY: "Chat"},
            bot_data={"max_client": max_client},
        )

        await _on_media_reply(update, ctx)

        max_client.upload_file.assert_awaited_once()
        data, filename = max_client.upload_file.await_args.args
        assert data == b"filebytes"
        assert filename == "photo.jpg"
        attaches = max_client.send_message.await_args.kwargs["attaches"]
        assert attaches[0]["fileId"] == "fid"

    @pytest.mark.asyncio
    async def test_document_uses_its_filename(self):
        max_client = _make_max_client()
        update = _make_media_update("document", file_name="report.pdf")
        ctx = _make_context(
            user_data={PENDING_REPLY_KEY: 42},
            bot_data={"max_client": max_client},
        )

        await _on_media_reply(update, ctx)

        assert max_client.upload_file.await_args.args[1] == "report.pdf"

    @pytest.mark.asyncio
    async def test_caption_is_forwarded_as_text(self):
        max_client = _make_max_client()
        update = _make_media_update("photo", caption="look at this")
        ctx = _make_context(
            user_data={PENDING_REPLY_KEY: 42},
            bot_data={"max_client": max_client},
        )

        await _on_media_reply(update, ctx)

        assert max_client.send_message.await_args.args[1] == "look at this"

    @pytest.mark.asyncio
    async def test_group_chat_prefixes_sender_name(self):
        max_client = _make_max_client()
        update = _make_media_update("photo", caption="hi", chat_type="group", user_name="Bob")
        ctx = _make_context(
            user_data={PENDING_REPLY_KEY: 42},
            bot_data={"max_client": max_client},
        )

        await _on_media_reply(update, ctx)

        text = max_client.send_message.await_args.args[1]
        elements = max_client.send_message.await_args.args[2]
        assert "Bob" in text
        assert elements != []

    @pytest.mark.asyncio
    async def test_does_nothing_without_pending_reply(self):
        """A photo sent without pressing Reply first must not crash or upload anything."""
        max_client = _make_max_client()
        update = _make_media_update("photo")
        ctx = _make_context(bot_data={"max_client": max_client})

        await _on_media_reply(update, ctx)

        max_client.upload_file.assert_not_called()
        max_client.send_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_clears_pending_state(self):
        max_client = _make_max_client()
        update = _make_media_update("photo")
        ctx = _make_context(
            user_data={PENDING_REPLY_KEY: 42, PENDING_REPLY_LABEL_KEY: "Chat"},
            bot_data={"max_client": max_client},
        )

        await _on_media_reply(update, ctx)

        assert PENDING_REPLY_KEY not in ctx.user_data
        assert PENDING_REPLY_LABEL_KEY not in ctx.user_data

    @pytest.mark.asyncio
    async def test_reports_when_max_client_missing(self):
        update = _make_media_update("photo")
        ctx = _make_context(user_data={PENDING_REPLY_KEY: 42}, bot_data={})

        await _on_media_reply(update, ctx)

        update.message.reply_text.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reports_failed_upload_and_skips_send(self):
        max_client = _make_max_client(attach=None)
        max_client.upload_file = AsyncMock(return_value=None)
        update = _make_media_update("photo")
        ctx = _make_context(
            user_data={PENDING_REPLY_KEY: 42},
            bot_data={"max_client": max_client},
        )

        await _on_media_reply(update, ctx)

        max_client.send_message.assert_not_called()
        update.message.reply_text.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_never_sends_telegram_file_url_to_max(self):
        """Regression for issue #35: the bot token must never reach Max."""
        max_client = _make_max_client()
        update = _make_media_update("photo", caption="hi")
        tg_file = await update.message.photo[-1].get_file()
        tg_file.file_path = "https://api.telegram.org/file/bot123:SECRET/photos/f.jpg"
        ctx = _make_context(
            user_data={PENDING_REPLY_KEY: 42},
            bot_data={"max_client": max_client},
        )

        await _on_media_reply(update, ctx)

        sent_text = max_client.send_message.await_args.args[1]
        assert "api.telegram.org" not in sent_text
        assert "SECRET" not in sent_text

    @pytest.mark.asyncio
    async def test_upload_error_is_reported_not_raised(self):
        max_client = _make_max_client()
        max_client.upload_file = AsyncMock(side_effect=RuntimeError("boom"))
        update = _make_media_update("photo")
        ctx = _make_context(
            user_data={PENDING_REPLY_KEY: 42},
            bot_data={"max_client": max_client},
        )

        await _on_media_reply(update, ctx)

        update.message.reply_text.assert_awaited_once()


def _make_album_update(message_id, kind="photo", caption="", *, group="album-1", user_id=7, chat_id=-100):
    update = _make_media_update(kind, caption=caption, file_name=f"{message_id}.{kind}", data=str(message_id).encode())
    update.effective_chat.id = chat_id
    update.effective_user.id = user_id
    update.message.message_id = message_id
    update.message.media_group_id = group
    return update


async def _wait_for_album_delivery(ctx):
    if groups := ctx.bot_data.get("tg_albums"):
        tasks = [album.task for album in groups.active.values()]
        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2)
        for result in results:
            if isinstance(result, Exception):
                raise result


@pytest.fixture
def fast_album(monkeypatch):
    monkeypatch.setattr("app.tg_handler._ALBUM_IDLE_SECONDS", 0.02)


def _album_client():
    client = _make_max_client()
    client.album_session = object()
    client.upload_photo = AsyncMock(side_effect=lambda data: {"_type": "PHOTO", "photoToken": data.decode()})
    return client


@pytest.mark.parametrize("count", [3, 10])
async def test_album_sends_all_photos_in_message_order(count, fast_album):
    client = _album_client()
    ctx = _make_context(user_data={PENDING_REPLY_KEY: 42}, bot_data={"max_client": client})
    ids = list(range(10, 10 + count))

    for message_id in reversed(ids):
        await _on_media_reply(_make_album_update(message_id), ctx)
    await _wait_for_album_delivery(ctx)

    client.send_message.assert_awaited_once_with(42, "", [], attaches=[{"_type": "PHOTO", "photoToken": str(i)} for i in ids])


async def test_photo_album_uses_native_http_uploads_and_one_ordered_max_request(fast_album):
    from aiohttp import ClientSession, web
    from aiohttp.test_utils import TestServer

    from app.max_client import MaxClient, OpCode, decode_frame

    client = MaxClient("fixture", "fixture-device")
    outbound = []
    upload_bodies = []

    async def receive_photo(request):
        part = await (await request.multipart()).next()
        assert part.name == "file"
        assert part.filename == "photo.jpg"
        assert part.headers["Content-Type"] == "image/jpeg"
        body = bytes(await part.read())
        upload_bodies.append(body)
        response = web.json_response({"photos": {"fixture-id": {"token": f"photo-{body.decode()}"}}})
        response.enable_compression(force=web.ContentCoding.gzip)
        return response

    app = web.Application()
    app.router.add_post("/photo", receive_photo)
    async with TestServer(app) as server, ClientSession() as session:
        client._session = session

        async def send_bytes(frame):
            request = decode_frame(frame)
            outbound.append(request)
            op = request["opcode"]
            cmd = 1
            if op == OpCode.PHOTO_UPLOAD:
                assert request["payload"] == {"count": 1, "profile": False}
                payload = {"url": str(server.make_url("/photo").with_query(photoIds="fixture-id"))}
            else:
                assert op == OpCode.SEND_MESSAGE
                attaches = request["payload"]["message"]["attaches"]
                if sum(attach["_type"] == "FILE" for attach in attaches) > 1:
                    cmd = 3
                    payload = {"error": "proto.payload", "message": "Must be only one FILE attachment"}
                else:
                    assert all(attach["_type"] == "PHOTO" for attach in attaches)
                    payload = {"message": {"id": 100}}
            await client._handle({"cmd": cmd, "opcode": op, "seq": request["seq"], "payload": payload})

        client._ws = MagicMock(closed=False, send_bytes=AsyncMock(side_effect=send_bytes))
        await client._handle({"cmd": 1, "opcode": OpCode.AUTH_SNAPSHOT, "payload": {
            "profile": {"contact": {"id": 1}},
        }})
        ctx = _make_context(user_data={PENDING_REPLY_KEY: -42}, bot_data={"max_client": client})
        first = _make_album_update(10, caption="первая подпись")
        await _on_media_reply(_make_album_update(11, caption="вторая подпись"), ctx)
        await _on_media_reply(first, ctx)
        await _wait_for_album_delivery(ctx)

    assert [request["opcode"] for request in outbound] == [
        OpCode.PHOTO_UPLOAD, OpCode.PHOTO_UPLOAD, OpCode.SEND_MESSAGE,
    ]
    assert upload_bodies == [b"10", b"11"]
    assert outbound[-1]["payload"]["chatId"] == -42
    message = outbound[-1]["payload"]["message"]
    assert message["text"] == "первая подпись\n\nвторая подпись"
    assert message["attaches"] == [{"_type": "PHOTO", "photoToken": f"photo-{i}"} for i in (10, 11)]
    assert "Альбом отправлен" in first.message.reply_text.await_args.args[0]


@pytest.mark.parametrize("kinds", [("photo", "video"), ("document", "document")])
async def test_non_photo_group_is_reported_without_uploading(kinds, fast_album):
    client = _album_client()
    ctx = _make_context(user_data={PENDING_REPLY_KEY: 42}, bot_data={"max_client": client})
    first = _make_album_update(10, kinds[0])
    await _on_media_reply(first, ctx)
    await _on_media_reply(_make_album_update(11, kinds[1]), ctx)
    await _wait_for_album_delivery(ctx)

    client.upload_file.assert_not_awaited()
    client.upload_photo.assert_not_awaited()
    client.send_message.assert_not_awaited()
    assert "только альбомы из фотографий" in first.message.reply_text.await_args.args[0]


async def test_album_waits_for_delayed_items(monkeypatch):
    monkeypatch.setattr("app.tg_handler._ALBUM_IDLE_SECONDS", 0.15)
    client = _album_client()
    ctx = _make_context(user_data={PENDING_REPLY_KEY: 42}, bot_data={"max_client": client})

    await _on_media_reply(_make_album_update(10), ctx)
    await asyncio.sleep(0.09)
    await _on_media_reply(_make_album_update(12), ctx)
    await asyncio.sleep(0.09)
    client.upload_photo.assert_not_awaited()
    await _on_media_reply(_make_album_update(11), ctx)
    await _wait_for_album_delivery(ctx)

    client.send_message.assert_awaited_once()
    assert [call.args[0] for call in client.upload_photo.await_args_list] == [b"10", b"11", b"12"]


@pytest.mark.parametrize("failure", [None, OSError("fixture upload failure")])
async def test_album_upload_failure_does_not_send_partial_album(failure, fast_album):
    client = _album_client()
    client.upload_photo.side_effect = [{"_type": "PHOTO", "photoToken": "10"}, failure]
    ctx = _make_context(user_data={PENDING_REPLY_KEY: 42}, bot_data={"max_client": client})
    first = _make_album_update(10)
    await _on_media_reply(first, ctx)
    await _on_media_reply(_make_album_update(11), ctx)
    await _wait_for_album_delivery(ctx)

    client.send_message.assert_not_awaited()
    first.message.reply_text.assert_awaited_once()
    assert "вложение 2 из 2" in first.message.reply_text.await_args.args[0]
    assert "Альбом не отправлен" in first.message.reply_text.await_args.args[0]


async def test_album_keeps_original_target_during_upload_and_ignores_duplicates(fast_album):
    client = _album_client()
    uploading = asyncio.Event()
    resume = asyncio.Event()

    async def upload(data):
        uploading.set()
        await resume.wait()
        return {"_type": "PHOTO", "photoToken": data.decode()}

    client.upload_photo.side_effect = upload
    ctx = _make_context(user_data={PENDING_REPLY_KEY: 42}, bot_data={"max_client": client, "allowed_chat_id": -100})
    await _on_media_reply(_make_album_update(10), ctx)
    await _on_media_reply(_make_album_update(11), ctx)
    await asyncio.wait_for(uploading.wait(), timeout=1)
    selection = _make_update_with_query(_make_callback_query("reply:99"))
    selection.update_id = 50
    await _on_reply_button(selection, ctx)

    await _on_media_reply(_make_album_update(11), ctx)
    resume.set()
    await _wait_for_album_delivery(ctx)
    await _on_media_reply(_make_album_update(10), ctx)

    late = _make_album_update(12)
    await _on_media_reply(late, ctx)
    await _on_media_reply(late, ctx)

    client.send_message.assert_awaited_once_with(42, "", [], attaches=[{"_type": "PHOTO", "photoToken": "10"}, {"_type": "PHOTO", "photoToken": "11"}])
    assert client.upload_photo.await_count == 2
    assert ctx.user_data[PENDING_REPLY_KEY] == 99
    late.message.reply_text.assert_awaited_once()
    assert "не отправлено" in late.message.reply_text.await_args.args[0]


@pytest.mark.parametrize("during_upload", [False, True])
async def test_cancel_album_and_ignore_late_items(during_upload, fast_album):
    client = _album_client()
    uploading = asyncio.Event()

    async def upload(*args, **kwargs):
        uploading.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            return {"_type": "PHOTO", "photoToken": "10"}

    client.upload_photo.side_effect = upload
    ctx = _make_context(user_data={PENDING_REPLY_KEY: 42}, bot_data={"max_client": client})
    await _on_media_reply(_make_album_update(10), ctx)
    if during_upload:
        await _on_media_reply(_make_album_update(11), ctx)
        await asyncio.wait_for(uploading.wait(), timeout=1)
    cancel = _make_message_update("/cancel")
    cancel.effective_chat.id = -100
    cancel.effective_user.id = 7
    await _on_cancel(cancel, ctx)
    await _wait_for_album_delivery(ctx)

    ctx.user_data[PENDING_REPLY_KEY] = 99
    await _on_media_reply(_make_album_update(12), ctx)

    client.send_message.assert_not_awaited()
    assert "отменён" in cancel.message.reply_text.await_args.args[0]
    assert ctx.user_data[PENDING_REPLY_KEY] == 99


@pytest.mark.parametrize("new_session", [None, object()])
async def test_album_aborts_on_max_disconnect_or_session_change(new_session, fast_album):
    client = _album_client()
    async def upload(*args, **kwargs):
        client.album_session = new_session
        return {"_type": "PHOTO", "photoToken": "10"}

    client.upload_photo.side_effect = upload
    ctx = _make_context(user_data={PENDING_REPLY_KEY: 42}, bot_data={"max_client": client})
    first = _make_album_update(10)
    await _on_media_reply(first, ctx)
    await _on_media_reply(_make_album_update(11), ctx)
    await _wait_for_album_delivery(ctx)

    client.upload_photo.assert_awaited_once()
    client.send_message.assert_not_awaited()
    assert "Альбом не отправлен" in first.message.reply_text.await_args.args[0]


async def test_album_never_claims_target_from_another_telegram_chat_or_user(fast_album):
    client = _album_client()
    groups = {"max_client": client, "allowed_chat_id": -100}
    selected = _make_context(bot_data=groups)
    other_user = _make_context(bot_data=groups)
    selection = _make_update_with_query(_make_callback_query("reply:42"))
    selection.update_id = 50
    await _on_reply_button(selection, selected)

    await _on_media_reply(_make_album_update(10, user_id=15), other_user)
    await _on_media_reply(_make_album_update(10, chat_id=-900), selected)
    assert selected.user_data[PENDING_REPLY_KEY] == 42
    for message_id in (10, 11):
        update = _make_album_update(message_id)
        update.update_id = 51 + message_id
        await _on_media_reply(update, selected)
    await _on_media_reply(_make_album_update(12, user_id=15), other_user)
    await _wait_for_album_delivery(selected)

    client.send_message.assert_awaited_once()
    assert client.send_message.await_args.args[0] == 42
    assert len(client.send_message.await_args.kwargs["attaches"]) == 2


@pytest.mark.parametrize("during_write", [True, False], ids=["during-write", "awaiting-reply"])
async def test_album_disconnect_during_send_reports_unconfirmed_without_retry(fast_album, during_write):
    from app.max_client import MaxClient, OpCode, decode_frame

    client = MaxClient("fixture", "fixture-device")
    auth = {"cmd": 1, "opcode": OpCode.AUTH_SNAPSHOT, "payload": {"profile": {"contact": {"id": 42}}}}
    started = asyncio.Event()
    disconnected = asyncio.Event()

    async def send_bytes(frame):
        request = decode_frame(frame)
        assert request["opcode"] == OpCode.SEND_MESSAGE
        assert request["payload"]["chatId"] == 42
        assert [attach["photoToken"] for attach in request["payload"]["message"]["attaches"]] == ["10", "11"]
        started.set()
        if during_write:
            await disconnected.wait()
            raise ConnectionResetError("fixture socket disconnected")

    old_ws = MagicMock(closed=False, send_bytes=AsyncMock(side_effect=send_bytes))
    new_ws = MagicMock(closed=False, send_bytes=AsyncMock())
    client._ws = old_ws
    await client._handle(auth)
    client.upload_photo = AsyncMock(side_effect=lambda data: {"_type": "PHOTO", "photoToken": data.decode()})

    ctx = _make_context(user_data={PENDING_REPLY_KEY: 42}, bot_data={"max_client": client})
    first = _make_album_update(10)
    await _on_media_reply(first, ctx)
    await _on_media_reply(_make_album_update(11), ctx)
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        old_ws.closed = True
        if not during_write:
            # The receive loop cancels the outstanding RPC on disconnect.
            for pending in client._pending.values():
                pending.cancel()
        client._ws = new_ws
        await client._handle(auth)
    finally:
        disconnected.set()
        await _wait_for_album_delivery(ctx)

    old_ws.send_bytes.assert_awaited_once()
    new_ws.send_bytes.assert_not_awaited()
    first.message.reply_text.assert_awaited_once()
    assert "Max не подтвердил отправку альбома" in first.message.reply_text.await_args.args[0]
    assert client._pending == {}


async def test_album_cancel_during_send_does_not_report_it_as_cancelled(fast_album):
    client = _album_client()
    sending = asyncio.Event()
    resume = asyncio.Event()

    async def send(*args, **kwargs):
        sending.set()
        await resume.wait()
        return {"ok": True}

    client.send_message.side_effect = send
    ctx = _make_context(user_data={PENDING_REPLY_KEY: 42}, bot_data={"max_client": client})
    await _on_media_reply(_make_album_update(10), ctx)
    await _on_media_reply(_make_album_update(11), ctx)
    await asyncio.wait_for(sending.wait(), timeout=1)
    cancel = _make_message_update("/cancel")
    cancel.effective_chat.id = -100
    cancel.effective_user.id = 7
    await _on_cancel(cancel, ctx)
    resume.set()
    await _wait_for_album_delivery(ctx)

    assert "уже отправляется" in cancel.message.reply_text.await_args.args[0]
    client.send_message.assert_awaited_once()


async def test_album_with_one_received_element_is_reported_as_incomplete(fast_album):
    client = _album_client()
    ctx = _make_context(user_data={PENDING_REPLY_KEY: 42}, bot_data={"max_client": client})
    update = _make_album_update(10)
    await _on_media_reply(update, ctx)
    await _wait_for_album_delivery(ctx)

    client.upload_photo.assert_not_awaited()
    client.send_message.assert_not_awaited()
    assert "только один элемент" in update.message.reply_text.await_args.args[0]


async def test_album_update_from_before_recipient_selection_is_not_rebound(fast_album):
    client = _album_client()
    ctx = _make_context(bot_data={"max_client": client})
    selection = _make_update_with_query(_make_callback_query("reply:99"))
    selection.update_id = 50
    await _on_reply_button(selection, ctx)
    first = _make_album_update(10)
    first.update_id = 49
    second = _make_album_update(11)
    second.update_id = 51
    await _on_media_reply(first, ctx)
    await _on_media_reply(second, ctx)
    await _wait_for_album_delivery(ctx)

    assert ctx.user_data[PENDING_REPLY_KEY] == 99
    client.send_message.assert_not_awaited()


async def test_stopping_telegram_cancels_album_collection(fast_album):
    client = _album_client()
    ctx = _make_context(user_data={PENDING_REPLY_KEY: 42}, bot_data={"max_client": client})
    await _on_media_reply(_make_album_update(10), ctx)
    await _on_media_reply(_make_album_update(11), ctx)

    app = MagicMock(bot_data=ctx.bot_data)
    await stop_media_groups(app)

    assert "tg_albums" not in ctx.bot_data
    client.upload_photo.assert_not_awaited()
    client.send_message.assert_not_awaited()


async def test_concurrent_albums_keep_separate_targets_and_bound_uploads(fast_album):
    client = _album_client()
    started = asyncio.Event()
    resume = asyncio.Event()
    in_flight = peak = 0

    async def upload(data):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        if in_flight == 2:
            started.set()
        try:
            await resume.wait()
            return {"_type": "PHOTO", "photoToken": data.decode()}
        finally:
            in_flight -= 1

    client.upload_photo.side_effect = upload
    ctx = _make_context(bot_data={"max_client": client})
    for target in (1, 2, 3):
        ctx.user_data[PENDING_REPLY_KEY] = target
        await _on_media_reply(_make_album_update(target * 10, group=f"group-{target}"), ctx)
    for target in (3, 1, 2):
        await _on_media_reply(_make_album_update(target * 10 + 1, group=f"group-{target}"), ctx)

    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        assert client.upload_photo.await_count == 2
    finally:
        resume.set()
        await _wait_for_album_delivery(ctx)

    assert peak == 2
    assert {call.args[0]: [int(attach["photoToken"]) for attach in call.kwargs["attaches"]]
            for call in client.send_message.await_args_list} == {1: [10, 11], 2: [20, 21], 3: [30, 31]}
    assert client.send_message.await_count == 3


async def test_late_photo_during_upload_aborts_instead_of_sending_partial_album(fast_album):
    client = _album_client()
    uploading = asyncio.Event()
    resume = asyncio.Event()

    async def upload(data):
        uploading.set()
        await resume.wait()
        return {"_type": "PHOTO", "photoToken": data.decode()}

    client.upload_photo.side_effect = upload
    ctx = _make_context(user_data={PENDING_REPLY_KEY: 42}, bot_data={"max_client": client})
    first = _make_album_update(10)
    await _on_media_reply(first, ctx)
    await _on_media_reply(_make_album_update(11), ctx)
    await asyncio.wait_for(uploading.wait(), timeout=1)
    await _on_media_reply(_make_album_update(12), ctx)
    resume.set()
    await _wait_for_album_delivery(ctx)

    client.send_message.assert_not_awaited()
    assert "Отправьте альбом заново" in first.message.reply_text.await_args.args[0]


async def test_album_reports_cancelled_rpc_as_disconnection(fast_album):
    client = _album_client()
    client.upload_photo.side_effect = asyncio.CancelledError
    ctx = _make_context(user_data={PENDING_REPLY_KEY: 42}, bot_data={"max_client": client})
    first = _make_album_update(10)
    await _on_media_reply(first, ctx)
    await _on_media_reply(_make_album_update(11), ctx)
    await _wait_for_album_delivery(ctx)

    client.send_message.assert_not_awaited()
    assert "Соединение с Max сменилось или потеряно" in first.message.reply_text.await_args.args[0]


async def test_album_collection_has_a_hard_deadline(monkeypatch):
    monkeypatch.setattr("app.tg_handler._ALBUM_IDLE_SECONDS", 10)
    monkeypatch.setattr("app.tg_handler._ALBUM_MAX_WAIT_SECONDS", 0.02)
    client = _album_client()
    ctx = _make_context(user_data={PENDING_REPLY_KEY: 42}, bot_data={"max_client": client})
    await _on_media_reply(_make_album_update(10), ctx)
    await _on_media_reply(_make_album_update(11), ctx)
    await _wait_for_album_delivery(ctx)
    client.send_message.assert_awaited_once()
