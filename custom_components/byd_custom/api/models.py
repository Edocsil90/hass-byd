"""Typed, validated state of a BYD vehicle.

Nothing coming from the cloud or MQTT is used directly. ``sanitize_payload``
bounds the size and shape of the JSON, then every dataclass field declares a
converter that checks the type and the plausible range of its value. Whatever
does not pass becomes ``None`` ("unknown"), never an exception and never a
made-up reading.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime
from enum import IntEnum, StrEnum
from typing import Any, Final, Self

from .exceptions import BydPayloadError

# --------------------------------------------------------------------------
# Payload sanitising
# --------------------------------------------------------------------------

MAX_PAYLOAD_CHARS: Final = 2_000_000
_MAX_DEPTH: Final = 12
_MAX_ITEMS: Final = 5_000
_MAX_STRING: Final = 8_192
_CONTROL_CHARS: Final = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]")


def _reject_constant(name: str) -> None:
    raise BydPayloadError(f"Non-finite number in payload: {name}")


def parse_json(text: str) -> Any:
    """Parse JSON with a size limit, refusing NaN and Infinity."""
    if len(text) > MAX_PAYLOAD_CHARS:
        raise BydPayloadError("Payload too large")
    try:
        return json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise BydPayloadError("Payload is not valid JSON") from exc


def sanitize_payload(value: Any, *, _depth: int = 0) -> Any:
    """Return a copy of *value* holding only bounded, plain JSON data."""
    if _depth > _MAX_DEPTH:
        raise BydPayloadError("Payload is nested too deeply")
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return _CONTROL_CHARS.sub("", value[:_MAX_STRING])
    if isinstance(value, Mapping):
        if len(value) > _MAX_ITEMS:
            raise BydPayloadError("Payload has too many keys")
        return {
            _CONTROL_CHARS.sub("", str(key)[:128]): sanitize_payload(item, _depth=_depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, list):
        if len(value) > _MAX_ITEMS:
            raise BydPayloadError("Payload has too many items")
        return [sanitize_payload(item, _depth=_depth + 1) for item in value]
    raise BydPayloadError(f"Unexpected type in payload: {type(value).__name__}")


# --------------------------------------------------------------------------
# Converters
# --------------------------------------------------------------------------

Converter = Callable[[Any], Any]
_MISSING_TEXT: Final = frozenset({"", "--", "nan", "null", "none"})
_NUMBER_RE: Final = re.compile(r"[+-]?[0-9]{1,15}(?:\.[0-9]{1,10})?")


def _to_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, str):
        text = value.strip()
        if text.lower() in _MISSING_TEXT or not _NUMBER_RE.fullmatch(text):
            return None
        return float(text)
    return None


def _number(low: float, high: float) -> Converter:
    def convert(value: Any) -> float | None:
        number = _to_number(value)
        return number if number is not None and low <= number <= high else None

    return convert


def _integer(low: int, high: int) -> Converter:
    def convert(value: Any) -> int | None:
        number = _to_number(value)
        if number is None or not number.is_integer() or not low <= number <= high:
            return None
        return int(number)

    return convert


def _flag(*, true: tuple[int, ...], false: tuple[int, ...]) -> Converter:
    """Map status codes to a bool; any other code means unknown."""

    def convert(value: Any) -> bool | None:
        number = _to_number(value)
        if number in true:
            return True
        if number in false:
            return False
        return None

    return convert


def _text(max_length: int = 64) -> Converter:
    def convert(value: Any) -> str | None:
        if not isinstance(value, (str, int)) or isinstance(value, bool):
            return None
        text = _CONTROL_CHARS.sub("", str(value)).strip()[:max_length]
        return None if text.lower() in _MISSING_TEXT else text

    return convert


def _timestamp(value: Any) -> datetime | None:
    """Convert an epoch in seconds or milliseconds; 0 means "no data"."""
    number = _to_number(value)
    if number is None or number <= 0:
        return None
    if number >= 1e11:
        number /= 1000
    # 2015-01-01 .. 2100-01-01
    if not 1_420_070_400 <= number <= 4_102_444_800:
        return None
    return datetime.fromtimestamp(int(number), tz=UTC)


def _consumption(leg: str) -> Converter:
    """Pick the electric ("kwh") or fuel ("l") leg of a consumption text.

    Seen in the wild: ``6.1``, ``6.1kW·h/100km``, ``6.1kW·h/100km+8.4L/100km``
    and ``(19.7kW·h+3.5L)/100km``. A figure without unit is electric unless it
    is the second of two.
    """

    def convert(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            return None
        text = str(value)[:64].replace("·", "").replace(" ", "").lower()
        if "mi" in text:  # per 100 miles: not mixed into a per-100-km statistic
            return None
        for index, part in enumerate(text.strip("(").split("+")[:2]):
            match = _NUMBER_RE.match(part)
            if match is None:
                continue
            unit = part[match.end() :]
            if unit.startswith(("kwh", "kw.h", "度")):
                found = "kwh"
            elif unit.startswith(("l", "升")):
                found = "l"
            else:
                found = "l" if index else "kwh"
            number = float(match.group())
            if found == leg and 0 <= number <= 200:
                return number
        return None

    return convert


def api(*keys: str, convert: Converter) -> Any:
    """Declare a dataclass field read from the first usable of *keys*."""
    return field(default=None, metadata={"keys": keys, "convert": convert})


class _ApiModel:
    """Mixin building a frozen dataclass from a sanitised payload."""

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> Self:
        """Validate *payload*; unknown keys are ignored."""
        values: dict[str, Any] = {}
        for item in fields(cls):  # type: ignore[arg-type]
            keys = item.metadata.get("keys")
            if keys is None:
                continue
            for key in keys:
                converted = item.metadata["convert"](payload.get(key))
                if converted is not None:
                    values[item.name] = converted
                    break
        return cls(**values)

    def patched(self, partial: Self) -> Self:
        """Return a copy with every known field of *partial* applied."""
        updates = {
            item.name: value
            for item in fields(self)  # type: ignore[arg-type]
            if (value := getattr(partial, item.name)) is not None
        }
        return replace(self, **updates)  # type: ignore[type-var]


# --------------------------------------------------------------------------
# Vehicle and capabilities
# --------------------------------------------------------------------------


class EnergyType(IntEnum):
    """Powertrain."""

    EV = 0
    ICE = 1
    HYBRID = 2


PERMISSION_CONTROL: Final = "21"
PERMISSION_LOCATION: Final = "31"

_VIN_RE: Final = re.compile(r"[A-HJ-NPR-Z0-9]{17}")


def _permission_codes(node: Any) -> set[str]:
    codes: set[str] = set()
    if isinstance(node, list):
        for item in node:
            codes |= _permission_codes(item)
    elif isinstance(node, dict):
        if code := str(node.get("code") or ""):
            codes.add(code)
        codes |= _permission_codes(node.get("children") or node.get("childList"))
    return codes


@dataclass(frozen=True, slots=True)
class Vehicle:
    """A vehicle the account can reach."""

    vin: str = field(repr=False)
    model_name: str = "BYD"
    brand_name: str = "BYD"
    energy_type: EnergyType = EnergyType.EV
    tbox_version: str | None = None
    is_guest: bool = False
    permissions: frozenset[str] = frozenset()
    learn_info: Mapping[str, int] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> Vehicle | None:
        """Build a vehicle, or return ``None`` when the VIN is not valid."""
        vin = str(payload.get("vin") or "").strip().upper()
        if not _VIN_RE.fullmatch(vin):
            return None
        energy = _integer(0, 2)(payload.get("energyType"))
        empower_type = _to_number(payload.get("empowerType"))
        learn = payload.get("vehicleFunLearnInfo")
        to_flag = _integer(-1, 1_000)
        return cls(
            vin=vin,
            model_name=_text()(payload.get("modelName")) or "BYD",
            brand_name=_text()(payload.get("brandName")) or "BYD",
            energy_type=EnergyType(energy) if energy is not None else EnergyType.EV,
            tbox_version=_text(32)(payload.get("tboxVersion")),
            is_guest=bool(payload.get("empowerId"))
            or (empower_type is not None and empower_type < 0),
            permissions=frozenset(_permission_codes(payload.get("rangeDetailList"))),
            learn_info={
                key: flag
                for key, value in (learn.items() if isinstance(learn, dict) else ())
                if (flag := to_flag(value)) is not None
            },
        )

    def has_permission(self, code: str) -> bool:
        """Return whether the account holds a "Family and friends" permission.

        Owners hold them all. A guest whose permission list is missing gets the
        benefit of the doubt: the cloud enforces the permission anyway.
        """
        return not self.is_guest or not self.permissions or code in self.permissions


class Command(StrEnum):
    """Remote commands (``commandType`` on the wire)."""

    LOCK = "LOCKDOOR"
    UNLOCK = "OPENDOOR"
    CLIMATE_START = "OPENAIR"
    CLIMATE_STOP = "CLOSEAIR"
    WINDOWS_OPEN = "OPENWINDOW"
    WINDOWS_CLOSE = "CLOSEWINDOW"
    SEAT_CLIMATE = "VENTILATIONHEATING"
    BATTERY_HEAT = "BATTERYHEAT"


#: Commands that give physical access to the car. The PIN is checked against
#: the cloud again immediately before each one.
CRITICAL_COMMANDS: Final = frozenset({Command.UNLOCK, Command.WINDOWS_OPEN})

_REQUIRED_FUNCTIONS: Final[Mapping[str, frozenset[str]]] = {
    "lock": frozenset({"1005"}),
    "unlock": frozenset({"1006"}),
    "climate": frozenset({"1001", "10300001", "1015"}),
    "windows": frozenset({"1026"}),
    "battery_heat": frozenset({"10300002", "10100001", "10100002"}),
    "steering_wheel_heat": frozenset({"10030010", "10300004"}),
    "location": frozenset({"1014"}),
    "tire_pressure": frozenset({"10040001"}),
}

_COMMAND_CAPABILITY: Final[Mapping[Command, str]] = {
    Command.LOCK: "lock",
    Command.UNLOCK: "unlock",
    Command.CLIMATE_START: "climate",
    Command.CLIMATE_STOP: "climate",
    Command.WINDOWS_OPEN: "windows",
    Command.WINDOWS_CLOSE: "windows",
    Command.SEAT_CLIMATE: "steering_wheel_heat",
    Command.BATTERY_HEAT: "battery_heat",
}


def _function_numbers(node: Any) -> set[str]:
    numbers: set[str] = set()
    if isinstance(node, list):
        for item in node:
            numbers |= _function_numbers(item)
    elif isinstance(node, dict):
        if number := str(node.get("functionNo") or ""):
            numbers.add(number)
        numbers |= _function_numbers(node.get("cfFixedSecondLevelList"))
    return numbers


@dataclass(frozen=True, slots=True)
class Capabilities:
    """What the car declares it can do.

    ``functions`` is ``None`` when the cloud did not tell.
    """

    functions: frozenset[str] | None = None

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> Capabilities:
        """Build from one entry of ``getLatestConfig``."""
        return cls(frozenset(_function_numbers(payload.get("cfFixedList"))))

    def supports(self, feature: str, *, default: bool) -> bool:
        """Return whether *feature* is declared, or *default* when unknown."""
        if self.functions is None:
            return default
        return not self.functions.isdisjoint(_REQUIRED_FUNCTIONS[feature])

    def allows(self, command: Command) -> bool:
        """Return False only when the car is known not to accept *command*."""
        return self.supports(_COMMAND_CAPABILITY[command], default=True)

    @property
    def dedicated_battery_heat(self) -> bool:
        """Whether battery heating has its own endpoint on this car."""
        functions = self.functions or frozenset()
        return "10300002" not in functions and not functions.isdisjoint({"10100001", "10100002"})


# --------------------------------------------------------------------------
# Telemetry
# --------------------------------------------------------------------------

_DOOR = _flag(true=(1,), false=(0,))
_WINDOW = _flag(true=(2,), false=(1,))
_LOCK = _flag(true=(2,), false=(1,))  # 0 is "unknown", sent while asleep
_SEAT = _integer(1, 3)  # 1 off, 2 low, 3 high
_WHEEL = _flag(true=(-1, 2), false=(1,))
_TEMPERATURE = _number(-60, 90)  # the sentinel is -129
_KM = _number(0, 3_000_000)
_PRESSURE = _number(0, 1_000)


class PressureUnit(IntEnum):
    """Unit of the tire pressures."""

    BAR = 1
    PSI = 2
    KPA = 3


class ChargeState(IntEnum):
    """Charging state reported by the car."""

    NOT_CHARGING = 0
    CHARGING = 1
    WAITING = 9
    IDLE = 15


def _pressure_unit(value: Any) -> PressureUnit | None:
    number = _integer(1, 3)(value)
    return PressureUnit(number) if number is not None else None


def _charge_state(value: Any) -> ChargeState | None:
    number = _to_number(value)
    return ChargeState(int(number)) if number in tuple(ChargeState) else None


@dataclass(frozen=True, slots=True)
class SeatClimate(_ApiModel):
    """Seat and steering wheel levels, shared by telemetry and HVAC status."""

    main_seat_heat: int | None = api("mainSeatHeatState", convert=_SEAT)
    main_seat_ventilation: int | None = api("mainSeatVentilationState", convert=_SEAT)
    copilot_seat_heat: int | None = api("copilotSeatHeatState", convert=_SEAT)
    copilot_seat_ventilation: int | None = api("copilotSeatVentilationState", convert=_SEAT)
    rear_left_heat: int | None = api("lrSeatHeatState", convert=_SEAT)
    rear_left_ventilation: int | None = api("lrSeatVentilationState", convert=_SEAT)
    rear_right_heat: int | None = api("rrSeatHeatState", convert=_SEAT)
    rear_right_ventilation: int | None = api("rrSeatVentilationState", convert=_SEAT)
    # "stearing" is how the cloud spells it
    steering_wheel_heat: bool | None = api(
        "steeringWheelHeatState", "stearingWheelHeatState", convert=_WHEEL
    )


@dataclass(frozen=True, slots=True)
class Realtime(SeatClimate):
    """Telemetry of the car."""

    online: bool | None = api("onlineState", convert=_flag(true=(1, 2, 3), false=(0,)))
    timestamp: datetime | None = api("time", "timestamp", convert=_timestamp)

    # battery and range
    elec_percent: float | None = api("elecPercent", convert=_number(0, 100))
    endurance_mileage: float | None = api("enduranceMileage", convert=_number(0, 3_000))
    total_mileage: float | None = api("totalMileage", convert=_KM)
    oil_percent: float | None = api("oilPercent", convert=_number(0, 100))
    oil_endurance: float | None = api("oilEndurance", convert=_number(0, 3_000))

    # power: "gl" in W, positive while charging; "rate" in kW, opposite sign
    battery_power: float | None = api("gl", convert=_number(-1_000_000, 1_000_000))
    charge_state: ChargeState | None = api("chargeState", convert=_charge_state)
    remaining_hours: int | None = api("remainingHours", convert=_integer(0, 99))
    remaining_minutes: int | None = api("remainingMinutes", convert=_integer(0, 59))
    battery_heating: bool | None = api("batteryHeatState", convert=_DOOR)

    # driving
    speed: float | None = api("speed", convert=_number(0, 400))
    power_gear: int | None = api("powerGear", convert=_integer(1, 3))  # 1 off, 2 starting, 3 on

    # climate
    temp_in_car: float | None = api("tempInCar", convert=_TEMPERATURE)
    ac_running: bool | None = api("airRunState", convert=_flag(true=(1,), false=(2,)))

    # doors
    left_front_door: bool | None = api("leftFrontDoor", convert=_DOOR)
    right_front_door: bool | None = api("rightFrontDoor", convert=_DOOR)
    left_rear_door: bool | None = api("leftRearDoor", convert=_DOOR)
    right_rear_door: bool | None = api("rightRearDoor", convert=_DOOR)
    trunk_lid: bool | None = api("trunkLid", "backCover", convert=_DOOR)
    forehold: bool | None = api("forehold", convert=_DOOR)

    # locks
    left_front_door_lock: bool | None = api("leftFrontDoorLock", convert=_LOCK)
    right_front_door_lock: bool | None = api("rightFrontDoorLock", convert=_LOCK)
    left_rear_door_lock: bool | None = api("leftRearDoorLock", convert=_LOCK)
    right_rear_door_lock: bool | None = api("rightRearDoorLock", convert=_LOCK)

    # windows
    left_front_window: bool | None = api("leftFrontWindow", convert=_WINDOW)
    right_front_window: bool | None = api("rightFrontWindow", convert=_WINDOW)
    left_rear_window: bool | None = api("leftRearWindow", convert=_WINDOW)
    right_rear_window: bool | None = api("rightRearWindow", convert=_WINDOW)
    skylight: bool | None = api("skylight", convert=_WINDOW)

    # tires
    left_front_tire_pressure: float | None = api(
        "leftFrontTirepressure", "leftFrontTirePressure", convert=_PRESSURE
    )
    right_front_tire_pressure: float | None = api(
        "rightFrontTirepressure", "rightFrontTirePressure", convert=_PRESSURE
    )
    left_rear_tire_pressure: float | None = api(
        "leftRearTirepressure", "leftRearTirePressure", convert=_PRESSURE
    )
    right_rear_tire_pressure: float | None = api(
        "rightRearTirepressure", "rightRearTirePressure", convert=_PRESSURE
    )
    tire_pressure_unit: PressureUnit | None = api("tirePressUnit", convert=_pressure_unit)

    # consumption, per 100 km
    last_50km_ev: float | None = api("energyConsumption", convert=_consumption("kwh"))
    last_50km_fuel: float | None = api("energyConsumption", convert=_consumption("l"))
    lifetime_ev: float | None = api("totalConsumptionEn", convert=_consumption("kwh"))
    lifetime_fuel: float | None = api("totalConsumptionEn", convert=_consumption("l"))

    @property
    def is_locked(self) -> bool | None:
        """Whether all doors are locked, ``None`` when the car did not say."""
        known = [
            lock
            for lock in (
                self.left_front_door_lock,
                self.right_front_door_lock,
                self.left_rear_door_lock,
                self.right_rear_door_lock,
            )
            if lock is not None
        ]
        return all(known) if known else None

    @property
    def any_door_open(self) -> bool | None:
        """Whether a door, the trunk or the hood is open."""
        return _any_known(
            self.left_front_door,
            self.right_front_door,
            self.left_rear_door,
            self.right_rear_door,
            self.trunk_lid,
            self.forehold,
        )

    @property
    def any_window_open(self) -> bool | None:
        """Whether a window or the sunroof is open."""
        return _any_known(
            self.left_front_window,
            self.right_front_window,
            self.left_rear_window,
            self.right_rear_window,
            self.skylight,
        )

    @property
    def is_on(self) -> bool:
        """Whether the car is switched on."""
        return self.power_gear in (2, 3)

    @property
    def is_charging(self) -> bool | None:
        """Whether the car is charging."""
        if self.charge_state is None:
            return None
        return self.charge_state is ChargeState.CHARGING

    @property
    def remaining_charge_minutes(self) -> int | None:
        """Minutes until fully charged."""
        if self.remaining_hours is None or self.remaining_minutes is None:
            return None
        return self.remaining_hours * 60 + self.remaining_minutes


def _any_known(*values: bool | None) -> bool | None:
    known = [value for value in values if value is not None]
    return any(known) if known else None


# A sleeping car answers with zeros in these; the last reading is kept instead.
_KEEP_WHEN_ZERO: Final = (
    "elec_percent",
    "endurance_mileage",
    "total_mileage",
    "oil_percent",
    "oil_endurance",
    "left_front_tire_pressure",
    "right_front_tire_pressure",
    "left_rear_tire_pressure",
    "right_rear_tire_pressure",
)
# Published over MQTT, but often missing from the HTTP answer.
_KEEP_WHEN_NONE: Final = ("last_50km_ev", "last_50km_fuel", "lifetime_ev", "lifetime_fuel")


def merge_realtime(previous: Realtime | None, new: Realtime, *, partial: bool = False) -> Realtime:
    """Merge a new reading into the last one.

    A *partial* push only touches the fields it carries. A full answer replaces
    everything except the placeholders a sleeping car sends.
    """
    old = previous or Realtime()
    result = old.patched(new) if partial else new
    updates: dict[str, Any] = {
        name: getattr(old, name) for name in _KEEP_WHEN_ZERO if not getattr(result, name)
    }
    updates.update(
        (name, getattr(old, name)) for name in _KEEP_WHEN_NONE if getattr(result, name) is None
    )
    # All-zero pressures come with a default unit that must not relabel the old ones.
    if not any(
        (
            new.left_front_tire_pressure,
            new.right_front_tire_pressure,
            new.left_rear_tire_pressure,
            new.right_rear_tire_pressure,
        )
    ):
        updates["tire_pressure_unit"] = old.tire_pressure_unit
    return replace(result, **updates)


def is_realtime_ready(payload: Mapping[str, Any]) -> bool:
    """Tell a real reading from the placeholder of a sleeping car."""
    if not payload or _to_number(payload.get("onlineState")) == 0:
        return False
    return any(
        (_to_number(payload.get(key)) or 0) > 0
        for key in (
            "time",
            "enduranceMileage",
            "leftFrontTirepressure",
            "rightFrontTirepressure",
            "leftRearTirepressure",
            "rightRearTirepressure",
        )
    )


# --------------------------------------------------------------------------
# Climate
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Hvac(SeatClimate):
    """Status of the climate control."""

    is_on: bool | None = api("status", convert=_flag(true=(1,), false=(2,)))
    # the A/C button, which keeps its setting while the climate is off
    ac_switch: bool | None = api("acSwitch", convert=_flag(true=(2,), false=(1,)))
    manual: bool | None = api("airConditioningMode", convert=_flag(true=(2,), false=(0, 1)))
    wind_mode: int | None = api("windMode", convert=_integer(1, 5))
    fan_level: int | None = api("windPosition", convert=_integer(1, 7))
    cycle_mode: int | None = api("cycleChoice", "cycleModel", convert=_integer(1, 2))
    target_temperature: float | None = api("mainSettingTempNew", convert=_number(10, 40))
    temp_in_car: float | None = api("tempInCar", convert=_TEMPERATURE)
    temp_out_car: float | None = api("tempOutCar", convert=_TEMPERATURE)
    range_min: float | None = api("vdeTempRangeMin", convert=_number(5, 30))
    range_max: float | None = api("vdeTempRangeMax", convert=_number(20, 45))
    pm25: float | None = api("pm", convert=_number(0, 2_000))

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> Self:
        """Validate an HVAC status, unwrapping ``statusNow``."""
        nested = payload.get("statusNow")
        data = nested if isinstance(nested, Mapping) else payload
        # called on the slots dataclass, so super() needs the explicit form
        hvac = super(Hvac, cls).from_payload(data)
        if not hvac.temp_in_car and not hvac.temp_out_car and not hvac.pm25:
            # all sensors at zero: placeholder of a sleeping climate unit
            hvac = replace(hvac, temp_in_car=None, temp_out_car=None, pm25=None)
        return hvac

    @property
    def temperature_offset(self) -> float:
        """Offset between degrees Celsius and BYD's 1-17 scale."""
        if self.range_min is None or self.range_max is None:
            return DEFAULT_TEMPERATURE_OFFSET
        if not 0 < self.range_max - self.range_min <= 16:
            return DEFAULT_TEMPERATURE_OFFSET
        return self.range_min - 1


