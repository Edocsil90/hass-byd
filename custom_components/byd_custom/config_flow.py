"""Config, reauthentication and options flows."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_COUNTRY, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from . import create_config
from .api import (
    BydAuthenticationError,
    BydClient,
    BydError,
    BydPinError,
    BydServiceBusyError,
    new_device_id,
)
from .api.client import PASSWORD_MAX_LENGTH
from .api.exceptions import BydCryptoError, BydPayloadError
from .api.models import CLIMATE_DURATIONS
from .api.redaction import get_logger
from .const import (
    CONF_CLIMATE_DURATION,
    CONF_CONTROL_PIN,
    CONF_DEVICE_ID,
    CONF_GPS_ENABLED,
    CONF_GPS_INTERVAL,
    CONF_MQTT_ENABLED,
    CONF_POLL_INTERVAL,
    CONF_REQUIRE_PIN,
    COUNTRIES,
    DEFAULT_CLIMATE_DURATION,
    DEFAULT_COUNTRY,
    DEFAULT_GPS_INTERVAL,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    MAX_POLL_INTERVAL,
    MIN_POLL_INTERVAL,
    PIN_PATTERN,
)

_LOGGER = get_logger(__name__)

_PASSWORD = selector.TextSelector(
    selector.TextSelectorConfig(
        type=selector.TextSelectorType.PASSWORD, autocomplete="current-password"
    )
)
_PIN = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD, autocomplete="off")
)
_COUNTRY = selector.CountrySelector(selector.CountrySelectorConfig(countries=sorted(COUNTRIES)))


def _seconds(minimum: int) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=minimum,
            max=MAX_POLL_INTERVAL,
            step=30,
            unit_of_measurement="s",
            mode=selector.NumberSelectorMode.BOX,
        )
    )


def _account_id(username: str) -> str:
    """Identify the account without putting the e-mail address in the logs."""
    return hashlib.sha256(username.strip().lower().encode()).hexdigest()


def _clean(user_input: Mapping[str, Any]) -> dict[str, Any]:
    """Normalise what the user typed, cutting the password like the app does."""
    data = dict(user_input)
    if CONF_USERNAME in data:
        data[CONF_USERNAME] = data[CONF_USERNAME].strip()
    if data.get(CONF_PASSWORD):
        data[CONF_PASSWORD] = data[CONF_PASSWORD][:PASSWORD_MAX_LENGTH]
    if CONF_CONTROL_PIN in data:
        data[CONF_CONTROL_PIN] = data[CONF_CONTROL_PIN].strip()
    return data


class BydConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up an account."""

    VERSION = 1

    def __init__(self) -> None:
        """Keep one device id for the whole flow, however many attempts it takes."""
        self._device_id = new_device_id()

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> BydOptionsFlow:
        """Return the options flow."""
        return BydOptionsFlow()

    async def _validate(self, data: Mapping[str, Any]) -> tuple[dict[str, str], str]:
        """Try the credentials. Returns the errors and the model of the car."""
        errors: dict[str, str] = {}
        if (pin := data.get(CONF_CONTROL_PIN)) and not re.fullmatch(PIN_PATTERN, pin):
            return {CONF_CONTROL_PIN: "invalid_pin_format"}, ""

        model = ""
        client = BydClient(
            create_config(self.hass, data), async_create_clientsession(self.hass, verify_ssl=True)
        )
        try:
            await client.start()
            vehicles = await client.get_vehicles()
            if not vehicles:
                return {"base": "no_vehicles"}, ""
            model = vehicles[0].model_name
            if pin:
                try:
                    await client.verify_pin(vehicles[0].vin)
                except BydPinError as exc:
                    errors[CONF_CONTROL_PIN] = {
                        "5006": "pin_locked",
                        "5011": "pin_not_set",
                    }.get(exc.code, "invalid_pin")
                except (BydPayloadError, BydCryptoError):
                    # an unreadable answer here has only been seen with bad PINs
                    errors[CONF_CONTROL_PIN] = "invalid_pin"
        except BydAuthenticationError as exc:
            _LOGGER.warning("BYD refused the login (code %s)", exc.code)
            errors["base"] = "invalid_auth"
        except BydServiceBusyError:
            errors["base"] = "busy"
        except BydError as exc:
            _LOGGER.warning("Could not validate the account: %s", exc)
            errors["base"] = "cannot_connect"
        except Exception:
            _LOGGER.exception("Unexpected error while validating the account")
            errors["base"] = "unknown"
        finally:
            await client.close()
        return errors, model

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the account."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**_clean(user_input), CONF_DEVICE_ID: self._device_id}
            await self.async_set_unique_id(_account_id(data[CONF_USERNAME]))
            self._abort_if_unique_id_configured()
            errors, model = await self._validate(data)
            if not errors:
                # not the e-mail address: Home Assistant logs entry titles
                title = model if model.upper().startswith("BYD") else f"BYD {model}"
                return self.async_create_entry(title=title, data=data)

        country = self.hass.config.country
        suggested = {
            CONF_COUNTRY: country if country in COUNTRIES else DEFAULT_COUNTRY,
            # never send secrets back to the browser
            **{
                key: value
                for key, value in (user_input or {}).items()
                if key not in (CONF_PASSWORD, CONF_CONTROL_PIN)
            },
        }
        schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME): selector.TextSelector(
                    selector.TextSelectorConfig(autocomplete="username")
                ),
                vol.Required(CONF_PASSWORD): _PASSWORD,
                vol.Optional(CONF_CONTROL_PIN): _PIN,
                vol.Required(CONF_COUNTRY): _COUNTRY,
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Start again after the credentials stopped working."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the new password."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            updates = {key: value for key, value in _clean(user_input).items() if value}
            errors, _ = await self._validate({**entry.data, **updates})
            if not errors:
                return self.async_update_reload_and_abort(entry, data_updates=updates)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PASSWORD): _PASSWORD,
                    vol.Optional(CONF_CONTROL_PIN): _PIN,
                }
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the PIN, password or country. Empty fields stay as they are."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            updates = {key: value for key, value in _clean(user_input).items() if value}
            errors, _ = await self._validate({**entry.data, **updates})
            if not errors:
                return self.async_update_reload_and_abort(entry, data_updates=updates)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Optional(CONF_CONTROL_PIN): _PIN,
                        vol.Optional(CONF_PASSWORD): _PASSWORD,
                        vol.Required(CONF_COUNTRY): _COUNTRY,
                    }
                ),
                {CONF_COUNTRY: entry.data[CONF_COUNTRY]},
            ),
            errors=errors,
        )


