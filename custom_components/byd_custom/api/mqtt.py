"""Minimal asynchronous MQTT 5 client for the BYD push channel.

The integration only needs to subscribe to one topic at QoS 0 and to receive,
so this implements exactly that on top of asyncio streams: no threads, no
external dependency, bounded packet sizes, and no way to connect without
validating the certificate and the host name of the broker.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import re
import secrets
import ssl
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Final

from .exceptions import BydError, BydPayloadError, BydTransportError
from .redaction import get_logger

_LOGGER = get_logger(__name__)

_CONNECT: Final = 0x10
_CONNACK: Final = 0x20
_PUBLISH: Final = 0x30
_PUBACK: Final = 0x40
_SUBSCRIBE: Final = 0x82
_SUBACK: Final = 0x90
_PINGREQ: Final = b"\xc0\x00"
_PINGRESP: Final = 0xD0
_DISCONNECT: Final = 0xE0

_MAX_PACKET: Final = 1_048_576
_CONNECT_TIMEOUT: Final = 20.0
_BACKOFF_MIN: Final = 5.0
_BACKOFF_MAX: Final = 900.0
_STABLE_AFTER: Final = 60.0
_REFUSALS_BEFORE_LOGIN: Final = 3

_HOSTNAME_RE: Final = re.compile(
    r"(?=.{4,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\Z", re.IGNORECASE
)

# MQTT 5 property identifier -> how its value is encoded.
_PROPERTY_BYTE: Final = frozenset({0x01, 0x17, 0x19, 0x24, 0x25, 0x28, 0x29, 0x2A})
_PROPERTY_U16: Final = frozenset({0x13, 0x21, 0x22, 0x23})
_PROPERTY_U32: Final = frozenset({0x02, 0x11, 0x18, 0x27})
_PROPERTY_BINARY: Final = frozenset({0x03, 0x08, 0x09, 0x12, 0x15, 0x16, 0x1A, 0x1C, 0x1F})
_PROPERTY_VARINT: Final = 0x0B
_PROPERTY_PAIR: Final = 0x26
_SERVER_KEEP_ALIVE: Final = 0x13


class MqttRefusedError(BydTransportError):
    """The broker refused the connection or the subscription."""


def parse_broker(value: str) -> tuple[str, int]:
    """Validate the broker address given by the cloud.

    Only host names are accepted: an IP address could not be matched against a
    certificate in a meaningful way and could point into the local network.
    """
    address = value.strip().rsplit("://", 1)[-1].split("/", 1)[0]
    host, separator, port_text = address.rpartition(":")
    if not separator:
        host, port_text = address, "8883"
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        raise BydPayloadError("The broker address is an IP address")
    if not _HOSTNAME_RE.match(host) or host.lower().endswith((".local", ".internal", ".lan")):
        raise BydPayloadError("The broker address is not a valid host name")
    if not port_text.isdecimal() or not 0 < int(port_text) < 65_536:
        raise BydPayloadError("The broker port is not valid")
    return host, int(port_text)


def require_strict_tls(context: ssl.SSLContext) -> ssl.SSLContext:
    """Refuse a TLS context that would skip any certificate check."""
    if context.verify_mode is not ssl.CERT_REQUIRED or not context.check_hostname:
        raise ValueError("TLS certificate and host name validation must be enabled")
    return context


@dataclass(frozen=True, slots=True)
class MqttConnection:
    """What is needed to connect. The credentials are kept out of ``repr``."""

    host: str
    port: int
    topic: str = field(repr=False)
    client_id: str = field(repr=False)
    username: str = field(repr=False)
    password: str = field(repr=False)


# --------------------------------------------------------------------------
# Wire format
# --------------------------------------------------------------------------


def _varint(value: int) -> bytes:
    encoded = bytearray()
    while True:
        value, digit = divmod(value, 128)
        encoded.append(digit | 0x80 if value else digit)
        if not value:
            return bytes(encoded)


def _string(value: str) -> bytes:
    data = value.encode()
    return len(data).to_bytes(2, "big") + data


def _packet(header: int, body: bytes) -> bytes:
    return bytes([header]) + _varint(len(body)) + body


def build_connect(connection: MqttConnection, keepalive: int) -> bytes:
    """Return a CONNECT packet: MQTT 5, clean start, user name and password."""
    return _packet(
        _CONNECT,
        _string("MQTT")
        + b"\x05\xc2"
        + keepalive.to_bytes(2, "big")
        + b"\x00"  # no properties
        + _string(connection.client_id)
        + _string(connection.username)
        + _string(connection.password),
    )


def build_subscribe(packet_id: int, topic: str) -> bytes:
    """Return a SUBSCRIBE packet for one topic at QoS 0."""
    return _packet(_SUBSCRIBE, packet_id.to_bytes(2, "big") + b"\x00" + _string(topic) + b"\x00")


class _Reader:
    """Bounds-checked cursor over a packet body."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._position = 0

    def take(self, count: int) -> bytes:
        end = self._position + count
        if end > len(self._data):
            raise BydPayloadError("Truncated MQTT packet")
        chunk = self._data[self._position : end]
        self._position = end
        return chunk

    def integer(self, count: int) -> int:
        return int.from_bytes(self.take(count), "big")

    def binary(self) -> bytes:
        return self.take(self.integer(2))

    def varint(self) -> int:
        value = 0
        for shift in range(0, 28, 7):
            digit = self.integer(1)
            value |= (digit & 0x7F) << shift
            if not digit & 0x80:
                return value
        raise BydPayloadError("Invalid MQTT length")

    def rest(self) -> bytes:
        return self.take(len(self._data) - self._position)

    def properties(self) -> dict[int, int]:
        """Read a property block, returning only the 16-bit ones."""
        block = _Reader(self.take(self.varint()))
        found: dict[int, int] = {}
        while block._position < len(block._data):
            identifier = block.varint()
            if identifier in _PROPERTY_BYTE:
                block.take(1)
            elif identifier in _PROPERTY_U16:
                found[identifier] = block.integer(2)
            elif identifier in _PROPERTY_U32:
                block.take(4)
            elif identifier in _PROPERTY_BINARY:
                block.binary()
            elif identifier == _PROPERTY_VARINT:
                block.varint()
            elif identifier == _PROPERTY_PAIR:
                block.binary()
                block.binary()
            else:
                raise BydPayloadError("Unknown MQTT property")
        return found