DEFAULT_TEMPERATURE_OFFSET: Final = 14.0  # 15-31 °C
CLIMATE_DURATIONS: Final = (10, 15, 20, 25, 30)
_DEFAULT_MANUAL_VENTS: Final = 2  # face and feet
CYCLE_FRESH: Final = 1
CYCLE_RECIRCULATE: Final = 2


def climate_start_params(
    temperature: float,
    duration: int,
    hvac: Hvac | None,
    *,
    fan_level: int | None = None,
) -> dict[str, Any]:
    """Return the ``OPENAIR`` parameters.

    ``OPENAIR`` resends every setting, so those of a running session have to be
    repeated or the car would reset them. When only the temperature changes,
    ``airSet`` 14 adjusts it without restarting the automatic shut-off timer.
    """
    if duration not in CLIMATE_DURATIONS:
        raise ValueError(f"Unsupported climate duration: {duration}")
    if fan_level is not None and not 1 <= fan_level <= 7:
        raise ValueError(f"Unsupported fan level: {fan_level}")
    offset = hvac.temperature_offset if hvac is not None else DEFAULT_TEMPERATURE_OFFSET
    scale = round(temperature - offset)
    if not 1 <= scale <= 17:
        raise ValueError(f"Temperature out of range: {temperature}")

    air_set: str | None = None
    manual = fan_level is not None
    vents = _DEFAULT_MANUAL_VENTS
    cycle_mode = CYCLE_RECIRCULATE
    fan_only = False
    if hvac is not None and hvac.is_on:
        if fan_level in (None, hvac.fan_level):
            air_set = "14"
        if hvac.manual:
            manual = True
            vents = hvac.wind_mode or vents
            fan_only = hvac.ac_switch is False
        fan_level = fan_level or hvac.fan_level
        cycle_mode = hvac.cycle_mode or cycle_mode
    # manual mode without a level leaves the fan at its lowest
    manual = manual and fan_level is not None

    params: dict[str, Any] = {
        "mainSettingTemp": scale,
        "copilotSettingTemp": scale,
        "cycleMode": cycle_mode,
        "timeSpan": CLIMATE_DURATIONS.index(duration) + 1,
        "remoteMode": 4,
        "airAccuracy": 1,
        "airConditioningMode": 2 if manual else 1,
        "airSet": air_set,
    }
    if fan_level is not None:
        params["windLevel"] = fan_level
    if manual:
        params["windMode"] = vents
        if fan_only:
            params["acSwitch"] = 1
    return params


