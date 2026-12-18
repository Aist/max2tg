import logging
import re
import time
from datetime import datetime
from html import escape
from typing import Any

from app.max_client import MaxClient, MaxMessage, OpCode, safe_url
from app.resolver import ContactResolver
from app.tg_sender import TelegramSender, reply_keyboard

log = logging.getLogger(__name__)

PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".webm"}


def _header(sender_label: str, chat_label: str, is_dm: bool) -> str:
    if not sender_label:
        return f"💬 <b>{chat_label or 'Неизвестный отправитель'}</b>"
    if is_dm:
        return f"✉ <b>{sender_label}</b>"
    if chat_label:
        return f"💬 <b>{chat_label}</b> | {sender_label}"
    return f"💬 <b>{sender_label}</b>"


def _extract_photo_url(attach: dict) -> str | None:
    """Extract the best available URL for a PHOTO attachment."""
    return attach.get("baseUrl") or attach.get("url")


def _extract_file_url(attach: dict) -> str | None:
    """Extract download URL for a FILE attachment (url field takes priority)."""
    url = attach.get("url")
    if url and url.startswith("http"):
        return url
    return None


def _guess_media_kind(filename: str) -> str:
    name_lower = filename.lower()
    for ext in PHOTO_EXTENSIONS:
        if name_lower.endswith(ext):
            return "photo"
    for ext in VIDEO_EXTENSIONS:
        if name_lower.endswith(ext):
            return "video"
    return "document"


def _video_rpc_id(value: Any) -> int | None:
    """Convert a decimal identifier to a nonzero signed 64-bit integer."""
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,19}", value):
        value = int(value)
    if type(value) is int and value != 0 and -(1 << 63) <= value < (1 << 63):
        return value
    return None


