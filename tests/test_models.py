"""Validation of what comes from the cloud."""

import json
import math

import pytest

from custom_components.byd_custom.api.exceptions import BydPayloadError
from custom_components.byd_custom.api.models import (
    Capabilities,
    Charging,
    Gps,
    Hvac,
    PressureUnit,
    Realtime,
    Vehicle,
    climate_start_params,
    is_realtime_ready,
    merge_realtime,
    parse_json,
    sanitize_payload,
    steering_heat_params,
)

from .conftest import VIN


@pytest.mark.parametrize(
    "text", ["", "{", "NaN", '{"a": Infinity}', "[" * 100_000, "x" * 2_000_001]
)
def test_bad_json(text: str) -> None:
    with pytest.raises(BydPayloadError):
        parse_json(text)


def test_sanitize() -> None:
    assert sanitize_payload({"a\x00": "b\x07\u202ec", "n": [1, 1.5, True, None]}) == {
        "a": "bc",
        "n": [1, 1.5, True, None],
    }
    assert sanitize_payload(math.inf) is None
    assert len(sanitize_payload("x" * 100_000)) == 8_192
    for bad in ({str(i): 1 for i in range(5_001)}, [0] * 5_001, {"a": object()}):
        with pytest.raises(BydPayloadError):
            sanitize_payload(bad)


@pytest.mark.parametrize(
    "value",
    [
        "--",
        "",
        None,
        True,
        [],
        {},
        "abc",
        -1,
        101,
        "1e5",
        "__import__('os')",
        "50; drop table",
        "\u0665",
    ],
)
def test_implausible_values_are_unknown(value: object) -> None:
    assert Realtime.from_payload({"elecPercent": value}).elec_percent is None


def test_status_codes() -> None:
    data = Realtime.from_payload(
        {
            "leftFrontDoorLock": 0,
            "rightFrontDoorLock": "2",
            "leftFrontWindow": 2,
            "backCover": 1,
            "tempInCar": -129,
            "stearingWheelHeatState": -1,
            "chargeState": 77,
            "tirePressUnit": 9,
        }
    )
    assert data.is_locked is True  # only one door said something
    assert data.any_window_open is True
    assert data.any_door_open is True
    assert data.temp_in_car is None
    assert data.steering_wheel_heat is True
    assert data.is_charging is None
    assert data.tire_pressure_unit is None
    assert Realtime().is_locked is None
    assert Realtime().any_door_open is None


@pytest.mark.parametrize(
    ("text", "electric", "fuel"),
    [
        ("6.1", 6.1, None),
        ("6.1kW·h/100km", 6.1, None),
        ("6.1kW·h/100km+8.4L/100km", 6.1, 8.4),
        ("(19.7kW·h+3.5L)/100km", 19.7, 3.5),
        ("6.1+8.4", 6.1, 8.4),
        ("8.4L/100km", None, 8.4),
        ("--", None, None),
        ("30kWh/100miles", None, None),
        ("kW·h/100km", None, None),
    ],
)
def test_consumption(text: str, electric: float | None, fuel: float | None) -> None:
    data = Realtime.from_payload({"energyConsumption": text})
    assert (data.last_50km_ev, data.last_50km_fuel) == (electric, fuel)


def test_merge() -> None:
    old = Realtime.from_payload(
        {
            "elecPercent": 50,
            "leftFrontTirepressure": 36,
            "tirePressUnit": 2,
            "leftFrontDoorLock": 2,
            "energyConsumption": "15",
        }
    )
    # a parked car: zeros for the readings, "unknown" for the locks
    new = merge_realtime(
        old,
        Realtime.from_payload(
            {
                "elecPercent": 0,
                "leftFrontTirepressure": 0,
                "tirePressUnit": 3,
                "leftFrontDoorLock": 0,
            }
        ),
    )
    assert new.elec_percent == 50
    assert new.left_front_tire_pressure == 36
    assert new.tire_pressure_unit is PressureUnit.PSI
    assert new.last_50km_ev == 15
    assert new.is_locked is None  # a stale lock state would be dangerous
    pushed = merge_realtime(old, Realtime.from_payload({"leftFrontDoor": 1}), partial=True)
    assert pushed.any_door_open is True
    assert pushed.is_locked is True
    assert pushed.elec_percent == 50