def steering_heat_params(
    turn_on: bool, hvac: Hvac | None, realtime: Realtime | None
) -> dict[str, Any]:
    """Return the ``VENTILATIONHEATING`` parameters for the steering wheel.

    The command carries every seat, so the current levels are sent back. The
    command scale is inverted: 1 high, 2 low, 3 off, 0 leave alone.
    """

    def level(name: str) -> int:
        for source in (hvac, realtime):
            value = getattr(source, name, None)
            if value is not None:
                return 4 - value
        return 0

    return {
        "chairType": "5",
        "remoteMode": 1,
        "mainHeat": level("main_seat_heat"),
        "mainVentilation": level("main_seat_ventilation"),
        "copilotHeat": level("copilot_seat_heat"),
        "copilotVentilation": level("copilot_seat_ventilation"),
        "lrSeatHeatState": level("rear_left_heat"),
        "lrSeatVentilationState": level("rear_left_ventilation"),
        "rrSeatHeatState": level("rear_right_heat"),
        "rrSeatVentilationState": level("rear_right_ventilation"),
        "lrThirdHeatState": 0,
        "lrThirdVentilationState": 0,
        "rrThirdHeatState": 0,
        "rrThirdVentilationState": 0,
        "steeringWheelHeatState": 1 if turn_on else 3,
    }


