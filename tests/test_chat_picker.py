import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import ForceReply, Message

from app import tg_handler
from app.chat_directory import ChatDirectory
from app.max_client import ChatPickerSnapshot, MaxClient, OpCode


def _chat(chat_id, title=None, *, kind="DIALOG", status="ACTIVE", participants=None):
    return {"id": chat_id, "title": title, "type": kind, "status": status, "participants": participants}


def _client(chats=(), marker=100):
    return SimpleNamespace(
        album_session=object(), chat_picker_snapshot=ChatPickerSnapshot(900, tuple(chats), marker),
        cmd=AsyncMock(return_value={}), fetch_chats_page=AsyncMock(), send_message=AsyncMock(return_value={"ok": True}),
        upload_file=AsyncMock(return_value={"_type": "FILE", "fileId": 1}),
        upload_photo=AsyncMock(side_effect=[{"_type": "PHOTO", "photoId": 1}, {"_type": "PHOTO", "photoId": 2}]),
    )


def _context(client):
    return SimpleNamespace(user_data={}, bot_data={"allowed_chat_id": -100, "max_client": client},
                           bot=SimpleNamespace(id=999))


def _message(message_id, *, target=None, album=None, photo=None, user_id=42, chat_id=-100):
    msg = MagicMock(spec=Message)
    msg.message_id = message_id
    msg.chat_id = chat_id
    msg.chat = SimpleNamespace(type="group")
    msg.from_user = SimpleNamespace(id=user_id, full_name="Test User")
    msg.reply_to_message = None if target is None else SimpleNamespace(message_id=target)
    msg.media_group_id = album
    msg.photo = (photo,) if photo is not None else ()
    msg.caption = None
    msg.text = "Test message"
    return msg


def _update(message, query=None, *, user_id=42):
    return SimpleNamespace(
        message=message if query is None else None, callback_query=query,
        effective_user=SimpleNamespace(id=user_id, full_name="Test User"),
        effective_chat=SimpleNamespace(id=message.chat_id), update_id=message.message_id + 100,
    )


async def _open(context):
    command = _message(10)
    listing = _message(11)
    command.reply_text.return_value = listing
    await tg_handler._on_chats(_update(command), context)
    return listing, command.reply_text.await_args.kwargs["reply_markup"]


def _data(markup, label):
    return next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == label)


async def _click(context, message, data, *, user_id=42):
    query = SimpleNamespace(
        data=data, message=message, answer=AsyncMock(), edit_message_text=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
    )
    await tg_handler._on_chat_picker_button(_update(message, query, user_id=user_id), context)
    return query


async def _select(context):
    listing, markup = await _open(context)
    prompt = _message(12)
    prompt.from_user = context.bot
    prompt.text = "Test User, ответьте на это сообщение, чтобы отправить в MAX → Other.\nДля отмены используйте /cancel."
    listing.reply_text.return_value = prompt
    await _click(context, listing, _data(markup, "Other"))
    assert isinstance(listing.reply_text.await_args.kwargs["reply_markup"], ForceReply)
    return prompt


async def _legacy(context, source_id=30, prompt_id=31):
    original = _message(source_id)
    original.reply_text.return_value = _message(prompt_id)
    query = SimpleNamespace(data="reply:77", message=original, from_user=original.from_user, answer=AsyncMock())
    await tg_handler._on_reply_button(_update(original, query), context)
    return original


@pytest.mark.parametrize("available", [False, True])
@pytest.mark.parametrize("previous", ["legacy", "picker"])
async def test_opening_chats_revokes_any_unused_recipient_even_if_max_is_unavailable(available, previous):
    client = _client([_chat(23, "Other")])
    context = _context(client)
    if previous == "legacy":
        old_message_id = (await _legacy(context, 7, 8)).message_id
    else:
        old_message_id = (await _select(context)).message_id
    if not available:
        client.album_session = None
    await tg_handler._on_chats(_update(_message(40)), context)
    for target in (None, old_message_id):
        await tg_handler._on_text_reply(_update(_message(41, target=target)), context)
    assert tg_handler.PENDING_REPLY_KEY not in context.user_data
    client.send_message.assert_not_awaited()


@pytest.mark.parametrize("target", [None, 30, 31, 45])
async def test_switch_to_legacy_ignores_old_picker_prompt_and_accepts_next_message(target):
    client = _client([_chat(23, "Other")])
    context = _context(client)
    picker_prompt = await _select(context)
    await _legacy(context)
    stale = _message(32)
    stale.reply_to_message = picker_prompt
    await tg_handler._on_text_reply(_update(stale), context)
    client.send_message.assert_not_awaited()
    reply = _update(_message(33, target=target))
    await tg_handler._on_text_reply(reply, context)
    await tg_handler._on_text_reply(reply, context)
    client.send_message.assert_awaited_once()
    assert client.send_message.await_args.args[0] == 77


