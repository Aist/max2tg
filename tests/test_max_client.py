"""Tests for app/max_client.py — OpCode enum and _parse_message."""

import asyncio
import logging
import math
import struct
from types import SimpleNamespace

import aiohttp
import lz4.block
import msgpack
import pytest
from unittest.mock import AsyncMock, Mock, patch

from app.max_client import (
    APP_VERSION,
    ChatPickerSnapshot,
    MaxClient,
    MaxMessage,
    OpCode,
    _BROWSER_HEADERS,
    _USER_AGENT,
    decode_frame,
    encode_frame,
    safe_url,
)


class _FakeWebSocket:
    def __init__(self, messages):
        self.messages = messages
        self.index = 0
        self.closed = False
        self.sent = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.index >= len(self.messages):
            raise StopAsyncIteration
        message = self.messages[self.index]
        self.index += 1
        return message

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        return False

    async def send_bytes(self, frame):
        self.sent.append(frame)


class _FakeClientSession:
    def __init__(self, ws):
        self.ws = ws
        self.ws_connect_calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        return False

    def ws_connect(self, *args, **kwargs):
        self.ws_connect_calls += 1
        return self.ws


@pytest.mark.parametrize("reply_cmd", [1, 3])
async def test_chats_list_uses_server_cursor_and_does_not_claim_another_rpc(reply_cmd, caplog):
    client = _make_client()
    client._ws = _FakeWebSocket([])
    cursor = 2**60 + 7
    page = {"chats": [{"id": -123, "title": "private title"}], "marker": 0}
    other_rpc = asyncio.get_running_loop().create_future()

    async def respond(frame):
        request = decode_frame(frame)
        assert request == {"cmd": 0, "opcode": 53, "seq": 0, "payload": {"marker": cursor, "count": 10}}
        key = (request["seq"], OpCode.CHATS_LIST)
        assert key in client._pending
        # A response for another opcode does not match the chat-list request.
        await client._handle({"opcode": OpCode.CONTACT_GET, "seq": 0, "cmd": 1, "payload": {"other": True}})
        assert not client._pending[key].done()
        client._pending[0] = other_rpc
        await client._handle({"opcode": 53, "seq": 0, "cmd": reply_cmd, "payload": page})
        assert not other_rpc.done()
        await client._handle({"opcode": OpCode.CONTACT_GET, "seq": 0, "cmd": 1, "payload": {"contacts": []}})

    client._ws.send_bytes = respond
    with caplog.at_level(logging.DEBUG, logger="app.max_client"):
        assert await client.fetch_chats_page(cursor) == (page if reply_cmd == 1 else {})
    assert await other_rpc == {"contacts": []}
    assert not client._pending
    assert str(cursor) not in caplog.text and "private title" not in caplog.text


async def test_picker_snapshot_uses_login_metadata_and_is_cleared_on_disconnect():
    client = _make_client()
    chat = {"id": -42, "type": "CHAT", "status": "ACTIVE", "title": "Test", "lastMessage": {"text": "private"}}
    payload = {"profile": {"contact": {"id": 9}}, "chatMarker": 100, "chats": [chat]}
    login = SimpleNamespace(type=aiohttp.WSMsgType.BINARY, data=encode_frame(1, 1, OpCode.AUTH_SNAPSHOT, payload))
    login_processed = asyncio.Event()

    class LoginSocket(_FakeWebSocket):
        async def __anext__(self):
            if self.index == len(self.messages):
                await login_processed.wait()
            return await super().__anext__()

    ws = LoginSocket([login])

    @client.on_ready
    async def ready(snapshot):
        assert client.album_session is not None
        assert client.chat_picker_snapshot == ChatPickerSnapshot(
            9, ({"id": -42, "type": "CHAT", "status": "ACTIVE", "title": "Test"},), 100,
        )
        assert snapshot == payload
        login_processed.set()

    @client.on_disconnect
    async def disconnected():
        assert client.chat_picker_snapshot is None
        assert client.album_session is None
        raise asyncio.CancelledError

    with patch("app.max_client.aiohttp.ClientSession", return_value=_FakeClientSession(ws)):
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(client.run(), timeout=1)
    # Authentication alone does not load more chats or fetch history.
    assert [decode_frame(frame)["opcode"] for frame in ws.sent] == [OpCode.HANDSHAKE]


# ---------------------------------------------------------------------------
# Binary WebSocket frame codec
# ---------------------------------------------------------------------------

