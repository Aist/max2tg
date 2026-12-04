"""A per-menu list of existing MAX recipients, independent of listener caches."""

import asyncio
from collections import Counter
from dataclasses import dataclass

from aiohttp import ClientError

from app.max_client import ChatPickerSnapshot, MaxClient, OpCode, normalize_contact_id
from app.resolver import ContactResolver

PAGE_SIZE = 8
_MAX_RPC_PAGES = 30
_ALLOWED_TYPES = {"DIALOG", "CHAT", "GROUP_CHAT"}


def _label_text(value: object) -> str:
    return " ".join(value.split())[:64] if isinstance(value, str) else ""


@dataclass(frozen=True)
class Recipient:
    chat_id: int
    kind: str
    title: str
    peer_id: int | None


class ChatDirectory:
    def __init__(self, client: MaxClient, session: object, snapshot: ChatPickerSnapshot):
        self.client = client
        self.session = session
        self.own_id = snapshot.own_id
        self.marker = snapshot.marker
        self.used_markers: set[int] = set()
        self.recipients: dict[int, Recipient] = {}
        self.names: dict[int, str] = {}
        self._add(snapshot.chats)

    @property
    def is_current(self) -> bool:
        return self.client.album_session is self.session

    def _add(self, chats: list | tuple) -> None:
        for chat in chats:
            if not isinstance(chat, dict) or chat.get("status") != "ACTIVE":
                continue
            kind = chat.get("type")
            chat_id = normalize_contact_id(chat.get("id"))
            if not isinstance(kind, str) or kind not in _ALLOWED_TYPES or chat_id is None or chat_id in self.recipients:
                continue
            title = _label_text(chat.get("title"))
            peer_id = None
            participants = chat.get("participants")
            if kind == "DIALOG" and not title and self.own_id is not None and isinstance(participants, (dict, list)):
                ids = {uid for raw in participants if (uid := normalize_contact_id(raw)) is not None}
                if len(ids) == 2 and self.own_id in ids:
                    peer_id = (ids - {self.own_id}).pop()
            self.recipients[chat_id] = Recipient(chat_id, kind, title, peer_id)

    async def load_more(self) -> str | None:
        marker = self.marker
        if marker is None or not self.is_current:
            return None
        try:
            response = await self.client.fetch_chats_page(marker)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            return
        except (ClientError, OSError, RuntimeError):
            response = {}
        if not self.is_current:
            return None
        chats = response.get("chats")
        if not isinstance(chats, list):
            return "Не удалось загрузить страницу MAX. Попробуйте ещё раз."
        self._add(chats)
        self.used_markers.add(marker)
        self.marker = None
        next_marker = response.get("marker")
        if type(next_marker) is int and next_marker <= 0:
            return None
        if (type(next_marker) is not int or next_marker >= (1 << 63)
                or next_marker in self.used_markers or len(self.used_markers) >= _MAX_RPC_PAGES):
            return "Доступна только часть списка MAX."
        self.marker = next_marker
        return None

    async def page(self, offset: int) -> list[tuple[int, str]]:
        recipients = list(self.recipients.values())[offset:offset + PAGE_SIZE]
        ids = {row.peer_id for row in recipients if row.peer_id is not None and row.peer_id not in self.names}
        if ids and self.is_current:
            await self._load_names(ids)

        labels = []
        for index, row in enumerate(recipients, offset + 1):
            kind = "Диалог" if row.kind == "DIALOG" else "Группа"
            name = row.title or self.names.get(row.peer_id)
            labels.append(name or f"{kind} №{index}")
        counts = Counter(labels)
        return [
            (row.chat_id, f"{label} ({index})" if counts[label] > 1 else label)
            for index, (row, label) in enumerate(zip(recipients, labels), offset + 1)
        ]

    async def _load_names(self, ids: set[int]) -> None:
        try:
            response = await self.client.cmd(OpCode.CONTACT_GET, {"contactIds": sorted(ids)}, timeout=3)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            return
        except (ClientError, OSError, RuntimeError):
            return
        if not self.is_current:
            return
        contacts = response.get("contacts") or response.get("users")
        if isinstance(contacts, dict):
            contacts = list(contacts.values())
        if not isinstance(contacts, list):
            contacts = [response]
        for peer_id in ids:
            self.names[peer_id] = ""
        for record in contacts:
            if not isinstance(record, dict):
                continue
            peer_id = normalize_contact_id(record.get("id")) or normalize_contact_id(record.get("userId"))
            if peer_id in ids:
                names = record.get("names")
                if isinstance(names, list) and names and not isinstance(names[0], dict):
                    record = {**record, "names": []}
                self.names[peer_id] = _label_text(ContactResolver._extract_name_from_contact(record))
