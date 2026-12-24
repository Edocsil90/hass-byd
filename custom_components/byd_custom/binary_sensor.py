"""Binary sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import Realtime, VehicleState
from .coordinator import BydConfigEntry, BydCoordinator
from .entity import BydEntity

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class BydBinarySensorDescription(BinarySensorEntityDescription):
    """Description of a binary sensor. ``key`` names the translation."""

    value_fn: Callable[[VehicleState], bool | None]
    suffix: str = ""


def _realtime(
    key: str,
    read: Callable[[Realtime], bool | None],
    device_class: BinarySensorDeviceClass | None = None,
    *,
    enabled: bool = True,
    category: EntityCategory | None = None,
) -> BydBinarySensorDescription:
    return BydBinarySensorDescription(
        key=key,
        suffix=f"realtime_{key}",
        device_class=device_class,
        entity_registry_enabled_default=enabled,
        entity_category=category,
        value_fn=lambda state: read(state.realtime) if state.realtime is not None else None,
    )


_DOOR = BinarySensorDeviceClass.DOOR
_WINDOW = BinarySensorDeviceClass.WINDOW

BINARY_SENSORS: tuple[BydBinarySensorDescription, ...] = (
    _realtime("is_online", lambda r: r.online, BinarySensorDeviceClass.CONNECTIVITY),
    _realtime("is_charging", lambda r: r.is_charging, BinarySensorDeviceClass.BATTERY_CHARGING),
    BydBinarySensorDescription(
        key="is_charger_connected",
        suffix="charging_is_charger_connected",
        device_class=BinarySensorDeviceClass.PLUG,
        value_fn=lambda state: state.charging.connected if state.charging is not None else None,
    ),
    _realtime("is_any_door_open", lambda r: r.any_door_open, _DOOR),
    _realtime("is_any_window_open", lambda r: r.any_window_open, _WINDOW),
    # for this device class "on" means unlocked
    _realtime(
        "is_locked",
        lambda r: None if r.is_locked is None else not r.is_locked,
        BinarySensorDeviceClass.LOCK,
    ),
    _realtime("ac_running", lambda r: r.ac_running, BinarySensorDeviceClass.RUNNING),
    _realtime(
        "vehicle_state",
        lambda r: r.is_on if r.power_gear is not None else None,
        BinarySensorDeviceClass.POWER,
        enabled=False,
        category=EntityCategory.DIAGNOSTIC,
    ),
    _realtime("left_front_door", lambda r: r.left_front_door, _DOOR, enabled=False),
    _realtime("right_front_door", lambda r: r.right_front_door, _DOOR, enabled=False),
    _realtime("left_rear_door", lambda r: r.left_rear_door, _DOOR, enabled=False),
    _realtime("right_rear_door", lambda r: r.right_rear_door, _DOOR, enabled=False),
    _realtime("trunk_lid", lambda r: r.trunk_lid, _DOOR, enabled=False),
    _realtime("forehold", lambda r: r.forehold, _DOOR, enabled=False),
    _realtime("left_front_window", lambda r: r.left_front_window, _WINDOW, enabled=False),
    _realtime("right_front_window", lambda r: r.right_front_window, _WINDOW, enabled=False),
    _realtime("left_rear_window", lambda r: r.left_rear_window, _WINDOW, enabled=False),
    _realtime("right_rear_window", lambda r: r.right_rear_window, _WINDOW, enabled=False),
    _realtime("skylight", lambda r: r.skylight, _WINDOW, enabled=False),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BydConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the binary sensors."""
    async_add_entities(
        BydBinarySensor(coordinator, description)
        for coordinator in entry.runtime_data.coordinators.values()
        for description in BINARY_SENSORS
    )


class BydBinarySensor(BydEntity, BinarySensorEntity):
    """A yes/no reading of the car."""

    entity_description: BydBinarySensorDescription

    def __init__(
        self, coordinator: BydCoordinator, description: BydBinarySensorDescription
    ) -> None:
        """Create the binary sensor."""
        super().__init__(coordinator, description.suffix)
        self.entity_description = description
        self._attr_translation_key = description.key

    @property
    def is_on(self) -> bool | None:
        """Return the reading."""
        return self.entity_description.value_fn(self.state_data)