class TestBinaryFrameCodec:
    def test_round_trip_preserves_header_and_payload(self):
        frame = encode_frame(
            cmd=0,
            seq=42,
            opcode=OpCode.SEND_MESSAGE,
            payload={"chatId": 7, "message": {"text": "hello"}},
        )

        assert len(frame[:10]) == 10
        assert decode_frame(frame) == {
            "cmd": 0,
            "seq": 42,
            "opcode": OpCode.SEND_MESSAGE,
            "payload": {"chatId": 7, "message": {"text": "hello"}},
        }

    def test_large_payload_is_lz4_compressed(self):
        payload = {"text": "x" * 200}
        frame = encode_frame(cmd=1, seq=3, opcode=OpCode.DISPATCH, payload=payload)

        plain_body = msgpack.packb(payload, use_bin_type=True, strict_types=True)
        compressed_body = frame[10:]
        expected_cof = math.ceil(len(plain_body) / len(compressed_body))

        assert frame[6] == expected_cof
        assert lz4.block.decompress(
            compressed_body,
            uncompressed_size=len(compressed_body) * expected_cof,
        ) == plain_body
        assert decode_frame(frame)["payload"] == payload

    def test_msgpack_bigint_extension_round_trips_id(self):
        big_id = 2**60 + 99
        body = msgpack.packb(
            {"id": msgpack.ExtType(1, msgpack.packb(big_id, use_bin_type=True))},
            use_bin_type=True,
        )
        frame = struct.pack(">BBhhB", 10, 0, 1, OpCode.SEND_MESSAGE, 0) + len(body).to_bytes(3, "big") + body

        assert decode_frame(frame)["payload"] == {"id": big_id}

    def test_header_uses_signed_sequence_and_opcode_fields(self):
        frame = encode_frame(cmd=3, seq=-1, opcode=300, payload={"error": "x"})

        assert frame[:7] == struct.pack(">BBhhB", 10, 3, -1, 300, 0)
        assert decode_frame(frame)["seq"] == -1

    async def test_send_uses_a_binary_websocket_frame(self):
        client = _make_client()
        client._ws = Mock(closed=False)
        client._ws.send_bytes = AsyncMock()

        await client._send(OpCode.HEARTBEAT_PING, {"interactive": False})

        frame = client._ws.send_bytes.await_args.args[0]
        assert decode_frame(frame)["opcode"] == OpCode.HEARTBEAT_PING

    async def test_send_wraps_sequence_after_signed_int16_maximum(self):
        client = _make_client()
        client._ws = Mock(closed=False)
        client._ws.send_bytes = AsyncMock()
        client._seq = 32767

        await client._send(OpCode.HEARTBEAT_PING, {"interactive": False})
        await client._send(OpCode.HEARTBEAT_PING, {"interactive": False})

        first, second = [call.args[0] for call in client._ws.send_bytes.await_args_list]
        assert decode_frame(first)["seq"] == 32767
        assert decode_frame(second)["seq"] == -32768

    def test_header_only_heartbeat_has_empty_payload(self):
        frame = (
            struct.pack(">BBhhB", 10, 0, 7, OpCode.HEARTBEAT_PING, 0)
            + b"\x00\x00\x00"
        )

        assert decode_frame(frame)["payload"] == {}

    def test_header_only_frame_of_any_opcode_has_empty_payload(self):
        """An empty response must decode, not stall the caller until timeout."""
        frame = (
            struct.pack(">BBhhB", 10, 1, 7, OpCode.GET_MESSAGES, 0)
            + b"\x00\x00\x00"
        )

        assert decode_frame(frame)["payload"] == {}

    def test_msgpack_nil_has_empty_payload(self):
        body = msgpack.packb(None)
        frame = (
            struct.pack(">BBhhB", 10, 1, 7, OpCode.HEARTBEAT_PING, 0)
            + len(body).to_bytes(3, "big")
            + body
        )

        assert decode_frame(frame)["payload"] == {}

    @pytest.mark.asyncio
    async def test_server_heartbeat_ping_sends_ack(self):
        client = _make_client()
        client._ws = Mock(closed=False)
        client._ws.send_bytes = AsyncMock()

        await client._handle({
            "opcode": OpCode.HEARTBEAT_PING,
            "cmd": 0,
            "seq": 7,
            "payload": {},
        })

        sent = decode_frame(client._ws.send_bytes.await_args.args[0])
        assert sent["opcode"] == OpCode.HEARTBEAT_PING
        assert sent["payload"] == {"interactive": True}
        assert client._pending == {}

    @pytest.mark.asyncio
    async def test_run_skips_invalid_frame_without_reconnecting(self, caplog):
        client = _make_client()
        ws = _FakeWebSocket([
            SimpleNamespace(type=aiohttp.WSMsgType.BINARY, data=b"\x00"),
            SimpleNamespace(
                type=aiohttp.WSMsgType.BINARY,
                data=encode_frame(
                    cmd=1,
                    seq=7,
                    opcode=OpCode.HEARTBEAT_PING,
                    payload={},
                ),
            ),
            SimpleNamespace(type=aiohttp.WSMsgType.CLOSED, data=None),
        ])
        session = _FakeClientSession(ws)
        client._on_disconnect_cb = AsyncMock(side_effect=asyncio.CancelledError)

        with (
            patch("app.max_client.aiohttp.ClientSession", return_value=session),
            patch.object(client, "_handle", wraps=client._handle) as handle,
            caplog.at_level(logging.ERROR, logger="app.max_client"),
            pytest.raises(asyncio.CancelledError),
        ):
            await client.run()

        assert session.ws_connect_calls == 1
        assert handle.await_count == 1
        assert "Skipping short MAX frame" in caplog.text

    @pytest.mark.asyncio
    async def test_run_survives_unexpected_decoder_error(self):
        """A decoder failure outside the known exception types must not
        tear down the connection either."""
        client = _make_client()
        ws = _FakeWebSocket([
            SimpleNamespace(type=aiohttp.WSMsgType.BINARY, data=b"payload"),
            SimpleNamespace(
                type=aiohttp.WSMsgType.BINARY,
                data=encode_frame(
                    cmd=1,
                    seq=7,
                    opcode=OpCode.HEARTBEAT_PING,
                    payload={},
                ),
            ),
            SimpleNamespace(type=aiohttp.WSMsgType.CLOSED, data=None),
        ])
        session = _FakeClientSession(ws)
        client._on_disconnect_cb = AsyncMock(side_effect=asyncio.CancelledError)

        real_decode = decode_frame
        calls = 0

        def flaky_decode(frame):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise TypeError("decoder bug")
            return real_decode(frame)

        with (
            patch("app.max_client.aiohttp.ClientSession", return_value=session),
            patch("app.max_client.decode_frame", side_effect=flaky_decode),
            patch.object(client, "_handle", wraps=client._handle) as handle,
            pytest.raises(asyncio.CancelledError),
        ):
            await client.run()

        assert session.ws_connect_calls == 1
        assert handle.await_count == 1


