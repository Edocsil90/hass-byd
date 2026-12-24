"""Nothing private may reach a log or a dump."""

import logging

import pytest

from custom_components.byd_custom.api.exceptions import BydError
from custom_components.byd_custom.api.redaction import (
    REDACTED,
    get_logger,
    redact_sensitive_data,
    redact_text,
    register_secrets,
    unregister_secrets,
)

from .conftest import VIN


def test_by_key() -> None:
    data = {
        "password": "x",
        "Control_PIN": "123456",
        "commandPwd": "abc",
        "signToken": "t",
        "vin": VIN,
        "latitude": 38.7,
        "nested": [{"longitude": -9.1, "elecPercent": 50}],
        VIN: {"functionNo": "1005"},
        "encryData": "00",
        "code": "1002",
        "pin": None,
    }
    clean = redact_sensitive_data(data)
    text = repr(clean)
    assert VIN not in text
    assert "38.7" not in text
    assert "-9.1" not in text
    assert clean["password"] == clean["Control_PIN"] == clean["commandPwd"] == REDACTED
    assert clean["nested"][0]["elecPercent"] == 50
    assert clean["code"] == "1002"  # a status, not a secret
    assert clean["pin"] is None
    assert redact_sensitive_data({"code": "123456"})["code"] == REDACTED
    assert data["password"] == "x"  # the original is untouched


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        (f"car {VIN} is asleep", VIN),
        (f"car {VIN.lower()}", VIN.lower()),
        ("login of ana.silva+byd@example.pt failed", "ana.silva"),
        ("password=hunter2", "hunter2"),
        ('{"commandPwd": "E10ADC39", "a": 1}', "E10ADC39"),
        ("at 38.7223, -9.1393 now", "38.7223"),
        ("latitude: 38.7", "38.7"),
        ("key E10ADC3949BA59ABBE56E057F20F883E", "E10ADC39"),
        ("blob QWxhZGRpbjpvcGVuIHNlc2FtZSBhbmQgbW9yZSB0ZXh0IGhlcmU5", "QWxh"),
    ],
)
def test_by_pattern(text: str, secret: str) -> None:
    assert secret not in redact_text(text)
    assert REDACTED in redact_text(text)


@pytest.mark.parametrize(
    "text",
    [
        "/vehicleInfo/vehicle/vehicleRealTimeRequest failed: code=1008",
        "File /config/custom_components/byd_custom/api/client.py, line 512",
        "/usr/local/lib/python3.14/site-packages/homeassistant/helpers/update_coordinator",
        "Token refresh failed, logging in again: timeout",
        "elecPercent 71, 342 km",
    ],
)
def test_useful_text_survives(text: str) -> None:
    assert redact_text(text) == text


def test_logger_redacts_everything(caplog: pytest.LogCaptureFixture) -> None:
    logger = get_logger("custom_components.byd_custom.test")
    caplog.set_level(logging.DEBUG)
    added = register_secrets(["s3cr3t-token", None, "ab"])
    assert added == ("s3cr3t-token",)
    logger.debug("token %s of %s", "s3cr3t-token", VIN)
    try:
        raise ValueError(f"boom {VIN}")
    except ValueError:
        logger.exception("failed")
    unregister_secrets(added)
    assert VIN not in caplog.text
    assert "s3cr3t-token" not in caplog.text
    assert "ValueError: boom" in caplog.text
    assert redact_text("s3cr3t-token") == "s3cr3t-token"


def test_exceptions_are_redacted() -> None:
    assert VIN not in str(BydError(f"failed for {VIN}"))
