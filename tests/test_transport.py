"""WebSocket upgrade check of the connection test, against a tiny HTTP server."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import logging
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.core import HomeAssistant

from custom_components.wattis_bridge import transport
from custom_components.wattis_bridge.transport import (
    async_probe_websocket,
    async_test_connection,
    classify_upgrade_status,
)

PKG = "custom_components.wattis_bridge.transport"
CF = {"CF-Access-Client-Id": "id.access", "CF-Access-Client-Secret": "s3cret"}

RESPONSES = {
    101: (
        b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
        b"Connection: Upgrade\r\nSec-WebSocket-Protocol: mqtt\r\n\r\n"
    ),
    502: (
        b"HTTP/1.1 502 Bad Gateway\r\nServer: cloudflare\r\n"
        b"CF-RAY: 8f00-FRA\r\nContent-Length: 0\r\n\r\n"
    ),
    403: b"HTTP/1.1 403 Forbidden\r\nServer: cloudflare\r\nContent-Length: 0\r\n\r\n",
    302: (
        b"HTTP/1.1 302 Found\r\nLocation: https://team.cloudflareaccess.com/login\r\n"
        b"Content-Length: 0\r\n\r\n"
    ),
    400: b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n",
}


@pytest.fixture(autouse=True)
def _allow_local_sockets(socket_enabled):
    """The fake server runs on 127.0.0.1; HA's test plugin blocks sockets by default."""
    yield


class FakeServer:
    """Answers each request with a fixed byte string and records the request."""

    def __init__(self, answer: bytes) -> None:
        self.answer = answer
        self.requests: list[bytes] = []
        self.port = 0
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            self.requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(self.answer)
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()


@pytest.fixture
async def server() -> AsyncIterator[Callable[[bytes], asyncio.Future]]:
    servers: list[FakeServer] = []

    async def _make(answer: bytes) -> FakeServer:
        srv = FakeServer(answer)
        await srv.start()
        servers.append(srv)
        return srv

    yield _make
    for srv in servers:
        await srv.stop()


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (101, None),
        (502, "bad_gateway"),
        (503, "bad_gateway"),
        (504, "bad_gateway"),
        (401, "access_denied"),
        (403, "access_denied"),
        (302, "access_denied"),
        (307, "access_denied"),
        (200, "handshake_failed"),
        (400, "handshake_failed"),
        (404, "handshake_failed"),
        (500, "handshake_failed"),
    ],
)
def test_classify_upgrade_status(status: int, expected: str | None) -> None:
    assert classify_upgrade_status(status) == expected


@pytest.mark.parametrize(
    ("status", "expected"),
    [(101, None), (502, "bad_gateway"), (403, "access_denied"),
     (302, "access_denied"), (400, "handshake_failed")],
)
async def test_probe_reads_status(server, status: int, expected: str | None) -> None:
    srv = await server(RESPONSES[status])
    error, detail = await async_probe_websocket(
        "127.0.0.1", srv.port, False, "/mqtt", CF
    )
    assert error == expected
    assert str(status) in detail


async def test_probe_sends_upgrade_and_cloudflare_headers(server) -> None:
    srv = await server(RESPONSES[101])
    await async_probe_websocket("127.0.0.1", srv.port, False, "mqtt", CF)
    request = srv.requests[0].decode()
    assert request.startswith("GET /mqtt HTTP/1.1\r\n")
    assert f"Host: 127.0.0.1:{srv.port}\r\n" in request
    assert "Upgrade: websocket\r\n" in request
    assert "Sec-WebSocket-Version: 13\r\n" in request
    assert "Sec-WebSocket-Protocol: mqtt\r\n" in request
    assert "CF-Access-Client-Id: id.access\r\n" in request
    assert "CF-Access-Client-Secret: s3cret\r\n" in request


async def test_probe_detail_lists_useful_headers(server) -> None:
    srv = await server(RESPONSES[302])
    _error, detail = await async_probe_websocket("127.0.0.1", srv.port, False)
    assert "302 Found" in detail
    assert "Location=https://team.cloudflareaccess.com/login" in detail


async def test_probe_garbage_is_handshake_failed(server) -> None:
    srv = await server(b"SSH-2.0-OpenSSH_9.6\r\n\r\n")
    error, _detail = await async_probe_websocket("127.0.0.1", srv.port, False)
    assert error == "handshake_failed"


async def test_probe_closed_without_answer_is_cannot_connect(server) -> None:
    srv = await server(b"")
    error, _detail = await async_probe_websocket("127.0.0.1", srv.port, False)
    assert error == "cannot_connect"


