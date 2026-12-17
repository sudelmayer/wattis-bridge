"""MQTT transports: HA's local MQTT or a direct connection to the central broker."""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import base64
from collections.abc import Awaitable, Callable
import logging
import os
import socket
import ssl
import threading
import time
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

_LOGGER = logging.getLogger(__name__)

# (topic, payload, retain)
MessageHandler = Callable[[str, str, bool], Awaitable[None]]

MAX_QUEUED = 500
CONNECT_TIMEOUT = 8
# MQTT test: paho tries each address in turn (5 s each), so a dead IPv6
# route costs 5 s before IPv4 is used
MQTT_TEST_TIMEOUT = 20
# Like curl: start the next address family if the first has not connected
HAPPY_EYEBALLS_DELAY = 0.25


class Transport(ABC):
    """Common interface used by the bridge."""

    def __init__(self) -> None:
        self.on_connected: Callable[[], Awaitable[None]] | None = None

    @abstractmethod
    async def async_start(self) -> None:
        """Connect (or wait for the local client)."""

    @abstractmethod
    async def async_publish(
        self, topic: str, payload: str, qos: int, retain: bool
    ) -> None:
        """Publish a message."""

    @abstractmethod
    async def async_subscribe(
        self, topic: str, handler: MessageHandler, qos: int
    ) -> CALLBACK_TYPE:
        """Subscribe; returns an unsubscribe callback."""

    @abstractmethod
    def async_stop(self) -> None:
        """Disconnect and release resources."""

    def will(self, topic: str, payload: str) -> None:
        """Set a last-will message (remote transport only)."""


class LocalTransport(Transport):
    """Uses the MQTT integration of Home Assistant."""

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__()
        self.hass = hass

    async def async_start(self) -> None:
        from homeassistant.components import mqtt  # noqa: PLC0415
        from homeassistant.exceptions import ConfigEntryNotReady  # noqa: PLC0415

        if not await mqtt.async_wait_for_mqtt_client(self.hass):
            raise ConfigEntryNotReady("MQTT integration is not available")

    async def async_publish(
        self, topic: str, payload: str, qos: int, retain: bool
    ) -> None:
        from homeassistant.components import mqtt  # noqa: PLC0415

        try:
            await mqtt.async_publish(self.hass, topic, payload, qos, retain)
        except HomeAssistantError as err:
            _LOGGER.warning("Publishing to %s failed: %s", topic, err)

    async def async_subscribe(
        self, topic: str, handler: MessageHandler, qos: int
    ) -> CALLBACK_TYPE:
        from homeassistant.components import mqtt  # noqa: PLC0415

        async def _adapter(msg: Any) -> None:
            payload = msg.payload
            if isinstance(payload, bytes):
                payload = payload.decode("utf-8", errors="replace")
            await handler(msg.topic, payload, bool(msg.retain))

        return await mqtt.async_subscribe(self.hass, topic, _adapter, qos)

    @callback
    def async_stop(self) -> None:
        """Nothing to release; subscriptions are removed by the caller."""