# --------------------------------------------------------------------------
# Position and charging
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Gps(_ApiModel):
    """Position of the car. The coordinates are kept out of ``repr``."""

    latitude: float | None = field(
        default=None,
        repr=False,
        metadata={"keys": ("latitude",), "convert": _number(-90, 90)},
    )
    longitude: float | None = field(
        default=None,
        repr=False,
        metadata={"keys": ("longitude",), "convert": _number(-180, 180)},
    )
    speed: float | None = api("speed", convert=_number(0, 400))
    direction: float | None = api("direction", convert=_number(0, 360))
    timestamp: datetime | None = api("gpsTimeStamp", convert=_timestamp)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> Self:
        """Validate a position, unwrapping ``data``."""
        nested = payload.get("data")
        merged = {**payload, **nested} if isinstance(nested, Mapping) else payload
        return super(Gps, cls).from_payload(merged)

    @property
    def is_valid(self) -> bool:
        """Whether there is a fix. (0, 0) is what a car without one reports."""
        if self.latitude is None or self.longitude is None:
            return False
        return abs(self.latitude) >= 0.1 or abs(self.longitude) >= 0.1


@dataclass(frozen=True, slots=True)
class Charging(_ApiModel):
    """Charging status, from its own endpoint."""

    soc: float | None = api("soc", "elecPercent", convert=_number(0, 100))
    state: ChargeState | None = api("chargingState", convert=_charge_state)
    connected: bool | None = api("connectState", convert=_flag(true=(1, 2, 3), false=(0,)))
    charge_power: float | None = api("chargePower", convert=_number(0, 1_000))
    updated: datetime | None = api("updateTime", "time", convert=_timestamp)


@dataclass(frozen=True, slots=True)
class VehicleState:
    """Everything known about one vehicle."""

    realtime: Realtime | None = None
    hvac: Hvac | None = None
    gps: Gps | None = None
    charging: Charging | None = None

    @property
    def climate_on(self) -> bool | None:
        """Whether the climate runs, from the best source available."""
        if self.hvac is not None and self.hvac.is_on is not None:
            return self.hvac.is_on
        return self.realtime.ac_running if self.realtime is not None else None
