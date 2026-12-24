"""Actions: open the windows with a PIN, and take over old entity ids."""

from __future__ import annotations

import asyncio

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_register_admin_service

from .api import Command
from .const import (
    ATTR_DEVICE_ID,
    ATTR_DRY_RUN,
    ATTR_PIN,
    DOMAIN,
    LEGACY_DOMAIN,
    SERVICE_ADOPT_LEGACY,
    SERVICE_OPEN_WINDOWS,
)
from .coordinator import BydConfigEntry, BydCoordinator, BydData
from .entity import unique_id_prefix


def _loaded_entries(hass: HomeAssistant) -> list[BydConfigEntry]:
    return [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
    ]


def _find_vehicle(hass: HomeAssistant, device_id: str | None) -> tuple[BydData, BydCoordinator]:
    """Return the vehicle of a device, or the only one when none is given."""
    found = [
        (entry.runtime_data, coordinator)
        for entry in _loaded_entries(hass)
        for coordinator in entry.runtime_data.coordinators.values()
    ]
    if device_id is not None:
        device = dr.async_get(hass).async_get(device_id)
        identifiers = device.identifiers if device is not None else set()
        found = [item for item in found if (DOMAIN, item[1].vehicle_id) in identifiers]
    if len(found) != 1:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="vehicle_not_found")
    return found[0]


def _find_legacy_pairs(hass: HomeAssistant) -> list[dict[str, str]]:
    """Pair our entities with their ``byd_vehicle`` counterparts."""
    registry = er.async_get(hass)
    pairs: list[dict[str, str]] = []
    reserved: set[str] = set()
    for entry in _loaded_entries(hass):
        for vin, coordinator in entry.runtime_data.coordinators.items():
            prefix = unique_id_prefix(coordinator.vehicle_id)
            for ours in er.async_entries_for_config_entry(registry, entry.entry_id):
                if not ours.unique_id.startswith(prefix):
                    continue
                suffix = ours.unique_id.removeprefix(prefix)
                wanted = registry.async_get_entity_id(ours.domain, LEGACY_DOMAIN, f"{vin}_{suffix}")
                if wanted is None or wanted.endswith("_legacy"):
                    continue
                parked = registry.async_get_available_entity_id(
                    ours.domain,
                    f"{wanted.split('.', 1)[1]}_legacy",
                    reserved_entity_ids=reserved,
                )
                reserved.add(parked)
                pairs.append({"from": ours.entity_id, "to": wanted, "old_entity": parked})
    return pairs


async def _adopt(hass: HomeAssistant, pairs: list[dict[str, str]]) -> None:
    """Swap the entity ids. The old entities are renamed, never deleted."""
    registry = er.async_get(hass)
    for pair in pairs:
        registry.async_update_entity(pair["to"], new_entity_id=pair["old_entity"])
    # The old states only go away once the entities have processed the change.
    async with asyncio.timeout(30):
        while not all(  # noqa: ASYNC110 - the state machine offers nothing to wait on
            hass.states.async_available(pair["to"]) for pair in pairs
        ):
            await asyncio.sleep(0.05)
    for pair in pairs:
        registry.async_update_entity(pair["from"], new_entity_id=pair["to"])


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions of the integration."""

    async def open_windows(call: ServiceCall) -> None:
        data, coordinator = _find_vehicle(hass, call.data.get(ATTR_DEVICE_ID))
        data.pin_guard.check(call.data.get(ATTR_PIN))
        await coordinator.async_command(Command.WINDOWS_OPEN)

    async def adopt_legacy(call: ServiceCall) -> ServiceResponse:
        dry_run: bool = call.data[ATTR_DRY_RUN]
        pairs = _find_legacy_pairs(hass)
        if not dry_run:
            await _adopt(hass, pairs)
        return {"dry_run": dry_run, "changes": list(pairs)}

    hass.services.async_register(
        DOMAIN,
        SERVICE_OPEN_WINDOWS,
        open_windows,
        schema=vol.Schema(
            {vol.Optional(ATTR_DEVICE_ID): cv.string, vol.Optional(ATTR_PIN): cv.string}
        ),
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_ADOPT_LEGACY,
        adopt_legacy,
        schema=vol.Schema({vol.Optional(ATTR_DRY_RUN, default=True): cv.boolean}),
        supports_response=SupportsResponse.ONLY,
    )
