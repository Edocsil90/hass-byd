"""Climate control."""

from __future__ import annotations

from typing import Any

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import Command
from .api.models import DEFAULT_TEMPERATURE_OFFSET, climate_start_params
from .const import CONF_CLIMATE_DURATION, DEFAULT_CLIMATE_DURATION, DEFAULT_TEMPERATURE
from .coordinator import BydConfigEntry, BydCoordinator
from .entity import BydEntity

PARALLEL_UPDATES = 0

_PRESET_MAX_HEAT = "max_heat"
_PRESET_MAX_COOL = "max_cool"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BydConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the climate entities."""
    duration = entry.options.get(CONF_CLIMATE_DURATION, DEFAULT_CLIMATE_DURATION)
    async_add_entities(
        BydClimate(coordinator, duration)
        for coordinator in entry.runtime_data.coordinators.values()
        if coordinator.capabilities.supports("climate", default=True)
    )


class BydClimate(BydEntity, ClimateEntity):
    """Remote climate control. The car switches it off after the set time."""

    _attr_translation_key = "climate"
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT_COOL]
    _attr_target_temperature_step = 1
    _attr_preset_modes = [_PRESET_MAX_HEAT, _PRESET_MAX_COOL]
    _attr_fan_modes = [str(level) for level in range(1, 8)]
    # Newer Home Assistant versions read the "native" name, older ones the other.
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.FAN_MODE
        | ClimateEntityFeature.PRESET_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )

    def __init__(self, coordinator: BydCoordinator, duration: int) -> None:
        """Create the entity."""
        super().__init__(coordinator, "climate")
        self._duration = duration
        # chosen while the climate is off, used by the next start
        self._next_temperature: float | None = None
        self._next_fan: int | None = None

    @property
    def _offset(self) -> float:
        hvac = self.state_data.hvac
        return hvac.temperature_offset if hvac is not None else DEFAULT_TEMPERATURE_OFFSET

    @property
    def min_temp(self) -> float:
        """Lowest temperature this car accepts."""
        return self._offset + 1

    @property
    def max_temp(self) -> float:
        """Highest temperature this car accepts."""
        return self._offset + 17

    @property
    def hvac_mode(self) -> HVACMode | None:
        """On, off or unknown."""
        running = self.state_data.climate_on
        if running is None:
            return None
        return HVACMode.HEAT_COOL if running else HVACMode.OFF

    @property
    def native_current_temperature(self) -> float | None:
        """Temperature inside the car."""
        for source in (self.state_data.hvac, self.state_data.realtime):
            if source is not None and source.temp_in_car is not None:
                return source.temp_in_car
        return None

    @property
    def native_target_temperature(self) -> float:
        """Temperature being kept, or that of the next start."""
        hvac = self.state_data.hvac
        if self._next_temperature is not None and not self.state_data.climate_on:
            wanted: float | None = self._next_temperature
        else:
            wanted = hvac.target_temperature if hvac is not None else None
        if wanted is None or not self.min_temp <= wanted <= self.max_temp:
            wanted = DEFAULT_TEMPERATURE
        return min(max(wanted, self.min_temp), self.max_temp)

    current_temperature = native_current_temperature
    target_temperature = native_target_temperature

    @property
    def fan_mode(self) -> str | None:
        """Fan level, 1 to 7."""
        hvac = self.state_data.hvac
        if self.state_data.climate_on and hvac is not None and hvac.fan_level is not None:
            return str(hvac.fan_level)
        return str(self._next_fan) if self._next_fan is not None else None

    @property
    def preset_mode(self) -> str | None:
        """Preset matching the target temperature while running."""
        if not self.state_data.climate_on:
            return None
        if self.native_target_temperature >= self.max_temp:
            return _PRESET_MAX_HEAT
        if self.native_target_temperature <= self.min_temp:
            return _PRESET_MAX_COOL
        return None

    async def _start(self, temperature: float, fan_level: int | None = None) -> None:
        temperature = round(min(max(temperature, self.min_temp), self.max_temp))
        if fan_level is None and not self.state_data.climate_on:
            fan_level = self._next_fan
        params = climate_start_params(
            temperature, self._duration, self.state_data.hvac, fan_level=fan_level
        )
        expected: dict[tuple[str, str], Any] = {
            ("hvac", "is_on"): True,
            ("hvac", "target_temperature"): float(temperature),
        }
        if fan_level is not None:
            expected["hvac", "fan_level"] = fan_level
        await self.coordinator.async_command(Command.CLIMATE_START, params, expected=expected)
        self._next_temperature = self._next_fan = None
        self.async_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Start or stop the climate."""
        if hvac_mode is HVACMode.OFF:
            await self.coordinator.async_command(
                Command.CLIMATE_STOP, expected={("hvac", "is_on"): False}
            )
        else:
            await self._start(self.native_target_temperature)

    async def async_turn_on(self) -> None:
        """Start the climate."""
        await self.async_set_hvac_mode(HVACMode.HEAT_COOL)

    async def async_turn_off(self) -> None:
        """Stop the climate."""
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set the temperature: now if running, else for the next start."""
        temperature: float = kwargs[ATTR_TEMPERATURE]
        mode = kwargs.get(ATTR_HVAC_MODE)
        if mode is HVACMode.OFF:
            await self.async_set_hvac_mode(mode)
        if mode is HVACMode.HEAT_COOL or (mode is None and self.state_data.climate_on):
            await self._start(temperature)
            return
        self._next_temperature = temperature
        self.async_write_ha_state()

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Set the fan level: now if running, else for the next start."""
        if self.state_data.climate_on:
            await self._start(self.native_target_temperature, int(fan_mode))
            return
        self._next_fan = int(fan_mode)
        self.async_write_ha_state()

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Heat or cool as much as possible."""
        await self._start(self.max_temp if preset_mode == _PRESET_MAX_HEAT else self.min_temp)