async def test_legacy_accepts_media_without_reply_after_picker_selection(monkeypatch):
    client = _client([_chat(23, "Other")])
    context = _context(client)
    picker_prompt = await _select(context)
    await _legacy(context)
    monkeypatch.setattr(tg_handler, "_download_media", AsyncMock(return_value=b"photo"))
    stale = _message(32, photo=object())
    stale.reply_to_message = picker_prompt
    await tg_handler._on_media_reply(_update(stale), context)
    client.upload_file.assert_not_awaited()
    await tg_handler._on_media_reply(_update(_message(33, photo=object())), context)
    client.send_message.assert_awaited_once()
    assert client.send_message.await_args.args[0] == 77


async def test_switch_to_picker_ignores_previous_legacy_replies_and_button():
    client = _client([_chat(23, "Other")])
    context = _context(client)
    original = await _legacy(context, 7, 8)
    prompt = await _select(context)
    for target in (original.message_id, 8):
        await tg_handler._on_text_reply(_update(_message(33, target=target)), context)
    client.send_message.assert_not_awaited()
    await tg_handler._on_text_reply(_update(_message(34, target=prompt.message_id)), context)
    assert client.send_message.await_args.args[0] == 23


async def test_legacy_selection_revokes_unselected_picker_menu():
    client = _client([_chat(23, "Other")])
    context = _context(client)
    listing, markup = await _open(context)
    await _legacy(context)
    stale = await _click(context, listing, _data(markup, "Other"))
    assert "устарел" in stale.answer.await_args.args[0]
    listing.reply_text.assert_not_awaited()
    assert context.user_data[tg_handler.PENDING_REPLY_KEY] == 77


async def test_directory_filters_and_labels_only_existing_writable_conversations():
    client = _client([
        _chat(-10, "Team", kind="GROUP_CHAT"), _chat(11, participants={"900": 0, "901": 0}),
        _chat(12, "Channel", kind="CHANNEL"), _chat(13, "Former", kind="CHAT", status="LEFT"),
        _chat(14, "Unknown", status=None), _chat(0, "Invalid"),
        _chat(15, participants={"901": 0, "902": 0}),
    ])
    client.cmd.return_value = {"contacts": [{"id": 901, "names": [{"firstName": "Existing", "lastName": "Peer"}]}]}
    directory = ChatDirectory(client, client.album_session, client.chat_picker_snapshot)

    assert await directory.page(0) == [(-10, "Team"), (11, "Existing Peer"), (15, "Диалог №3")]
    client.cmd.assert_awaited_once_with(OpCode.CONTACT_GET, {"contactIds": [901]}, timeout=3)
    assert client.chat_picker_snapshot.chats[1]["title"] is None


async def test_directory_distinguishes_same_name_across_types_and_keeps_fallback():
    client = _client([_chat(1, "Team"), _chat(-2, "Team", kind="GROUP_CHAT"), _chat(-3, kind="CHAT")])
    directory = ChatDirectory(client, client.album_session, client.chat_picker_snapshot)
    assert await directory.page(0) == [(1, "Team (1)"), (-2, "Team (2)"), (-3, "Группа №3")]


async def test_private_picker_prompt_and_confirmation_use_plain_recipient_name():
    client = _client([_chat(23, "Other")])
    context = _context(client)
    listing, markup = await _open(context)
    listing.chat.type = "private"
    prompt = _message(12)
    listing.reply_text.return_value = prompt
    await _click(context, listing, _data(markup, "Other"))
    assert listing.reply_text.await_args.args[0].startswith(
        "Ответьте на это сообщение, чтобы отправить в MAX → <b>Other</b>."
    )
    reply = _message(13, target=prompt.message_id)
    await tg_handler._on_text_reply(_update(reply), context)
    assert reply.reply_text.await_args.args == ("✅ Отправлено → <b>Other</b>",)
    await _legacy(context)
    prompt.from_user = context.bot
    prompt.text = "Ответьте на это сообщение, чтобы отправить в MAX → Other.\nДля отмены используйте /cancel."
    stale = _message(33)
    stale.reply_to_message = prompt
    await tg_handler._on_text_reply(_update(stale), context)
    client.send_message.assert_awaited_once()


