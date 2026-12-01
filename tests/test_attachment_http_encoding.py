import gzip

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from app.max_client import MaxClient


@pytest.mark.parametrize("operation", ("download", "download_no_origin", "upload"))
async def test_attachment_http_advertises_supported_encodings(monkeypatch, operation):
    # Exercise an installation without optional Brotli or Zstandard support.
    monkeypatch.setitem(aiohttp.ClientRequest.DEFAULT_HEADERS, "Accept-Encoding", "gzip, deflate")
    payload = b"upstream attachment fixture"
    # Brotli-compressed payload, stored so the test needs no Brotli dependency.
    brotli_payload = bytes.fromhex("1b1a0000c46d6c5df76d18348230834a177c42dbcd5a8c860ab2de2702")
    advertised = []

    async def negotiate(request):
        encodings = {value.strip() for value in request.headers.get("Accept-Encoding", "").split(",")}
        advertised.append(encodings)
        if "br" in encodings:
            return web.Response(body=brotli_payload, headers={"Content-Encoding": "br"})
        if "gzip" in encodings:
            return web.Response(body=gzip.compress(payload), headers={"Content-Encoding": "gzip"})
        return web.Response(status=406)

    app = web.Application()
    app.router.add_get("/attachment", negotiate)
    app.router.add_post("/attachment", negotiate)
    client = MaxClient(token="fixture", device_id="fixture")
    async with TestServer(app) as server:
        url = str(server.make_url("/attachment"))
        if operation == "upload":
            result = await client._post_file(url, payload, "fixture.txt")
            assert result is True, advertised
        else:
            result = await client.download_file(url, omit_origin=operation == "download_no_origin")
            assert result == payload, advertised

    assert advertised == [{"gzip", "deflate"}]
