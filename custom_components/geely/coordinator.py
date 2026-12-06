"""Polling coordinator. One read of each car, on a timer.

When the cloud copy has gone quiet, one request asks the car to upload a
fresh status. That is the request the Geely app sends when its map is opened,
and it wakes the car. It is not sent on every poll.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .cloud.capabilities import controls
from .cloud.client import GeelyClient, GeelyError, VehicleLink
from .cloud.commands import (
    BUSY_CODE,
    CommandError,
    action_body,
    deliver,
    schedule_body,
    still_busy,
)
from .cloud.regions import RegionUnavailable
from .cloud.transport import GuardedTransport, TlsTransport
from .const import (
    CONF_ACTIVE_SECONDS,
    CONF_PARKED_SECONDS,
    CONF_VEHICLES,
    CONF_WAKE_SECONDS,
    DEFAULT_ACTIVE_SECONDS,
    DEFAULT_PARKED_SECONDS,
    DOMAIN,
    WAKE_GAP_SECONDS,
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
_LOG_LEVELS = {"info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}
_COMMANDS = {
    "lock": "Lock doors",
    "unlock": "Unlock doors",
    "boot": "Release boot",
    "frunk": "Release front trunk",
    "find": "Find car",
    "lights": "Flash lights",
    "ac_on": "Air conditioning on",
    "ac_off": "Air conditioning off",
    "windows_open": "Open windows",
    "windows_close": "Close windows",
    "windows_vent": "Vent windows",
    "charge_start": "Start charging",
    "charge_stop": "Stop charging",
    "schedule_on": "Scheduled charging on",
    "schedule_off": "Scheduled charging off",
    "fetch": "Fetch status",
    "reset_consumption": "Reset consumption",
}


def _percent_at(path: str, entity_id: str, when: float) -> float | None:
    """The battery percent recorded at or just before a moment."""
    import sqlite3

    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None
    try:
        meta = conn.execute(
            "SELECT metadata_id FROM states_meta WHERE entity_id = ?",
            (entity_id,),
        ).fetchone()
        if not meta:
            return None
        row = conn.execute(
            """
            SELECT state FROM states
            WHERE metadata_id = ? AND last_updated_ts <= ?
              AND state NOT IN ('unknown', 'unavailable', 'none', '')
            ORDER BY last_updated_ts DESC
            LIMIT 1
            """,
            (meta[0], when),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if not row:
        return None
    try:
        percent = float(row[0])
    except (TypeError, ValueError):
        return None
    if not 0 <= percent <= 100:
        return None
    return percent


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
        self._woke_wall: dict[str, float] = {}
        self._force: set[str] = set()
        self._battery_ids: dict[str, str] = {}
        self._command_log: list[dict[str, str]] = []
        self._pending: list[tuple[str, str]] = []
        self._command_gates: dict[str, threading.Lock] = {}
        self._quiet_until: dict[str, float] = {}
        active = int(entry.options.get(CONF_ACTIVE_SECONDS, DEFAULT_ACTIVE_SECONDS))
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=active),
        )
        self._load_command_log()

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
            parsed["read_at"] = time.time()
            parsed["woke_at"] = self._woke_wall.get(vin)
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
        gap = int(self.entry.options.get(CONF_WAKE_SECONDS, WAKE_GAP_SECONDS))
        if not forced and self._command_pending(vin):
            return raw
        if not fresh_upload_due(
                report_age_seconds(raw, time.time()), since, forced=forced, gap=gap):
            return raw
        try:
            self._run_command(
                vin, lambda: self._client.request_upload(account, link),
                "Status refresh")
        except GeelyError as err:
            if err.kind == "auth":
                raise
            _LOGGER.warning(
                "status refresh was refused (result %s)", err.code or "unknown")
            detail = f" (code {err.code})" if err.code else ""
            self._pending.append(
                ("warning", f"The car refused a status refresh{detail}"))
            self._remember_wake(vin)
            return raw
        self._remember_wake(vin)
        time.sleep(WAKE_SETTLE_SECONDS)
        return self._client.read_status(account, link)

    def _remember_wake(self, vin: str) -> None:
        """The gap uses a monotonic clock. The dashboard needs the wall time."""
        self._woke_at[vin] = time.monotonic()
        self._woke_wall[vin] = time.time()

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

    async def async_reset_consumption(self, vin: str, *, source: str = "Home Assistant") -> str:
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
        line = f"{source}: sent {_COMMANDS['reset_consumption']}"
        await self._record("info", line)
        return line

    def controls_for(self, vin: str) -> dict:
        """The commands this car's catalogue allows."""
        return controls(self._catalogues.get(vin))

    def _saved(self, vin: str) -> dict:
        for saved in self.entry.data.get(CONF_VEHICLES, []):
            if str(saved.get("vin")) == vin:
                return saved
        raise CommandError("That car is not on this account")

    def _command_pending(self, vin: str) -> bool:
        gate = self._command_gates.get(vin)
        if gate is not None and gate.locked():
            return True
        return time.monotonic() < self._quiet_until.get(vin, 0)

    def _run_command(self, vin: str, send, label: str = "Command") -> str:
        """One command at a time. A busy car is asked again, not overwritten.

        The waits and retries go into the command log, so a slow or stubborn
        delivery can be read back later instead of guessed at.
        """
        gate = self._command_gates.setdefault(vin, threading.Lock())

        def attempt():
            try:
                return send()
            except GeelyError as err:
                if still_busy(err.code):
                    return "busy"
                raise

        with gate:
            started = time.monotonic()
            result, quiet = deliver(
                attempt,
                quiet_until=self._quiet_until.get(vin, 0),
                now=time.monotonic,
                sleep=time.sleep,
                note=lambda text: self._pending.append(
                    ("info", f"{label}: {text}")),
            )
            if result == "busy":
                raise GeelyError("upstream", BUSY_CODE)
            self._quiet_until[vin] = quiet
            took = time.monotonic() - started
            if took >= 3:
                self._pending.append(
                    ("info", f"{label}: delivered after {took:.0f} s"))
            return result

    def _send_command(self, vin: str, action: str, options: dict) -> str:
        saved = self._saved(vin)
        account = account_from_data(dict(self.entry.data))
        link = self._link_for(saved)
        caps = self.controls_for(vin)
        name = _COMMANDS.get(action, action)
        if action in ("schedule_on", "schedule_off"):
            stored = ((self.data or {}).get(vin) or {}).get("schedule")
            command = "start" if action == "schedule_on" else "stop"
            body = schedule_body(caps.get("schedule"), command, stored, link.vin)
            return self._run_command(
                vin, lambda: self._client.set_charge_schedule(account, link, body),
                name)
        body = action_body(action, account.user_id, caps, **options)
        return self._run_command(
            vin, lambda: self._client.send_telematics(account, link, body), name)

    async def async_command(self, vin: str, action: str, *,
                            source: str = "Home Assistant", **options: Any) -> str:
        """Send one app command, then read the car again."""
        name = _COMMANDS.get(action, action)
        if action in ("ac_on", "ac_off") and options.get("temperature") is None:
            options["temperature"] = self.controls_for(vin).get("temp_min") or 16
        try:
            summary = await self.hass.async_add_executor_job(
                self._send_command, vin, action, options)
        except CommandError as err:
            await self._drain_pending()
            line = f"{source}: {name} was not sent. {err}"
            await self._record("warning", line)
            raise HomeAssistantError(line) from None
        except GeelyError as err:
            await self._drain_pending()
            if err.kind == "auth":
                line = f"{source}: {name} was not sent. Sign-in expired"
                await self._record("error", line)
                raise ConfigEntryAuthFailed("Sign-in expired") from None
            if still_busy(err.code):
                detail = ("the car had not finished the previous command "
                          "(code 8070), even after retries")
            else:
                detail = f"code {err.code}" if err.code else "no code"
            line = f"{source}: {name} was refused. {detail}"
            await self._record("error", line)
            raise HomeAssistantError(line) from None
        await self._drain_pending()
        line = f"{source}: sent {name}. {summary}"
        if action == "ac_on" and options.get("temperature") is not None:
            line = f"{source}: sent {name} at {float(options['temperature']):g}°C. {summary}"
        await self._record("info", line)
        await self.async_request_refresh()
        # The read above routinely returns the snapshot from before the
        # command. The car uploads its new state once it has executed, so a
        # second read a little later lets the screen catch up, the way the
        # app re-reads after a press.
        async def _read_again(_now) -> None:
            await self.async_request_refresh()

        async_call_later(self.hass, 15, _read_again)
        return line

    async def async_fetch(self, vin: str, *, source: str = "Home Assistant") -> str:
        """Wake the car and read now, even if an automatic wake just happened."""
        self._force.add(vin)
        await self.async_request_refresh()
        line = f"{source}: sent {_COMMANDS['fetch']}"
        await self._record("info", line)
        return line

    def _link_for(self, saved: dict) -> VehicleLink:
        """The same open channel across polls, so the read token is reused."""
        vin = str(saved["vin"])
        link = self._links.get(vin)
        if link is None:
            link = link_from_saved(saved)
            self._links[vin] = link
        return link

    def _fill_last_trip(self, vin: str) -> None:
        """The battery percent is not stored on drives recorded before it was kept."""
        window = self.trips.charge_window(vin)
        if window is None:
            return
        entity_id = self._battery_entity(vin)
        if not entity_id:
            return
        start = _percent_at(self.hass.config.path("home-assistant_v2.db"), entity_id, window["started"])
        end = _percent_at(self.hass.config.path("home-assistant_v2.db"), entity_id, window["ended"])
        if start is None or end is None:
            return
        self.trips.remember_charge(vin, window["id"], start, end)

    def _battery_entity(self, vin: str) -> str | None:
        found = self._battery_ids.get(vin)
        if found:
            return found
        from homeassistant.helpers import entity_registry as er

        entity_id = er.async_get(self.hass).async_get_entity_id(
            "sensor", DOMAIN, f"{vin}_battery_pct")
        if entity_id:
            self._battery_ids[vin] = entity_id
        return entity_id

    def _remember_trip(self, vin: str, parsed: dict, raw: Any) -> None:
        self._fill_last_trip(vin)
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
            result = await self.hass.async_add_executor_job(self._poll)
        except (ConfigEntryAuthFailed, UpdateFailed):
            await self._drain_pending()
            raise
        except Exception as err:
            _LOGGER.debug("status read failed: %s", type(err).__name__)
            await self._drain_pending()
            raise UpdateFailed(type(err).__name__) from None
        await self._drain_pending()
        return result

    def command_log(self) -> list[dict[str, str]]:
        """Recent commands, warnings, and errors. Newest last."""
        return list(self._command_log)

    def _load_command_log(self) -> None:
        import json

        path = self.hass.config.path("geely_command_log.json")
        try:
            with open(path, encoding="utf-8") as handle:
                rows = json.load(handle)
        except (OSError, ValueError):
            return
        if isinstance(rows, list):
            self._command_log = [
                row for row in rows
                if isinstance(row, dict) and "message" in row
            ][-80:]

    async def _drain_pending(self) -> None:
        pending = self._pending
        self._pending = []
        for level, message in pending:
            await self._record(level, message)

    async def _record(self, level: str, message: str) -> None:
        """Keep one line, and write it where the logbook and the file can show it."""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        _LOGGER.log(_LOG_LEVELS.get(level, logging.INFO), "%s", message)
        zone = self.hass.config.time_zone or "Africa/Johannesburg"
        self._command_log.append({
            "t": datetime.now(ZoneInfo(zone)).strftime("%d %b %H:%M:%S"),
            "level": level,
            "message": message,
        })
        del self._command_log[:-80]
        await self.hass.async_add_executor_job(self._write_command_log)
        if self.hass.services.has_service("logbook", "log"):
            await self.hass.services.async_call(
                "logbook", "log",
                {"name": "Geely", "message": message},
                blocking=False,
            )

    def _write_command_log(self) -> None:
        import json
        import os

        path = self.hass.config.path("geely_command_log.json")
        temporary = path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(self._command_log, handle)
        os.replace(temporary, path)
