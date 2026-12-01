import asyncio
import html
import logging

from dataclasses import dataclass, field

from telegram import Message, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
import telegram.constants

from app.max_client import MaxClient

log = logging.getLogger(__name__)

PENDING_REPLY_KEY = "pending_reply_chat_id"
PENDING_REPLY_LABEL_KEY = "pending_reply_label"

_ALLOWED_CHAT_ID_KEY = "allowed_chat_id"

_REPLY_ORIGIN_KEY = "pending_reply_origin"
_ALBUMS_KEY = "tg_albums"
_ALBUM_IDLE_SECONDS = 1.5
_ALBUM_MAX_WAIT_SECONDS = 8
_ALBUM_MAX_ITEMS = 10
_ALBUM_MAX_ACTIVE = 8
# Telegram retains undelivered updates for up to 24 hours.
_ALBUM_HISTORY_SECONDS = 24 * 60 * 60
_ALBUM_INCOMPLETE = "⚠️ Часть вложений пришла после окончания сбора. Отправьте альбом заново."
_AlbumKey = tuple[int, int, str]


@dataclass
class _Album:
    client: MaxClient
    session: object
    target: int
    label: str | None
    started: float
    last_item: float
    items: dict[int, Message]
    task: asyncio.Task = field(init=False)
    collecting: bool = True
    late: bool = False
    cancelled: bool = False
    sending: bool = False


@dataclass
class _ClosedAlbum:
    expires_at: float
    message_ids: frozenset[int]
    warn_late: bool


class _Albums:
    def __init__(self):
        self.active: dict[_AlbumKey, _Album] = {}
        self.closed: dict[_AlbumKey, _ClosedAlbum] = {}
        self.upload_slots = asyncio.Semaphore(2)

    def prune(self, now: float) -> None:
        while self.closed:
            key = next(iter(self.closed))
            if self.closed[key].expires_at > now:
                break
            del self.closed[key]

    def remember(self, key: _AlbumKey, message_ids=(), *, warn_late: bool = False) -> None:
        expires_at = asyncio.get_running_loop().time() + _ALBUM_HISTORY_SECONDS
        self.closed[key] = _ClosedAlbum(expires_at, frozenset(message_ids), warn_late)

    def finish(self, key: _AlbumKey, task: asyncio.Task) -> None:
        album = self.active.pop(key)
        self.remember(key, album.items, warn_late=album.sending and not album.late)
        if not task.cancelled() and (error := task.exception()) is not None:
            log.warning("Telegram album task failed: %s", type(error).__name__)


async def stop_media_groups(app: Application) -> None:
    """Cancel and join album workers before shutting down the Telegram bot."""
    groups = app.bot_data.pop(_ALBUMS_KEY, None)
    if groups is not None:
        tasks = []
        for album in groups.active.values():
            album.cancelled = True
            album.task.cancel()
            tasks.append(album.task)
        await asyncio.gather(*tasks, return_exceptions=True)


def _take_reply(user_data) -> tuple[int | str | None, str | None]:
    user_data.pop(_REPLY_ORIGIN_KEY, None)
    return user_data.pop(PENDING_REPLY_KEY, None), user_data.pop(PENDING_REPLY_LABEL_KEY, None)