class RemoteTransport(Transport):
    """Own paho client connected straight to the central broker."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        client_id: str,
        host: str,
        port: int,
        tls: bool,
        username: str | None,
        password: str | None,
        websockets: bool = False,
        ws_path: str = "/",
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__()
        self.hass = hass
        self._websockets = websockets
        self._ws_path = ws_path or "/"
        self._headers = headers or None
        self._client_id = client_id
        self._host = host
        self._port = port
        self._tls = tls
        self._username = username or None
        self._password = password or None
        self._client: Any = None
        self._subs: dict[str, tuple[MessageHandler, int]] = {}
        self._will: tuple[str, str] | None = None
        self._connected = threading.Event()
        self._stopped = False

    def will(self, topic: str, payload: str) -> None:
        self._will = (topic, payload)

    async def async_start(self) -> None:
        import paho.mqtt.client as paho  # noqa: PLC0415

        client = _client_class(paho)(
            paho.CallbackAPIVersion.VERSION2,
            client_id=self._client_id,
            clean_session=False,
            transport="websockets" if self._websockets else "tcp",
        )
        if self._websockets:
            client.ws_set_options(path=self._ws_path, headers=self._headers)
        if self._username:
            client.username_pw_set(self._username, self._password)
        if self._tls:
            context = await self.hass.async_add_executor_job(
                ssl.create_default_context
            )
            client.tls_set_context(context)
        if self._will:
            client.will_set(self._will[0], self._will[1], qos=1, retain=True)
        client.max_queued_messages_set(MAX_QUEUED)
        client.reconnect_delay_set(min_delay=1, max_delay=60)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        self._client = client
        # connect_async + loop thread: never blocks HA, retries on its own
        client.connect_async(self._host, self._port, keepalive=30)
        client.loop_start()

    # --- paho thread callbacks ---------------------------------------

    def _on_connect(
        self, client: Any, _userdata: Any, _flags: Any, reason_code: Any, _props: Any
    ) -> None:
        if reason_code.is_failure:
            _LOGGER.warning("Central broker refused connection: %s", reason_code)
            return
        _LOGGER.info("Connected to central broker %s:%s", self._host, self._port)
        self._connected.set()
        for topic, (_handler, qos) in self._subs.items():
            client.subscribe(topic, qos)
        if self.on_connected is not None and not self._stopped:
            self.hass.loop.call_soon_threadsafe(self._schedule_connected)

    def _on_disconnect(
        self, _client: Any, _userdata: Any, _flags: Any, reason_code: Any, _props: Any
    ) -> None:
        self._connected.clear()
        if not self._stopped:
            _LOGGER.warning("Lost connection to central broker: %s", reason_code)

    def _on_message(self, _client: Any, _userdata: Any, message: Any) -> None:
        if not self._stopped:
            self.hass.loop.call_soon_threadsafe(self._schedule_message, message)

    # --- event loop side ---------------------------------------------

    @callback
    def _schedule_connected(self) -> None:
        if self.on_connected is not None and not self._stopped:
            self.hass.async_create_task(self.on_connected())

    @callback
    def _schedule_message(self, message: Any) -> None:
        for pattern, (handler, _qos) in self._subs.items():
            if _topic_matches(pattern, message.topic):
                payload = message.payload.decode("utf-8", errors="replace")
                self.hass.async_create_task(
                    handler(message.topic, payload, bool(message.retain))
                )

    async def async_publish(
        self, topic: str, payload: str, qos: int, retain: bool
    ) -> None:
        if self._client is None:
            return
        # paho queues QoS>0 while offline (bounded); thread-safe
        self._client.publish(topic, payload, qos, retain)

    async def async_subscribe(
        self, topic: str, handler: MessageHandler, qos: int
    ) -> CALLBACK_TYPE:
        self._subs[topic] = (handler, qos)
        if self._client is not None and self._connected.is_set():
            self._client.subscribe(topic, qos)

        @callback
        def _unsub() -> None:
            self._subs.pop(topic, None)
            if self._client is not None and self._connected.is_set():
                self._client.unsubscribe(topic)

        return _unsub

    @callback
    def async_stop(self) -> None:
        self._stopped = True
        client, self._client = self._client, None
        if client is None:
            return
        self.hass.async_add_executor_job(self._shutdown, client)

    @staticmethod
    def _shutdown(client: Any) -> None:
        try:
            client.disconnect()
        finally:
            client.loop_stop()


PAHO_CONNECT_TIMEOUT = 4.0


def connect_prefer_ipv4(host: str, port: int, timeout: float) -> socket.socket:
    """TCP connect trying IPv4 addresses first, then IPv6.

    paho tries the addresses in resolver order with 5 s each; on a host
    with a dead IPv6 route that costs 10 s per (re)connect.
    """
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    infos.sort(key=lambda info: 0 if info[0] == socket.AF_INET else 1)
    last_err: OSError | None = None
    for family, socktype, proto, _canon, sockaddr in infos:
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(timeout)
            sock.connect(sockaddr)
        except OSError as err:
            sock.close()
            last_err = err
            continue
        return sock
    raise last_err or OSError(f"no address for {host}")


_CLIENT_CLASSES: dict[int, type] = {}


def _client_class(paho: Any) -> type:
    """paho.Client whose TCP connect prefers IPv4 (see connect_prefer_ipv4)."""
    key = id(paho.Client)
    if key not in _CLIENT_CLASSES:

        class _Client(paho.Client):  # type: ignore[misc, name-defined]
            def _create_socket_connection(self) -> socket.socket:
                if self._get_proxy():
                    return super()._create_socket_connection()
                return connect_prefer_ipv4(
                    self._host, self._port, PAHO_CONNECT_TIMEOUT
                )

        _CLIENT_CLASSES[key] = _Client
    return _CLIENT_CLASSES[key]


def _topic_matches(pattern: str, topic: str) -> bool:
    """MQTT wildcard match for + and #."""
    p_parts = pattern.split("/")
    t_parts = topic.split("/")
    for i, part in enumerate(p_parts):
        if part == "#":
            return True
        if i >= len(t_parts):
            return False
        if part != "+" and part != t_parts[i]:
            return False
    return len(p_parts) == len(t_parts)