async def test_directory_deduplicates_and_stops_when_server_repeats_earlier_marker():
    client = _client([_chat(1, "Initial")])
    client.fetch_chats_page.side_effect = [
        {"chats": [_chat("1", "Duplicate"), _chat(2, "Second")], "marker": 200},
        {"chats": [_chat(3, "Third")], "marker": 100},
    ]
    directory = ChatDirectory(client, client.album_session, client.chat_picker_snapshot)

    await directory.load_more()
    assert "часть" in await directory.load_more()
    await directory.load_more()

    assert [call.args for call in client.fetch_chats_page.await_args_list] == [(100,), (200,)]
    assert list(directory.recipients) == [1, 2, 3]
    assert directory.recipients[1].title == "Initial"
    assert len(client.chat_picker_snapshot.chats) == 1


async def test_picker_paginates_on_demand_and_refresh_reloads_from_snapshot():
    client = _client([_chat(i, str(i)) for i in range(1, 9)])
    client.fetch_chats_page.side_effect = [
        {"chats": [_chat(20, "Older")], "marker": 0},
        {"chats": [_chat(21, "Refreshed")], "marker": 0},
    ]
    context = _context(client)
    listing, first = await _open(context)
    client.fetch_chats_page.assert_not_awaited()

    next_button = await _click(context, listing, _data(first, "Дальше"))
    second = next_button.edit_message_text.await_args.kwargs["reply_markup"]
    assert _data(second, "Older")
    stale = await _click(context, listing, _data(first, "1"))
    assert "устарел" in stale.answer.await_args.args[0]
    previous = await _click(context, listing, _data(second, "Назад"))
    first = previous.edit_message_text.await_args.kwargs["reply_markup"]
    refreshed = await _click(context, listing, _data(first, "Обновить"))
    first = refreshed.edit_message_text.await_args.kwargs["reply_markup"]
    next_button = await _click(context, listing, _data(first, "Дальше"))
    assert _data(next_button.edit_message_text.await_args.kwargs["reply_markup"], "Refreshed")
    assert [call.args for call in client.fetch_chats_page.await_args_list] == [(100,), (100,)]


async def test_empty_filtered_page_can_continue_and_failed_page_is_retryable():
    client = _client()
    client.fetch_chats_page.side_effect = [
        {}, {"chats": [_chat(1, "Hidden", kind="CHANNEL")], "marker": 200},
        {"chats": [_chat(2, "Available")], "marker": 0},
    ]
    context = _context(client)
    listing, markup = await _open(context)
    failed = await _click(context, listing, _data(markup, "Дальше"))
    assert "Не удалось" in failed.edit_message_text.await_args.args[0]
    filtered = await _click(context, listing, _data(failed.edit_message_text.await_args.kwargs["reply_markup"], "Дальше"))
    available = await _click(context, listing, _data(filtered.edit_message_text.await_args.kwargs["reply_markup"], "Дальше"))
    assert _data(available.edit_message_text.await_args.kwargs["reply_markup"], "Available")
    assert [call.args for call in client.fetch_chats_page.await_args_list] == [(100,), (100,), (200,)]


async def test_picker_fills_partial_visible_page_before_advancing():
    client = _client([_chat(i, str(i)) for i in range(1, 7)])
    client.fetch_chats_page.return_value = {"chats": [_chat(i, str(i)) for i in range(7, 10)], "marker": 0}
    context = _context(client)
    listing, first = await _open(context)
    filled = await _click(context, listing, _data(first, "Дальше"))
    markup = filled.edit_message_text.await_args.kwargs["reply_markup"]
    assert _data(markup, "7")
    assert _data(markup, "8")
    advanced = await _click(context, listing, _data(markup, "Дальше"))
    assert _data(advanced.edit_message_text.await_args.kwargs["reply_markup"], "9")
    client.fetch_chats_page.assert_awaited_once_with(100)


def test_picker_command_and_callbacks_are_registered():
    application = tg_handler.build_tg_app("123:test", _client(), "-100")
    handlers = application.handlers[0]
    assert any("chats" in getattr(handler, "commands", ()) and handler.callback is tg_handler._on_chats
               for handler in handlers)
    assert any(handler.callback is tg_handler._on_chat_picker_button and handler.pattern.match("chats:" + "a" * 16 + ":pick0")
               for handler in handlers)


async def test_picker_rejects_other_users_chats_messages_and_old_sessions():
    client = _client([_chat(23, "Other")])
    context = _context(client)
    listing, markup = await _open(context)
    data = _data(markup, "Other")
    for message, user_id in [(listing, 43), (_message(11, chat_id=-101), 42), (_message(99), 42)]:
        query = await _click(context, message, data, user_id=user_id)
        assert "устарел" in query.answer.await_args.args[0]
        message.reply_text.assert_not_awaited()
    client.album_session = object()
    result = await _click(context, listing, data)
    assert "устарел" in result.answer.await_args.args[0]
    listing.reply_text.assert_not_awaited()


