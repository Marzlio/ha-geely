"""Charging controls. A switch exists only when the catalogue lists it."""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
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
    entities: list[SwitchEntity] = []
    for car in entry.data.get(CONF_VEHICLES, []):
        caps = coordinator.controls_for(car["vin"])
        if caps.get("charge_switch"):
            entities.append(GeelyChargeNow(coordinator, car["vin"]))
        if caps.get("schedule"):
            entities.append(GeelySchedule(coordinator, car["vin"]))
    async_add_entities(entities)


class GeelyChargeNow(GeelyEntity, SwitchEntity):
    """Start or stop a charge. This E2's catalogue has no such switch."""

    def __init__(self, coordinator: GeelyCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "charge_now", "Charge now")

    @property
    def is_on(self) -> bool | None:
        charging = self.car.get("charging")
        return charging if isinstance(charging, bool) else None

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_command(self._vin, "charge_start")

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_command(self._vin, "charge_stop")


class GeelySchedule(GeelyEntity, SwitchEntity):
    """Turn the car's saved charging window on or off.

    The times stay as they are. The window is set in the Geely app.
    """

    def __init__(self, coordinator: GeelyCoordinator, vin: str) -> None:
        super().__init__(coordinator, vin, "charge_schedule", "Scheduled charging")

    @property
    def is_on(self) -> bool | None:
        if self.coordinator.controls_for(self._vin).get("schedule") == "slot_2":
            status = self.car.get("status")
            if not isinstance(status, dict):
                return None
            electric = ((status.get("vehicleStatus") or {}).get("additionalVehicleStatus") or {}).get(
                "electricVehicleStatus") or {}
            state = str(electric.get("chargeSts"))
            if state in ("0", "1"):
                return state == "1"
            return None
        schedule = self.car.get("schedule")
        if not isinstance(schedule, dict):
            return None
        active = str(schedule.get("bcCycleActive")).lower()
        if active in ("true", "false"):
            return active == "true"
        return None

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_command(self._vin, "schedule_on")

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_command(self._vin, "schedule_off")