# HTTP status of the WebSocket upgrade -> error key for the setup form
UPGRADE_BAD_GATEWAY = {502, 503, 504}
UPGRADE_ACCESS_DENIED = {301, 302, 303, 307, 308, 401, 403}
MAX_RESPONSE_HEAD = 16384
# Response headers worth logging (never the request headers: they hold the token)
LOG_HEADERS = ("server", "cf-ray", "cf-mitigated", "location", "content-type")


def classify_upgrade_status(status: int) -> str | None:
    """Map the status of the upgrade response to an error key (None = go on)."""
    if status == 101:
        return None
    if status in UPGRADE_BAD_GATEWAY:
        return "bad_gateway"
    if status in UPGRADE_ACCESS_DENIED:
        return "access_denied"
    return "handshake_failed"


async def async_probe_websocket(
    host: str,
    port: int,
    tls: bool,
    path: str = "/",
    headers: dict[str, str] | None = None,
    timeout: float = CONNECT_TIMEOUT,
    ssl_context: ssl.SSLContext | None = None,
    mqtt_login: tuple[str | None, str | None] | None = None,
) -> tuple[str | None, str]:
    """Send the WebSocket upgrade request and read the status.

    With mqtt_login, an MQTT CONNECT goes over the upgraded connection and
    the CONNACK is checked too (without paho). Returns (error key or None,
    detail text for the log). Connection problems before any HTTP answer
    give "cannot_connect".
    """
    if tls and ssl_context is None:
        ssl_context = await asyncio.get_running_loop().run_in_executor(
            None, ssl.create_default_context
        )
    path = path or "/"
    if not path.startswith("/"):
        path = "/" + path
    default_port = 443 if tls else 80
    host_header = host if port == default_port else f"{host}:{port}"
    key = base64.b64encode(os.urandom(16)).decode()
    lines = [
        f"GET {path} HTTP/1.1",
        f"Host: {host_header}",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Key: {key}",
        "Sec-WebSocket-Version: 13",
        "Sec-WebSocket-Protocol: mqtt",
    ]
    lines += [f"{name}: {value}" for name, value in (headers or {}).items()]
    request = ("\r\n".join(lines) + "\r\n\r\n").encode()

    loop = asyncio.get_running_loop()
    start = loop.time()
    phase = "DNS lookup"
    steps: list[str] = []

    def _elapsed() -> str:
        return f"{loop.time() - start:.2f}s"

    writer: asyncio.StreamWriter | None = None
    try:
        async with asyncio.timeout(timeout):
            infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            addrs = sorted({info[4][0] for info in infos})
            steps.append(f"DNS {', '.join(addrs)} after {_elapsed()}")
            phase = "TCP/TLS connect"
            reader, writer = await asyncio.open_connection(
                host,
                port,
                ssl=ssl_context if tls else None,
                server_hostname=host if tls else None,
                happy_eyeballs_delay=HAPPY_EYEBALLS_DELAY,
                interleave=1,
            )
            peer = writer.get_extra_info("peername")
            steps.append(
                f"connected to {peer[0] if peer else '?'} after {_elapsed()}"
            )
            phase = "waiting for HTTP response"
            writer.write(request)
            await writer.drain()
            try:
                head = await reader.readuntil(b"\r\n\r\n")
            except asyncio.IncompleteReadError as err:
                if not err.partial:
                    raise
                head = err.partial
            steps.append(f"answer after {_elapsed()}")
        error, detail = _parse_upgrade(head)
        steps.append(detail)
        if error is not None or mqtt_login is None:
            return error, "; ".join(steps)

        phase = "MQTT CONNECT"
        async with asyncio.timeout(timeout):
            writer.write(_ws_frame(_mqtt_connect_packet(*mqtt_login)))
            await writer.drain()
            opcode, data = await _ws_read_frame(reader)
        if opcode == 0x8:
            code = int.from_bytes(data[:2], "big") if len(data) >= 2 else None
            return "cannot_connect", _join(
                steps, f"broker closed WebSocket after CONNECT (code {code})"
            )
        if len(data) < 4 or data[0] != 0x20:
            return "cannot_connect", _join(
                steps, f"no CONNACK after {_elapsed()}: {data[:8].hex()}"
            )
        rc = data[3]
        text = f"CONNACK {rc} ({CONNACK_CODES.get(rc, 'unknown')}) after {_elapsed()}"
        if rc == 0:
            return None, _join(steps, text)
        if rc in (4, 5):
            return "invalid_auth", _join(steps, text)
        return "cannot_connect", _join(steps, text)
    except asyncio.LimitOverrunError:
        return "handshake_failed", "response header too long"
    except asyncio.IncompleteReadError:
        if phase == "MQTT CONNECT":
            return "cannot_connect", _join(
                steps, "broker closed connection without CONNACK"
            )
        return "cannot_connect", _join(
            steps, "connection closed without HTTP response"
        )
    except TimeoutError:
        return "cannot_connect", _join(
            steps, f"timeout after {timeout}s during {phase}"
        )
    except ssl.SSLError as err:
        return "cannot_connect", _join(steps, f"TLS error: {err}")
    except OSError as err:
        return "cannot_connect", _join(
            steps, f"connection failed during {phase}: {err}"
        )
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except (OSError, ssl.SSLError):
                pass


