import asyncio
import html
import logging
import secrets
import time

from dataclasses import dataclass, field

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.error import BadRequest, NetworkError, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
import telegram.constants

from app.chat_directory import PAGE_SIZE, ChatDirectory
from app.max_client import MaxClient

log = logging.getLogger(__name__)

PENDING_REPLY_KEY = "pending_reply_chat_id"
PENDING_REPLY_LABEL_KEY = "pending_reply_label"

_ALLOWED_CHAT_ID_KEY = "allowed_chat_id"

_REPLY_ORIGIN_KEY = "pending_reply_origin"
_PICKER_REPLY_KEY = "pending_chat_picker_reply"
_PICKER_KEY = "chat_picker_menu"
_PICKER_TTL = 300
_PICKER_PROMPT = "ответьте на это сообщение, чтобы отправить в MAX → "
_PICKER_PROMPT_FOOTER = "Для отмены используйте /cancel."
_PICKER_EXPIRED = "Этот список устарел. Откройте /chats ещё раз."
_PICKER_BUSY = "Список обновляется. Попробуйте ещё раз."
_PICKER_SNAPSHOT_ONLY = "Список может содержать устаревшие чаты из начальной загрузки MAX."
_MAX_UNAVAILABLE = "⚠️ Max клиент не подключён."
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
class _ChatPicker:
    directory: ChatDirectory
    owner_id: int
    chat_id: int
    expires_at: float
    message_id: int | None = None
    nonce: str = ""
    offset: int = 0
    choices: list[tuple[int, str]] = field(default_factory=list)
    task: asyncio.Task | None = field(default=None, repr=False)
    publishing: bool = False

    @property
    def busy(self) -> bool:
        return self.task is not None and not self.task.done()


@dataclass(frozen=True)
class _PickerReply:
    session: object
    owner_id: int
    message_id: int
    expires_at: float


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
    user_data.pop(_PICKER_REPLY_KEY, None)
    return user_data.pop(PENDING_REPLY_KEY, None), user_data.pop(PENDING_REPLY_LABEL_KEY, None)


def _set_reply(update: Update, context: ContextTypes.DEFAULT_TYPE, target: int | str, label: str,
               picker_reply: _PickerReply | None = None) -> None:
    user_data = context.user_data
    user_data.pop(_PICKER_REPLY_KEY, None)
    if picker_reply is not None:
        user_data[_PICKER_REPLY_KEY] = picker_reply
    user_data[PENDING_REPLY_KEY] = target
    user_data[PENDING_REPLY_LABEL_KEY] = label
    user_data[_REPLY_ORIGIN_KEY] = (update.effective_chat.id, update.update_id)


