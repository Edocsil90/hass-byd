"""Diagnostics download, without secrets, VIN or position."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, Final

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .api.redaction import redact_sensitive_data
from .const import CONF_CONTROL_PIN, CONF_DEVICE_ID
from .coordinator import BydConfigEntry

TO_REDACT: Final = {
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_CONTROL_PIN,
    CONF_DEVICE_ID,
    "title",
    "unique_id",
    "vin",
    "gps",
    "latitude",
    "longitude",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: BydConfigEntry
) -> dict[str, Any]:
    """Return the state of the integration.

    The data is redacted twice: by key with the Home Assistant helper, then by
    key *and* pattern with ours.
    """
    data = entry.runtime_data
    vehicles = []
    for coordinator in data.coordinators.values():
        vehicle = coordinator.vehicle
        functions = coordinator.capabilities.functions
        vehicles.append(
            {
                "model": vehicle.model_name,
                "energy_type": vehicle.energy_type.name,
                "is_guest": vehicle.is_guest,
                "permissions": sorted(vehicle.permissions),
                "learn_info": dict(vehicle.learn_info),
                "functions": sorted(functions) if functions is not None else None,
                "polling": coordinator.polling,
                "last_update_success": coordinator.last_update_success,
                "state": asdict(coordinator.data),
            }
        )
    payload = {
        "entry": {
            "title": entry.title,
            "unique_id": entry.unique_id,
            "data": dict(entry.data),
            "options": dict(entry.options),
        },
        "push": {
            "enabled": data.client.push_enabled,
            "connected": data.client.push_connected,
        },
        "commands": {
            "configured": data.client.pin_configured,
            "refused_with": data.client.pin_rejected,
        },
        "vehicles": vehicles,
    }
    return redact_sensitive_data(async_redact_data(payload, TO_REDACT))
