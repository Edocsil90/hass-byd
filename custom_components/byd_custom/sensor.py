"""Sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfEnergyDistance,
    UnitOfLength,
    UnitOfPower,
    UnitOfPressure,
    UnitOfSpeed,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import Charging, Gps, Hvac, Realtime, Vehicle, VehicleState
from .api.models import ChargeState, EnergyType, PressureUnit
from .coordinator import BydConfigEntry, BydCoordinator
from .entity import BydEntity

PARALLEL_UPDATES = 0

type SensorValue = str | int | float | datetime | None

_PRESSURE_UNITS = {
    PressureUnit.BAR: UnitOfPressure.BAR,
    PressureUnit.PSI: UnitOfPressure.PSI,
    PressureUnit.KPA: UnitOfPressure.KPA,
}
_LITERS_PER_100_KM = "L/100km"


def _is_hybrid(vehicle: Vehicle) -> bool:
    return vehicle.energy_type is not EnergyType.EV


@dataclass(frozen=True, kw_only=True)
class BydSensorDescription(SensorEntityDescription):
    """Description of a sensor. ``key`` names the translation."""

    suffix: str
    value_fn: Callable[[VehicleState], SensorValue]
    exists_fn: Callable[[BydCoordinator], bool] = lambda _: True
    #: Show the last known value after a restart: slow-moving readings that a
    #: sleeping car does not repeat.
    restore: bool = False


def _realtime(read: Callable[[Realtime], SensorValue]) -> Callable[[VehicleState], SensorValue]:
    return lambda state: read(state.realtime) if state.realtime is not None else None


def _hvac(read: Callable[[Hvac], SensorValue]) -> Callable[[VehicleState], SensorValue]:
    return lambda state: read(state.hvac) if state.hvac is not None else None


def _charging(read: Callable[[Charging], SensorValue]) -> Callable[[VehicleState], SensorValue]:
    return lambda state: read(state.charging) if state.charging is not None else None


def _gps(read: Callable[[Gps], SensorValue]) -> Callable[[VehicleState], SensorValue]:
    return lambda state: read(state.gps) if state.gps is not None else None


def _tire(key: str, read: Callable[[Realtime], SensorValue]) -> BydSensorDescription:
    return BydSensorDescription(
        key=key,
        suffix=f"realtime_{key}",
        native_unit_of_measurement=UnitOfPressure.KPA,
        device_class=SensorDeviceClass.PRESSURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_realtime(read),
        exists_fn=lambda c: c.capabilities.supports("tire_pressure", default=True),
        restore=True,
    )


def _charge_power(charging: Charging) -> float | None:
    if charging.state is None:
        return None
    # the last value stays behind after a charge
    return charging.charge_power if charging.state is ChargeState.CHARGING else 0


SENSORS: tuple[BydSensorDescription, ...] = (
    BydSensorDescription(
        key="elec_percent",
        suffix="realtime_elec_percent",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=_realtime(lambda r: r.elec_percent),
        restore=True,
    ),
    BydSensorDescription(
        key="endurance_mileage",
        suffix="realtime_endurance_mileage",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=_realtime(lambda r: r.endurance_mileage),
        restore=True,
    ),
    BydSensorDescription(
        key="total_mileage",
        suffix="realtime_total_mileage",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=0,
        value_fn=_realtime(lambda r: r.total_mileage),
        restore=True,
    ),
    BydSensorDescription(
        key="speed",
        suffix="realtime_speed",
        native_unit_of_measurement=UnitOfSpeed.KILOMETERS_PER_HOUR,
        device_class=SensorDeviceClass.SPEED,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=_realtime(lambda r: r.speed),
    ),
    BydSensorDescription(
        key="temp_in_car",
        suffix="realtime_temp_in_car",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=_realtime(lambda r: r.temp_in_car),
    ),
    BydSensorDescription(
        key="temp_out_car",
        suffix="hvac_temp_out_car",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=_hvac(lambda h: h.temp_out_car),
    ),
    BydSensorDescription(
        key="pm",
        suffix="hvac_pm",
        native_unit_of_measurement="µg/m³",
        device_class=SensorDeviceClass.PM25,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_hvac(lambda h: h.pm25),
        entity_registry_enabled_default=False,
    ),
    _tire("left_front_tire_pressure", lambda r: r.left_front_tire_pressure),
    _tire("right_front_tire_pressure", lambda r: r.right_front_tire_pressure),
    _tire("left_rear_tire_pressure", lambda r: r.left_rear_tire_pressure),
    _tire("right_rear_tire_pressure", lambda r: r.right_rear_tire_pressure),
    BydSensorDescription(
        key="battery_power",
        suffix="realtime_battery_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=_realtime(lambda r: r.battery_power),
    ),
    BydSensorDescription(
        key="charge_state",
        suffix="realtime_charge_state",
        device_class=SensorDeviceClass.ENUM,
        options=[state.name.lower() for state in ChargeState],
        value_fn=_realtime(
            lambda r: r.charge_state.name.lower() if r.charge_state is not None else None
        ),
    ),
    BydSensorDescription(
        key="charge_power",
        suffix="charging_charge_power",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_charging(_charge_power),
    ),
    BydSensorDescription(
        key="charge_remaining_time",
        suffix="realtime_charge_remaining_time",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        device_class=SensorDeviceClass.DURATION,
        value_fn=_realtime(lambda r: r.remaining_charge_minutes),
    ),
    BydSensorDescription(
        key="oil_percent",
        suffix="realtime_oil_percent",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=_realtime(lambda r: r.oil_percent),
        exists_fn=lambda c: _is_hybrid(c.vehicle),
        restore=True,
    ),
    BydSensorDescription(
        key="oil_endurance",
        suffix="realtime_oil_endurance",
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=_realtime(lambda r: r.oil_endurance),
        exists_fn=lambda c: _is_hybrid(c.vehicle),
        restore=True,
    ),
    BydSensorDescription(
        key="last_50km_avg_ev_consumption",
        suffix="snapshot_last_50km_avg_ev_consumption",
        native_unit_of_measurement=UnitOfEnergyDistance.KILO_WATT_HOUR_PER_100_KM,
        device_class=SensorDeviceClass.ENERGY_DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_realtime(lambda r: r.last_50km_ev),
        entity_registry_enabled_default=False,
        restore=True,
    ),
    BydSensorDescription(
        key="lifetime_avg_ev_consumption",
        suffix="snapshot_lifetime_avg_ev_consumption",
        native_unit_of_measurement=UnitOfEnergyDistance.KILO_WATT_HOUR_PER_100_KM,
        device_class=SensorDeviceClass.ENERGY_DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_realtime(lambda r: r.lifetime_ev),
        entity_registry_enabled_default=False,
        restore=True,
    ),
    BydSensorDescription(
        key="last_50km_avg_fuel_consumption",
        suffix="snapshot_last_50km_avg_fuel_consumption",
        native_unit_of_measurement=_LITERS_PER_100_KM,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_realtime(lambda r: r.last_50km_fuel),
        exists_fn=lambda c: _is_hybrid(c.vehicle),
        entity_registry_enabled_default=False,
        restore=True,
    ),
    BydSensorDescription(
        key="lifetime_avg_fuel_consumption",
        suffix="snapshot_lifetime_avg_fuel_consumption",
        native_unit_of_measurement=_LITERS_PER_100_KM,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_realtime(lambda r: r.lifetime_fuel),
        exists_fn=lambda c: _is_hybrid(c.vehicle),
        entity_registry_enabled_default=False,
        restore=True,
    ),
    BydSensorDescription(
        key="last_updated",
        suffix="realtime_last_updated",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_realtime(lambda r: r.timestamp),
    ),
    BydSensorDescription(
        key="gps_last_updated",
        suffix="gps_gps_last_updated",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_gps(lambda g: g.timestamp),
        exists_fn=lambda c: c.gps_enabled,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BydConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors."""
    async_add_entities(
        BydSensor(coordinator, description)
        for coordinator in entry.runtime_data.coordinators.values()
        for description in SENSORS
        if description.exists_fn(coordinator)
    )