async def _on_reply_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle inline 'Reply' button press."""
    query = update.callback_query

    allowed_chat_id = context.bot_data.get(_ALLOWED_CHAT_ID_KEY)
    if allowed_chat_id is not None and (
        update.effective_chat.id != allowed_chat_id
        and update.effective_user.id != allowed_chat_id
    ):
        await query.answer()
        return

    await query.answer()

    data = query.data or ""
    if not data.startswith("reply:"):
        return

    chat_id_str = data[len("reply:"):]
    try:
        max_chat_id = int(chat_id_str)
    except ValueError:
        max_chat_id = chat_id_str

    context.user_data[PENDING_REPLY_KEY] = max_chat_id
    context.user_data[_REPLY_ORIGIN_KEY] = (update.effective_chat.id, update.update_id)

    source_text = query.message.text or query.message.caption or (query.message.poll.question if query.message.poll else "") or ""
    label = source_text.split("\n")[0] if source_text else str(max_chat_id)
    context.user_data[PENDING_REPLY_LABEL_KEY] = label
    addressee = ""
    if query.message.chat.type in (telegram.constants.ChatType.GROUP, telegram.constants.ChatType.SUPERGROUP):
        addressee = f" {html.escape(query.from_user.full_name)},"
    await query.message.reply_text(
        f"✏️{addressee} напишите ответ для <b>{html.escape(label)}</b> (ответом на оригинальное сообщение):\n"
        "<i>(или /cancel для отмены)</i>",
        parse_mode="HTML",
        disable_notification=True,
    )


async def _on_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cancel pending reply."""
    target, _ = _take_reply(context.user_data)
    cancelled = sending = False
    groups = context.bot_data.get(_ALBUMS_KEY)
    if groups is not None and update.effective_chat is not None and update.effective_user is not None:
        owner = (update.effective_chat.id, update.effective_user.id)
        for key, album in groups.active.items():
            if key[:2] != owner or album.cancelled or album.task.done():
                continue
            if album.sending:
                sending = True
            else:
                album.cancelled = True
                album.task.cancel()
                cancelled = True
    if target is not None or cancelled:
        text = "❌ Ответ отменён."
        if sending:
            text += " Уже начатую отправку альбома остановить нельзя."
    elif sending:
        text = "⚠️ Альбом уже отправляется. Остановить отправку нельзя."
    else:
        text = "Нет активного ответа для отмены."
    await update.message.reply_text(text, disable_notification=True)


def _with_sender_prefix(message, text: str) -> tuple[str, list]:
    """In a group, prefix the text with who wrote it and mark the name bold for Max."""
    if message.chat.type not in [telegram.constants.ChatType.GROUP, telegram.constants.ChatType.SUPERGROUP]:
        return text, []
    name = message.from_user.full_name
    return f"💬 {name}:\n{text}", [{"type": "STRONG", "length": len(name) + 1, "from": 2}]


def _extract_media(message) -> tuple[object, str] | None:
    """Pick the attachment to forward from a Telegram message, with a filename for Max."""
    if message.photo:
        return message.photo[-1], "photo.jpg"
    if message.document:
        return message.document, message.document.file_name or "file"
    if message.video:
        return message.video, message.video.file_name or "video.mp4"
    if message.voice:
        return message.voice, "voice.ogg"
    if message.audio:
        return message.audio, message.audio.file_name or "audio.m4a"
    if message.animation:
        return message.animation, message.animation.file_name or "animation.mp4"
    return None


async def _on_text_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Forward user's text as a reply to Max."""
    max_chat_id, label = _take_reply(context.user_data)
    if max_chat_id is None:
        return

    max_client: MaxClient | None = context.bot_data.get("max_client")
    if not max_client:
        await update.message.reply_text("⚠️ Max клиент не подключён.", disable_notification=True)
        return

    text, elements = _with_sender_prefix(update.message, update.message.text)
    try:
        resp = await max_client.send_message(max_chat_id, text, elements)
        if resp:
            safe_target = html.escape(str(label or max_chat_id))
            await update.message.reply_text(f"✅ Отправлено → <b>{safe_target}</b>", parse_mode="HTML", disable_notification=True)
        else:
            await update.message.reply_text("⚠️ Не удалось отправить сообщение в Max.", disable_notification=True)
    except Exception:
        log.exception("Failed to send reply to Max chat %s", max_chat_id)
        await update.message.reply_text("⚠️ Ошибка при отправке в Max.", disable_notification=True)