class TestBinaryPayloadLogging:
    async def test_auth_snapshot_with_binary_field_reaches_ready_callback(self):
        client = _make_client()
        received = []

        @client.on_ready
        async def ready(snapshot):
            received.append(snapshot)

        payload = {"profile": {"contact": {"id": 9}}, "binary": b"\x00\xff"}
        await client._handle({"opcode": OpCode.AUTH_SNAPSHOT, "cmd": 1, "seq": 0, "payload": payload})
        await asyncio.sleep(0)

        assert received == [payload]


class TestHelloPayload:
    """Handshake packet must look like the web client's own hello."""

    def test_repeats_the_web_client_field_set(self):
        client = _make_client()
        hello = client._hello_payload()

        assert hello["deviceId"] == "dev"
        assert hello["clientSessionId"] == client._client_session_id
        assert hello["userAgent"] == {
            "deviceType": "WEB",
            "pushDeviceType": "WEBPUSH",
            "locale": "ru",
            "deviceLocale": "ru",
            "osVersion": "Linux",
            "deviceName": "Google Chrome 152.0",
            "headerUserAgent": _USER_AGENT,
            "isPwa": False,
            "appVersion": APP_VERSION,
            "screen": "1920x1080 1.0x",
            "timezone": "Europe/Moscow",
        }

    def test_user_agent_matches_http_headers(self):
        """hello and the HTTP headers must present the same browser."""
        client = _make_client()
        ua = client._hello_payload()["userAgent"]

        assert ua["headerUserAgent"] == _BROWSER_HEADERS["User-Agent"]
        assert '"152"' in _BROWSER_HEADERS["sec-ch-ua"]
        assert _BROWSER_HEADERS["sec-ch-ua-platform"] == '"Linux"'

    def test_client_session_id_captured_once_at_init(self):
        with patch("app.max_client.time.time", return_value=1_700_000_000.5):
            client = MaxClient(token="tok", device_id="dev")
        assert client._client_session_id == 1_700_000_000_500

    def test_hello_survives_a_wire_round_trip(self):
        client = _make_client()
        frame = encode_frame(cmd=0, seq=0, opcode=OpCode.HANDSHAKE, payload=client._hello_payload())
        assert decode_frame(frame)["payload"] == client._hello_payload()


class TestUnclaimedErrorResponse:
    """An error reply nobody waits for (hello, auth) must not vanish silently."""

    @pytest.mark.asyncio
    async def test_cmd3_without_pending_future_is_logged(self, caplog):
        client = _make_client()
        with caplog.at_level(logging.WARNING, logger="app.max_client"):
            await client._handle({
                "opcode": OpCode.AUTH_SNAPSHOT,
                "cmd": 3,
                "seq": 7,
                "payload": {"error": "auth.token.invalid"},
            })

        errors = [r for r in caplog.records
                  if r.levelno == logging.WARNING and "<<< ERROR" in r.message]
        assert errors, "unclaimed cmd=3 response must reach the log"
        assert "auth.token.invalid" in errors[0].message

    @pytest.mark.asyncio
    async def test_event_is_not_mistaken_for_error(self, caplog):
        client = _make_client()
        with caplog.at_level(logging.WARNING, logger="app.max_client"):
            await client._handle({
                "opcode": OpCode.DISPATCH,
                "cmd": 0,
                "seq": 0,
                "payload": {"chatId": 1, "message": {"id": 1}},
            })

        assert not [r for r in caplog.records if "<<< ERROR" in r.message]


def test_current_max_app_version():
    assert APP_VERSION == "26.11.9"


# ---------------------------------------------------------------------------
# OpCode enum
# ---------------------------------------------------------------------------

class TestOpCode:
    """Validate that all expected opcodes exist with their correct integer values."""

    def test_heartbeat_ping(self):
        assert OpCode.HEARTBEAT_PING == 1

    def test_handshake(self):
        assert OpCode.HANDSHAKE == 6

    def test_auth_snapshot(self):
        assert OpCode.AUTH_SNAPSHOT == 19

    def test_logout(self):
        assert OpCode.LOGOUT == 20

    def test_sticker_store(self):
        assert OpCode.STICKER_STORE == 27

    def test_asset_get(self):
        assert OpCode.ASSET_GET == 28

    def test_favorite_sticker(self):
        assert OpCode.FAVORITE_STICKER == 29

    def test_contact_get(self):
        assert OpCode.CONTACT_GET == 32

    def test_contact_presence(self):
        assert OpCode.CONTACT_PRESENCE == 35

    def test_chat_get(self):
        assert OpCode.CHAT_GET == 48

    def test_send_message(self):
        assert OpCode.SEND_MESSAGE == 64

    def test_edit_message(self):
        assert OpCode.EDIT_MESSAGE == 67

    def test_dispatch(self):
        assert OpCode.DISPATCH == 128

    def test_all_values_are_ints(self):
        for member in OpCode:
            assert isinstance(member.value, int), f"{member.name} is not an int"

    def test_no_duplicate_values(self):
        values = [m.value for m in OpCode]
        assert len(values) == len(set(values)), "Duplicate opcode values found"

    def test_can_be_used_as_int(self):
        # IntEnum should compare equal to a plain int
        assert OpCode.HANDSHAKE == 6
        assert 6 == OpCode.HANDSHAKE


# ---------------------------------------------------------------------------
# MaxMessage dataclass defaults
# ---------------------------------------------------------------------------

