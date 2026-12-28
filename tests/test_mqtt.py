"""The MQTT client: wire format, TLS rules and message handling."""

import asyncio
import json
import ssl
from collections.abc import Callable

import pytest

from custom_components.byd_custom.api import BydClient, Command, UpdateKind, mqtt
from custom_components.byd_custom.api.crypto import aes_encrypt_hex, md5_hex
from custom_components.byd_custom.api.exceptions import BydPayloadError

from .conftest import DEVICE, VIN, FakeCloud
from .test_api import make_config

CONNECTION = mqtt.MqttConnection("broker.example.com", 8883, "topic/1", "client", "user", "pass")


def test_connect_packet_matches_paho() -> None:
    expected = b"\x10\x1f\x00\x04MQTT\x05\xc2\x00\x78\x00\x00\x06client\x00\x04user\x00\x04pass"
    assert mqtt.build_connect(CONNECTION, 120) == expected
    assert mqtt.build_subscribe(1, "a/b") == b"\x82\x09\x00\x01\x00\x00\x03a/b\x00"


def test_credentials_stay_out_of_repr() -> None:
    text = repr(CONNECTION)
    assert "user" not in text.replace("username", "")
    assert "pass" not in text.replace("password", "")


def test_unverified_tls_is_refused() -> None:
    lax = ssl.create_default_context()
    lax.check_hostname = False
    with pytest.raises(ValueError, match="validation"):
        mqtt.require_strict_tls(lax)
    lax.verify_mode = ssl.CERT_NONE
    with pytest.raises(ValueError, match="validation"):
        mqtt.require_strict_tls(lax)
    strict = ssl.create_default_context()
    assert mqtt.require_strict_tls(strict) is strict


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("broker.example.com:8883", ("broker.example.com", 8883)),
        ("ssl://broker.example.com:1234/x", ("broker.example.com", 1234)),
        ("broker.example.com", ("broker.example.com", 8883)),
    ],
)
def test_broker_address(value: str, expected: tuple[str, int]) -> None:
    assert mqtt.parse_broker(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        *("", "192.168.1.1:8883", "[::1]:8883", "localhost:8883", "ha.local:8883"),
        *("a.example.com:99999", "a.example.com:x", "bad_host.example.com:1", "a..com:1"),
    ],
)
def test_bad_broker_address(value: str) -> None:
    with pytest.raises(BydPayloadError):
        mqtt.parse_broker(value)


async def _run_session(
    serve: Callable, monkeypatch: pytest.MonkeyPatch, received: list[bytes] | None = None
) -> None:
    """Run one session of the listener against *serve*, over memory streams."""
    received = [] if received is None else received
    reader = asyncio.StreamReader()

    class Writer:
        def write(self, data: bytes) -> None:
            for packet in serve(data):
                reader.feed_data(packet)

        async def drain(self) -> None:
            await asyncio.sleep(0)

        def close(self) -> None:
            pass

    async def connect(host: str, port: int, **options: object):
        assert isinstance(options["ssl"], ssl.SSLContext)
        assert options["server_hostname"] == host == CONNECTION.host
        return reader, Writer()

    async def connection() -> mqtt.MqttConnection:
        return CONNECTION

    monkeypatch.setattr(mqtt.asyncio, "open_connection", connect)
    listener = mqtt.MqttListener(
        ssl_context=ssl.create_default_context(),
        get_connection=connection,
        on_payload=received.append,
        on_refused=connection,
    )
    reader_task = asyncio.ensure_future(listener._session())
    try:
        await asyncio.wait_for(reader_task, 2)
    finally:
        assert not listener.connected


async def test_receives_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[bytes] = []

    def serve(data: bytes):
        sent.append(data)
        if data[0] == 0x10:
            return [b"\x20\x06\x00\x00\x03\x13\x00\x3c"]  # server keep alive: 60
        if data[0] == 0x82:
            return [
                b"\x90\x04\x00\x01\x00\x00",
                b"\x30\x0a\x00\x01t\x00hello!",
                b"\x32\x0b\x00\x01t\x00\x07\x00world",
                b"\xe0\x01\x8e",  # session taken over
            ]
        return []

    received: list[bytes] = []
    with pytest.raises(mqtt.BydTransportError, match="0x8e"):
        await _run_session(serve, monkeypatch, received)
    assert received == [b"hello!", b"world"]
    assert b"\x40\x02\x00\x07" in sent  # the QoS 1 message was acknowledged
    assert sent[-1] == b"\xe0\x00"