class BydSensor(BydEntity, RestoreSensor):
    """A reading of the car."""

    entity_description: BydSensorDescription

    def __init__(self, coordinator: BydCoordinator, description: BydSensorDescription) -> None:
        """Create the sensor."""
        super().__init__(coordinator, description.suffix)
        self.entity_description = description
        self._attr_translation_key = description.key
        self._restored_value: SensorValue = None
        self._restored_unit: str | None = None

    async def async_added_to_hass(self) -> None:
        """Bring back the last reading, for the sensors that want it."""
        await super().async_added_to_hass()
        if not self.entity_description.restore:
            return
        if (last := await self.async_get_last_sensor_data()) is not None and isinstance(
            last.native_value, (int, float)
        ):
            self._restored_value = last.native_value
            self._restored_unit = last.native_unit_of_measurement

    @property
    def native_value(self) -> SensorValue:
        """Return the current reading, or the restored one before the first."""
        value = self.entity_description.value_fn(self.state_data)
        if value is None:
            return self._restored_value
        # "71" rather than "71.0": the cloud sends most readings as whole numbers
        return int(value) if isinstance(value, float) and value.is_integer() else value

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit; the car chooses the one of the tire pressures."""
        if self.entity_description.device_class is SensorDeviceClass.PRESSURE:
            if self.entity_description.value_fn(self.state_data) is None:
                if self._restored_unit is not None:
                    return self._restored_unit
            elif (realtime := self.state_data.realtime) and realtime.tire_pressure_unit:
                return _PRESSURE_UNITS[realtime.tire_pressure_unit]
        return self.entity_description.native_unit_of_measurement