async def _send_attach(
    attach: dict,
    client: MaxClient,
    sender: TelegramSender,
    header_text: str,
    chat_id: Any,
    message_id: Any,
    kb=None,
) -> bool:
    """Process and send a single attachment. Returns True if handled."""
    atype = attach.get("_type", "")
    log.info("Processing attach _type=%s keys=%s", atype, list(attach.keys()))

    if atype == "CONTROL" or atype == "WIDGET" or atype == "INLINE_KEYBOARD":
        return False

    if atype == "PHOTO":
        url = _extract_photo_url(attach)
        if not url:
            log.warning("PHOTO attach has no URL: %s", attach)
            return False
        data = await client.download_file(url)
        if data:
            await sender.send_photo(data, caption=header_text, reply_markup=kb)
            return True
        await sender.send(f"{header_text}\n<i>[фото — не удалось загрузить]</i>", reply_markup=kb)
        return True

    if atype == "VIDEO":
        video_id = _video_rpc_id(attach.get("videoId"))
        request_chat_id = _video_rpc_id(chat_id)
        request_message_id = _video_rpc_id(message_id)
        token = attach.get("token")
        if video_id is not None and request_chat_id is not None and request_message_id is not None:
            payload: dict[str, int | str] = {
                "chatId": request_chat_id,
                "videoId": video_id,
                "messageId": request_message_id,
            }
            if isinstance(token, str) and token:
                payload["token"] = token
            log.info("Get url by chatId=%s videoId=%s messageId=%s", request_chat_id, video_id, request_message_id)
            resp = await client.cmd(OpCode.GET_VIDEO_URL, payload)
            url = None
            for quality in ("MP4_1080", "MP4_720", "MP4_480", "MP4_360", "MP4_240", "MP4_144"):
                if resp.get(quality):
                    url = resp[quality]
                    break
            log.info("Got url by videoId: %s", safe_url(url))
            if url:
                data = await client.download_file(url, omit_origin=True)
                if data:
                    if await sender.send_video(data, caption=header_text, reply_markup=kb):
                        return True
                    log.warning("failed to send video to Telegram, falling back to thumbnail: %s", safe_url(url))
                else:
                    log.warning("failed to download video: %s", safe_url(url))
            else:
                # The response is a quality → signed URL map, so log only its keys.
                log.warning("failed to find video url, response has: %s",
                            list(resp.keys()) if isinstance(resp, dict) else resp)

        # video not downloaded
        thumb = attach.get("thumbnail")
        if thumb:
            data = await client.download_file(thumb)
            if data:
                await sender.send_photo(data, caption=f"{header_text}\n<i>[видео — превью]</i>", reply_markup=kb)
                return True
        await sender.send(f"{header_text}\n<i>[видео]</i>", reply_markup=kb)
        return True

    if atype == "FILE":
        name = attach.get("name", "file")
        size = attach.get("size", 0)
        token_url = _extract_file_url(attach)
        file_id = attach.get("fileId")
        if not token_url and file_id and chat_id and message_id:
            log.info("Get url by fileId chatId=%s fileId=%s messageId=%s", chat_id, file_id, message_id)
            resp = await client.cmd(
                OpCode.GET_FILE_URL,
                {
                    "chatId": chat_id,
                    "fileId": file_id,
                    "messageId": message_id,
                },
            )
            token_url = resp.get("url")
            log.info("Got url by fileId: %s", safe_url(token_url))
        if token_url:
            data = await client.download_file(token_url)
            if data:
                kind = _guess_media_kind(name)
                if kind == "photo":
                    await sender.send_photo(data, caption=header_text, filename=name, reply_markup=kb)
                elif kind == "video":
                    await sender.send_video(data, caption=header_text, filename=name, reply_markup=kb)
                else:
                    await sender.send_document(data, caption=header_text, filename=name, reply_markup=kb)
                return True
        size_str = f" ({_human_size(size)})" if size else ""
        await sender.send(f"{header_text}\n📎 <b>{escape(name)}</b>{size_str}", reply_markup=kb)
        return True

    if atype == "AUDIO":
        url = attach.get("url")
        if url:
            data = await client.download_file(url)
            if data:
                await sender.send_voice(data, caption=header_text, reply_markup=kb)
                return True
        await sender.send(f"{header_text}\n<i>[аудио]</i>", reply_markup=kb)
        return True

    if atype == "STICKER":
        url = attach.get("url")
        if url:
            data = await client.download_file(url)
            if data:
                await sender.send_sticker(data, reply_markup=kb)
                return True
        await sender.send(f"{header_text}\n<i>[стикер]</i>", reply_markup=kb)
        return True

    if atype == "SHARE":
        await sender.send(header_text, reply_markup=kb)
        return True

    if atype == "LOCATION":
        lat = attach.get("lat") or attach.get("latitude")
        lon = attach.get("lon") or attach.get("lng") or attach.get("longitude")
        if lat and lon:
            await sender.send(f"{header_text}\n📍 {lat}, {lon}", reply_markup=kb)
        else:
            await sender.send(f"{header_text}\n<i>[геолокация]</i>", reply_markup=kb)
        return True

    if atype == "CONTACT":
        name = attach.get("name", "")
        phone = attach.get("phone", "")
        text = f"{header_text}\n👤 {escape(name)}"
        if phone:
            text += f" — {escape(phone)}"
        await sender.send(text, reply_markup=kb)
        return True

    if atype == "POLL":
        title = attach.get("title", "Опрос")
        options = [
            answer.get("text") for answer in attach.get("answers", [])
            if isinstance(answer, dict) and answer.get("text")
        ]
        if len(options) >= 2:
            await sender.send_poll(f"{header_text}\n{escape(title)}", options, reply_markup=kb)
            return True
        log.warning("POLL attach has too few valid options: %s", attach)
        await sender.send(f"{header_text}\n📊 <b>{escape(title)}</b>\n<i>[опрос — не удалось переслать]</i>", reply_markup=kb)
        return True

    log.info("Unknown attach type %s, sending as info", atype)
    await sender.send(f"{header_text}\n<i>[вложение: {escape(atype or 'unknown')}]</i>", reply_markup=kb)
    return True


async def _send_photo_album(
    attaches: list[dict],
    header_text: str,
    extra: str,
    client: MaxClient,
    sender: TelegramSender,
    kb=None,
) -> bool:
    """Send the attaches as one Telegram album (2+ photos, nothing else).

    `extra` is the reply quote and/or message text appended under the header.
    Returns True when the album was handled; the caller then skips per-attach sending."""
    if len(attaches) < 2 or any(a.get("_type") != "PHOTO" for a in attaches):
        return False
    caption = f"{header_text}\n{extra}" if extra else header_text

    photos: list[bytes] = []
    failed = 0
    for attach in attaches:
        url = _extract_photo_url(attach)
        data = await client.download_file(url) if url else None
        if not data:
            log.warning("Album photo failed to download: %s", safe_url(url))
            failed += 1
            continue
        photos.append(data)

    if not photos:
        return False
    if await sender.send_photo_album(photos, caption=caption, reply_markup=kb):
        if failed:
            await sender.send(
                f"{header_text}\n<i>[{failed} фото альбома — не удалось загрузить]</i>",
                reply_markup=kb,
            )
        log.info("Forwarded photo album (%d photos) → TG", len(attaches))
        return True
    log.warning("send_photo_album failed, falling back to separate photos")
    return False


