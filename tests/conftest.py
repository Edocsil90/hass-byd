"""Fixtures: a fake BYD cloud that speaks the real, encrypted protocol."""

from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.const import CONF_COUNTRY, CONF_PASSWORD, CONF_USERNAME
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.byd_custom.api import crypto
from custom_components.byd_custom.const import (
    CONF_CONTROL_PIN,
    CONF_DEVICE_ID,
    CONF_MQTT_ENABLED,
    DOMAIN,
)

VIN = "LGXCE4CB1R0123456"
USERNAME = "carro@example.com"
PASSWORD = "uma-password-comprida-demais"  # cut to 21 characters
PIN = "135790"
DEVICE = "0123456789ABCDEF0123456789ABCDEF"

FUNCTIONS = ["1001", "1005", "1006", "1014", "1026", "10040001", "10300002", "10300004"]


class _Content:
    def __init__(self, body: bytes) -> None:
        self._body = body

    async def iter_chunked(self, size: int):
        for start in range(0, len(self._body), size):
            yield self._body[start : start + size]


class _Response:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.headers: dict[str, str] = {}
        self.content = _Content(body)


class FakeCloud:
    """Stands in for the aiohttp session, and answers like BYD does."""

    def __init__(self) -> None:
        self.codec = crypto.BangcleCodec()
        self.codec.load()
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self.request_options: list[dict[str, Any]] = []
        self.logins = 0
        self.tokens: dict[str, str] = {}
        self.pin = PIN
        self.broker = "broker.example.com:8883"
        self.status = 200
        self.guest = False
        self.asleep = False
        #: endpoint -> codes to answer with, one per request, before behaving
        self.errors: dict[str, list[str]] = {}
        self.learn_info = {"openWindowLearnInfo": 1, "musics": "[]"}
        self.functions = list(FUNCTIONS)
        self.command_results: list[dict[str, Any]] = []
        self.realtime: dict[str, Any] = {
            "onlineState": 1,
            "time": int(time.time()),
            "elecPercent": 71,
            "enduranceMileage": 342,
            "totalMileage": 12345,
            "speed": 0,
            "powerGear": 1,
            "tempInCar": 18,
            "airRunState": 2,
            "chargeState": 15,
            "gl": -120.5,
            "leftFrontDoor": 0,
            "rightFrontDoor": 0,
            "leftFrontDoorLock": 2,
            "rightFrontDoorLock": 2,
            "leftRearDoorLock": 2,
            "rightRearDoorLock": 2,
            "leftFrontWindow": 1,
            "rightFrontWindow": 1,
            "leftFrontTirepressure": 250,
            "rightFrontTirepressure": 251,
            "leftRearTirepressure": 249,
            "rightRearTirepressure": 0,
            "tirePressUnit": 3,
            "energyConsumption": "15.2kW·h/100km",
        }
        self.hvac: dict[str, Any] = {
            "status": 2,
            "mainSettingTempNew": 22,
            "tempInCar": 18,
            "tempOutCar": 9,
            "windPosition": 0,
        }
        self.gps: dict[str, Any] = {
            "data": {"latitude": 38.7223, "longitude": -9.1393, "gpsTimeStamp": int(time.time())}
        }

    # -- helpers for the tests ---------------------------------------------

    def endpoints(self) -> list[str]:
        return [endpoint for endpoint, _, _ in self.calls]

    def commands(self) -> list[dict[str, Any]]:
        return [inner for endpoint, inner, _ in self.calls if endpoint == "/control/remoteControl"]

    # -- aiohttp interface --------------------------------------------------

    @asynccontextmanager
    async def post(self, url: str, *, data: str, headers: dict[str, str], **options: Any):
        self.request_options.append(options)
        assert url.startswith("https://dilinkappoversea-eu.byd.auto/")
        endpoint = url.removeprefix("https://dilinkappoversea-eu.byd.auto")
        outer = json.loads(self.codec.decode(json.loads(data)["request"]))
        checkcode = outer.pop("checkcode")
        assert checkcode == crypto.compute_checkcode(outer)
        if self.status != 200:
            yield _Response(self.status, b"secret server error")
            return
        answer = self._login(outer) if endpoint.endswith("/login") else self._api(endpoint, outer)
        body = json.dumps({"response": self.codec.encode(json.dumps(answer))}).encode()
        yield _Response(200, body)

    # -- server side --------------------------------------------------------

    @staticmethod
    def _seal(payload: Any, key: str) -> dict[str, Any]:
        return {"code": "0", "respondData": crypto.aes_encrypt_hex(json.dumps(payload), key)}

    def _login(self, outer: dict[str, Any]) -> dict[str, Any]:
        self.logins += 1
        assert len(outer["signKey"]) <= 21
        if errors := self.errors.get("/app/account/login"):
            return {"code": errors.pop(0), "message": "error"}
        if outer["identifier"] != USERNAME or outer["signKey"] != PASSWORD[:21]:
            return {"code": "1005", "message": f"bad login for {outer['identifier']}"}
        key = crypto.login_key(outer["signKey"])
        inner = json.loads(crypto.aes_decrypt_hex(outer["encryData"], key))
        signed = {
            **inner,
            **{
                name: outer[name]
                for name in (
                    "countryCode",
                    "functionType",
                    "identifier",
                    "identifierType",
                    "language",
                    "reqTimestamp",
                )
            },
        }
        assert outer["sign"] == crypto.sign_fields(signed, crypto.md5_hex(outer["signKey"]))
        self.tokens = {
            "userId": "987654321",
            "signToken": f"sign-token-{self.logins}",
            "encryToken": f"encry-token-{self.logins}",
            "refreshToken": f"refresh-token-{self.logins}",
        }
        return self._seal({"token": self.tokens}, key)

    def _api(self, endpoint: str, outer: dict[str, Any]) -> dict[str, Any]:
        key = crypto.md5_hex(self.tokens["encryToken"])
        try:
            inner = json.loads(crypto.aes_decrypt_hex(outer["encryData"], key))
        except crypto.BydCryptoError:
            return {"code": "1002", "message": "session expired"}
        signed = {
            **inner,
            **{
                name: outer[name]
                for name in ("countryCode", "identifier", "imeiMD5", "language", "reqTimestamp")
            },
        }
        if "userType" in outer:
            signed["userType"] = outer["userType"]
        assert outer["sign"] == crypto.sign_fields(signed, crypto.md5_hex(self.tokens["signToken"]))
        self.calls.append((endpoint, inner, outer))
        if errors := self.errors.get(endpoint):
            return {"code": errors.pop(0), "message": f"failed for {VIN}"}
        if "userType" in outer and outer["userType"] != ("1" if self.guest else "0"):
            return {"code": "1001" if self.guest else "8003", "message": "wrong user type"}
        return self._answer(endpoint, inner, key)

    def _answer(self, endpoint: str, inner: dict[str, Any], key: str) -> dict[str, Any]:
        checked = ("/control/remoteControl", "/vehicle/vehicleswitch/verifyControlPassword")
        if endpoint in checked and inner["commandPwd"] != crypto.pin_hash(self.pin):
            return {"code": "5005", "message": "wrong password"}
        payload: Any = {
            "/app/account/getAllListByUserId": lambda: [
                {
                    "vin": VIN,
                    "modelName": "BYD SEAL",
                    "brandName": "BYD",
                    "energyType": "0",
                    "tboxVersion": "3",
                    "vehicleFunLearnInfo": self.learn_info,
                }
            ],
            "/app/token/refresh": self._refresh,
            "/app/emqAuth/getEmqBrokerIp": lambda: {"emqBorker": self.broker},
            "/vehicle/vehicleswitch/getLatestConfig": lambda: {
                VIN: {"cfFixedList": [{"functionNo": number} for number in self.functions]}
            },
            "/vehicle/vehicleswitch/verifyControlPassword": lambda: {"ok": True},
            "/vehicleInfo/vehicle/vehicleRealTimeRequest": lambda: {"requestSerial": "R1"},
            "/vehicleInfo/vehicle/vehicleRealTimeResult": lambda: (
                {"onlineState": 1, "time": 0, "elecPercent": 0} if self.asleep else self.realtime
            ),
            "/control/getGpsInfo": lambda: {"requestSerial": "G1"},
            "/control/getGpsInfoResult": lambda: {"res": 1} if self.asleep else self.gps,
            "/control/getStatusNow": lambda: {"statusNow": self.hvac},
            "/control/smartCharge/homePage": lambda: {
                "elecPercent": 71,
                "chargingState": 15,
                "connectState": 0,
            },
            "/control/remoteControl": lambda: {"requestSerial": "C1", "controlState": 0},
            "/control/remoteControlResult": lambda: (
                self.command_results.pop(0) if self.command_results else {"res": 2}
            ),
        }[endpoint]()
        return self._seal(payload, key)

    def _refresh(self) -> dict[str, Any]:
        return {"newTokens": {**self.tokens}}


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations: None) -> None:
    """Let Home Assistant find the integration."""


@pytest.fixture(autouse=True)
def _no_waiting():
    """Do not wait for real between polls."""
    target = "custom_components.byd_custom.api.client"
    with (
        patch(f"{target}._READ_POLL_DELAYS", (0, 0, 0)),
        patch(f"{target}._COMMAND_POLL_DELAYS", (0, 0, 0)),
        patch(f"{target}._COMMAND_BUSY_DELAY", 0),
    ):
        yield


@pytest.fixture
def cloud():
    """Replace the HTTP session of the integration with the fake cloud."""
    fake = FakeCloud()
    target = "custom_components.byd_custom"
    with (
        patch(f"{target}.async_create_clientsession", return_value=fake),
        patch(f"{target}.config_flow.async_create_clientsession", return_value=fake),
    ):
        yield fake


@pytest.fixture
def entry() -> MockConfigEntry:
    """Return a configured account."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="BYD SEAL",
        unique_id="account",
        data={
            CONF_USERNAME: USERNAME,
            CONF_PASSWORD: PASSWORD[:21],
            CONF_CONTROL_PIN: PIN,
            CONF_COUNTRY: "PT",
            CONF_DEVICE_ID: DEVICE,
        },
        options={CONF_MQTT_ENABLED: False},
    )