def _matches_reply_anchor(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    pending = context.user_data.get(_PICKER_REPLY_KEY)
    message = update.message
    original = message.reply_to_message if message is not None else None
    if pending is None:
        # A reply to an old picker prompt must never consume a legacy selection.
        text = getattr(original, "text", None)
        sender = getattr(original, "from_user", None)
        return not (isinstance(text, str) and _PICKER_PROMPT.lower() in text.lower()
                    and text.endswith("\n" + _PICKER_PROMPT_FOOTER)
                    and sender is not None and sender.id == context.bot.id)
    client = context.bot_data.get("max_client")
    if client is None or client.album_session is not pending.session or time.monotonic() >= pending.expires_at:
        _take_reply(context.user_data)
        return False
    chat_id, selected_at = context.user_data[_REPLY_ORIGIN_KEY]
    return (original is not None and original.message_id == pending.message_id
            and message.chat_id == chat_id
            and message.from_user is not None and message.from_user.id == pending.owner_id
            and update.update_id > selected_at)


def _login_directory(client: MaxClient | None) -> ChatDirectory | None:
    if client is not None and (session := client.album_session) is not None:
        if (snapshot := client.chat_picker_snapshot) is not None:
            return ChatDirectory(client, session, snapshot)
    return None


def _is_current_directory(context: ContextTypes.DEFAULT_TYPE, directory: ChatDirectory) -> bool:
    return context.bot_data.get("max_client") is directory.client and directory.is_current


def _discard_picker(user_data) -> _ChatPicker | None:
    menu = user_data.pop(_PICKER_KEY, None)
    # Finish an in-flight Telegram edit before replacing that keyboard.
    if menu is not None and not menu.publishing:
        task = menu.task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
    return menu


def _start_picker_task(update: Update, context: ContextTypes.DEFAULT_TYPE, menu: _ChatPicker, work) -> None:
    def clear_task(task):
        if menu.task is task:
            menu.task = None

    menu.task = context.application.create_task(work, update=update)
    menu.task.add_done_callback(clear_task)


async def _picker_view(
    menu: _ChatPicker, notice: str | None = None,
) -> tuple[str, InlineKeyboardMarkup, str, list[tuple[int, str]]]:
    choices = await menu.directory.page(menu.offset)
    nonce = secrets.token_hex(8)
    prefix = f"chats:{nonce}:"
    rows = [[InlineKeyboardButton(label, callback_data=f"{prefix}pick{index}")]
            for index, (_, label) in enumerate(choices)]
    navigation = []
    if menu.offset:
        navigation.append(InlineKeyboardButton("Назад", callback_data=f"{prefix}prev"))
    if menu.offset + PAGE_SIZE < len(menu.directory.recipients) or menu.directory.marker is not None:
        navigation.append(InlineKeyboardButton("Дальше", callback_data=f"{prefix}next"))
    if navigation:
        rows.append(navigation)
    rows.append([
        InlineKeyboardButton("Обновить", callback_data=f"{prefix}refresh"),
        InlineKeyboardButton("Отмена", callback_data=f"{prefix}cancel"),
    ])
    text = "Кому отправить сообщение в MAX?" if choices else "На этой странице нет доступных диалогов и групп."
    if notice:
        text += f"\n{notice}"
    if menu.directory.from_login:
        text += f"\n{_PICKER_SNAPSHOT_ONLY}"
    return text, InlineKeyboardMarkup(rows), nonce, choices


async def _on_chats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, user = update.message, update.effective_user
    if message is None or user is None or message.chat_id != context.bot_data.get(_ALLOWED_CHAT_ID_KEY):
        return
    _take_reply(context.user_data)
    _discard_picker(context.user_data)
    directory = _login_directory(context.bot_data.get("max_client"))
    if directory is None:
        await message.reply_text(_MAX_UNAVAILABLE, disable_notification=True)
        return
    menu = _ChatPicker(directory, user.id, message.chat_id, time.monotonic() + _PICKER_TTL)
    context.user_data[_PICKER_KEY] = menu
    _start_picker_task(update, context, menu, _publish_new_picker(message, context, menu))


async def _can_open_picker(message: Message, context: ContextTypes.DEFAULT_TYPE, menu: _ChatPicker) -> bool:
    if context.user_data.get(_PICKER_KEY) is not menu:
        return False
    if _is_current_directory(context, menu.directory):
        return True
    del context.user_data[_PICKER_KEY]
    await message.reply_text(_MAX_UNAVAILABLE, disable_notification=True)
    return False


async def _publish_new_picker(message: Message, context: ContextTypes.DEFAULT_TYPE, menu: _ChatPicker) -> None:
    if not await _can_open_picker(message, context, menu):
        return
    fresh, notice = await menu.directory.load_first_page()
    if not await _can_open_picker(message, context, menu):
        return
    if fresh is not None:
        menu.directory = fresh
    menu.expires_at = time.monotonic() + _PICKER_TTL
    text, markup, nonce, choices = await _picker_view(menu, notice)
    if await _can_open_picker(message, context, menu):
        menu.publishing = True
        try:
            sent = await message.reply_text(text, reply_markup=markup, disable_notification=True)
            if context.user_data.get(_PICKER_KEY) is menu:
                if _is_current_directory(context, menu.directory):
                    menu.message_id = sent.message_id
                    menu.nonce, menu.choices = nonce, choices
                else:
                    del context.user_data[_PICKER_KEY]
        except TelegramError:
            if context.user_data.get(_PICKER_KEY) is menu:
                del context.user_data[_PICKER_KEY]
            raise
        finally:
            menu.publishing = False


async def _on_chat_picker_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    message, user = query.message, update.effective_user
    menu = context.user_data.get(_PICKER_KEY)
    _, nonce, action = query.data.split(":", 2)
    if (menu is None or not isinstance(message, Message) or user is None
            or user.id != menu.owner_id or message.chat_id != menu.chat_id
            or message.chat_id != context.bot_data.get(_ALLOWED_CHAT_ID_KEY)
            or message.message_id != menu.message_id or not nonce
            or time.monotonic() >= menu.expires_at):
        await query.answer(_PICKER_EXPIRED)
        return
    if nonce != menu.nonce:
        await query.answer(_PICKER_BUSY if menu.publishing else _PICKER_EXPIRED)
        return

    if action == "cancel":
        _discard_picker(context.user_data)
        await query.answer()
        if context.application.running:
            context.application.create_task(_publish_picker_cancellation(query, menu), update=update)
        return
    if not _is_current_directory(context, menu.directory):
        _discard_picker(context.user_data)
        await query.answer(_PICKER_EXPIRED)
        return
    if menu.busy:
        await query.answer(_PICKER_BUSY)
        return
    choice = int(action[4:]) if action.startswith("pick") else None
    if choice is not None and choice >= len(menu.choices):
        await query.answer(_PICKER_EXPIRED)
        return
    await query.answer()
    if context.user_data.get(_PICKER_KEY) is not menu:
        return
    if not _is_current_directory(context, menu.directory):
        del context.user_data[_PICKER_KEY]
        await query.edit_message_text(_PICKER_EXPIRED)
        return
    if choice is not None:
        await _select_chat(update, context, menu, menu.choices[choice])
        return

    _start_picker_task(update, context, menu, _navigate_picker(query, context, menu, action))


async def _publish_picker_cancellation(query, menu: _ChatPicker) -> None:
    if menu.busy:
        await asyncio.gather(menu.task, return_exceptions=True)
    await query.edit_message_text("Выбор чата отменён.")


async def _next_picker_page(menu: _ChatPicker) -> str | None:
    recipients = menu.directory.recipients
    next_offset = menu.offset + PAGE_SIZE
    if next_offset < len(recipients):
        menu.offset = next_offset
        return None

    previous_ids = tuple(recipients)
    notice = await menu.directory.load_more()
    # Unseen chats can shift left when a server page removes entries from LOGIN.
    boundary = sum(chat_id in recipients for chat_id in previous_ids[:next_offset])
    if next_offset <= len(previous_ids) and boundary < len(recipients):
        menu.offset = boundary
    else:
        start = sum(chat_id in recipients for chat_id in previous_ids[:menu.offset])
        menu.offset = start if start < len(recipients) else max(0, len(recipients) - 1) // PAGE_SIZE * PAGE_SIZE
    return notice


async def _navigate_picker(query, context: ContextTypes.DEFAULT_TYPE, menu: _ChatPicker, action: str) -> None:
    if context.user_data.get(_PICKER_KEY) is not menu:
        return
    if not _is_current_directory(context, menu.directory):
        del context.user_data[_PICKER_KEY]
        await query.edit_message_text(_PICKER_EXPIRED)
        return
    notice = None
    if action == "refresh":
        directory, notice = await menu.directory.load_first_page()
        if context.user_data.get(_PICKER_KEY) is not menu:
            return
        if _is_current_directory(context, menu.directory):
            if directory is not None:
                menu.directory = directory
                menu.offset = 0
            menu.expires_at = time.monotonic() + _PICKER_TTL
    elif action == "prev":
        menu.offset = max(0, menu.offset - PAGE_SIZE)
    elif action == "next":
        notice = await _next_picker_page(menu)

    if context.user_data.get(_PICKER_KEY) is not menu:
        return
    if _is_current_directory(context, menu.directory):
        text, markup, nonce, choices = await _picker_view(menu, notice)
        if context.user_data.get(_PICKER_KEY) is not menu:
            return
        if _is_current_directory(context, menu.directory):
            menu.publishing = True
            try:
                published = await _edit_picker_view(query, context, menu, text, markup)
                if context.user_data.get(_PICKER_KEY) is menu:
                    if published and _is_current_directory(context, menu.directory):
                        menu.nonce, menu.choices = nonce, choices
                    else:
                        del context.user_data[_PICKER_KEY]
                        await query.message.reply_text(_PICKER_EXPIRED, disable_notification=True)
            finally:
                menu.publishing = False
            return
    del context.user_data[_PICKER_KEY]
    await query.edit_message_text(_PICKER_EXPIRED)


async def _edit_picker_view(query, context: ContextTypes.DEFAULT_TYPE, menu: _ChatPicker,
                            text: str, markup: InlineKeyboardMarkup) -> bool:
    for _ in range(2):
        if context.user_data.get(_PICKER_KEY) is not menu:
            break
        if not _is_current_directory(context, menu.directory):
            break
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except BadRequest as error:
            if str(error).lower().startswith("message is not modified"):
                return True
            break
        except NetworkError:
            continue
        except TelegramError:
            break
        else:
            return True
    return False


async def _select_chat(update: Update, context: ContextTypes.DEFAULT_TYPE, menu: _ChatPicker,
                       recipient: tuple[int, str]) -> None:
    query = update.callback_query
    target, label = recipient
    user = update.effective_user
    is_group = query.message.chat.type in (telegram.constants.ChatType.GROUP, telegram.constants.ChatType.SUPERGROUP)
    addressee = f'<a href="tg://user?id={user.id}">{html.escape(user.full_name)}</a>, ' if is_group else ""
    instruction = _PICKER_PROMPT if is_group else _PICKER_PROMPT[0].upper() + _PICKER_PROMPT[1:]
    prompt = await query.message.reply_text(
        f"{addressee}{instruction}<b>{html.escape(label)}</b>.\n{_PICKER_PROMPT_FOOTER}",
        parse_mode="HTML", reply_markup=ForceReply(selective=is_group), disable_notification=True,
    )
    if context.user_data.get(_PICKER_KEY) is not menu or not menu.directory.is_current:
        return
    del context.user_data[_PICKER_KEY]
    _set_reply(
        update, context, target, label,
        _PickerReply(menu.directory.session, menu.owner_id, prompt.message_id, time.monotonic() + _PICKER_TTL),
    )
    await query.edit_message_reply_markup(reply_markup=None)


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

    _discard_picker(context.user_data)
    context.user_data.pop(_PICKER_REPLY_KEY, None)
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
    picker_cancelled = _discard_picker(context.user_data) is not None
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
    elif picker_cancelled:
        text = "❌ Выбор чата отменён."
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
    if not _matches_reply_anchor(update, context):
        return
    picker = context.user_data.get(_PICKER_REPLY_KEY)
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
    except asyncio.CancelledError:
        # The upstream client cancels RPC futures if the socket closes.
        if picker is None or asyncio.current_task().cancelling():
            raise
        await update.message.reply_text(_MAX_UNAVAILABLE, disable_notification=True)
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
    if not _matches_reply_anchor(update, context):
        return
    picker = context.user_data.get(_PICKER_REPLY_KEY)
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
        data = await _download_media(obj)
        if picker is not None and max_client.album_session is not picker.session:
            await update.message.reply_text(_MAX_UNAVAILABLE, disable_notification=True)
            return
        attach = await max_client.upload_file(data, filename)
        if picker is not None and max_client.album_session is not picker.session:
            await update.message.reply_text(_MAX_UNAVAILABLE, disable_notification=True)
            return
        if not attach:
            await update.message.reply_text("⚠️ Не удалось загрузить файл в Max.", disable_notification=True)
            return

        resp = await max_client.send_message(max_chat_id, text, elements, attaches=[attach])
        if resp:
            safe_target = html.escape(str(label or max_chat_id))
            await update.message.reply_text(f"✅ Отправлено → <b>{safe_target}</b>", parse_mode="HTML", disable_notification=True)
        else:
            await update.message.reply_text("⚠️ Не удалось отправить сообщение в Max.", disable_notification=True)
    except asyncio.CancelledError:
        # The upstream client cancels RPC futures if the socket closes.
        if picker is None or asyncio.current_task().cancelling():
            raise
        await update.message.reply_text(_MAX_UNAVAILABLE, disable_notification=True)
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
    if not _matches_reply_anchor(update, context) or context.user_data.get(PENDING_REPLY_KEY) is None or (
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
    app.add_handler(CallbackQueryHandler(
        _on_chat_picker_button, pattern=r"^chats:[0-9a-f]{16}:(?:prev|next|refresh|cancel|pick[0-9]{1,2})\Z",
    ))
    app.add_handler(CommandHandler("chats", _on_chats, filters=chat_filter))
    app.add_handler(CommandHandler("cancel", _on_cancel, filters=chat_filter))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & chat_filter, _on_text_reply))
    app.add_handler(MessageHandler(media_filter & chat_filter, _on_media_reply))

    return app
