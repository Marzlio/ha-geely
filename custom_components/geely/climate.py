"""Air conditioning. The temperature range comes from the car's catalogue."""

from __future__ import annotations

from homeassistant.components.climate import ClimateEntity, ClimateEntityFeature, HVACMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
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
        GeelyClimate(coordinator, car["vin"])
        for car in entry.data.get(CONF_VEHICLES, [])
        if coordinator.controls_for(car["vin"]).get("climate")
    )


class GeelyClimate(GeelyEntity, ClimateEntity):
    """Turn the air conditioning on or off, at a chosen temperature."""

    _attr_hvac_modes = [HVACMode.OFF, HVACMode.COOL]
    _attr_supported_features = ClimateEntityFeature.TARGET_TEMPERATURE
    _attr_temperature_unit = UnitOfTemperature.CELSIUS

    def __init__(self, coordinator: GeelyCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "climate", "Air conditioning")
        caps = coordinator.controls_for(vin)
        self._attr_min_temp = float(caps.get("temp_min") or 16)
        self._attr_max_temp = float(caps.get("temp_max") or 28)
        self._attr_target_temperature_step = float(caps.get("temp_step") or 1)
        self._target = self._attr_min_temp

    @property
    def current_temperature(self) -> float | None:
        cabin = self.car.get("cabin_c")
        return cabin if isinstance(cabin, (int, float)) else None

    @property
    def target_temperature(self) -> float:
        return self._target

    @property
    def hvac_mode(self) -> HVACMode | None:
        return None

    async def async_set_temperature(self, **kwargs) -> None:
        temperature = kwargs.get("temperature")
        if temperature is None:
            return
        self._target = float(temperature)
        await self.coordinator.async_command(self._vin, "ac_on", temperature=self._target)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        action = "ac_off" if hvac_mode == HVACMode.OFF else "ac_on"
        await self.coordinator.async_command(self._vin, action, temperature=self._target)
