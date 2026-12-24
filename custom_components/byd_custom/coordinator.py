"""Coordinator holding the state of one vehicle."""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import timedelta
from time import monotonic
from typing import Any, Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    BydAuthenticationError,
    BydClient,
    BydCommandError,
    BydDataUnavailableError,
    BydError,
    BydNotSupportedError,
    BydPinError,
    BydServiceBusyError,
    Capabilities,
    Charging,
    Command,
    Hvac,
    Realtime,
    UpdateKind,
    Vehicle,
    VehicleState,
)
from .api.crypto import secrets_equal
from .api.models import PERMISSION_LOCATION, merge_realtime
from .api.redaction import get_logger
from .const import (
    CONF_CONTROL_PIN,
    CONF_GPS_ENABLED,
    CONF_GPS_INTERVAL,
    CONF_POLL_INTERVAL,
    CONF_REQUIRE_PIN,
    DEFAULT_GPS_INTERVAL,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    PIN_LOCKOUT_SECONDS,
    PIN_MAX_ATTEMPTS,
)

_LOGGER = get_logger(__name__)

_MAX_FAILURES: Final = 3
_MAX_BUSY_FACTOR: Final = 8
_REFRESH_AFTER_COMMAND: Final = 15
_EXPECTATION_SECONDS: Final = 90.0
_TELEMETRY: Final = "telemetry"
_RETRY_UNSUPPORTED: Final = 6 * 3600.0


class PinGuard:
    """Check PINs typed by the user, locally and with a limit on attempts.

    Wrong PINs never reach BYD, which locks remote control after a few.
    """

    def __init__(self, pin: str | None, *, required: bool) -> None:
        """Remember the configured PIN."""
        self._pin = pin
        self.required = required
        self._failures = 0
        self._locked_until = 0.0

    def check(self, typed: str | None) -> None:
        """Raise unless *typed* is the configured PIN."""
        if not self._pin:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="pin_missing")
        if not self.required:
            return
        if monotonic() < self._locked_until:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="pin_locked")
        if typed and secrets_equal(typed, self._pin):
            self._failures = 0
            return
        if not typed:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="pin_required")
        self._failures += 1
        if self._failures >= PIN_MAX_ATTEMPTS:
            self._failures = 0
            self._locked_until = monotonic() + PIN_LOCKOUT_SECONDS
            _LOGGER.warning("Too many wrong PINs; critical actions are blocked for a while")
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="pin_wrong")


@dataclass
class BydData:
    """Runtime data of a config entry."""

    client: BydClient
    pin_guard: PinGuard
    coordinators: dict[str, BydCoordinator] = field(default_factory=dict)


type BydConfigEntry = ConfigEntry[BydData]


def vehicle_id(vin: str) -> str:
    """Return a stable identifier that does not reveal the VIN.

    Unique ids show up in Home Assistant's own log messages, which this
    integration cannot redact.
    """
    return hashlib.sha256(vin.encode()).hexdigest()[:16]