def test_ready() -> None:
    assert not is_realtime_ready({})
    assert not is_realtime_ready({"onlineState": 0, "time": 1})
    assert not is_realtime_ready({"onlineState": 1, "time": 0})
    assert is_realtime_ready({"onlineState": 1, "time": "1"})


def test_vehicle() -> None:
    for bad in ({}, {"vin": "short"}, {"vin": "LGXCE4CB1R01234/6"}, {"vin": None}):
        assert Vehicle.from_payload(bad) is None
    guest = Vehicle.from_payload(
        {
            "vin": VIN,
            "empowerId": 7,
            "rangeDetailList": [{"code": "2", "childList": [{"code": "21"}]}],
        }
    )
    assert guest is not None
    assert guest.is_guest
    assert guest.has_permission("21")
    assert not guest.has_permission("31")
    owner = Vehicle.from_payload({"vin": VIN.lower()})
    assert owner is not None
    assert owner.has_permission("31")


def test_capabilities() -> None:
    nested = {
        "cfFixedList": [{"functionNo": "1", "cfFixedSecondLevelList": [{"functionNo": 10100001}]}]
    }
    capabilities = Capabilities.from_payload(nested)
    assert capabilities.supports("battery_heat", default=False)
    assert capabilities.dedicated_battery_heat
    assert not capabilities.supports("lock", default=True)
    assert Capabilities().supports("lock", default=True)


def test_gps() -> None:
    assert not Gps.from_payload({"data": {"latitude": 0, "longitude": 0}}).is_valid
    assert not Gps.from_payload({"latitude": 91, "longitude": 1}).is_valid
    assert not Gps.from_payload({"latitude": 38.7}).is_valid
    assert Gps.from_payload({"latitude": "38.7", "longitude": "-9.1"}).is_valid


def test_hvac_placeholder() -> None:
    asleep = Hvac.from_payload({"statusNow": {"tempInCar": 0, "tempOutCar": 0, "status": 2}})
    assert asleep.temp_in_car is None
    assert asleep.is_on is False
    freezing = Hvac.from_payload({"tempInCar": 3, "tempOutCar": 0})
    assert freezing.temp_out_car == 0


def test_climate_params() -> None:
    fresh = climate_start_params(21, 15, None)
    assert fresh["mainSettingTemp"] == 7
    assert fresh["timeSpan"] == 2
    assert fresh["airSet"] is None
    running = Hvac.from_payload({"status": 1, "windPosition": 4, "cycleChoice": 1})
    adjusted = climate_start_params(24, 15, running)
    assert adjusted["airSet"] == "14"
    assert adjusted["windLevel"] == 4
    assert adjusted["cycleMode"] == 1
    han = Hvac.from_payload({"vdeTempRangeMin": 17, "vdeTempRangeMax": 33})
    assert climate_start_params(21, 15, han)["mainSettingTemp"] == 5
    for arguments in ((14, 15, None), (32, 15, None), (21, 12, None)):
        with pytest.raises(ValueError, match=r"range|duration"):
            climate_start_params(*arguments)


def test_steering_params_keep_the_seats() -> None:
    hvac = Hvac.from_payload({"mainSeatHeatState": 3})
    realtime = Realtime.from_payload({"copilotSeatHeatState": 1})
    params = steering_heat_params(True, hvac, realtime)
    assert (params["mainHeat"], params["copilotHeat"], params["lrSeatHeatState"]) == (1, 3, 0)
    assert params["steeringWheelHeatState"] == 1
    assert json.dumps(params)


def test_charging() -> None:
    assert Charging.from_payload({"elecPercent": 80, "connectState": -1}).connected is None
