import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from telegram import Chat, ForceReply, Message, MessageEntity, PhotoSize, Update, User
from telegram.error import BadRequest, NetworkError
from telegram.ext import ExtBot

from app import tg_handler
from app.chat_directory import ChatDirectory
from app.max_client import ChatPickerSnapshot, MaxClient, OpCode, decode_frame, encode_frame


INT64_MAX = 9_223_372_036_854_775_807


def _chat(chat_id, title=None, *, kind="DIALOG", status="ACTIVE", participants=None):
    return {"id": chat_id, "title": title, "type": kind, "status": status, "participants": participants}


def _client(chats=(), marker=100):
    snapshot = ChatPickerSnapshot(900, tuple(chats), marker)
    return SimpleNamespace(
        album_session=object(), chat_picker_snapshot=snapshot,
        cmd=AsyncMock(return_value={}), send_message=AsyncMock(return_value={"ok": True}),
        fetch_chats_page=AsyncMock(return_value={"chats": list(snapshot.chats), "marker": marker or 0}),
        upload_file=AsyncMock(return_value={"_type": "FILE", "fileId": 1}),
        upload_photo=AsyncMock(side_effect=[{"_type": "PHOTO", "photoId": 1}, {"_type": "PHOTO", "photoId": 2}]),
    )


def _context(client):
    tasks = []

    def create_task(coroutine, *, update):
        task = asyncio.create_task(coroutine)
        tasks.append(task)
        return task

    return SimpleNamespace(user_data={}, bot_data={"allowed_chat_id": -100, "max_client": client},
                           bot=SimpleNamespace(id=999), application=SimpleNamespace(create_task=create_task, running=True),
                           tasks=tasks)


async def _wait_picker(context):
    tasks = context.tasks.copy()
    context.tasks.clear()
    for result in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
            raise result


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


def _open_command():
    command, listing = _message(10), _message(11)
    command.reply_text.return_value = listing
    return command, listing


async def _open(context):
    command, listing = _open_command()
    await tg_handler._on_chats(_update(command), context)
    await _wait_picker(context)
    return listing, command.reply_text.await_args.kwargs["reply_markup"]


def _data(markup, label):
    return next(button.callback_data for row in markup.inline_keyboard for button in row if button.text == label)


def _labels(markup):
    return [button.text for row in markup.inline_keyboard for button in row]


async def _click(context, message, data, *, user_id=42, edits=None, wait=True):
    query = SimpleNamespace(
        data=data, message=message, answer=AsyncMock(), edit_message_text=AsyncMock(side_effect=edits),
        edit_message_reply_markup=AsyncMock(),
    )
    await tg_handler._on_chat_picker_button(_update(message, query, user_id=user_id), context)
    if wait:
        await _wait_picker(context)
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
    await _wait_picker(context)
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
        {"chats": [_chat("1", "Updated"), _chat(2, "Second")], "marker": 200},
        {"chats": [_chat(1, "Duplicate"), _chat(3, "Third")], "marker": 100},
    ]
    directory = ChatDirectory(client, client.album_session, client.chat_picker_snapshot)

    await directory.load_more()
    assert "часть" in await directory.load_more()
    await directory.load_more()

    assert [call.args for call in client.fetch_chats_page.await_args_list] == [(100,), (200,)]
    assert list(directory.recipients) == [1, 2, 3]
    assert directory.recipients[1].title == "Updated"
    assert len(client.chat_picker_snapshot.chats) == 1