class TestMaxMessageDefaults:
    def test_default_text_is_empty_string(self):
        msg = MaxMessage()
        assert msg.text == ""

    def test_default_is_self_is_false(self):
        msg = MaxMessage()
        assert msg.is_self is False

    def test_default_attaches_is_empty_list(self):
        msg = MaxMessage()
        assert msg.attaches == []

    def test_default_link_is_empty_dict(self):
        msg = MaxMessage()
        assert msg.link == {}

    def test_default_raw_is_empty_dict(self):
        msg = MaxMessage()
        assert msg.raw == {}

    def test_attaches_are_independent_instances(self):
        # mutable default via field(default_factory=...) must not be shared
        m1 = MaxMessage()
        m2 = MaxMessage()
        m1.attaches.append("x")
        assert m2.attaches == []


# ---------------------------------------------------------------------------
# MaxClient._parse_message
# ---------------------------------------------------------------------------

def _make_client() -> MaxClient:
    return MaxClient(token="tok", device_id="dev")


class TestParseMessage:
    """Tests for _parse_message — the only complex pure-ish method."""

    def test_returns_none_when_no_message_key(self):
        client = _make_client()
        assert client._parse_message({}) is None

    def test_returns_none_when_message_is_not_dict(self):
        client = _make_client()
        assert client._parse_message({"message": "oops"}) is None
        assert client._parse_message({"message": 42}) is None
        assert client._parse_message({"message": None}) is None

    def test_basic_text_message(self):
        client = _make_client()
        payload = {
            "chatId": 100,
            "message": {
                "sender": 7,
                "text": "Hello",
                "time": 1700000000000,
                "id": "abc123",
            },
        }
        msg = client._parse_message(payload)
        assert msg is not None
        assert msg.chat_id == 100
        assert msg.sender_id == 7
        assert msg.text == "Hello"
        assert msg.timestamp == 1700000000000
        assert msg.message_id == "abc123"

    def test_message_id_is_always_string(self):
        client = _make_client()
        payload = {"chatId": 1, "message": {"id": 99999}}
        msg = client._parse_message(payload)
        assert isinstance(msg.message_id, str)
        assert msg.message_id == "99999"

    def test_missing_text_defaults_to_empty_string(self):
        client = _make_client()
        payload = {"chatId": 1, "message": {"sender": 1}}
        msg = client._parse_message(payload)
        assert msg.text == ""

    def test_attaches_populated(self):
        client = _make_client()
        attaches = [{"_type": "PHOTO", "url": "http://example.com/img.jpg"}]
        payload = {"chatId": 1, "message": {"attaches": attaches}}
        msg = client._parse_message(payload)
        assert msg.attaches == attaches

    def test_attaches_none_becomes_empty_list(self):
        client = _make_client()
        payload = {"chatId": 1, "message": {"attaches": None}}
        msg = client._parse_message(payload)
        assert msg.attaches == []

    def test_link_populated(self):
        client = _make_client()
        link = {"type": "FORWARD", "message": {"text": "original"}}
        payload = {"chatId": 1, "message": {"link": link}}
        msg = client._parse_message(payload)
        assert msg.link == link

    def test_link_none_becomes_empty_dict(self):
        client = _make_client()
        payload = {"chatId": 1, "message": {"link": None}}
        msg = client._parse_message(payload)
        assert msg.link == {}

    def test_raw_is_full_payload(self):
        client = _make_client()
        payload = {"chatId": 1, "message": {"text": "hi"}, "extra": "data"}
        msg = client._parse_message(payload)
        assert msg.raw is payload

    def test_is_self_false_when_my_id_not_set(self):
        client = _make_client()
        payload = {"chatId": 1, "message": {"sender": 42}}
        msg = client._parse_message(payload)
        assert msg.is_self is False

    def test_is_self_false_when_sender_differs(self):
        client = _make_client()
        client._my_id = 1
        payload = {"chatId": 1, "message": {"sender": 99}}
        msg = client._parse_message(payload)
        assert msg.is_self is False

    def test_is_self_true_when_sender_matches_my_id(self):
        client = _make_client()
        client._my_id = 42
        payload = {"chatId": 1, "message": {"sender": 42}}
        msg = client._parse_message(payload)
        assert msg.is_self is True

    def test_chat_id_none_when_absent(self):
        client = _make_client()
        payload = {"message": {"text": "no chat id"}}
        msg = client._parse_message(payload)
        assert msg.chat_id is None

    def test_empty_message_dict_returns_none(self):
        # Empty dict is falsy in Python, so _parse_message treats it as absent
        client = _make_client()
        payload = {"chatId": 5, "message": {}}
        msg = client._parse_message(payload)
        assert msg is None


