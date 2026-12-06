"""The command bodies the Geely app sends. Nothing here opens a connection.

Each body is the one captured from the app for that car's catalogue. A car
whose catalogue does not list the feature gets no body, rather than a guess.
"""

from __future__ import annotations

import time
from typing import Any


class CommandError(Exception):
    """The command cannot be sent. The message names no account and no car."""


# The gateway answers 8070 while the previous command is still running.
# The new one is dropped, not queued. The app waits; these are that wait.
BUSY_CODE = "8070"
COMMAND_GAP_SECONDS = 12
BUSY_RETRIES = (8, 8, 8)


def still_busy(code: Any) -> bool:
    return str(code) == BUSY_CODE


def deliver(send, *, quiet_until: float, now, sleep,
            note=lambda text: None) -> tuple[Any, float]:
    """Send one command after the previous one has had time to finish.

    `send` returns a result, or the string "busy" when the car still has the
    last command. Any other exception is left to the caller. A command the
    car is still too busy to take is tried again, then given up. Each wait
    is told to `note`, so the command log can show what actually happened.
    """
    remain = quiet_until - now()
    if remain > 0:
        note(f"waited {remain:.0f} s for the previous command to finish")
        sleep(remain)
    for delay in (0, *BUSY_RETRIES):
        if delay:
            note(f"the car was still busy (code {BUSY_CODE}), trying again in {delay} s")
            sleep(delay)
        outcome = send()
        if outcome != "busy":
            return outcome, now() + COMMAND_GAP_SECONDS
    return "busy", quiet_until


def _stamp(now_ms: int | None) -> str:
    return str(int(time.time() * 1000) if now_ms is None else now_ms)


def telematics(service_id: str, command: str, parameters: list[dict],
               user_id: str, *, duration: int = 0, now_ms: int | None = None) -> dict:
    """One telematics command, with the scheduling block the app sends."""
    return {
        "command": command,
        "creator": "tc",
        "serviceId": service_id,
        "serviceParameters": parameters,
        "timestamp": _stamp(now_ms),
        "userId": str(user_id),
        "operationScheduling": {
            "duration": duration,
            "interval": 0,
            "occurs": 1,
            "recurrentOperation": False,
        },
    }


def _temp(value: Any, caps: dict, *, whole: bool) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError) as err:
        raise CommandError("Choose a temperature first") from err
    lo = float(caps.get("temp_min") or 16)
    hi = float(caps.get("temp_max") or 28)
    if not lo <= number <= hi:
        raise CommandError("That temperature is outside the car's range")
    if whole:
        return str(int(round(number)))
    return f"{number:.1f}"