async def test_picker_open_and_refresh_replace_chats_and_use_server_cursors():
    client = _client([_chat(1, "LOGIN title"), _chat(2, "Left before opening")])
    client.fetch_chats_page.side_effect = [
        {"chats": [
            _chat(1, "First title"), _chat(2, "Left before opening", status="LEFT"), _chat(3, "New at opening"),
            *[_chat(i, str(i)) for i in range(4, 10)],
        ], "marker": 201},
        {"chats": [_chat(20, "Older")], "marker": 202},
        {"chats": [
            _chat(1, "Renamed"), _chat(3, "New at opening", status="LEFT"), _chat(21, "New at refresh"),
            *[_chat(i, str(i)) for i in range(4, 10)],
        ], "marker": 301},
        {"chats": [_chat(30, "Older after refresh")], "marker": 0},
    ]
    context = _context(client)
    listing, first = await _open(context)
    assert _labels(first)[:2] == ["First title", "New at opening"]
    assert "LOGIN title" not in _labels(first)
    assert "Left before opening" not in _labels(first)
    client.fetch_chats_page.assert_awaited_once_with(INT64_MAX)

    next_button = await _click(context, listing, _data(first, "Дальше"))
    second = next_button.edit_message_text.await_args.kwargs["reply_markup"]
    assert "Older" in _labels(second)
    stale = await _click(context, listing, _data(first, "First title"))
    assert "устарел" in stale.answer.await_args.args[0]
    previous = await _click(context, listing, _data(second, "Назад"))
    assert "First title" in _labels(previous.edit_message_text.await_args.kwargs["reply_markup"])
    assert client.fetch_chats_page.await_args_list == [call(INT64_MAX), call(201)]

    markup = previous.edit_message_text.await_args.kwargs["reply_markup"]
    refreshed = await _click(context, listing, _data(markup, "Обновить"))
    fresh = refreshed.edit_message_text.await_args.kwargs["reply_markup"]
    assert _labels(fresh)[:2] == ["Renamed", "New at refresh"]
    assert {"First title", "New at opening", "Назад"}.isdisjoint(_labels(fresh))
    next_button = await _click(context, listing, _data(fresh, "Дальше"))
    last = _labels(next_button.edit_message_text.await_args.kwargs["reply_markup"])
    assert "Older after refresh" in last and "Дальше" not in last
    assert client.fetch_chats_page.await_args_list == [call(INT64_MAX), call(201), call(INT64_MAX), call(301)]
    assert client.chat_picker_snapshot.chats[0]["title"] == "LOGIN title"


@pytest.mark.parametrize("failure", [{}, {"chats": None, "marker": 11}, OSError("connection failure")])
async def test_failed_refresh_keeps_the_current_page_and_can_be_retried(failure):
    client = _client([_chat(99, "From LOGIN")])
    client.fetch_chats_page.side_effect = [
        {"chats": [_chat(i, str(i)) for i in range(1, 9)], "marker": 201},
        {"chats": [_chat(20, "Older")], "marker": 202},
        failure,
        {"chats": [_chat(21, "Retried")], "marker": 0},
    ]
    context = _context(client)
    listing, markup = await _open(context)
    next_button = await _click(context, listing, _data(markup, "Дальше"))
    second = next_button.edit_message_text.await_args.kwargs["reply_markup"]
    menu = context.user_data[tg_handler._PICKER_KEY]
    directory = menu.directory

    failed = await _click(context, listing, _data(second, "Обновить"))
    assert "Не удалось" in failed.edit_message_text.await_args.args[0]
    retry_markup = failed.edit_message_text.await_args.kwargs["reply_markup"]
    assert _labels(retry_markup) == _labels(second)
    assert menu.directory is directory and directory.marker == 202 and menu.offset == 8

    retried = await _click(context, listing, _data(retry_markup, "Обновить"))
    labels = _labels(retried.edit_message_text.await_args.kwargs["reply_markup"])
    assert labels == ["Retried", "Обновить", "Отмена"]
    assert client.fetch_chats_page.await_args_list == [
        call(INT64_MAX), call(201), call(INT64_MAX), call(INT64_MAX),
    ]