class TestRPCTransport:
    @pytest.mark.parametrize("opcode, payload, response", [
        (OpCode.CONTACT_GET, {"contactIds": [42]}, {"contacts": [{"id": 42}]}),
        (OpCode.FILE_UPLOAD, {"count": 1}, {"info": [{"fileId": 42}]}),
        (OpCode.GET_FILE_URL, {"fileId": 42}, {"url": "https://example.invalid/file"}),
        (OpCode.GET_VIDEO_URL, {"videoId": 42}, {"url": "https://example.invalid/video"}),
    ])
    async def test_immediate_reply_is_resolved_before_write_returns(self, opcode, payload, response):
        client = _make_client()

        async def send_bytes(frame):
            request = decode_frame(frame)
            assert request["opcode"] == opcode
            assert request["payload"] == payload
            seq = request["seq"]
            assert seq in client._pending
            await client._handle({"cmd": 1, "seq": seq, "opcode": opcode, "payload": response})
            assert seq not in client._pending

        client._ws = Mock(closed=False, send_bytes=AsyncMock(side_effect=send_bytes))
        if opcode == OpCode.CONTACT_GET:
            result = await client.fetch_contacts([None, "42"])
        else:
            result = await client.cmd(opcode, payload, timeout=0.1)

        assert result == response
        client._ws.send_bytes.assert_awaited_once()
        assert client._pending == {}

    async def test_write_exception_removes_only_its_own_pending_request(self):
        client = _make_client()
        other = asyncio.get_running_loop().create_future()
        client._pending[5] = other

        async def fail_write(frame):
            assert decode_frame(frame)["seq"] in client._pending
            raise ConnectionResetError("fixture write failure")

        client._ws = Mock(closed=False, send_bytes=AsyncMock(side_effect=fail_write))
        try:
            with pytest.raises(ConnectionResetError, match="fixture write failure"):
                await client.cmd(OpCode.CONTACT_GET, {"contactIds": [42]})
            assert client._pending == {5: other}
            assert not other.done()
        finally:
            other.cancel()

    @pytest.mark.parametrize("during_write", [True, False], ids=["during-write", "awaiting-reply"])
    async def test_cancelling_photo_upload_removes_pending(self, during_write):
        client = _make_client()
        started = asyncio.Event()

        async def send_bytes(frame):
            assert decode_frame(frame)["opcode"] == OpCode.PHOTO_UPLOAD
            started.set()
            if during_write:
                await asyncio.Future()

        client._ws = Mock(closed=False, send_bytes=AsyncMock(side_effect=send_bytes))
        client._album_session = (client._ws,)
        client._session = Mock()
        task = asyncio.create_task(client.upload_photo(b"fixture"))
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            assert list(client._pending) == [0]
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert client._pending == {}
        client._session.post.assert_not_called()

    async def test_handshake_and_login_leave_no_pending_request(self):
        client = _make_client()
        client._ws = Mock(closed=False, send_bytes=AsyncMock())

        await client._handle({"cmd": 1, "seq": -1, "opcode": OpCode.HANDSHAKE, "payload": {}})

        login = decode_frame(client._ws.send_bytes.await_args.args[0])
        assert login["opcode"] == OpCode.AUTH_SNAPSHOT
        assert login["payload"]["token"] == client.token
        assert client._pending == {}

        await client._handle({"cmd": 1, "seq": login["seq"], "opcode": OpCode.AUTH_SNAPSHOT,
                              "payload": {"profile": {"contact": {"id": 42}}}})
        assert client._my_id == 42
        assert client.album_session is not None
        assert client._pending == {}

    @pytest.mark.parametrize("outcome", ["success", "timeout", "cancel"])
    async def test_photo_log_redaction_survives_completion_until_sequence_reuse(self, caplog, outcome):
        client = _make_client()
        client._seq = photo_seq = -32768
        sent = asyncio.Event()

        async def send_photo(frame):
            request = decode_frame(frame)
            sent.set()
            if outcome == "success":
                await client._handle({**request, "cmd": 1, "payload": {"message": {"id": 42}}})

        client._ws = Mock(closed=False, send_bytes=AsyncMock(side_effect=send_photo))
        payload = {"message": {"attaches": [{"_type": "PHOTO", "photoToken": "fixture-token"}]}}
        if outcome == "cancel":
            task = asyncio.create_task(client.cmd(OpCode.SEND_MESSAGE, payload))
            try:
                await asyncio.wait_for(sent.wait(), timeout=1)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        else:
            response = await client.cmd(OpCode.SEND_MESSAGE, payload, timeout=0)
            assert response == ({"message": {"id": 42}} if outcome == "success" else {})

        assert client._pending == {}
        assert photo_seq in client._photo_send_seqs
        await client._handle({"cmd": 3, "seq": photo_seq, "opcode": OpCode.SEND_MESSAGE,
                              "payload": {"message": "https://example.invalid/?sig=fixture-secret"}})
        assert "ERROR photo album" in caplog.text
        assert "fixture-secret" not in caplog.text

        async def reject_plain_message(frame):
            request = decode_frame(frame)
            if request["opcode"] == OpCode.SEND_MESSAGE:
                await client._handle({**request, "cmd": 3, "payload": {"message": "fixture ordinary error"}})

        client._ws.send_bytes.side_effect = reject_plain_message
        client._seq = 32767
        await client._send(OpCode.HEARTBEAT_PING, {"interactive": False})
        assert photo_seq in client._photo_send_seqs
        assert await client.send_message(42, "plain reply") == {}
        assert decode_frame(client._ws.send_bytes.await_args.args[0])["seq"] == photo_seq
        assert photo_seq not in client._photo_send_seqs
        assert "fixture ordinary error" in caplog.text
        assert client._pending == {}


# ---------------------------------------------------------------------------
# MaxClient constructor / basic state
# ---------------------------------------------------------------------------