async def _read_packet(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    header = (await reader.readexactly(1))[0]
    length = 0
    for shift in range(0, 28, 7):
        digit = (await reader.readexactly(1))[0]
        length |= (digit & 0x7F) << shift
        if not digit & 0x80:
            break
    else:
        raise BydPayloadError("Invalid MQTT length")
    if length > _MAX_PACKET:
        raise BydPayloadError("MQTT packet too large")
    return header, await reader.readexactly(length)


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------


class MqttListener:
    """Keep a subscription alive and hand every payload to a callback."""

    def __init__(
        self,
        *,
        ssl_context: ssl.SSLContext,
        get_connection: Callable[[], Awaitable[MqttConnection]],
        on_payload: Callable[[bytes], None],
        on_refused: Callable[[], Awaitable[None]],
        keepalive: int = 120,
    ) -> None:
        """Prepare the listener; nothing connects before :meth:`start`.

        *get_connection* runs before every attempt, because the password
        contains a timestamp. *on_refused* runs after repeated refusals and
        should obtain a new session.
        """
        self._ssl_context = require_strict_tls(ssl_context)
        self._get_connection = get_connection
        self._on_payload = on_payload
        self._on_refused = on_refused
        self._keepalive = keepalive
        self._task: asyncio.Task[None] | None = None
        self._connected = False

    @property
    def connected(self) -> bool:
        """Whether the subscription is active."""
        return self._connected

    def start(self) -> None:
        """Start the background task."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="byd_custom_mqtt")

    async def stop(self) -> None:
        """Disconnect and wait for the background task to end."""
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        backoff = _BACKOFF_MIN
        refusals = 0
        while True:
            started = loop.time()
            try:
                await self._session()
            except MqttRefusedError as exc:
                refusals += 1
                _LOGGER.debug("MQTT refused (%s in a row): %s", refusals, exc)
                if refusals % _REFUSALS_BEFORE_LOGIN == 0:
                    # another login on the account may have taken the session
                    with contextlib.suppress(BydError):
                        await self._on_refused()
            except (BydError, OSError, TimeoutError, asyncio.IncompleteReadError) as exc:
                refusals = 0
                _LOGGER.debug("MQTT connection lost: %s: %s", type(exc).__name__, exc)
            except Exception:
                _LOGGER.exception("Unexpected error in the MQTT listener")
            if loop.time() - started >= _STABLE_AFTER:
                backoff = _BACKOFF_MIN
                refusals = 0
            # jitter, so two clients on one account do not keep evicting each other
            await asyncio.sleep(backoff * (0.8 + secrets.randbelow(401) / 1000))
            backoff = min(backoff * 2, _BACKOFF_MAX)

    async def _session(self) -> None:
        connection = await self._get_connection()
        writer: asyncio.StreamWriter | None = None
        try:
            async with asyncio.timeout(_CONNECT_TIMEOUT):
                reader, writer = await asyncio.open_connection(
                    connection.host,
                    connection.port,
                    ssl=self._ssl_context,
                    server_hostname=connection.host,
                )
                keepalive = await self._handshake(reader, writer, connection)
            self._connected = True
            _LOGGER.debug("MQTT connected")
            await self._receive(reader, writer, keepalive)
        finally:
            self._connected = False
            if writer is not None:
                with contextlib.suppress(OSError, RuntimeError):
                    writer.write(b"\xe0\x00")
                    writer.close()

    async def _handshake(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        connection: MqttConnection,
    ) -> int:
        writer.write(build_connect(connection, self._keepalive))
        await writer.drain()
        header, body = await _read_packet(reader)
        packet = _Reader(body)
        if header != _CONNACK:
            raise BydPayloadError("Unexpected MQTT answer to CONNECT")
        packet.take(1)  # session present
        if (reason := packet.integer(1)) != 0:
            raise MqttRefusedError(f"CONNACK reason 0x{reason:02x}", code=f"{reason:02x}")
        keepalive = packet.properties().get(_SERVER_KEEP_ALIVE, self._keepalive)

        writer.write(build_subscribe(1, connection.topic))
        await writer.drain()
        while True:
            header, body = await _read_packet(reader)
            if header == _SUBACK:
                packet = _Reader(body)
                packet.take(2)
                packet.properties()
                if (reason := packet.integer(1)) >= 0x80:
                    raise MqttRefusedError(f"SUBACK reason 0x{reason:02x}", code=f"{reason:02x}")
                return keepalive
            self._handle(header, body, writer)

    async def _receive(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, keepalive: int
    ) -> None:
        # The broker counts what we send, not what it sends, so pings follow a
        # clock instead of incoming traffic. A keep alive of 0 turns the
        # mechanism off on the broker; still ping, to notice a dead connection.
        loop = asyncio.get_running_loop()
        interval = max(10.0, (keepalive or 120) / 2)
        next_ping = loop.time() + interval
        waiting_for_pong = False
        pending: asyncio.Task[tuple[int, bytes]] | None = None
        try:
            while True:
                if pending is None:
                    pending = asyncio.create_task(_read_packet(reader))
                # wait() leaves a half-read packet alone when the time is up
                done, _ = await asyncio.wait({pending}, timeout=max(0.0, next_ping - loop.time()))
                if done:
                    header, body = pending.result()
                    pending = None
                    waiting_for_pong = False
                    self._handle(header, body, writer)
                if loop.time() >= next_ping:
                    if waiting_for_pong:
                        raise BydTransportError("The broker stopped answering")
                    writer.write(_PINGREQ)
                    await writer.drain()
                    waiting_for_pong = True
                    next_ping = loop.time() + interval
        finally:
            if pending is not None:
                pending.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await pending

    def _handle(self, header: int, body: bytes, writer: asyncio.StreamWriter) -> None:
        kind = header & 0xF0
        if kind == _PUBLISH:
            packet = _Reader(body)
            packet.binary()  # topic: there is only one subscription
            if qos := (header >> 1) & 0x03:
                packet_id = packet.take(2)
                if qos == 1:
                    writer.write(_packet(_PUBACK, packet_id))
            packet.properties()
            try:
                self._on_payload(packet.rest())
            except Exception:
                _LOGGER.exception("Could not process an MQTT message")
        elif kind == _DISCONNECT:
            reason = body[0] if body else 0
            raise BydTransportError(f"Broker disconnected, reason 0x{reason:02x}")
        elif kind != _PINGRESP:
            raise BydPayloadError(f"Unexpected MQTT packet 0x{header:02x}")