class BydOptionsFlow(OptionsFlowWithReload):
    """Change how the integration behaves."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show and save the options."""
        if user_input is not None:
            for key in (CONF_POLL_INTERVAL, CONF_GPS_INTERVAL, CONF_CLIMATE_DURATION):
                user_input[key] = int(user_input[key])
            return self.async_create_entry(data=user_input)

        options = self.config_entry.options
        schema = vol.Schema(
            {
                vol.Required(CONF_REQUIRE_PIN): selector.BooleanSelector(),
                vol.Required(CONF_POLL_INTERVAL): _seconds(MIN_POLL_INTERVAL),
                vol.Required(CONF_GPS_ENABLED): selector.BooleanSelector(),
                vol.Required(CONF_GPS_INTERVAL): _seconds(MIN_POLL_INTERVAL),
                vol.Required(CONF_CLIMATE_DURATION): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(value=str(value), label=f"{value} min")
                            for value in CLIMATE_DURATIONS
                        ],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(CONF_MQTT_ENABLED): selector.BooleanSelector(),
            }
        )
        suggested = {
            CONF_REQUIRE_PIN: options.get(CONF_REQUIRE_PIN, True),
            CONF_POLL_INTERVAL: options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL),
            CONF_GPS_ENABLED: options.get(CONF_GPS_ENABLED, True),
            CONF_GPS_INTERVAL: options.get(CONF_GPS_INTERVAL, DEFAULT_GPS_INTERVAL),
            CONF_CLIMATE_DURATION: str(
                options.get(CONF_CLIMATE_DURATION, DEFAULT_CLIMATE_DURATION)
            ),
            CONF_MQTT_ENABLED: options.get(CONF_MQTT_ENABLED, True),
        }
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
        )