class BydCoordinator(DataUpdateCoordinator[VehicleState]):
    """Poll one vehicle, merge the pushes and run its commands."""

    config_entry: BydConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: BydConfigEntry,
        client: BydClient,
        vehicle: Vehicle,
        capabilities: Capabilities,
    ) -> None:
        """Prepare the coordinator with the options of the entry."""
        self.vehicle_id = vehicle_id(vehicle.vin)
        self._interval = timedelta(
            seconds=entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {self.vehicle_id[:6]}",
            update_interval=self._interval,
        )
        self.client = client
        self.vehicle = vehicle
        self.capabilities = capabilities
        self.gps_enabled: bool = (
            entry.options.get(CONF_GPS_ENABLED, True)
            and vehicle.has_permission(PERMISSION_LOCATION)
            and capabilities.supports("location", default=True)
        )
        self._gps_interval: int = entry.options.get(CONF_GPS_INTERVAL, DEFAULT_GPS_INTERVAL)
        self._gps_due = 0.0
        self._state = VehicleState()
        # what a confirmed command changed, until the car reports it
        self._expected: dict[tuple[str, str], tuple[Any, float]] = {}
        # sections the cloud called unsupported, and when to ask again
        self._unsupported: dict[str, float] = {}
        self._failures = 0
        self._busy_factor = 1
        self._polling = True
        # the first reading happens even with polling off, or a restart would
        # leave the locks, doors and windows unknown
        self._force = True
        self._cancel_refresh: CALLBACK_TYPE | None = None
        self.data = self._state

    # ----------------------------------------------------------------------
    # State
    # ----------------------------------------------------------------------

    def _overlay(self) -> VehicleState:
        """Return the state with the effects of recent commands on top.

        The cloud keeps answering with the old state for a while, which would
        make a lock flip back right after it was locked.
        """
        now = monotonic()
        state = self._state
        for (section, name), (value, until) in list(self._expected.items()):
            current = getattr(state, section)
            if now >= until or (current is not None and getattr(current, name) == value):
                del self._expected[section, name]
            elif current is not None:
                state = replace(state, **{section: replace(current, **{name: value})})
        return state

    @callback
    def handle_push(self, kind: UpdateKind, payload: Mapping[str, Any]) -> None:
        """Merge an MQTT push. It does not postpone the next poll."""
        state = self._state
        if kind is UpdateKind.REALTIME:
            state = replace(
                state, realtime=merge_realtime(state.realtime, Realtime.from_payload(payload))
            )
        elif kind is UpdateKind.STATUS and state.realtime is not None:
            new = Realtime.from_payload(payload)
            state = replace(state, realtime=merge_realtime(state.realtime, new, partial=True))
        elif kind is UpdateKind.CLIMATE and state.hvac is not None:
            state = replace(state, hvac=state.hvac.patched(Hvac.from_payload(payload)))
        elif kind is UpdateKind.CHARGING and state.charging is not None:
            state = replace(state, charging=state.charging.patched(Charging.from_payload(payload)))
        else:
            return
        self._state = state
        self.data = self._overlay()
        self.last_update_success = True
        self.async_update_listeners()

    # ----------------------------------------------------------------------
    # Polling
    # ----------------------------------------------------------------------

    @property
    def polling(self) -> bool:
        """Whether the car is polled."""
        return self._polling

    async def async_set_polling(self, enabled: bool) -> None:
        """Turn polling on or off; pushes keep working either way."""
        resumed = enabled and not self._polling
        self._polling = enabled
        self.update_interval = self._interval * self._busy_factor if enabled else None
        if resumed:
            await self.async_request_refresh()

    async def _read[T](self, name: str, read: Callable[[str], Awaitable[T]]) -> T | None:
        """Read one optional section. Returns ``None`` when there is nothing new.

        The cloud says "not supported" for unrelated, passing problems too, so
        the section is only left alone for a while.
        """
        if monotonic() < self._unsupported.get(name, 0.0):
            return None
        try:
            data = await read(self.vehicle.vin)
        except BydAuthenticationError as exc:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from exc
        except BydNotSupportedError as exc:
            if name == _TELEMETRY:
                # every car has it: count it as a failure, so it gets noticed
                raise
            if name not in self._unsupported:
                _LOGGER.info("The car does not provide %s (code %s)", name, exc.code)
            self._unsupported[name] = monotonic() + _RETRY_UNSUPPORTED
        except BydDataUnavailableError as exc:
            _LOGGER.debug("No new %s, the car may be asleep: %s", name, exc)
        else:
            self._unsupported.pop(name, None)
            return data
        return None

    async def _async_update_data(self) -> VehicleState:
        """Read everything that is due."""
        force, self._force = self._force, False
        if not self._polling and not force:
            return self._overlay()
        busy = False
        error: BydError | None = None

        try:
            if (realtime := await self._read(_TELEMETRY, self.client.get_realtime)) is not None:
                self._state = replace(
                    self._state, realtime=merge_realtime(self._state.realtime, realtime)
                )
        except BydError as exc:
            error = exc
            busy = isinstance(exc, BydServiceBusyError)

        # Do not insist with a backend that is already struggling.
        if error is None:
            try:
                await self._update_details(force)
            except BydError as exc:
                busy = isinstance(exc, BydServiceBusyError)
                _LOGGER.debug("Partial update: %s", exc)

        self._busy_factor = min(self._busy_factor * 2, _MAX_BUSY_FACTOR) if busy else 1
        if self._polling:
            self.update_interval = self._interval * self._busy_factor

        if error is not None:
            self._failures += 1
            if self._state.realtime is None or self._failures >= _MAX_FAILURES:
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="update_failed",
                    translation_placeholders={"error": str(error)},
                ) from error
            _LOGGER.debug("Update failed, keeping the last state: %s", error)
        else:
            self._failures = 0
        return self._overlay()

    async def _update_details(self, force: bool) -> None:
        realtime, hvac = self._state.realtime, self._state.hvac
        climate_matters = (
            force
            or hvac is None
            or hvac.is_on
            or (realtime is not None and (realtime.is_on or realtime.ac_running))
        )
        if climate_matters and (new := await self._read("climate", self.client.get_hvac)):
            self._state = replace(self._state, hvac=new)
        if charging := await self._read("charging", self.client.get_charging):
            self._state = replace(self._state, charging=charging)
        if self.gps_enabled and monotonic() >= self._gps_due:
            # set first, so a failure does not turn into an attempt per poll
            self._gps_due = monotonic() + self._gps_interval - 5
            if gps := await self._read("location", self.client.get_gps):
                self._state = replace(self._state, gps=gps)

    # ----------------------------------------------------------------------
    # Commands
    # ----------------------------------------------------------------------

    async def async_command(
        self,
        command: Command,
        params: Mapping[str, Any] | None = None,
        *,
        expected: Mapping[tuple[str, str], Any] | None = None,
    ) -> None:
        """Run a command, then show and re-read its effect."""
        try:
            await self.client.execute(self.vehicle.vin, command, params)
        except BydPinError as exc:
            if exc.code == "no_pin":
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="pin_missing"
                ) from exc
            self.report_pin_problem()
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="pin_rejected",
                translation_placeholders={"code": exc.code},
            ) from exc
        except BydNotSupportedError as exc:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="not_supported"
            ) from exc
        except BydCommandError as exc:
            # without confirmation it may still have run
            self._schedule_refresh_after_command()
            key = "command_timeout" if exc.code == "timeout" else "command_rejected"
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key=key) from exc
        except BydError as exc:
            self._schedule_refresh_after_command()
            if isinstance(exc, BydAuthenticationError):
                self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(exc)},
            ) from exc

        self._schedule_refresh_after_command()
        until = monotonic() + _EXPECTATION_SECONDS
        self._expected.update({key: (value, until) for key, value in (expected or {}).items()})
        self.data = self._overlay()
        self.async_update_listeners()

    def report_pin_problem(self) -> None:
        """Tell the user, in Repairs, that the PIN no longer works."""
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"pin_rejected_{self.config_entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="pin_rejected",
        )

    @callback
    def _schedule_refresh_after_command(self) -> None:
        async def refresh(_now: Any) -> None:
            self._cancel_refresh = None
            self._force = True
            await self.async_refresh()

        self.cancel_scheduled_refresh()
        self._cancel_refresh = async_call_later(self.hass, _REFRESH_AFTER_COMMAND, refresh)

    @callback
    def cancel_scheduled_refresh(self) -> None:
        """Cancel the refresh that follows a command."""
        if self._cancel_refresh is not None:
            self._cancel_refresh()
            self._cancel_refresh = None


def create_pin_guard(entry: ConfigEntry) -> PinGuard:
    """Create the PIN guard of an entry."""
    return PinGuard(
        entry.data.get(CONF_CONTROL_PIN), required=entry.options.get(CONF_REQUIRE_PIN, True)
    )