async def test_probe_refused_is_cannot_connect(server) -> None:
    srv = await server(b"")
    port = srv.port
    await srv.stop()
    error, detail = await async_probe_websocket("127.0.0.1", port, False)
    assert error == "cannot_connect"
    assert "connection failed" in detail


async def test_probe_timeout_is_cannot_connect() -> None:
    async def _silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        await asyncio.sleep(5)
        writer.close()

    srv = await asyncio.start_server(_silent, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    try:
        error, detail = await async_probe_websocket(
            "127.0.0.1", port, False, timeout=0.3
        )
    finally:
        srv.close()
    assert error == "cannot_connect"
    assert "timeout after 0.3s during waiting for HTTP response" in detail
    assert "connected to 127.0.0.1" in detail


@pytest.mark.parametrize(
    ("status", "expected"),
    [(502, "bad_gateway"), (403, "access_denied"), (400, "handshake_failed")],
)
async def test_connection_test_stops_at_failed_upgrade(
    hass: HomeAssistant, server, caplog, status: int, expected: str
) -> None:
    srv = await server(RESPONSES[status])
    mqtt = AsyncMock(return_value=None)
    caplog.set_level(logging.WARNING, logger=PKG)
    with patch(f"{PKG}._async_test_mqtt", mqtt):
        error = await async_test_connection(
            hass, "127.0.0.1", srv.port, False, "jan", "pw",
            websockets=True, ws_path="/", headers=CF,
        )
    assert error == expected
    mqtt.assert_not_called()
    assert expected in caplog.text
    assert str(status) in caplog.text
    assert "s3cret" not in caplog.text


@pytest.mark.parametrize("mqtt_result", [None, "invalid_auth", "cannot_connect"])
async def test_connection_test_goes_on_to_mqtt_after_101(
    hass: HomeAssistant, server, mqtt_result: str | None
) -> None:
    srv = await server(RESPONSES[101])
    mqtt = AsyncMock(return_value=mqtt_result)
    with patch(f"{PKG}._async_test_mqtt", mqtt):
        error = await async_test_connection(
            hass, "127.0.0.1", srv.port, False, "jan", "pw",
            websockets=True, ws_path="/", headers=CF,
        )
    assert error == mqtt_result
    mqtt.assert_awaited_once()
    assert len(srv.requests) == 1


async def test_connection_test_tcp_skips_upgrade(hass: HomeAssistant) -> None:
    probe = AsyncMock()
    mqtt = AsyncMock(return_value=None)
    with patch(f"{PKG}.async_probe_websocket", probe), patch(
        f"{PKG}._async_test_mqtt", mqtt
    ):
        assert await async_test_connection(
            hass, "127.0.0.1", 1883, False, None, None
        ) is None
    probe.assert_not_called()
    mqtt.assert_awaited_once()


def test_error_keys_are_translated() -> None:
    import json
    from pathlib import Path

    base = Path(transport.__file__).parent / "translations"
    for lang in ("de", "en"):
        data = json.loads((base / f"{lang}.json").read_text(encoding="utf-8"))
        errors = data["config"]["error"]
        for key in ("bad_gateway", "access_denied", "handshake_failed"):
            assert key in errors, (lang, key)
            assert "<" not in errors[key] and ">" not in errors[key]


async def test_probe_detail_has_timeline(server) -> None:
    srv = await server(RESPONSES[101])
    error, detail = await async_probe_websocket("127.0.0.1", srv.port, False)
    assert error is None
    assert detail.startswith("DNS 127.0.0.1 after ")
    assert "connected to 127.0.0.1 after " in detail
    assert "answer after " in detail
    assert detail.endswith("HTTP/1.1 101 Switching Protocols")


async def test_probe_uses_happy_eyeballs(server) -> None:
    srv = await server(RESPONSES[101])
    real = asyncio.open_connection
    with patch(f"{PKG}.asyncio.open_connection", side_effect=real) as spy:
        await async_probe_websocket("127.0.0.1", srv.port, False)
    kwargs = spy.call_args.kwargs
    assert kwargs["happy_eyeballs_delay"] == transport.HAPPY_EYEBALLS_DELAY
    assert kwargs["interleave"] == 1


async def test_probe_names_hanging_connect_phase() -> None:
    async def _hang(*_args, **_kwargs):
        await asyncio.sleep(5)

    with patch(f"{PKG}.asyncio.open_connection", side_effect=_hang):
        error, detail = await async_probe_websocket(
            "127.0.0.1", 9, False, timeout=0.2
        )
    assert error == "cannot_connect"
    assert "DNS 127.0.0.1" in detail
    assert "during TCP/TLS connect" in detail
