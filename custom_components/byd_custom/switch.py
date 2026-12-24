"""Switches."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_OFF, STATE_UNAVAILABLE, STATE_UNKNOWN, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .api import Command
from .api.models import climate_start_params, steering_heat_params
from .const import DEFAULT_TEMPERATURE, DOMAIN
from .coordinator import BydConfigEntry, BydCoordinator, PinGuard
from .entity import BydEntity

PARALLEL_UPDATES = 0

_CAR_ON_MINUTES = 20


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BydConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the switches the car supports."""
    data = entry.runtime_data
    entities: list[SwitchEntity] = []
    for coordinator in data.coordinators.values():
        supports = coordinator.capabilities.supports
        entities.append(BydDisablePollingSwitch(coordinator))
        if supports("climate", default=True):
            entities.append(BydCarOnSwitch(coordinator))
        if supports("windows", default=False):
            entities.append(BydWindowsSwitch(coordinator, data.pin_guard))
        if supports("battery_heat", default=False):
            entities.append(BydBatteryHeatSwitch(coordinator))
        if supports("steering_wheel_heat", default=False):
            entities.append(BydSteeringHeatSwitch(coordinator))
    async_add_entities(entities)


class BydCarOnSwitch(BydEntity, SwitchEntity):
    """Climate at 21 °C with a single tap."""

    _attr_translation_key = "car_on"

    def __init__(self, coordinator: BydCoordinator) -> None:
        """Create the switch."""
        super().__init__(coordinator, "switch_car_on")

    @property
    def is_on(self) -> bool | None:
        """Whether the climate runs."""
        return self.state_data.climate_on

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Start the climate."""
        await self.coordinator.async_command(
            Command.CLIMATE_START,
            climate_start_params(DEFAULT_TEMPERATURE, _CAR_ON_MINUTES, self.state_data.hvac),
            expected={
                ("hvac", "is_on"): True,
                ("hvac", "target_temperature"): DEFAULT_TEMPERATURE,
            },
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop the climate."""
        await self.coordinator.async_command(
            Command.CLIMATE_STOP, expected={("hvac", "is_on"): False}
        )


class BydWindowsSwitch(BydEntity, SwitchEntity):
    """On: a window is open. Turning it on opens them a crack to ventilate."""

    _attr_translation_key = "windows"

    def __init__(self, coordinator: BydCoordinator, pin_guard: PinGuard) -> None:
        """Create the switch."""
        super().__init__(coordinator, "switch_windows")
        self._pin_guard = pin_guard

    @property
    def is_on(self) -> bool | None:
        """Whether a window is open."""
        realtime = self.state_data.realtime
        return realtime.any_window_open if realtime is not None else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Open the windows, unless a PIN is needed: a switch cannot ask for one."""
        if self._pin_guard.required:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="windows_need_pin"
            )
        self._pin_guard.check(None)
        await self.coordinator.async_command(Command.WINDOWS_OPEN)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Close the windows."""
        await self.coordinator.async_command(Command.WINDOWS_CLOSE)


class BydBatteryHeatSwitch(BydEntity, SwitchEntity):
    """Heating of the traction battery."""

    _attr_translation_key = "battery_heat"

    def __init__(self, coordinator: BydCoordinator) -> None:
        """Create the switch."""
        super().__init__(coordinator, "switch_battery_heat")

    @property
    def is_on(self) -> bool | None:
        """Whether the battery is being heated."""
        realtime = self.state_data.realtime
        return realtime.battery_heating if realtime is not None else None

    async def _set(self, turn_on: bool) -> None:
        if self.coordinator.capabilities.dedicated_battery_heat:
            params = {"batteryHeat": int(turn_on), "heatType": 2}
        else:
            params = {"batteryHeatSwitch": int(turn_on)}
        await self.coordinator.async_command(
            Command.BATTERY_HEAT, params, expected={("realtime", "battery_heating"): turn_on}
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Start heating."""
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop heating."""
        await self._set(False)


class BydSteeringHeatSwitch(BydEntity, SwitchEntity):
    """Heating of the steering wheel."""

    _attr_translation_key = "steering_wheel_heat"

    def __init__(self, coordinator: BydCoordinator) -> None:
        """Create the switch."""
        super().__init__(coordinator, "switch_steering_wheel_heat")

    @property
    def is_on(self) -> bool | None:
        """Whether the steering wheel is being heated."""
        for source in (self.state_data.hvac, self.state_data.realtime):
            if source is not None and source.steering_wheel_heat is not None:
                return source.steering_wheel_heat
        return None

    async def _set(self, turn_on: bool) -> None:
        state = self.state_data
        expected = {
            ("hvac", "steering_wheel_heat"): turn_on,
            ("realtime", "steering_wheel_heat"): turn_on,
        }
        if turn_on:  # the car starts the climate along with it
            expected["hvac", "is_on"] = True
        await self.coordinator.async_command(
            Command.SEAT_CLIMATE,
            steering_heat_params(turn_on, state.hvac, state.realtime),
            expected=expected,
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Start heating."""
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop heating."""
        await self._set(False)


class BydDisablePollingSwitch(BydEntity, RestoreEntity, SwitchEntity):
    """Stop waking the car up; pushes are still received."""

    _attr_translation_key = "disable_polling"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: BydCoordinator) -> None:
        """Create the switch."""
        super().__init__(coordinator, "switch_disable_polling")

    async def async_added_to_hass(self) -> None:
        """Restore the choice of the user."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state not in (STATE_OFF, STATE_UNKNOWN, STATE_UNAVAILABLE):
            await self.coordinator.async_set_polling(False)

    @property
    def available(self) -> bool:
        """Stay usable when the cloud is not."""
        return True

    @property
    def is_on(self) -> bool:
        """Whether polling is off."""
        return not self.coordinator.polling

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Stop polling."""
        await self.coordinator.async_set_polling(False)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Poll again."""
        await self.coordinator.async_set_polling(True)
        self.async_write_ha_state()
