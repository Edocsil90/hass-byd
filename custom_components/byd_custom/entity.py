"""Base entity."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import VehicleState
from .const import DOMAIN
from .coordinator import BydCoordinator


def unique_id_prefix(vehicle_id: str) -> str:
    """Return what every unique id of a vehicle starts with."""
    return f"{DOMAIN}_{vehicle_id}_"


class BydEntity(CoordinatorEntity[BydCoordinator]):
    """Entity of a vehicle.

    ``suffix`` is the end of the unique id. Where an entity has a counterpart
    in the ``byd_vehicle`` integration, it is the same as over there: that is
    how the migration action pairs them.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: BydCoordinator, suffix: str) -> None:
        """Set the identity of the entity."""
        super().__init__(coordinator)
        vehicle = coordinator.vehicle
        self._attr_unique_id = f"{unique_id_prefix(coordinator.vehicle_id)}{suffix}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.vehicle_id)},
            name=vehicle.model_name,
            manufacturer=vehicle.brand_name,
            model=vehicle.model_name,
            hw_version=vehicle.tbox_version,
        )

    @property
    def state_data(self) -> VehicleState:
        """Return the current state of the vehicle."""
        return self.coordinator.data