@pytest.mark.parametrize(
    "packet",
    [
        b"\x30\xff\xff\xff\x7f",  # 256 MB
        b"\x30\xff\xff\xff\xff\xff",  # endless length
        b"\x30\x02\x00\x09",  # topic longer than the packet
        b"\x30\x05\x00\x01t\x01\x7e",  # unknown property
        b"\x10\x00",  # not something a broker sends
    ],
)
async def test_malformed_packets_end_the_session(
    monkeypatch: pytest.MonkeyPatch, packet: bytes
) -> None:
    def serve(data: bytes):
        if data[0] == 0x10:
            return [b"\x20\x03\x00\x00\x00"]
        return [b"\x90\x04\x00\x01\x00\x00", packet] if data[0] == 0x82 else []

    with pytest.raises(BydPayloadError):
        await _run_session(serve, monkeypatch)


async def test_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(mqtt.MqttRefusedError):
        await _run_session(lambda data: [b"\x20\x03\x00\x87\x00"], monkeypatch)


async def test_push_messages_are_validated(cloud: FakeCloud) -> None:
    updates: list[tuple[str, UpdateKind, dict]] = []
    client = BydClient(make_config(), cloud, on_update=lambda *args: updates.append(args))
    await client.start()
    await client.get_vehicles()
    key = md5_hex(cloud.tokens["encryToken"])

    def push(message: object, key: str = key) -> None:
        client._on_mqtt_payload(aes_encrypt_hex(json.dumps(message), key).encode())

    for bad in (b"", b"zz", b"\xff\xfe", b"00" * 16):
        client._on_mqtt_payload(bad)
    push([1, 2])
    push({"event": "vehicleInfo", "vin": "LGXCE4CB1R0999999", "data": {}})  # someone else's
    push({"event": "vehicleInfo", "vin": VIN, "data": {"respondData": {"time": 0}}})
    push({"event": "vehicleInfo", "vin": VIN}, key=md5_hex("other session"))
    deep: object = 1
    for _ in range(50):
        deep = [deep]
    push({"event": "vehicleInfo", "vin": VIN, "data": deep})
    assert updates == []

    push({"event": "vehicleInfo", "vin": VIN, "data": {"respondData": cloud.realtime}})
    sections = {
        "doorStatusDto": {"leftFrontDoor": 1},
        "airStatusDto": {"status": 1},
        "smartChargeDto": {"status": 0},
    }
    push({"event": "vehicleStatusPush", "vin": VIN, "data": {"respondData": sections}})
    assert [kind for _, kind, _ in updates] == ["realtime", "status", "climate"]
    assert updates[1][2] == {"leftFrontDoor": 1, "status": 1}
    assert updates[2][2] == {"status": 1}
    await client.close()


async def test_connection_details(cloud: FakeCloud) -> None:
    client = BydClient(make_config(), cloud, ssl_context=ssl.create_default_context())
    await client.start()
    connection = await client._mqtt_connection()
    assert (connection.host, connection.port) == ("broker.example.com", 8883)
    assert connection.topic == "oversea/res/987654321"
    assert connection.client_id == f"oversea_{DEVICE}"
    stamp, digest = connection.password[:-32], connection.password[-32:]
    assert digest == md5_hex(f"sign-token-1{connection.client_id}987654321{stamp}")

    # after repeated refusals: a new session, and the broker is looked up again
    cloud.broker = "192.168.1.1:8883"
    await client._on_mqtt_refused()
    assert cloud.logins == 2
    with pytest.raises(BydPayloadError):
        await client._mqtt_connection()
    await client.close()