async def _on_media_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Forward user's photo/file/video/voice as a reply to Max."""
    if update.message is None:
        return
    if update.message.media_group_id is not None:
        await _collect_album(update, context)
        return
    max_chat_id, label = _take_reply(context.user_data)
    if max_chat_id is None:
        return

    max_client: MaxClient | None = context.bot_data.get("max_client")
    if not max_client:
        await update.message.reply_text("⚠️ Max клиент не подключён.", disable_notification=True)
        return

    media = _extract_media(update.message)
    if media is None:
        await update.message.reply_text("⚠️ Этот тип вложения не поддерживается.", disable_notification=True)
        return
    obj, filename = media

    text, elements = _with_sender_prefix(update.message, update.message.caption or "")
    try:
        attach = await max_client.upload_file(await _download_media(obj), filename)
        if not attach:
            await update.message.reply_text("⚠️ Не удалось загрузить файл в Max.", disable_notification=True)
            return

        resp = await max_client.send_message(max_chat_id, text, elements, attaches=[attach])
        if resp:
            safe_target = html.escape(str(label or max_chat_id))
            await update.message.reply_text(f"✅ Отправлено → <b>{safe_target}</b>", parse_mode="HTML", disable_notification=True)
        else:
            await update.message.reply_text("⚠️ Не удалось отправить сообщение в Max.", disable_notification=True)
    except Exception:
        log.exception("Failed to send file reply to Max chat %s", max_chat_id)
        await update.message.reply_text("⚠️ Ошибка при отправке файла в Max.", disable_notification=True)


async def _download_media(obj) -> bytes:
    # The Telegram download URL includes the bot token. Pass only the bytes to MAX.
    tg_file = await obj.get_file()
    return bytes(await tg_file.download_as_bytearray())