async def _handle_forward_message(
    link: dict,
    header_text: str,
    client: MaxClient,
    sender: TelegramSender,
    resolver: ContactResolver,
    kb=None,
) -> None:
    """Handle FORWARD link inside a message."""
    fwd_meaningful, fwd_sender_label, fwd_text = await _parse_link(link, resolver)

    prefix = "↩️ <b>Переслано</b>"
    if fwd_sender_label:
        prefix = f"↩️ <b>Переслано от {fwd_sender_label}</b>"

    full_header = f"{header_text}\n{prefix}"
    if fwd_meaningful:
        extra = escape(fwd_text) if fwd_text else ""
        if await _send_photo_album(fwd_meaningful, full_header, extra, client, sender, kb=kb):
            return
        text_sent = False
        for i, attach in enumerate(fwd_meaningful):
            if i == 0 and fwd_text:
                cap = f"{full_header}\n{escape(fwd_text)}"
                text_sent = True
            else:
                cap = full_header
            await _send_attach(attach, client, sender, cap, None, None, kb=kb)

        if fwd_text and not text_sent:
            await sender.send(f"{full_header}\n{escape(fwd_text)}", reply_markup=kb)
    elif fwd_text:
        await sender.send(f"{full_header}\n{escape(fwd_text)}", reply_markup=kb)
    else:
        await sender.send(f"{full_header}\n<i>[без содержимого]</i>", reply_markup=kb)


async def _handle_reply_message(
    link: dict,
    header_text: str,
    resolver: ContactResolver,
):
    fwd_meaningful, fwd_sender_label, fwd_text = await _parse_link(link, resolver)

    prefix = "↩ <b>Ответ</b>"
    if fwd_sender_label:
        prefix = f"↩ <b>Ответ на {fwd_sender_label}</b>"

    full_header = f"{header_text}\n{prefix}"
    attaches_str = ""
    if fwd_meaningful:
        for fwd_attach in fwd_meaningful:
            name = fwd_attach.get("name", fwd_attach.get("_type", "file").lower())
            size = fwd_attach.get("size", 0)
            size_str = f" ({_human_size(size)})" if size else ""
            attaches_str += f"📎 <b>{escape(name)}</b>{size_str}\n"
    return attaches_str, full_header, fwd_text


async def _parse_link(link: dict, resolver: ContactResolver):
    inner = link.get("message") or link
    fwd_text = inner.get("text", "") or link.get("text", "")
    fwd_attaches = inner.get("attaches") or link.get("attaches") or []
    fwd_sender_name = await resolver.resolve_user(inner.get("sender"))
    if fwd_sender_name is None and inner is not link:
        fwd_sender_name = await resolver.resolve_user(link.get("sender"))
    fwd_sender_label = escape(fwd_sender_name or link.get("chatName") or "")
    fwd_meaningful = [
        a for a in fwd_attaches
        if isinstance(a, dict) and a.get("_type") not in ("CONTROL", "WIDGET", "INLINE_KEYBOARD", None)
    ]
    return fwd_meaningful, fwd_sender_label, fwd_text

def _human_size(n: int) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} ТБ"


