"""Door lock."""

from __future__ import annotations

from typing import Any

from homeassistant.components.lock import LockEntity
from homeassistant.const import ATTR_CODE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import Command
from .coordinator import BydConfigEntry, BydCoordinator, PinGuard
from .entity import BydEntity

PARALLEL_UPDATES = 0

# Also matches nothing at all, so that locking never needs a code.
_CODE_FORMAT = r"^([0-9]{6})?$"
_LOCKS = (
    "left_front_door_lock",
    "right_front_door_lock",
    "left_rear_door_lock",
    "right_rear_door_lock",
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BydConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the locks."""
    data = entry.runtime_data
    async_add_entities(
        BydLock(coordinator, data.pin_guard)
        for coordinator in data.coordinators.values()
        if coordinator.capabilities.supports("lock", default=True)
    )


class BydLock(BydEntity, LockEntity):
    """The doors of the car."""

    _attr_translation_key = "lock"

    def __init__(self, coordinator: BydCoordinator, pin_guard: PinGuard) -> None:
        """Create the lock."""
        super().__init__(coordinator, "lock")
        self._pin_guard = pin_guard

    @property
    def is_locked(self) -> bool | None:
        """Whether every door is locked; unknown while the car sleeps."""
        realtime = self.state_data.realtime
        return realtime.is_locked if realtime is not None else None

    @property
    def code_format(self) -> str | None:
        """Make the frontend ask for the PIN when the next step is unlocking."""
        if self._pin_guard.required and self.is_locked is not False:
            return _CODE_FORMAT
        return None

    async def async_lock(self, **kwargs: Any) -> None:
        """Lock the car."""
        self._attr_is_locking = True
        self.async_write_ha_state()
        try:
            await self.coordinator.async_command(Command.LOCK, expected=_expected(True))
        finally:
            self._attr_is_locking = False
            self.async_write_ha_state()

    async def async_unlock(self, **kwargs: Any) -> None:
        """Unlock the car, after checking the PIN here and with the cloud."""
        self._pin_guard.check(kwargs.get(ATTR_CODE))
        self._attr_is_unlocking = True
        self.async_write_ha_state()
        try:
            await self.coordinator.async_command(Command.UNLOCK, expected=_expected(False))
        finally:
            self._attr_is_unlocking = False
            self.async_write_ha_state()


def _expected(locked: bool) -> dict[tuple[str, str], bool]:
    return {("realtime", name): locked for name in _LOCKS}
