"""Position of the car."""

from __future__ import annotations

from typing import Any

from homeassistant.components.device_tracker import SourceType, TrackerEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import BydConfigEntry, BydCoordinator
from .entity import BydEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BydConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the trackers, unless location is turned off in the options."""
    async_add_entities(
        BydTracker(coordinator)
        for coordinator in entry.runtime_data.coordinators.values()
        if coordinator.gps_enabled
    )


class BydTracker(BydEntity, TrackerEntity):
    """The car on the map."""

    _attr_translation_key = "location"
    _attr_source_type = SourceType.GPS

    def __init__(self, coordinator: BydCoordinator) -> None:
        """Create the tracker."""
        super().__init__(coordinator, "tracker")

    @property
    def latitude(self) -> float | None:
        """Latitude of the last fix."""
        return self.state_data.gps.latitude if self.state_data.gps is not None else None

    @property
    def longitude(self) -> float | None:
        """Longitude of the last fix."""
        return self.state_data.gps.longitude if self.state_data.gps is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Details of the last fix."""
        gps = self.state_data.gps
        if gps is None:
            return None
        return {
            "gps_speed": gps.speed,
            "gps_direction": gps.direction,
            "gps_timestamp": gps.timestamp,
        }
