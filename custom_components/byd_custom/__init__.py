"""BYD Custom: BYD vehicles in Home Assistant, with an embedded client."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.const import CONF_COUNTRY, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.typing import ConfigType
from homeassistant.util.ssl import client_context

from .api import (
    BydAuthenticationError,
    BydClient,
    BydConfig,
    BydError,
    BydPinError,
    Capabilities,
    UpdateKind,
)
from .api.redaction import get_logger
from .const import (
    CONF_CONTROL_PIN,
    CONF_DEVICE_ID,
    CONF_MQTT_ENABLED,
    COUNTRIES,
    DOMAIN,
    PLATFORMS,
)
from .coordinator import BydConfigEntry, BydCoordinator, BydData, create_pin_guard
from .services import async_setup_services

_LOGGER = get_logger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def create_config(hass: HomeAssistant, data: Mapping[str, Any]) -> BydConfig:
    """Build the client configuration from the data of a config entry."""
    base_url, language = COUNTRIES[data[CONF_COUNTRY]]
    return BydConfig(
        username=data[CONF_USERNAME],
        password=data[CONF_PASSWORD],
        base_url=base_url,
        country_code=data[CONF_COUNTRY],
        language=language,
        time_zone=hass.config.time_zone,
        device_id=data[CONF_DEVICE_ID],
        control_pin=data.get(CONF_CONTROL_PIN) or None,
    )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions."""
    async_setup_services(hass)
    return True


async def _check_pin(hass: HomeAssistant, coordinator: BydCoordinator) -> None:
    """Check the PIN once at start, so that a wrong one is noticed early."""
    client = coordinator.client
    if client.pin_configured:
        try:
            await client.verify_pin(coordinator.vehicle.vin)
        except BydPinError as exc:
            _LOGGER.warning("BYD refused the control PIN (code %s); commands are off", exc.code)
            coordinator.report_pin_problem()
            return
        except BydAuthenticationError:
            raise
        except BydError as exc:
            # not the PIN's fault, and every critical command checks it again
            _LOGGER.debug("Could not check the PIN: %s", exc)
            return
    ir.async_delete_issue(hass, DOMAIN, f"pin_rejected_{coordinator.config_entry.entry_id}")


async def async_setup_entry(hass: HomeAssistant, entry: BydConfigEntry) -> bool:
    """Log in and set up the vehicles of an account."""
    coordinators: dict[str, BydCoordinator] = {}

    def on_update(vin: str, kind: UpdateKind, payload: Mapping[str, Any]) -> None:
        if (coordinator := coordinators.get(vin)) is not None:
            coordinator.handle_push(kind, payload)

    push = entry.options.get(CONF_MQTT_ENABLED, True)
    client = BydClient(
        create_config(hass, entry.data),
        # its own session: the cookies must not mix with other integrations
        async_create_clientsession(hass, verify_ssl=True),
        ssl_context=client_context() if push else None,
        on_update=on_update,
    )
    try:
        await client.start()
        vehicles = await client.get_vehicles()
        if not vehicles:
            raise ConfigEntryNotReady(translation_domain=DOMAIN, translation_key="no_vehicles")
        for vehicle in vehicles:
            try:
                capabilities = await client.get_capabilities(vehicle.vin)
            except BydAuthenticationError:
                raise
            except BydError as exc:
                _LOGGER.debug("Capabilities unknown: %s", exc)
                capabilities = Capabilities()
            coordinators[vehicle.vin] = BydCoordinator(hass, entry, client, vehicle, capabilities)

        await _check_pin(hass, coordinators[vehicles[0].vin])
    except BydAuthenticationError as exc:
        await client.close()
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="auth_failed"
        ) from exc
    except BydError as exc:
        await client.close()
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="update_failed",
            translation_placeholders={"error": str(exc)},
        ) from exc
    except BaseException:
        await client.close()
        raise

    entry.runtime_data = BydData(client, create_pin_guard(entry), coordinators)
    client.start_push()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # A sleeping car takes most of a minute to (not) answer, so the first
    # reading must not hold up the start of Home Assistant.
    for coordinator in coordinators.values():
        entry.async_on_unload(coordinator.cancel_scheduled_refresh)
        entry.async_create_background_task(
            hass, coordinator.async_refresh(), f"{coordinator.name} first refresh"
        )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BydConfigEntry) -> bool:
    """Unload an account."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.client.close()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: BydConfigEntry) -> None:
    """Clean up after an account is removed."""
    ir.async_delete_issue(hass, DOMAIN, f"pin_rejected_{entry.entry_id}")