async def test_push_answers_a_read(cloud: FakeCloud, monkeypatch: pytest.MonkeyPatch) -> None:
    client = BydClient(make_config(), cloud, ssl_context=ssl.create_default_context())
    await client.start()
    await client.get_vehicles()
    monkeypatch.setattr(client._mqtt, "_connected", True)
    task = asyncio.create_task(client.get_realtime(VIN))
    while not client._waiters:  # noqa: ASYNC110
        await asyncio.sleep(0)
    for uuid in ("other", "R1"):
        body = {**cloud.realtime, "elecPercent": 33 if uuid == "R1" else 1}
        message = {"event": "vehicleInfo", "vin": VIN, "data": {"uuid": uuid, "respondData": body}}
        key = md5_hex(cloud.tokens["encryToken"])
        client._on_mqtt_payload(aes_encrypt_hex(json.dumps(message), key).encode())
    assert (await task).elec_percent == 33
    assert "/vehicleInfo/vehicle/vehicleRealTimeResult" not in cloud.endpoints()
    await client.close()


class FakeBroker:
    """Accept MQTT connections over memory streams, and drop them on request."""

    def __init__(self) -> None:
        self.refuse = False
        self.connects: list[bytes] = []
        self._reader: asyncio.StreamReader | None = None

    async def open_connection(self, host: str, port: int, **options: object):
        reader = self._reader = asyncio.StreamReader()
        broker = self

        class Writer:
            def write(self, data: bytes) -> None:
                if data[0] == 0x10:
                    broker.connects.append(data)
                    reader.feed_data(
                        b"\x20\x03\x00\x87\x00" if broker.refuse else b"\x20\x03\x00\x00\x00"
                    )
                elif data[0] == 0x82:
                    reader.feed_data(b"\x90\x04\x00\x01\x00\x00")

            async def drain(self) -> None:
                await asyncio.sleep(0)

            def close(self) -> None:
                pass

        return reader, Writer()

    def drop(self) -> None:
        self._reader.feed_eof()

    def publish(self, payload: bytes) -> None:
        self._reader.feed_data(mqtt._packet(0x30, b"\x00\x01t\x00" + payload))


async def _until(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(5):
        while not condition():  # noqa: ASYNC110 - there is no event to wait on
            await asyncio.sleep(0.001)


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch) -> FakeBroker:
    fake = FakeBroker()
    monkeypatch.setattr(mqtt.asyncio, "open_connection", fake.open_connection)
    monkeypatch.setattr(mqtt, "_BACKOFF_MIN", 0.001)
    monkeypatch.setattr(mqtt, "_BACKOFF_MAX", 0.001)
    monkeypatch.setattr("custom_components.byd_custom.api.client._MQTT_WAIT", 0.2)
    return fake


async def test_reconnecting_does_not_repeat_a_command(cloud: FakeCloud, broker: FakeBroker) -> None:
    updates: list[tuple] = []
    client = BydClient(
        make_config(),
        cloud,
        ssl_context=ssl.create_default_context(),
        on_update=lambda *args: updates.append(args),
    )
    await client.start()
    await client.get_vehicles()
    client.start_push()
    await _until(lambda: client.push_connected)

    # the connection drops while the car is still working on the command
    unlock = asyncio.create_task(client.execute(VIN, Command.UNLOCK))
    await _until(lambda: client._waiters)
    broker.drop()
    await _until(lambda: len(broker.connects) == 2 and client.push_connected)
    await unlock
    broker.drop()
    await _until(lambda: len(broker.connects) == 3 and client.push_connected)
    assert [item["commandType"] for item in cloud.commands()] == ["OPENDOOR"]
    assert cloud.logins == 1

    # and the new connection delivers, once
    message = {"event": "vehicleInfo", "vin": VIN, "data": {"respondData": cloud.realtime}}
    key = md5_hex(cloud.tokens["encryToken"])
    broker.publish(aes_encrypt_hex(json.dumps(message), key).encode())
    await _until(lambda: updates)
    assert [kind for _, kind, _ in updates] == ["realtime"]
    await client.close()
    assert not client.push_connected


async def test_repeated_refusals_renew_the_session(cloud: FakeCloud, broker: FakeBroker) -> None:
    broker.refuse = True
    client = BydClient(make_config(), cloud, ssl_context=ssl.create_default_context())
    await client.start()
    await client.get_vehicles()
    client.start_push()
    await _until(lambda: cloud.logins == 2)
    assert len(broker.connects) == 3  # not a login per refusal
    broker.refuse = False
    await _until(lambda: client.push_connected)
    await client.close()
