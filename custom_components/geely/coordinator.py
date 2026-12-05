"""Polling coordinator. One read of each car, on a timer.

When the cloud copy has gone quiet, one request asks the car to upload a
fresh status. That is the request the Geely app sends when its map is opened,
and it wakes the car. It is not sent on every poll.
"""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .cloud.capabilities import controls
from .cloud.client import GeelyClient, GeelyError, VehicleLink
from .cloud.commands import CommandError, action_body, schedule_body
from .cloud.regions import RegionUnavailable
from .cloud.transport import GuardedTransport, TlsTransport
from .const import (
    CONF_ACTIVE_SECONDS,
    CONF_PARKED_SECONDS,
    CONF_VEHICLES,
    DEFAULT_ACTIVE_SECONDS,
    DEFAULT_PARKED_SECONDS,
    DOMAIN,
    WAKE_SETTLE_SECONDS,
)
from .session import account_from_data, link_from_saved
from .snapshot import (
    charge_rate,
    consumption,
    fresh_upload_due,
    keep,
    parse_status,
    report_age_seconds,
    reported_days,
)
from .trips import TripLog

_LOGGER = logging.getLogger(__name__)


class GeelyCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Latest parsed snapshot for every car on the account, keyed by VIN."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.entry = entry
        self.trips = TripLog(hass.config.path("geely_trips.json"))
        self._client = GeelyClient(GuardedTransport(TlsTransport()))
        self._catalogues: dict[str, list] = {}
        # The read token lives on the link. A new link every poll would open
        # a new Geely session every poll, and Geely allows only one.
        self._links: dict[str, VehicleLink] = {}
        self._woke_at: dict[str, float] = {}
        self._force: set[str] = set()
        active = int(entry.options.get(CONF_ACTIVE_SECONDS, DEFAULT_ACTIVE_SECONDS))
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=active),
        )

    def _poll(self) -> dict[str, dict[str, Any]]:
        account = account_from_data(dict(self.entry.data))
        found: dict[str, dict[str, Any]] = {}
        moving = False
        for saved in self.entry.data.get(CONF_VEHICLES, []):
            try:
                link = self._link_for(saved)
                vin = str(saved["vin"])
                raw = self._client.read_status(account, link)
                raw = self._refresh_if_quiet(account, link, vin, raw)
                state = self._client.read_vehicle_state(account, link)
                reservation = self._client.read_charging_reservation(account, link)
                if vin not in self._catalogues:
                    catalogue = self._client.read_catalogue(account, link)
                    if isinstance(catalogue, list):
                        self._catalogues[vin] = catalogue
            except GeelyError as err:
                if err.kind == "auth":
                    _LOGGER.warning(
                        "Geely ended the sign-in (result %s)", err.code or "unknown")
                    raise ConfigEntryAuthFailed("Sign-in expired") from None
                raise UpdateFailed(err.kind) from None
            except RegionUnavailable:
                raise UpdateFailed("region") from None
            parsed = parse_status(raw)
            catalogue = self._catalogues.get(vin)
            parsed["days_to_service"] = reported_days(
                parsed.get("days_to_service"), catalogue)
            parsed.update(charge_rate(raw, catalogue))
            parsed.update(consumption(raw))
            parsed["name"] = saved.get("name") or "Geely"
            parsed["series"] = saved.get("series") or ""
            parsed["status"] = keep(raw)
            parsed["state"] = keep(state)
            parsed["reservation"] = keep(reservation)
            parsed["catalogue"] = keep(self._catalogues.get(vin, []))
            slot = controls(catalogue).get("schedule")
            biz = {"slot_2": "2", "slot_6": "6"}.get(slot or "")
            if biz:
                try:
                    parsed["schedule"] = self._client.read_charge_schedule(account, link, biz)
                except GeelyError as err:
                    if err.kind == "auth":
                        raise ConfigEntryAuthFailed("Sign-in expired") from None
                    parsed["schedule"] = None
            found[vin] = parsed
            self._remember_trip(vin, parsed, raw)
            if parsed.get("engine_on") or parsed.get("charging"):
                moving = True
        parked = int(self.entry.options.get(
            CONF_PARKED_SECONDS, DEFAULT_PARKED_SECONDS))
        active = int(self.entry.options.get(
            CONF_ACTIVE_SECONDS, DEFAULT_ACTIVE_SECONDS))
        self.update_interval = timedelta(seconds=active if moving else parked)
        return found

    def _refresh_if_quiet(self, account, link: VehicleLink, vin: str,
                           raw: dict) -> dict:
        """Ask a quiet car to upload, then read again. A manual fetch always asks."""
        forced = vin in self._force
        self._force.discard(vin)
        since = (time.monotonic() - self._woke_at[vin]
                 if vin in self._woke_at else 10**9)
        if not fresh_upload_due(
                report_age_seconds(raw, time.time()), since, forced=forced):
            return raw
        try:
            self._client.request_upload(account, link)
        except GeelyError as err:
            if err.kind == "auth":
                raise
            _LOGGER.warning(
                "status refresh was refused (result %s)", err.code or "unknown")
            self._woke_at[vin] = time.monotonic()
            return raw
        self._woke_at[vin] = time.monotonic()
        time.sleep(WAKE_SETTLE_SECONDS)
        return self._client.read_status(account, link)

    def _write_consumption(self, parsed: dict, figures: dict) -> None:
        """Copy the four saved-drive figures onto the entity values."""
        parsed["trip_consumption_kwh_100"] = figures["trip"]
        parsed["trip_consumption_source"] = None if figures["trip"] is None else "estimated"
        parsed["trip_km"] = figures["trip_km"]
        parsed["trip_drives"] = figures["trip_drives"]
        parsed["since_charge_kwh_100"] = figures["since_charge"]
        parsed["since_charge_source"] = None if figures["since_charge"] is None else "estimated"
        parsed["since_charge_km"] = figures["since_charge_km"]
        parsed["since_charge_drives"] = figures["since_charge_drives"]
        parsed["consumption_kwh_100"] = figures["all_time"]
        parsed["consumption_source"] = None if figures["all_time"] is None else "estimated"
        parsed["all_time_km"] = figures["all_time_km"]
        parsed["all_time_drives"] = figures["all_time_drives"]
        parsed["since_reset_kwh_100"] = figures["since_reset"]
        parsed["since_reset_source"] = None if figures["since_reset"] is None else "estimated"
        parsed["since_reset_km"] = figures["since_reset_km"]
        parsed["since_reset_drives"] = figures["since_reset_drives"]

    async def async_reset_consumption(self, vin: str) -> None:
        """Start the since-reset window. The saved drives stay."""
        def _do() -> dict:
            self.trips.reset(vin, time.time())
            return self.trips.windows(vin)

        figures = await self.hass.async_add_executor_job(_do)
        current = dict(self.data or {})
        car = dict(current.get(vin) or {})
        self._write_consumption(car, figures)
        current[vin] = car
        self.async_set_updated_data(current)

    def controls_for(self, vin: str) -> dict:
        """The commands this car's catalogue allows."""
        return controls(self._catalogues.get(vin))

    def _saved(self, vin: str) -> dict:
        for saved in self.entry.data.get(CONF_VEHICLES, []):
            if str(saved.get("vin")) == vin:
                return saved
        raise CommandError("That car is not on this account")

    def _send_command(self, vin: str, action: str, options: dict) -> None:
        saved = self._saved(vin)
        account = account_from_data(dict(self.entry.data))
        link = self._link_for(saved)
        caps = self.controls_for(vin)
        if action in ("schedule_on", "schedule_off"):
            stored = ((self.data or {}).get(vin) or {}).get("schedule")
            command = "start" if action == "schedule_on" else "stop"
            body = schedule_body(caps.get("schedule"), command, stored, link.vin)
            self._client.set_charge_schedule(account, link, body)
            return
        body = action_body(action, account.user_id, caps, **options)
        self._client.send_telematics(account, link, body)

    async def async_command(self, vin: str, action: str, **options: Any) -> None:
        """Send one app command, then read the car again."""
        try:
            await self.hass.async_add_executor_job(self._send_command, vin, action, options)
        except CommandError as err:
            raise HomeAssistantError(str(err)) from None
        except GeelyError as err:
            if err.kind == "auth":
                raise ConfigEntryAuthFailed("Sign-in expired") from None
            raise HomeAssistantError("Geely did not accept the command") from None
        await self.async_request_refresh()

    async def async_fetch(self, vin: str) -> None:
        """Wake the car and read now, even if an automatic wake just happened."""
        self._force.add(vin)
        await self.async_request_refresh()

    def _link_for(self, saved: dict) -> VehicleLink:
        """The same open channel across polls, so the read token is reused."""
        vin = str(saved["vin"])
        link = self._links.get(vin)
        if link is None:
            link = link_from_saved(saved)
            self._links[vin] = link
        return link

    def _remember_trip(self, vin: str, parsed: dict, raw: Any) -> None:
        when = time.time()
        if isinstance(raw, dict):
            vehicle = raw.get("vehicleStatus")
            stamp = vehicle.get("updateTime") if isinstance(vehicle, dict) else None
            if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > 0:
                when = float(stamp) / 1000.0
        try:
            self.trips.observe(vin, {
                "t": when,
                "engine_on": parsed.get("engine_on"),
                "odometer_km": parsed.get("odometer_km"),
                "latitude": parsed.get("latitude"),
                "longitude": parsed.get("longitude"),
                "altitude_m": parsed.get("altitude_m"),
                "battery_pct": parsed.get("battery_pct"),
                "charging": parsed.get("charging") if isinstance(parsed.get("charging"), bool) else None,
            })
        except Exception as err:
            _LOGGER.debug("trip record failed: %s", type(err).__name__)
        try:
            self._write_consumption(parsed, self.trips.windows(vin))
        except Exception as err:
            _LOGGER.debug("consumption record failed: %s", type(err).__name__)

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        try:
            return await self.hass.async_add_executor_job(self._poll)
        except (ConfigEntryAuthFailed, UpdateFailed):
            raise
        except Exception as err:
            _LOGGER.debug("status read failed: %s", type(err).__name__)
            raise UpdateFailed(type(err).__name__) from None