@pytest.mark.parametrize("marker", [100, None])
async def test_failed_open_uses_the_login_snapshot_and_empty_refresh_replaces_it(marker):
    client = _client([_chat(99, "From LOGIN")], marker=marker)
    client.fetch_chats_page.side_effect = [{}, {"chats": [], "marker": 0}]
    context = _context(client)
    command, listing = _open_command()
    await tg_handler._on_chats(_update(command), context)
    await _wait_picker(context)
    text = command.reply_text.await_args.args[0]
    assert "Не удалось" in text and tg_handler._PICKER_SNAPSHOT_ONLY in text
    markup = command.reply_text.await_args.kwargs["reply_markup"]
    assert "From LOGIN" in _labels(markup)
    assert ("Дальше" in _labels(markup)) == (marker is not None)
    refreshed = await _click(context, listing, _data(markup, "Обновить"))
    assert refreshed.edit_message_text.await_args.args == ("На этой странице нет доступных диалогов и групп.",)
    assert _labels(refreshed.edit_message_text.await_args.kwargs["reply_markup"]) == ["Обновить", "Отмена"]
    assert client.fetch_chats_page.await_args_list == [call(INT64_MAX), call(INT64_MAX)]


async def test_paging_a_login_fallback_updates_names_and_hides_removed_chats():
    client = _client([_chat(1, "Old title"), _chat(2, "Removed chat"), _chat(3, "Unverified")])
    client.fetch_chats_page.side_effect = [
        {},
        {"chats": [_chat(1, "Updated"), _chat(2, "Removed chat", status="REMOVED")], "marker": 77},
        {"chats": [_chat(2, "Older server copy")], "marker": 0},
        {"chats": [_chat(4, "Fresh")], "marker": 0},
    ]
    context = _context(client)
    listing, markup = await _open(context)
    assert {"Old title", "Removed chat", "Unverified"} <= set(_labels(markup))
    for _ in range(2):
        moved = await _click(context, listing, _data(markup, "Дальше"))
        assert tg_handler._PICKER_SNAPSHOT_ONLY in moved.edit_message_text.await_args.args[0]
        markup = moved.edit_message_text.await_args.kwargs["reply_markup"]
        assert {"Updated", "Unverified"} <= set(_labels(markup))
        assert {"Old title", "Removed chat", "Older server copy"}.isdisjoint(_labels(markup))
    refreshed = await _click(context, listing, _data(markup, "Обновить"))
    assert tg_handler._PICKER_SNAPSHOT_ONLY not in refreshed.edit_message_text.await_args.args[0]
    assert _labels(refreshed.edit_message_text.await_args.kwargs["reply_markup"]) == ["Fresh", "Обновить", "Отмена"]
    assert client.fetch_chats_page.await_args_list == [call(INT64_MAX), call(100), call(77), call(INT64_MAX)]


async def test_picker_uses_int64_max_without_login_time_and_passes_through_continuation():
    client = MaxClient("fixture", "fixture")
    records = [
        {**_chat(i, f"Chat {i}"), "lastEventTime": 1_800_000_000_000 - i}
        for i in range(1, 19)
    ]
    requests = []

    async def send(frame):
        request = decode_frame(frame)
        opcode, seq = request["opcode"], request["seq"]
        if opcode == OpCode.AUTH_SNAPSHOT:
            response = {"profile": {"contact": {"id": 900}}, "chats": records[-1:]}
        else:
            assert opcode == OpCode.CHATS_LIST
            marker, count = request["payload"]["marker"], request["payload"]["count"]
            assert count == 10
            requests.append(marker)
            candidates = [record for record in records if record["lastEventTime"] < marker]
            chats = candidates[:count]
            response = {"chats": chats, "marker": chats[-1]["lastEventTime"] if len(candidates) > count else 0}
        await client._handle(decode_frame(encode_frame(1, seq, opcode, response)))

    client._ws = SimpleNamespace(closed=False, send_bytes=send)
    await client._handle(decode_frame(encode_frame(1, 0, OpCode.HANDSHAKE, {})))
    context = _context(client)
    listing, markup = await _open(context)
    assert _labels(markup)[:8] == [f"Chat {i}" for i in range(1, 9)]
    assert requests == [INT64_MAX]

    first = await _click(context, listing, _data(markup, "Дальше"))
    markup = first.edit_message_text.await_args.kwargs["reply_markup"]
    assert _labels(markup)[:2] == ["Chat 9", "Chat 10"]
    assert requests == [INT64_MAX]

    second = await _click(context, listing, _data(markup, "Дальше"))
    markup = second.edit_message_text.await_args.kwargs["reply_markup"]
    assert _labels(markup)[:8] == [f"Chat {i}" for i in range(9, 17)]

    last = await _click(context, listing, _data(markup, "Дальше"))
    markup = last.edit_message_text.await_args.kwargs["reply_markup"]
    assert _labels(markup) == ["Chat 17", "Chat 18", "Назад", "Обновить", "Отмена"]
    continuation = records[9]["lastEventTime"]
    assert requests == [INT64_MAX, continuation]

    records.insert(0, {**_chat(19, "New since LOGIN"), "lastEventTime": 1_800_000_000_001})
    refreshed = await _click(context, listing, _data(markup, "Обновить"))
    assert _labels(refreshed.edit_message_text.await_args.kwargs["reply_markup"])[0] == "New since LOGIN"
    assert requests == [INT64_MAX, continuation, INT64_MAX]