class TestMaxClientInit:
    def test_token_stored(self):
        c = MaxClient(token="my_token", device_id="dev1")
        assert c.token == "my_token"

    def test_device_id_stored(self):
        c = MaxClient(token="tok", device_id="mydev")
        assert c.device_id == "mydev"

    def test_debug_default_false(self):
        c = MaxClient(token="tok", device_id="dev")
        assert c.debug is False

    def test_debug_explicit_true(self):
        c = MaxClient(token="tok", device_id="dev", debug=True)
        assert c.debug is True

    def test_initial_seq_is_zero(self):
        c = MaxClient(token="tok", device_id="dev")
        assert c._seq == 0

    def test_initial_my_id_is_none(self):
        c = MaxClient(token="tok", device_id="dev")
        assert c._my_id is None

    def test_ws_url_constant(self):
        assert MaxClient.WS_URL == "wss://api.oneme.ru/websocket"

    def test_heartbeat_sec_constant(self):
        assert MaxClient.HEARTBEAT_SEC == 30

    def test_reconnect_sec_constant(self):
        assert MaxClient.RECONNECT_SEC == 5

    def test_on_disconnect_cb_initial_none(self):
        c = MaxClient(token="tok", device_id="dev")
        assert c._on_disconnect_cb is None

    def test_on_disconnect_decorator_registers_callback(self):
        c = MaxClient(token="tok", device_id="dev")

        @c.on_disconnect
        async def my_handler():
            pass

        assert c._on_disconnect_cb is my_handler

    def test_on_disconnect_returns_function(self):
        c = MaxClient(token="tok", device_id="dev")

        async def my_handler():
            pass

        result = c.on_disconnect(my_handler)
        assert result is my_handler


    def test_chat_ids_are_not_shared_between_instances(self):
        c1 = MaxClient(token="tok", device_id="dev", chat_ids="1,2")
        c2 = MaxClient(token="tok", device_id="dev")
        assert c1.chat_ids == [1, 2]
        assert c2.chat_ids == []

    def test_proxy_url_default_none(self):
        c = MaxClient(token="tok", device_id="dev")
        assert c.proxy_url is None

    def test_proxy_url_stored(self):
        c = MaxClient(token="tok", device_id="dev", proxy_url="socks5://127.0.0.1:1080")
        assert c.proxy_url == "socks5://127.0.0.1:1080"

    def test_exclude_chat_ids_default_empty(self):
        c = MaxClient(token="tok", device_id="dev")
        assert c.exclude_chat_ids == []

    def test_exclude_chat_ids_parsed(self):
        c = MaxClient(token="tok", device_id="dev", exclude_chat_ids="-789,-012")
        assert c.exclude_chat_ids == [-789, -12]

    def test_exclude_chat_ids_are_not_shared_between_instances(self):
        c1 = MaxClient(token="tok", device_id="dev", exclude_chat_ids="1,2")
        c2 = MaxClient(token="tok", device_id="dev")
        assert c1.exclude_chat_ids == [1, 2]
        assert c2.exclude_chat_ids == []


# ---------------------------------------------------------------------------
# MaxClient.process_message — chat_ids / exclude_chat_ids filtering
# ---------------------------------------------------------------------------

def _payload(chat_id, message_id="1"):
    return {"chatId": chat_id, "message": {"id": message_id, "text": "hi"}}


class TestProcessMessageFiltering:
    async def _received(self, client: MaxClient, *payloads) -> list:
        received = []

        @client.on_message
        async def handler(msg):
            received.append(msg)

        for payload in payloads:
            client.process_message(payload)
        await asyncio.sleep(0)
        return received

    @pytest.mark.asyncio
    async def test_excluded_chat_is_skipped(self):
        client = MaxClient(token="tok", device_id="dev", exclude_chat_ids="42")
        received = await self._received(client, _payload(42))
        assert received == []

    @pytest.mark.asyncio
    async def test_non_excluded_chat_is_delivered(self):
        client = MaxClient(token="tok", device_id="dev", exclude_chat_ids="42")
        received = await self._received(client, _payload(99))
        assert [m.chat_id for m in received] == [99]

    @pytest.mark.asyncio
    async def test_exclude_wins_over_chat_ids_allowlist(self):
        client = MaxClient(token="tok", device_id="dev", chat_ids="42,99", exclude_chat_ids="42")
        received = await self._received(client, _payload(42), _payload(99))
        assert [m.chat_id for m in received] == [99]

    @pytest.mark.asyncio
    async def test_no_exclude_list_forwards_everything(self):
        client = MaxClient(token="tok", device_id="dev")
        received = await self._received(client, _payload(1), _payload(2))
        assert [m.chat_id for m in received] == [1, 2]


class TestMakeConnector:
    """Tests for MaxClient._make_connector."""

    def test_returns_none_without_proxy(self):
        c = MaxClient(token="tok", device_id="dev")
        assert c._make_connector() is None

    def test_builds_proxy_connector_from_url(self):
        c = MaxClient(token="tok", device_id="dev", proxy_url="socks5://user:pass@127.0.0.1:1080")

        with patch("app.max_client.ProxyConnector") as proxy_connector_cls:
            connector = c._make_connector()

        proxy_connector_cls.from_url.assert_called_once_with("socks5://user:pass@127.0.0.1:1080")
        assert connector is proxy_connector_cls.from_url.return_value


class TestMaskSensitive:
    def test_masks_token_field_in_json(self):
        text = '{"token":"secret-value","x":1}'
        masked = MaxClient._mask_sensitive(text)
        assert 'secret-value' not in masked
        assert '***' in masked

    def test_masks_max_token_env_like_string(self):
        text = 'MAX_TOKEN=my-secret-token DEBUG=true'
        masked = MaxClient._mask_sensitive(text)
        assert 'my-secret-token' not in masked
        assert 'MAX_TOKEN=***' in masked


# ---------------------------------------------------------------------------
# MaxClient.upload_file / send_message with attaches
# ---------------------------------------------------------------------------

_UPLOAD_INFO = {
    "info": [{
        "url": "https://file-ms.oneme.ru/upload/abc",
        "fileId": "file-uuid",
        "token": "tok-123",
        "name": "photo.jpg",
    }]
}


def _upload_client(cmd_response, post_ok=True):
    client = MaxClient(token="tok", device_id="dev")
    # These tests cover the upload slot and attach shape, not the wait for
    # NOTIF_ATTACH — no notification arrives, so keep that wait out of the way.
    client.ATTACH_READY_TIMEOUT_SEC = 0.01
    client.cmd = AsyncMock(return_value=cmd_response)
    client._post_file = AsyncMock(return_value=post_ok)
    return client


