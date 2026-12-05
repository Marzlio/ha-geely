"""Lock and unlock. Shown only when the car's catalogue lists a lock."""

from __future__ import annotations

from homeassistant.components.lock import LockEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_VEHICLES
from .coordinator import GeelyCoordinator
from .entity import GeelyEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: GeelyCoordinator = entry.runtime_data
    async_add_entities(
        GeelyLock(coordinator, car["vin"])
        for car in entry.data.get(CONF_VEHICLES, [])
        if coordinator.controls_for(car["vin"]).get("lock")
    )


class GeelyLock(GeelyEntity, LockEntity):
    """The doors. Locking and unlocking use the app's own commands."""

    def __init__(self, coordinator: GeelyCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "lock", "Doors")

    @property
    def is_locked(self) -> bool | None:
        locked = self.car.get("lock_driver")
        return locked if isinstance(locked, bool) else None

    async def async_lock(self, **kwargs) -> None:
        await self.coordinator.async_command(self._vin, "lock")

    async def async_unlock(self, **kwargs) -> None:
        await self.coordinator.async_command(self._vin, "unlock")