async def _collect_album(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat, user = update.message, update.effective_chat, update.effective_user
    if chat is None or user is None or chat.id != context.bot_data.get(_ALLOWED_CHAT_ID_KEY, chat.id):
        return
    key = (chat.id, user.id, message.media_group_id)
    groups = context.bot_data.get(_ALBUMS_KEY)
    if groups is None:
        groups = context.bot_data[_ALBUMS_KEY] = _Albums()
    now = asyncio.get_running_loop().time()
    groups.prune(now)

    if record := groups.closed.get(key):
        if record.warn_late and message.message_id not in record.message_ids:
            record.warn_late = False
            await _warn_late(message)
        return
    if album := groups.active.get(key):
        if album.cancelled or album.late or message.message_id in album.items:
            return
        if (not album.collecting or len(album.items) == _ALBUM_MAX_ITEMS
                or now >= album.started + _ALBUM_MAX_WAIT_SECONDS):
            album.late = True
            if album.sending:
                await _warn_late(message)
            return
        album.items[message.message_id] = message
        album.last_item = now
        return

    # Claim the selection once, before any await. Later Updates use only the album's target.
    origin = context.user_data.get(_REPLY_ORIGIN_KEY)
    if context.user_data.get(PENDING_REPLY_KEY) is None or (
        origin is not None and (origin[0] != chat.id or update.update_id <= origin[1])
    ):
        groups.remember(key)
        return
    if len(groups.active) >= _ALBUM_MAX_ACTIVE:
        groups.remember(key)
        await message.reply_text("⚠️ Слишком много альбомов в обработке. Повторите отправку позже.",
                                 disable_notification=True)
        return
    target, label = _take_reply(context.user_data)
    client = context.bot_data.get("max_client")
    session = client.album_session if client is not None else None
    if type(target) is not int or target == 0 or not -(1 << 63) <= target < (1 << 63) or session is None:
        groups.remember(key)
        warning = ("⚠️ Max клиент не подключён." if session is None
                   else "⚠️ Не удалось определить получателя в Max.")
        await message.reply_text(f"{warning} Альбом не отправлен.", disable_notification=True)
        return

    album = _Album(client, session, target, label, now, now, {message.message_id: message})
    groups.active[key] = album
    album.task = asyncio.create_task(_deliver_album(album, groups))
    album.task.add_done_callback(lambda task: groups.finish(key, task))


async def _warn_late(message: Message) -> None:
    await message.reply_text("⚠️ Вложение пришло после окончания сбора и не отправлено.",
                             disable_notification=True)


async def _deliver_album(album: _Album, groups: _Albums) -> None:
    loop = asyncio.get_running_loop()
    while not album.late and len(album.items) < _ALBUM_MAX_ITEMS:
        deadline = min(album.last_item + _ALBUM_IDLE_SECONDS, album.started + _ALBUM_MAX_WAIT_SECONDS)
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        await asyncio.sleep(remaining)
    album.collecting = False
    messages = [album.items[key] for key in sorted(album.items)]
    first = messages[0]
    if album.late:
        result = _ALBUM_INCOMPLETE
    elif any(not message.photo for message in messages):
        result = ("⚠️ Поддерживаются только альбомы из фотографий. "
                  "Отправьте остальные вложения отдельными сообщениями.")
    elif len(messages) < 2:
        result = "⚠️ Получен только один элемент альбома. Отправьте альбом заново."
    else:
        async with groups.upload_slots:
            result = await _upload_album(album, messages)
    if result and not album.cancelled:
        await first.reply_text(result, parse_mode="HTML", disable_notification=True)


async def _upload_album(album: _Album, messages: list[Message]) -> str | None:
    disconnected = "⚠️ Соединение с Max сменилось или потеряно. Альбом не отправлен."
    unconfirmed = "⚠️ Max не подтвердил отправку альбома. Проверьте чат в Max."
    client = album.client
    attaches = []
    for index, message in enumerate(messages, 1):
        if album.cancelled:
            return None
        if album.late:
            return _ALBUM_INCOMPLETE
        if client.album_session is not album.session:
            return disconnected
        try:
            data = await _download_media(message.photo[-1])
            if album.cancelled:
                return None
            if album.late:
                return _ALBUM_INCOMPLETE
            if client.album_session is not album.session:
                return disconnected
            attach = await client.upload_photo(data)
        except asyncio.CancelledError:
            # Upstream cancels pending RPC futures on disconnect; /cancel cancels the task.
            if asyncio.current_task().cancelling():
                raise
            return disconnected
        except Exception as error:
            log.warning("Telegram album item %d failed: %s", index, type(error).__name__)
            attach = None

        if client.album_session is not album.session:
            return disconnected
        if not attach:
            return f"⚠️ Не удалось загрузить вложение {index} из {len(messages)}. Альбом не отправлен."
        attaches.append(attach)

    if album.cancelled:
        return None
    if album.late:
        return _ALBUM_INCOMPLETE
    text, elements = _with_sender_prefix(messages[0], "\n\n".join(msg.caption for msg in messages if msg.caption))
    album.sending = True
    try:
        response = await client.send_message(album.target, text, elements, attaches=attaches)
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise
        return unconfirmed
    except Exception as error:
        log.warning("Telegram album send failed: %s", type(error).__name__)
        return unconfirmed
    if not response or client.album_session is not album.session:
        return unconfirmed
    label = html.escape(str(album.label or album.target))
    return f"✅ Альбом отправлен ({len(attaches)} влож.) → <b>{label}</b>"


def build_tg_app(token: str, max_client: MaxClient, allowed_chat_id: str,
                  proxy_url: str | None = None, read_timeout: int | None = None, write_timeout: int | None = None, base_url: str | None = None,) -> Application:
    """Build and configure the Telegram Application with handlers."""
    builder = Application.builder().token(token)
    if proxy_url:
        builder = builder.proxy(proxy_url).get_updates_proxy(proxy_url)
    if read_timeout:
        builder = builder.read_timeout(read_timeout)
    if write_timeout:
        builder = builder.write_timeout(write_timeout)
    if base_url:
        builder = builder.base_url(base_url + "/bot").base_file_url(base_url + "/file/bot")
    app = builder.build()
    app.bot_data["max_client"] = max_client
    app.bot_data[_ALLOWED_CHAT_ID_KEY] = int(allowed_chat_id)

    chat_filter = filters.Chat(chat_id=int(allowed_chat_id))

    media_filter = (
        filters.PHOTO | filters.Document.ALL | filters.VIDEO
        | filters.VOICE | filters.AUDIO | filters.ANIMATION
    )

    app.add_handler(CallbackQueryHandler(_on_reply_button, pattern=r"^reply:"))
    app.add_handler(CommandHandler("cancel", _on_cancel, filters=chat_filter))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & chat_filter, _on_text_reply))
    app.add_handler(MessageHandler(media_filter & chat_filter, _on_media_reply))

    return app