class TestUploadFile:
    @pytest.mark.asyncio
    async def test_returns_attach_on_success(self):
        client = _upload_client(_UPLOAD_INFO)

        attach = await client.upload_file(b"12345", "photo.jpg")

        assert attach == {
            "_type": "FILE",
            "fileId": "file-uuid",
            "token": "tok-123",
            "name": "photo.jpg",
            "size": 5,
        }

    @pytest.mark.asyncio
    async def test_requests_upload_slot_with_name_size_ext(self):
        client = _upload_client(_UPLOAD_INFO)

        await client.upload_file(b"12345", "report.PDF")

        payload = client.cmd.await_args.args[1]
        assert payload["name"] == "report.PDF"
        assert payload["size"] == 5
        assert payload["ext"] == "pdf"  # lowercased, no dot
        assert payload["count"] == 1

    @pytest.mark.asyncio
    async def test_uses_file_upload_opcode(self):
        client = _upload_client(_UPLOAD_INFO)

        await client.upload_file(b"x", "a.txt")

        assert client.cmd.await_args.args[0] == OpCode.FILE_UPLOAD

    @pytest.mark.asyncio
    async def test_filename_without_extension_sends_empty_ext(self):
        client = _upload_client(_UPLOAD_INFO)

        await client.upload_file(b"x", "README")

        assert client.cmd.await_args.args[1]["ext"] == ""

    @pytest.mark.asyncio
    async def test_returns_none_on_empty_response(self):
        client = _upload_client({})
        assert await client.upload_file(b"x", "a.txt") is None

    @pytest.mark.asyncio
    async def test_returns_none_when_info_missing_fields(self):
        client = _upload_client({"info": [{"url": "https://u", "fileId": "f"}]})  # no token
        assert await client.upload_file(b"x", "a.txt") is None

    @pytest.mark.asyncio
    async def test_returns_none_when_http_post_fails(self):
        client = _upload_client(_UPLOAD_INFO, post_ok=False)
        assert await client.upload_file(b"x", "a.txt") is None

    @pytest.mark.asyncio
    async def test_does_not_post_when_no_upload_slot(self):
        client = _upload_client({})

        await client.upload_file(b"x", "a.txt")

        client._post_file.assert_not_called()


class TestSendMessageAttaches:
    @pytest.mark.asyncio
    async def test_attaches_included_when_given(self):
        client = MaxClient(token="tok", device_id="dev")
        client.cmd = AsyncMock(return_value={"ok": True})
        attach = {"_type": "FILE", "fileId": "f", "token": "t", "name": "a.txt", "size": 1}

        await client.send_message(42, "hi", attaches=[attach])

        message = client.cmd.await_args.args[1]["message"]
        assert message["attaches"] == [attach]

    @pytest.mark.asyncio
    async def test_attaches_key_absent_for_plain_text(self):
        client = MaxClient(token="tok", device_id="dev")
        client.cmd = AsyncMock(return_value={"ok": True})

        await client.send_message(42, "hi")

        assert "attaches" not in client.cmd.await_args.args[1]["message"]


# ---------------------------------------------------------------------------
# NOTIF_ATTACH — upload waits until the server reports the file processed
# ---------------------------------------------------------------------------