def create_max_client(
    max_token: str, max_device_id: str, sender: TelegramSender, max_chat_ids: str | None = None,
    debug: bool = False, reply_enabled: bool = False, proxy_url: str | None = None,
    exclude_chat_ids: str | None = None,
) -> MaxClient:
    client = MaxClient(token=max_token, device_id=max_device_id, debug=debug, chat_ids=max_chat_ids,
                        proxy_url=proxy_url, exclude_chat_ids=exclude_chat_ids)
    resolver = ContactResolver(client=client)

    _first_connect = True
    _notif_count = 0
    _last_notif_time: datetime | None = None

    def _can_notify() -> bool:
        if _last_notif_time is None:
            return True
        elapsed = (datetime.now() - _last_notif_time).total_seconds()
        if _notif_count == 1:
            return elapsed >= 3600    # 2-е: через 1 час
        if _notif_count == 2:
            return elapsed >= 10800   # 3-е: через 3 часа
        return elapsed >= 86400       # 4-е и далее: раз в сутки

    @client.on_ready
    async def handle_ready(snapshot: dict):
        nonlocal _first_connect
        participant_ids = resolver.load_snapshot(snapshot)

        if participant_ids:
            log.info("Batch-resolving %d participants...", len(participant_ids))
            await resolver.resolve_users_batch(participant_ids)
            log.info("Resolved users: %s", resolver.users)

            log.info("Known chats: %s", resolver.chats)
            log.info("Known users: %s", resolver.users)

        if not _first_connect:
            await sender.send("✅ <b>Max:</b> соединение восстановлено")
            # After reconnect need to process messages sent in reconnect period, to avoid  messages loss while reconnecting
            chat_ids = client.chat_ids or [*resolver.chats, *resolver.users]
            for chat_id in chat_ids:
                resp = await client.cmd(OpCode.GET_MESSAGES, {
                    "chatId": chat_id,
                    "from": (int(time.time()) - client.RECONNECT_SEC) * 1000,
                    "forward": 20,
                    "backward": 0,
                    "getMessages": True
                })
                for message in resp.get("messages", []):
                    client.process_message({"message": message, "chatId": chat_id})
        else:
            chat_count = len(resolver.chats)
            await sender.send(f"✅ <b>Max:</b> подключён | чатов: {chat_count}")
        _first_connect = False

    @client.on_disconnect
    async def handle_disconnect():
        nonlocal _notif_count, _last_notif_time
        if not _can_notify():
            log.info("Disconnect notification suppressed (throttle)")
            return
        _notif_count += 1
        _last_notif_time = datetime.now()
        await sender.send("⚠️ <b>Max:</b> соединение потеряно, переподключение...")

    @client.on_message
    async def handle_message(msg: MaxMessage):
        log.info(
            "New message: chat=%s sender=%s is_self=%s text=%r attaches=%d",
            msg.chat_id,
            msg.sender_id,
            msg.is_self,
            (msg.text[:80] + "…") if len(msg.text) > 80 else msg.text,
            len(msg.attaches),
        )

        if msg.is_self:
            return

        sender_name = await resolver.resolve_user(msg.sender_id)
        chat_label = ""
        if msg.chat_id is not None and (sender_name is None or len(client.chat_ids) != 1):
            chat_label = escape(resolver.chat_name(msg.chat_id))
        header_text = _header(escape(sender_name or ""), chat_label, resolver.is_dm(msg.chat_id))
        kb = reply_keyboard(msg.chat_id) if reply_enabled else None

        link = msg.link
        link_type = link.get("type") if isinstance(link, dict) else None

        if link_type == "FORWARD":
            await _handle_forward_message(link, header_text, client, sender, resolver, kb=kb)
            if msg.text:
                await sender.send(f"{header_text}\n{escape(msg.text)}", reply_markup=kb)
            log.info("Forwarded message → TG")
            return

        reply = ""
        if link_type == "REPLY":
            attaches_str, full_header, fwd_text = await _handle_reply_message(link, header_text, resolver)
            header_text = full_header
            reply = f"<blockquote>{escape(fwd_text)}\n{attaches_str}</blockquote>"

        meaningful_attaches = [
            a for a in msg.attaches
            if isinstance(a, dict) and a.get("_type") not in ("CONTROL", "WIDGET", "INLINE_KEYBOARD", None)
        ]

        if meaningful_attaches:
            extra = f"{reply}{escape(msg.text)}" if (reply or msg.text) else ""
            if await _send_photo_album(meaningful_attaches, header_text, extra, client, sender, kb=kb):
                return
            text_sent = False
            for i, attach in enumerate(meaningful_attaches):
                if i == 0:
                    cap = f"{header_text}\n{reply}{escape(msg.text)}"
                    text_sent = bool(msg.text)
                else:
                    cap = header_text
                await _send_attach(attach, client, sender, cap, msg.chat_id, msg.message_id, kb=kb)
                log.info("Forwarded attach _type=%s → TG", attach.get("_type"))

            if msg.text and not text_sent:
                await sender.send(f"{header_text}\n{reply}{escape(msg.text)}", reply_markup=kb)
        else:
            if msg.text:
                await sender.send(f"{header_text}\n{reply}{escape(msg.text)}", reply_markup=kb)
                log.info("Forwarded text → TG")
            else:
                log.warning("Нетекстовое сообщение! %s", msg.attaches)

    return client