def _parse_upgrade(head: bytes) -> tuple[str | None, str]:
    """Error key and log text for the HTTP answer to the upgrade."""
    text = head[:MAX_RESPONSE_HEAD].decode("latin-1", errors="replace")
    status_line, _, rest = text.partition("\r\n")
    parts = status_line.split(" ", 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/") or not parts[1].isdigit():
        return "handshake_failed", f"not an HTTP response: {status_line[:80]!r}"
    shown = []
    for line in rest.split("\r\n"):
        name, sep, value = line.partition(":")
        if sep and name.strip().lower() in LOG_HEADERS:
            shown.append(f"{name.strip()}={value.strip()[:120]}")
    detail = status_line.strip()
    if shown:
        detail += " (" + ", ".join(shown) + ")"
    return classify_upgrade_status(int(parts[1])), detail


CONNACK_CODES = {
    0: "accepted",
    1: "protocol version refused",
    2: "client id refused",
    3: "server unavailable",
    4: "bad username or password",
    5: "not authorized",
}


def _mqtt_str(text: str) -> bytes:
    data = text.encode()
    return len(data).to_bytes(2, "big") + data


def _mqtt_connect_packet(username: str | None, password: str | None) -> bytes:
    """MQTT 3.1.1 CONNECT, clean session, keepalive 30."""
    flags = 0x02
    payload = _mqtt_str(f"wattis-test-{os.urandom(4).hex()}")
    if username:
        flags |= 0x80
        payload += _mqtt_str(username)
        if password:
            flags |= 0x40
            payload += _mqtt_str(password)
    body = _mqtt_str("MQTT") + bytes([4, flags]) + (30).to_bytes(2, "big") + payload
    length = len(body)
    remaining = b""
    while True:
        byte, length = length % 128, length // 128
        remaining += bytes([byte | (0x80 if length else 0)])
        if not length:
            break
    return b"\x10" + remaining + body


def _ws_frame(data: bytes) -> bytes:
    """Masked binary WebSocket frame (client to server)."""
    mask = os.urandom(4)
    if len(data) < 126:
        head = bytes([0x82, 0x80 | len(data)])
    else:
        head = bytes([0x82, 0x80 | 126]) + len(data).to_bytes(2, "big")
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data))


