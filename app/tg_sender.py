import asyncio
import io
import logging
from typing import Sequence

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, InputMediaPhoto
from telegram.constants import ParseMode, PollLimit
from telegram.error import RetryAfter, TimedOut
from telegram.request import HTTPXRequest

log = logging.getLogger(__name__)

TG_MAX_LENGTH = 4096
TG_CAPTION_MAX = 1024
MAX_RETRIES = 3
TRUNCATED_LABEL = "\n\n[...усечено]"


def reply_keyboard(max_chat_id) -> InlineKeyboardMarkup:
    """Build an inline keyboard with a single 'Reply' button."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("💬 Ответить", callback_data=f"reply:{max_chat_id}")
    ]])


class TelegramSender:
    def __init__(
            self,
            token: str,
            chat_id: str,
            proxy_url: str | None = None,
            read_timeout: int | None = None,
            write_timeout: int | None = None,
            media_write_timeout: int | None = None,
            base_url: str | None = None,
    ):
        request = HTTPXRequest(proxy=proxy_url, read_timeout=read_timeout, write_timeout=write_timeout, media_write_timeout=media_write_timeout)
        if base_url:
            self._bot = Bot(token=token, request=request, base_url=base_url+"/bot", base_file_url=base_url+"/file/bot")
        else:
            self._bot = Bot(token=token, request=request)
        self._chat_id = chat_id

    @property
    def bot(self) -> Bot:
        return self._bot

    async def start(self):
        await self._bot.initialize()
        me = await self._bot.get_me()
        log.info("Telegram bot ready: @%s", me.username)

    async def stop(self):
        await self._bot.shutdown()

    def _truncate(self, text: str, limit: int, suffix: str = "…") -> str:
        if len(text) > limit:
            return text[: limit - len(suffix)] + suffix
        return text

    def _truncate_caption(self, text: str) -> str:
        if len(text) > TG_CAPTION_MAX:
            return text[: TG_CAPTION_MAX - len(TRUNCATED_LABEL)] + TRUNCATED_LABEL
        return text

    async def _retry(self, coro_factory):
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                return await coro_factory()
            except RetryAfter as e:
                log.warning("Telegram rate limit, retry after %ss", e.retry_after)
                await asyncio.sleep(e.retry_after)
            except TimedOut:
                log.warning("Telegram timeout (attempt %d/%d). Consider increasing TG_ timeouts settings", attempt, MAX_RETRIES)
                await asyncio.sleep(2 * attempt)
            except Exception:
                log.exception("Failed to send to Telegram (attempt %d/%d)", attempt, MAX_RETRIES)
                if attempt == MAX_RETRIES:
                    return None
                await asyncio.sleep(2 * attempt)
        return None

    async def send(self, text: str, reply_markup=None) -> None:
        if not text:
            return

        if len(text) > TG_MAX_LENGTH:
            text = text[: TG_MAX_LENGTH - len(TRUNCATED_LABEL)] + TRUNCATED_LABEL

        await self._retry(
            lambda: self._bot.send_message(
                chat_id=self._chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        )

    async def send_photo(self, data: bytes, caption: str = "", filename: str = "photo.jpg", reply_markup=None) -> None:
        caption = self._truncate_caption(caption)
        await self._retry(
            lambda: self._bot.send_photo(
                chat_id=self._chat_id,
                photo=InputFile(io.BytesIO(data), filename=filename),
                caption=caption or None,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        )

    async def send_photo_album(self, photos: Sequence[bytes], caption: str = "", reply_markup=None) -> bool:
        """Send photos as a single Telegram album (media group).

        The caption is set on the first photo. Bot API sendMediaGroup has no reply_markup support,
        so with a reply keyboard the caption is sent as a separate message carrying the button.
        Chunks of 10 photos — Telegram's hard limit."""
        album_caption = self._truncate_caption(caption) if caption and reply_markup is None else None
        media = [
            InputMediaPhoto(io.BytesIO(data), caption=album_caption if i == 0 else None,
                            parse_mode=ParseMode.HTML)
            for i, data in enumerate(photos)
        ]
        sent_any = False
        for i in range(0, len(media), 10):
            chunk = list(media[i:i + 10])
            result = await self._retry(
                lambda chunk=chunk: self._bot.send_media_group(
                    chat_id=self._chat_id,
                    media=chunk,
                )
            )
            if result is None and not sent_any:
                return False
            sent_any = sent_any or result is not None
        if sent_any and reply_markup is not None and caption:
            await self.send(caption, reply_markup=reply_markup)
        return sent_any

    async def send_document(self, data: bytes, caption: str = "", filename: str = "file", reply_markup=None) -> None:
        caption = self._truncate_caption(caption)
        await self._retry(
            lambda: self._bot.send_document(
                chat_id=self._chat_id,
                document=InputFile(io.BytesIO(data), filename=filename),
                caption=caption or None,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        )

    async def send_video(self, data: bytes, caption: str = "", filename: str = "video.mp4", reply_markup=None) -> bool:
        caption = self._truncate_caption(caption)
        result = await self._retry(
            lambda: self._bot.send_video(
                chat_id=self._chat_id,
                video=InputFile(io.BytesIO(data), filename=filename),
                caption=caption or None,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        )
        return result is not None

    async def send_voice(self, data: bytes, caption: str = "", reply_markup=None) -> None:
        caption = self._truncate_caption(caption)
        result = await self._retry(
            lambda: self._bot.send_voice(
                chat_id=self._chat_id,
                voice=InputFile(io.BytesIO(data), filename="voice.ogg"),
                caption=caption or None,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        )
        if result is None:
            log.info("send_voice failed, falling back to send_audio")
            await self._retry(
                lambda: self._bot.send_audio(
                    chat_id=self._chat_id,
                    audio=InputFile(io.BytesIO(data), filename="audio.m4a"),
                    caption=caption or None,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                )
            )

    async def send_sticker(self, data: bytes, reply_markup=None) -> None:
        await self._retry(
            lambda: self._bot.send_sticker(
                chat_id=self._chat_id,
                sticker=InputFile(io.BytesIO(data), filename="sticker.webp"),
                reply_markup=reply_markup,
            )
        )

    async def send_poll(self, question: str, options: Sequence[str], reply_markup=None) -> None:
        """Send a poll. Caller must ensure at least PollLimit.MIN_OPTION_NUMBER non-empty options."""
        question = self._truncate(question, PollLimit.MAX_QUESTION_LENGTH)
        options = [
            self._truncate(opt, PollLimit.MAX_OPTION_LENGTH)
            for opt in options[: PollLimit.MAX_OPTION_NUMBER]
        ]
        await self._retry(
            lambda: self._bot.send_poll(
                chat_id=self._chat_id,
                question=question,
                options=options,
                question_parse_mode=ParseMode.HTML,
                is_anonymous=False,
                allows_multiple_answers=False,
                reply_markup=reply_markup,
            )
        )
