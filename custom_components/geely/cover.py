"""Windows. Open, close, and the ventilate command are the app's own."""

from __future__ import annotations

from homeassistant.components.cover import CoverEntity, CoverEntityFeature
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
        GeelyWindows(coordinator, car["vin"])
        for car in entry.data.get(CONF_VEHICLES, [])
        if coordinator.controls_for(car["vin"]).get("windows")
    )


class GeelyWindows(GeelyEntity, CoverEntity):
    """All the windows together."""

    _attr_supported_features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE

    def __init__(self, coordinator: GeelyCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "windows", "Windows")

    @property
    def is_closed(self) -> bool | None:
        """The car does not report whether the windows are shut."""
        return None

    async def async_open_cover(self, **kwargs) -> None:
        await self.coordinator.async_command(self._vin, "windows_open")

    async def async_close_cover(self, **kwargs) -> None:
        await self.coordinator.async_command(self._vin, "windows_close")