async def _ws_read_frame(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    """Read one WebSocket frame; returns (opcode, payload)."""
    first, second = await reader.readexactly(2)
    length = second & 0x7F
    if length == 126:
        length = int.from_bytes(await reader.readexactly(2), "big")
    elif length == 127:
        length = int.from_bytes(await reader.readexactly(8), "big")
    mask = await reader.readexactly(4) if second & 0x80 else None
    data = await reader.readexactly(length)
    if mask:
        data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    return first & 0x0F, data


def _join(steps: list[str], last: str) -> str:
    """Timeline of the probe for the log: what worked before it ended."""
    return "; ".join([*steps, last])


async def async_test_connection(
    hass: HomeAssistant,
    host: str,
    port: int,
    tls: bool,
    username: str | None,
    password: str | None,
    websockets: bool = False,
    ws_path: str = "/",
    headers: dict[str, str] | None = None,
) -> str | None:
    """Try to connect once; return None on success or an error key.

    With WebSocket the HTTP upgrade and an MQTT login are checked first
    without paho, so a gateway error of the tunnel, a refused Cloudflare
    token or a refused login gets its own error key. Then paho, which the
    bridge uses later, has to get through as well ("client_failed").
    """
    if websockets:
        error, detail = await async_probe_websocket(
            host, port, tls, ws_path, headers, mqtt_login=(username, password)
        )
        if error is not None:
            _LOGGER.warning(
                "Connection check to %s:%s%s failed (%s): %s",
                host,
                port,
                ws_path or "/",
                error,
                detail,
            )
            return error
        _LOGGER.info("Connection check to %s:%s ok: %s", host, port, detail)
    error = await _async_test_mqtt(
        hass, host, port, tls, username, password, websockets, ws_path, headers
    )
    if error is not None:
        _LOGGER.warning(
            "MQTT connection test to %s:%s failed: %s", host, port, error
        )
        if websockets:
            # broker and login are fine (checked above): it is the client
            return "client_failed"
    return error


async def _async_test_mqtt(
    hass: HomeAssistant,
    host: str,
    port: int,
    tls: bool,
    username: str | None,
    password: str | None,
    websockets: bool,
    ws_path: str,
    headers: dict[str, str] | None,
) -> str | None:
    """MQTT CONNECT with paho; return None on success or an error key."""
    import paho.mqtt.client as paho  # noqa: PLC0415

    result: dict[str, str | None] = {}
    done = threading.Event()

    def _run() -> None:
        client = _client_class(paho)(
            paho.CallbackAPIVersion.VERSION2,
            # like the bridge later: never an empty client id
            client_id=f"wattis-test-{os.urandom(4).hex()}",
            clean_session=True,
            transport="websockets" if websockets else "tcp",
        )
        if websockets:
            client.ws_set_options(path=ws_path or "/", headers=headers or None)
        if username:
            client.username_pw_set(username, password or None)
        if tls:
            client.tls_set_context(ssl.create_default_context())

        def on_connect(_c: Any, _u: Any, _f: Any, rc: Any, _p: Any) -> None:
            if rc.is_failure:
                _LOGGER.warning("Broker %s:%s refused MQTT login: %s", host, port, rc)
                text = str(rc).lower()
                bad_auth = "not authorized" in text or "bad user" in text
                result["error"] = "invalid_auth" if bad_auth else "cannot_connect"
            else:
                result["error"] = None
            done.set()

        def on_log(_c: Any, _u: Any, _level: int, buf: str) -> None:
            _LOGGER.info("paho test %.2fs: %s", time.monotonic() - started, buf)

        def on_connect_fail(_c: Any, _u: Any) -> None:
            _LOGGER.info("paho test %.2fs: connect failed", time.monotonic() - started)

        def on_disconnect(_c: Any, _u: Any, _f: Any, rc: Any, _p: Any) -> None:
            _LOGGER.info(
                "paho test %.2fs: disconnected: %s", time.monotonic() - started, rc
            )

        client.on_connect = on_connect
        client.on_log = on_log
        client.on_connect_fail = on_connect_fail
        client.on_disconnect = on_disconnect
        started = time.monotonic()
        try:
            client.connect_async(host, port, keepalive=10)
            client.loop_start()
            if not done.wait(MQTT_TEST_TIMEOUT):
                result["error"] = "timeout"
        except (OSError, ValueError, ssl.SSLError):
            result["error"] = "cannot_connect"
        finally:
            try:
                client.disconnect()
            finally:
                client.loop_stop()

    await asyncio.shield(hass.async_add_executor_job(_run))
    error = result.get("error", "cannot_connect")
    if error == "timeout":
        _LOGGER.warning(
            "MQTT connection to %s:%s: no CONNACK within %ss", host, port,
            MQTT_TEST_TIMEOUT,
        )
        return "cannot_connect"
    return error
