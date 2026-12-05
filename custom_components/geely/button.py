"""A button that asks the car to upload, then reads that upload."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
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
    cars = entry.data.get(CONF_VEHICLES, [])
    entities = []
    for car in cars:
        vin = car["vin"]
        caps = coordinator.controls_for(vin)
        entities.append(GeelyFetch(coordinator, vin))
        entities.append(GeelyResetConsumption(coordinator, vin))
        if caps.get("find"):
            entities.append(GeelyCommand(coordinator, vin, "find", "Find car", "find"))
            entities.append(GeelyCommand(coordinator, vin, "lights", "Flash lights", "lights"))
        if caps.get("boot"):
            entities.append(GeelyCommand(coordinator, vin, "boot", "Release boot", "boot"))
        if caps.get("frunk"):
            entities.append(GeelyCommand(coordinator, vin, "frunk", "Release front trunk", "frunk"))
        if caps.get("windows"):
            entities.append(GeelyCommand(coordinator, vin, "vent", "Vent windows", "windows_vent"))
    async_add_entities(entities)


class GeelyFetch(GeelyEntity, ButtonEntity):
    """One press wakes the car and reads the status it uploads."""

    def __init__(self, coordinator: GeelyCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "fetch", "Fetch status")

    async def async_press(self) -> None:
        await self.coordinator.async_fetch(self._vin)


class GeelyResetConsumption(GeelyEntity, ButtonEntity):
    """One press starts the since-reset consumption window."""

    def __init__(self, coordinator: GeelyCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "reset_consumption", "Reset consumption")

    async def async_press(self) -> None:
        await self.coordinator.async_reset_consumption(self._vin)


class GeelyCommand(GeelyEntity, ButtonEntity):
    """One press sends one command the app sends."""

    def __init__(self, coordinator: GeelyCoordinator, vin: str,
                 key: str, name: str, action: str) -> None:
        super().__init__(coordinator, vin, key, name)
        self._action = action

    async def async_press(self) -> None:
        await self.coordinator.async_command(self._vin, self._action)