async def test_empty_or_filtered_page_can_continue_and_failed_page_is_retryable():
    client = _client()
    client.fetch_chats_page.side_effect = [
        {"chats": [], "marker": 101},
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
    assert client.fetch_chats_page.await_args_list == [call(INT64_MAX), call(101), call(101), call(200)]


async def test_picker_fills_partial_visible_page_before_advancing():
    client = _client()
    client.fetch_chats_page.side_effect = [
        {"chats": [_chat(i, str(i)) for i in range(1, 7)], "marker": 100},
        {"chats": [_chat(i, str(i)) for i in range(7, 10)], "marker": 0},
    ]
    context = _context(client)
    listing, first = await _open(context)
    filled = await _click(context, listing, _data(first, "Дальше"))
    markup = filled.edit_message_text.await_args.kwargs["reply_markup"]
    assert _data(markup, "7")
    assert _data(markup, "8")
    advanced = await _click(context, listing, _data(markup, "Дальше"))
    assert _data(advanced.edit_message_text.await_args.kwargs["reply_markup"], "9")
    assert client.fetch_chats_page.await_args_list == [call(INT64_MAX), call(100)]


@pytest.mark.parametrize("login_count", [8, 10])
async def test_paging_after_removal_does_not_skip_unseen_chats(login_count):
    client = _client([_chat(i, f"Chat {i}") for i in range(1, login_count + 1)])
    client.fetch_chats_page.side_effect = [
        {},
        {"chats": [_chat(1, status="REMOVED"), _chat(2, status="REMOVED"),
                   *[_chat(i, f"New {i}") for i in range(11, 15)]], "marker": 0},
    ]
    context = _context(client)
    listing, markup = await _open(context)
    if login_count == 10:
        moved = await _click(context, listing, _data(markup, "Дальше"))
        markup = moved.edit_message_text.await_args.kwargs["reply_markup"]
        assert _labels(markup)[:2] == ["Chat 9", "Chat 10"]
    moved = await _click(context, listing, _data(markup, "Дальше"))
    labels = _labels(moved.edit_message_text.await_args.kwargs["reply_markup"])
    expected = [f"New {i}" for i in range(11, 15)]
    if login_count == 10:
        expected = ["Chat 9", "Chat 10", *expected]
    assert labels == [*expected, "Назад", "Обновить", "Отмена"]


def test_picker_command_and_callbacks_are_registered():
    application = tg_handler.build_tg_app("123:test", _client(), "-100")
    handlers = application.handlers[0]
    assert any("chats" in getattr(handler, "commands", ()) and handler.callback is tg_handler._on_chats
               for handler in handlers)
    assert any(handler.callback is tg_handler._on_chat_picker_button and handler.pattern.match("chats:" + "a" * 16 + ":pick0")
               for handler in handlers)


async def test_slow_chats_between_album_items_does_not_block_sequential_updates(monkeypatch):
    client = _client([_chat(23, "Other")])
    client.upload_photo.side_effect = lambda data: {"_type": "PHOTO", "photoId": data}
    lookup_started, release_lookup, album_sent = (asyncio.Event() for _ in range(3))

    async def slow_page(_):
        lookup_started.set()
        await release_lookup.wait()
        return client.fetch_chats_page.return_value

    async def send_album(*args, **kwargs):
        album_sent.set()
        return {"ok": True}

    async def download(photo):
        return photo.file_id

    client.fetch_chats_page.side_effect = slow_page
    client.send_message.side_effect = send_album
    monkeypatch.setattr(tg_handler, "_download_media", download)
    monkeypatch.setattr(tg_handler, "_ALBUM_IDLE_SECONDS", 0.03)
    monkeypatch.setattr(ExtBot, "initialize", AsyncMock())
    monkeypatch.setattr(ExtBot, "shutdown", AsyncMock())
    monkeypatch.setattr(Message, "reply_text", AsyncMock(return_value=_message(99)))
    application = tg_handler.build_tg_app("123:test", client, "-100")
    object.__setattr__(application.bot, "_bot_user", User(123, "Bot", True, username="picker_bot"))
    assert application.update_processor.max_concurrent_updates == 1
    chat = Chat(-100, "group")
    album_user, command_user = User(42, "A", False), User(43, "B", False)

    def album_update(index):
        message = Message(index, datetime.now(timezone.utc), chat, from_user=album_user,
                          media_group_id="album", photo=[PhotoSize(str(index), str(index), 10, 10)])
        return Update(index, message=message)

    command = Message(3, datetime.now(timezone.utc), chat, from_user=command_user,
                      text="/chats", entities=[MessageEntity("bot_command", 0, 6)])
    command.set_bot(application.bot)
    await application.initialize()
    await application.start()
    try:
        application.user_data[album_user.id][tg_handler.PENDING_REPLY_KEY] = 77
        for update in (album_update(1), album_update(2), Update(3, message=command), album_update(4)):
            application.update_queue.put_nowait(update)
        await asyncio.wait_for(lookup_started.wait(), timeout=1)
        await asyncio.wait_for(album_sent.wait(), timeout=2)
        client.send_message.assert_awaited_once()
        assert client.send_message.await_args.args[0] == 77
        assert [attach["photoId"] for attach in client.send_message.await_args.kwargs["attaches"]] == ["1", "2", "4"]
    finally:
        release_lookup.set()
        await application.stop()
        await tg_handler.stop_media_groups(application)
        await application.shutdown()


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


@pytest.mark.parametrize("action", ["open", "refresh"])
@pytest.mark.parametrize("change", ["session", "client"])
async def test_first_page_rejects_results_after_max_changes(action, change):
    client = _client([_chat(1, "From LOGIN")])
    context = _context(client)

    async def fetch_from_old_session(_):
        if change == "session":
            client.album_session = object()
        else:
            context.bot_data["max_client"] = _client([_chat(3, "Different client")])
        return {"chats": [_chat(2, "Wrong session")], "marker": 150}

    if action == "open":
        client.fetch_chats_page.side_effect = fetch_from_old_session
        command, _ = _open_command()
        await tg_handler._on_chats(_update(command), context)
        await _wait_picker(context)
        command.reply_text.assert_awaited_once_with(tg_handler._MAX_UNAVAILABLE, disable_notification=True)
        assert tg_handler._PICKER_KEY not in context.user_data
    else:
        listing, markup = await _open(context)
        menu = context.user_data[tg_handler._PICKER_KEY]
        directory = menu.directory
        client.fetch_chats_page.side_effect = fetch_from_old_session
        query = await _click(context, listing, _data(markup, "Обновить"))
        query.edit_message_text.assert_awaited_once_with(tg_handler._PICKER_EXPIRED)
        assert menu.directory is directory
    assert tg_handler.PENDING_REPLY_KEY not in context.user_data


async def test_open_names_disconnect_removes_menu_and_notifies_user():
    client = _client([_chat(1, participants={"900": 0, "901": 0})])
    context = _context(client)
    command, _ = _open_command()

    async def disconnect_during_contact_get(*args, **kwargs):
        client.album_session = None
        return {"contacts": [{"id": 901, "name": "Old session"}]}

    client.cmd.side_effect = disconnect_during_contact_get
    await tg_handler._on_chats(_update(command), context)
    await _wait_picker(context)
    client.cmd.assert_awaited_once_with(OpCode.CONTACT_GET, {"contactIds": [901]}, timeout=3)
    command.reply_text.assert_awaited_once_with(tg_handler._MAX_UNAVAILABLE, disable_notification=True)
    assert tg_handler._PICKER_KEY not in context.user_data


@pytest.mark.parametrize("second_attempt", [None, BadRequest("Message is not modified")])
async def test_refresh_retries_an_edit_with_the_same_keyboard(second_attempt):
    client = _client([_chat(1, "Initial")])
    context = _context(client)
    listing, markup = await _open(context)
    client.fetch_chats_page.return_value = {"chats": [_chat(2, "Updated")], "marker": 0}
    query = await _click(context, listing, _data(markup, "Обновить"), edits=[NetworkError("timeout"), second_attempt])
    edits = query.edit_message_text.await_args_list
    assert len(edits) == 2 and edits[0] == edits[1]
    listing.reply_text.assert_not_awaited()
    listing.reply_text.return_value = _message(12)
    await _click(context, listing, _data(edits[1].kwargs["reply_markup"], "Updated"))
    assert context.user_data[tg_handler.PENDING_REPLY_KEY] == 2


async def test_failed_telegram_edits_offer_a_new_chats_command():
    client = _client([_chat(1, "Initial")])
    context = _context(client)
    listing, markup = await _open(context)
    await _click(context, listing, _data(markup, "Обновить"), edits=NetworkError("timeout"))
    listing.reply_text.assert_awaited_once_with(tg_handler._PICKER_EXPIRED, disable_notification=True)
    assert tg_handler._PICKER_KEY not in context.user_data
    stale = await _click(context, listing, _data(markup, "Обновить"))
    stale.answer.assert_awaited_once_with(tg_handler._PICKER_EXPIRED)
    fresh_listing, fresh_markup = await _open(context)
    assert fresh_listing is not listing and "Initial" in _labels(fresh_markup)


async def test_reply_selection_supersedes_a_pending_open():
    client = _client()
    context = _context(client)
    command, _ = _open_command()

    async def fetch_while_reply_is_selected(_):
        await _legacy(context)
        return {"chats": [_chat(2, "Late result")], "marker": 0}

    client.fetch_chats_page.side_effect = fetch_while_reply_is_selected
    await tg_handler._on_chats(_update(command), context)
    await _wait_picker(context)

    command.reply_text.assert_not_awaited()
    assert context.user_data[tg_handler.PENDING_REPLY_KEY] == 77
    assert tg_handler._PICKER_KEY not in context.user_data


@pytest.mark.parametrize("action", ["open", "cancel", "reply"])
async def test_superseding_a_menu_cancels_its_pending_load(action):
    client = _client()
    context = _context(client)
    command, _ = _open_command()
    started, stopped = asyncio.Event(), asyncio.Event()

    async def slow_page(_):
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    client.fetch_chats_page.side_effect = slow_page
    await tg_handler._on_chats(_update(command), context)
    await asyncio.wait_for(started.wait(), timeout=1)
    old_task = context.user_data[tg_handler._PICKER_KEY].task
    client.fetch_chats_page.side_effect = None
    if action == "open":
        await _open(context)
        assert context.user_data[tg_handler._PICKER_KEY].task is not old_task
    elif action == "reply":
        await _legacy(context)
        assert context.user_data[tg_handler.PENDING_REPLY_KEY] == 77
    else:
        await tg_handler._on_cancel(_update(_message(45)), context)
    await asyncio.wait_for(stopped.wait(), timeout=1)
    await _wait_picker(context)
    assert old_task.cancelled()
    command.reply_text.assert_not_awaited()


async def test_inline_cancel_can_stop_a_refresh_before_publication():
    client = _client([_chat(1, "Initial")])
    context = _context(client)
    listing, markup = await _open(context)
    started = asyncio.Event()

    async def slow_page(_):
        started.set()
        await asyncio.Future()

    client.fetch_chats_page.side_effect = slow_page
    refresh = await _click(context, listing, _data(markup, "Обновить"), wait=False)
    await asyncio.wait_for(started.wait(), timeout=1)
    task = context.user_data[tg_handler._PICKER_KEY].task
    cancel = await _click(context, listing, _data(markup, "Отмена"))
    assert task.cancelled()
    refresh.edit_message_text.assert_not_awaited()
    cancel.edit_message_text.assert_awaited_once_with("Выбор чата отменён.")
    assert tg_handler._PICKER_KEY not in context.user_data


@pytest.mark.parametrize("running_when_callback_starts", [False, True])
async def test_inline_cancel_does_not_schedule_edit_during_shutdown(running_when_callback_starts):
    context = _context(_client([_chat(1, "Initial")]))
    listing, markup = await _open(context)
    context.application.running = running_when_callback_starts
    context.application.create_task = MagicMock(wraps=context.application.create_task)

    async def answer():
        context.application.running = False

    query = SimpleNamespace(
        data=_data(markup, "Отмена"), message=listing, answer=AsyncMock(side_effect=answer),
        edit_message_text=AsyncMock(),
    )
    await tg_handler._on_chat_picker_button(_update(listing, query), context)
    await _wait_picker(context)

    context.application.create_task.assert_not_called()
    query.answer.assert_awaited_once_with()
    query.edit_message_text.assert_not_awaited()
    assert tg_handler._PICKER_KEY not in context.user_data


@pytest.mark.parametrize("cancel", [False, True])
async def test_keyboard_is_committed_only_after_edit_and_cancel_waits_for_publication(cancel):
    client = _client([_chat(1, "Initial")])
    context = _context(client)
    listing, markup = await _open(context)
    menu = context.user_data[tg_handler._PICKER_KEY]
    old_nonce = menu.nonce
    started, release = asyncio.Event(), asyncio.Event()
    client.fetch_chats_page.return_value = {"chats": [_chat(2, "Updated")], "marker": 0}

    async def slow_edit(text, *, reply_markup):
        started.set()
        await release.wait()

    refresh = await _click(context, listing, _data(markup, "Обновить"), edits=slow_edit, wait=False)
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        assert menu.nonce == old_nonce and menu.choices == [(1, "Initial")]
        busy = await _click(context, listing, _data(markup, "Обновить"), wait=False)
        busy.answer.assert_awaited_once_with(tg_handler._PICKER_BUSY)
        assert client.fetch_chats_page.await_count == 2
        pending = refresh.edit_message_text.await_args.kwargs["reply_markup"]
        unconfirmed = await _click(context, listing, _data(pending, "Updated"), wait=False)
        unconfirmed.answer.assert_awaited_once_with(tg_handler._PICKER_BUSY)
        assert tg_handler.PENDING_REPLY_KEY not in context.user_data
        if cancel:
            closing = await _click(context, listing, _data(markup, "Отмена"), wait=False)
            await asyncio.sleep(0)
            assert tg_handler._PICKER_KEY not in context.user_data
            assert not menu.task.cancelled()
            closing.edit_message_text.assert_not_awaited()
    finally:
        release.set()
        await _wait_picker(context)
    assert menu.task is None
    if cancel:
        closing.edit_message_text.assert_awaited_once_with("Выбор чата отменён.")
        assert refresh.edit_message_text.await_count == 1
        assert menu.nonce == old_nonce
    else:
        assert menu.nonce != old_nonce and menu.choices == [(2, "Updated")]
        updated = refresh.edit_message_text.await_args.kwargs["reply_markup"]
        listing.reply_text.return_value = _message(12)
        await _click(context, listing, _data(updated, "Updated"))
        assert context.user_data[tg_handler.PENDING_REPLY_KEY] == 2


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