async def test_picker_refuses_results_that_arrive_after_reconnect():
    client = _client()
    context = _context(client)
    listing, markup = await _open(context)

    async def reconnect(_):
        client.album_session = object()
        return {"chats": [_chat(1, "Wrong session")], "marker": 0}

    client.fetch_chats_page.side_effect = reconnect
    query = await _click(context, listing, _data(markup, "Дальше"))
    assert query.edit_message_text.await_args.args == (tg_handler._PICKER_EXPIRED,)
    assert tg_handler.PENDING_REPLY_KEY not in context.user_data


async def test_picker_text_sends_once_and_only_as_reply_to_prompt():
    client = _client([_chat(23, "Other")])
    context = _context(client)
    prompt = await _select(context)
    for message in (_message(13), _message(14, target=999), _message(15, target=prompt.message_id, user_id=41)):
        await tg_handler._on_text_reply(_update(message), context)
    client.send_message.assert_not_awaited()

    reply = _update(_message(16, target=prompt.message_id))
    await tg_handler._on_text_reply(reply, context)
    await tg_handler._on_text_reply(reply, context)
    client.send_message.assert_awaited_once()
    assert client.send_message.await_args.args[0] == 23


@pytest.mark.parametrize("cancel", [False, True])
async def test_picker_target_cannot_send_after_reconnect_or_cancel(cancel):
    client = _client([_chat(23, "Other")])
    context = _context(client)
    prompt = await _select(context)
    if cancel:
        await tg_handler._on_cancel(_update(_message(13)), context)
    else:
        client.album_session = object()
    await tg_handler._on_text_reply(_update(_message(14, target=prompt.message_id)), context)
    client.send_message.assert_not_awaited()
    assert tg_handler.PENDING_REPLY_KEY not in context.user_data


@pytest.mark.parametrize("album", [None, "album"])
async def test_picker_media_and_album_use_the_existing_one_time_path(album, monkeypatch):
    client = _client([_chat(23, "Other")])
    context = _context(client)
    prompt = await _select(context)
    monkeypatch.setattr(tg_handler, "_download_media", AsyncMock(return_value=b"photo"))
    monkeypatch.setattr(tg_handler, "_ALBUM_MAX_ITEMS", 2)
    first = _message(13, target=prompt.message_id, album=album, photo=object())
    await tg_handler._on_media_reply(_update(first), context)
    if album:
        groups = context.bot_data[tg_handler._ALBUMS_KEY]
        task = next(iter(groups.active.values())).task
        second = _message(14, album=album, photo=object())
        await tg_handler._on_media_reply(_update(second), context)
        await asyncio.wait_for(task, timeout=1)
        assert client.upload_photo.await_count == 2
        assert len(client.send_message.await_args.kwargs["attaches"]) == 2
    else:
        client.upload_file.assert_awaited_once()
    client.send_message.assert_awaited_once()
    assert client.send_message.await_args.args[0] == 23
    assert tg_handler.PENDING_REPLY_KEY not in context.user_data


async def test_cancel_revokes_unselected_menu():
    client = _client([_chat(23, "Other")])
    context = _context(client)
    listing, markup = await _open(context)
    await tg_handler._on_cancel(_update(_message(13)), context)
    query = await _click(context, listing, _data(markup, "Other"))
    assert "устарел" in query.answer.await_args.args[0]
    listing.reply_text.assert_not_awaited()


async def test_picker_attachment_does_not_upload_or_send_after_reconnect(monkeypatch):
    client = _client([_chat(23, "Other")])
    context = _context(client)
    prompt = await _select(context)

    async def download(_):
        client.album_session = object()
        return b"photo"

    monkeypatch.setattr(tg_handler, "_download_media", download)
    update = _update(_message(13, target=prompt.message_id, photo=object()))
    await tg_handler._on_media_reply(update, context)
    client.upload_file.assert_not_awaited()
    client.send_message.assert_not_awaited()
    assert update.message.reply_text.await_args.args == (tg_handler._MAX_UNAVAILABLE,)


async def test_picker_treats_cancelled_rpc_future_from_upstream_as_disconnect():
    client = _client()
    context = _context(client)
    listing, markup = await _open(context)

    async def disconnected(_):
        client.album_session = None
        raise asyncio.CancelledError

    client.fetch_chats_page.side_effect = disconnected
    query = await _click(context, listing, _data(markup, "Дальше"))
    assert query.edit_message_text.await_args.args == (tg_handler._PICKER_EXPIRED,)
    client.send_message.assert_not_awaited()