async def _wait_registered(client, timeout: float = 1.0) -> None:
    """Block until upload_file has registered its NOTIF_ATTACH waiter."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not client._attach_waiters:
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("upload_file never registered an attach waiter")
        await asyncio.sleep(0.001)


async def _notify(client, file_id) -> None:
    await client._handle({"opcode": OpCode.NOTIF_ATTACH, "cmd": 0,
                          "payload": {"fileId": file_id}})


class TestAttachReadyWait:
    def _client(self, file_id=5187728943):
        """Client whose upload slot returns the given fileId and whose POST succeeds."""
        client = MaxClient(token="tok", device_id="dev")
        client.ATTACH_READY_TIMEOUT_SEC = 0.2  # keep the suite fast
        client.cmd = AsyncMock(return_value={
            "info": [{"url": "https://u", "fileId": file_id, "token": "t", "name": "photo.jpg"}]
        })
        client._post_file = AsyncMock(return_value=True)
        return client

    @pytest.mark.asyncio
    async def test_upload_waits_for_notif_attach(self):
        client = self._client()
        task = asyncio.create_task(client.upload_file(b"x", "photo.jpg"))
        await _wait_registered(client)

        assert not task.done(), "upload_file must wait for NOTIF_ATTACH"

        await _notify(client, 5187728943)
        attach = await asyncio.wait_for(task, timeout=1)
        assert attach["fileId"] == 5187728943

    @pytest.mark.asyncio
    async def test_notification_for_other_file_does_not_release(self):
        client = self._client()
        task = asyncio.create_task(client.upload_file(b"x", "photo.jpg"))
        await _wait_registered(client)

        await _notify(client, 999)
        assert not task.done(), "a different fileId must not release this upload"

        await _notify(client, 5187728943)
        await asyncio.wait_for(task, timeout=1)

    @pytest.mark.asyncio
    async def test_string_and_int_file_ids_match(self):
        """The upload slot and the notification may disagree on int vs str."""
        client = self._client(file_id="5187728943")
        task = asyncio.create_task(client.upload_file(b"x", "photo.jpg"))
        await _wait_registered(client)

        await _notify(client, 5187728943)
        assert await asyncio.wait_for(task, timeout=1) is not None

    @pytest.mark.asyncio
    async def test_attaches_anyway_after_timeout(self):
        """A missed notification must not silently lose the file."""
        client = self._client()
        client.ATTACH_READY_TIMEOUT_SEC = 0.01

        assert await client.upload_file(b"x", "photo.jpg") is not None

    @pytest.mark.asyncio
    async def test_waiter_cleaned_up_after_upload(self):
        client = self._client()
        task = asyncio.create_task(client.upload_file(b"x", "photo.jpg"))
        await _wait_registered(client)
        await _notify(client, 5187728943)
        await asyncio.wait_for(task, timeout=1)

        assert client._attach_waiters == {}

    @pytest.mark.asyncio
    async def test_no_waiter_left_when_post_fails(self):
        client = self._client()
        client._post_file = AsyncMock(return_value=False)

        assert await client.upload_file(b"x", "photo.jpg") is None
        assert client._attach_waiters == {}

    @pytest.mark.asyncio
    async def test_cancelled_wait_gives_up_instead_of_attaching(self):
        """A dropped connection cancels waiters; the file must not be attached blindly."""
        client = self._client()
        client.ATTACH_READY_TIMEOUT_SEC = 30  # must lose to the cancellation, not the timeout
        task = asyncio.create_task(client.upload_file(b"x", "photo.jpg"))
        await _wait_registered(client)

        for fut in client._attach_waiters.values():
            fut.cancel()

        assert await asyncio.wait_for(task, timeout=1) is None

    @pytest.mark.asyncio
    async def test_notification_without_waiter_is_harmless(self):
        client = MaxClient(token="tok", device_id="dev")
        await _notify(client, 123)


# ---------------------------------------------------------------------------
# safe_url — signed URLs must not reach the logs
# ---------------------------------------------------------------------------

class TestSafeUrl:
    def test_drops_query_string(self):
        url = "https://file-ms.oneme.ru/download/abc?token=SIGNED_SECRET&exp=123"
        assert safe_url(url) == "https://file-ms.oneme.ru/download/abc?…"

    def test_signed_token_is_gone(self):
        assert "SIGNED_SECRET" not in safe_url(
            "https://cdn.oneme.ru/f/1?sig=SIGNED_SECRET"
        )

    def test_keeps_url_without_query_intact(self):
        url = "https://cdn.oneme.ru/video/720.mp4"
        assert safe_url(url) == url

    def test_keeps_host_and_path_for_diagnostics(self):
        shown = safe_url("https://cdn.oneme.ru/video/720.mp4?sig=x")
        assert "cdn.oneme.ru" in shown
        assert "/video/720.mp4" in shown

    def test_none_and_empty(self):
        assert safe_url(None) == "None"
        assert safe_url("") == ""

    def test_non_url_string(self):
        assert safe_url("not a url") == "<non-url>"

    def test_does_not_sanitize_a_secret_in_the_path(self):
        """Documented limitation: only the query is stripped, never the path.

        A Telegram file URL carries the bot token in its path, so safe_url is no
        protection there — such URLs must not be logged at all. Asserting the
        current behaviour here keeps that limitation visible instead of implied.
        """
        shown = safe_url("https://api.telegram.org/file/bot123:SECRET/photos/f.jpg")
        assert "SECRET" in shown


@pytest.mark.parametrize("query, photos, token", [
    ("photos=9007199254740993", {"9007199254740993": {"token": "matched"}}, "matched"),
    ("photoIds=42", {"1": {"token": "other"}, "42": {"token": "matched"}}, "matched"),
    ("photoIds=42", {"43": {"token": "wrong-photo"}}, None),
    ("photos=41&photoIds=42", {"42": {"token": "matched"}}, None),
    ("", {"41": {"token": "first"}, "42": {"token": "second"}}, None),
    ("", {"42": {"token": "only"}}, "only"),
])
async def test_upload_photo_matches_the_slot_photo_id(query, photos, token):
    client = _make_client()
    client._ws = Mock(closed=False)
    client._album_session = (client._ws,)
    client.cmd = AsyncMock(return_value={"url": f"https://example.invalid/upload?{query}"})
    response = AsyncMock(status=200, history=())
    response.json.return_value = {"photos": photos}
    client._session = Mock(closed=False)
    client._session.post.return_value = AsyncMock()
    client._session.post.return_value.__aenter__.return_value = response

    attachment = await client.upload_photo(b"fixture")

    assert attachment == ({"_type": "PHOTO", "photoToken": token} if token is not None else None)


async def test_album_session_is_replaced_on_authorization_and_closed_socket():
    client = _make_client()
    client._ws = Mock(closed=False)
    auth = {"cmd": 1, "opcode": OpCode.AUTH_SNAPSHOT, "payload": {"profile": {"contact": {"id": 1}}}}
    assert client.album_session is None
    await client._handle(auth)
    first_session = client.album_session
    assert first_session is not None

    await client._handle(auth)
    assert client.album_session is not None and client.album_session is not first_session
    client._ws.closed = True
    assert client.album_session is None

    client._ws = Mock(closed=False)
    assert client.album_session is None


async def test_photo_album_logs_neither_signed_urls_nor_tokens(caplog):
    client = _make_client()
    signed_url = "https://upload.example.invalid/private-path?signature=private-signature"

    async def reject(frame):
        request = decode_frame(frame)
        await client._handle({**request, "cmd": 3, "payload": {"message": signed_url, "token": "private-token"}})

    client._ws = Mock(closed=False, send_bytes=AsyncMock(side_effect=reject))
    client._album_session = (client._ws,)
    with caplog.at_level("DEBUG", logger="app.max_client"):
        assert await client.upload_photo(b"fixture") is None
        assert not await client.send_message(42, "", attaches=[{"_type": "PHOTO", "photoToken": "private-photo-token"}])

    client.cmd = AsyncMock(return_value={"url": signed_url})
    client._session = Mock(closed=False)
    client._session.post.return_value = AsyncMock()
    client._session.post.return_value.__aenter__.side_effect = OSError(signed_url)

    assert await client.upload_photo(b"fixture") is None
    assert "stage=request host=upload.example.invalid" in caplog.text
    assert "detail=OSError" in caplog.text
    assert "private-" not in caplog.text