def action_body(action: str, user_id: str, caps: dict, *,
                temperature: Any = None, now_ms: int | None = None) -> dict:
    """The telematics body for one button, lock, window, or climate action."""
    caps = caps or {}

    def send(service_id: str, command: str, parameters: list[dict], duration: int = 0) -> dict:
        return telematics(service_id, command, parameters, user_id,
                          duration=duration, now_ms=now_ms)

    if action == "lock":
        if not caps.get("lock"):
            raise CommandError("This car has no lock command")
        return send("RDL_2", "start", [{"key": "door", "value": "all"}])
    if action == "unlock":
        if not caps.get("lock"):
            raise CommandError("This car has no lock command")
        return send("RDU_2", "start", [{"key": "door", "value": "all"}])
    if action == "boot":
        if caps.get("boot") == "rtu":
            return send("RTU", "start", [])
        if caps.get("boot") == "rdu":
            return send("RDU_2", "start", [{"key": "target", "value": "trunk"}])
        raise CommandError("This car has no boot command")
    if action == "frunk":
        if not caps.get("frunk"):
            raise CommandError("This car has no front trunk")
        return send("rlu", "start", [
            {"key": "operation", "value": "1"},
            {"key": "rlu.target", "value": "1"},
        ])
    if action == "find":
        if not caps.get("find"):
            raise CommandError("This car has no find command")
        return send("RHL", "start", [{"key": "rhl", "value": "horn-light-flash"}])
    if action == "lights":
        if not caps.get("find"):
            raise CommandError("This car has no find command")
        return send("RHL", "start", [{"key": "rhl", "value": "light-flash"}])
    if action in ("ac_on", "ac_off"):
        scheme = caps.get("climate")
        if scheme == "rce":
            return send("RCE", "start" if action == "ac_on" else "stop",
                        [{"key": "rce", "value": _temp(temperature, caps, whole=True)}], 60)
        if scheme == "rce_2":
            return send(
                "RCE_2", "start" if action == "ac_on" else "stop",
                [{"key": "rce.conditioner", "value": "1"},
                 {"key": "rce.temp", "value": _temp(temperature, caps, whole=False)}],
                180 if action == "ac_on" else 0)
        raise CommandError("This car has no air conditioning command")
    if action in ("windows_open", "windows_close", "windows_vent"):
        scheme = caps.get("windows")
        if scheme == "rws":
            if action == "windows_open":
                return send("RWS", "start", [{"key": "rws", "value": "window"}])
            if action == "windows_close":
                return send("RWS", "stop", [{"key": "rws", "value": "all"}])
            return send("RWS", "start", [{"key": "rws", "value": "ventilate"}])
        if scheme == "rws_2":
            if action == "windows_close":
                return send("RWS_2", "stop", [{"key": "target", "value": "window"}])
            target = "ventilate" if action == "windows_vent" else "window"
            return send("RWS_2", "start", [{"key": "target", "value": target}])
        raise CommandError("This car has no window command")
    if action == "charge_start":
        if not caps.get("charge_switch"):
            raise CommandError("This car has no charge switch")
        return send("RCS", "start", [
            {"key": "operation", "value": "1"},
            {"key": "rcs.restart", "value": "1"},
        ])
    if action == "charge_stop":
        if not caps.get("charge_switch"):
            raise CommandError("This car has no charge switch")
        return send("RCS", "stop", [
            {"key": "operation", "value": "0"},
            {"key": "rcs.terminate", "value": "1"},
        ])
    raise CommandError("That command is not available")


def _minutes(hhmm: str) -> int:
    hour, minute = str(hhmm).split(":")
    return int(hour) * 60 + int(minute)


def window_length(start: str, end: str) -> str:
    """How long a charging window runs, as HH:MM, across midnight."""
    length = (_minutes(end) - _minutes(start)) % (24 * 60)
    if not length:
        raise CommandError("The charging window has no length")
    return f"{length // 60:02d}:{length % 60:02d}"


def schedule_body(slot: str | None, command: str, schedule: Any, vin: str, *,
                  now_ms: int | None = None) -> dict:
    """The schedule toggle, keeping the window the car already has.

    No start or end time is invented. Without a window already on the car,
    nothing is sent.
    """
    saved = schedule if isinstance(schedule, dict) else {}
    if slot == "slot_2":
        windows = saved.get("scheduleList")
        window = windows[0] if isinstance(windows, list) and windows and isinstance(windows[0], dict) else {}
        start = window.get("startTime")
        end = window.get("endtime")
        if not start or not end:
            raise CommandError("Set the charging window in the Geely app first")
        return {
            "bizType": "2",
            "command": command,
            "pin": "",
            "scheduleList": [{
                "day": window.get("day") or "1,2,3,4,5,6,7",
                "duration": window_length(str(start), str(end)),
                "startTime": start,
                "timerActivation": "1",
            }],
            "sessionId": "",
            "timerId": "2",
            "timestamp": _stamp(now_ms),
            "vin": vin,
        }
    if slot == "slot_6":
        start = saved.get("rbcStartTime")
        end = saved.get("rbcEndTime")
        if not start or not end:
            raise CommandError("Set the charging window in the Geely app first")
        model = saved.get("chargeModel") or saved.get("rbcModel") or "0"
        return {
            "bizType": "6",
            "command": command,
            "chargeModel": str(model),
            "endTime": "",
            "pin": vin,
            "rbc": str(saved.get("rbc") or "2"),
            "rbcEndTime": end,
            "rbcStartTime": start,
            "rbcTarget": str(saved.get("rbcTarget") or "2"),
            "scheduledTime": "",
            "sessionId": "",
            "vin": vin,
        }
    raise CommandError("This car has no charging schedule")
