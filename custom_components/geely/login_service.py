"""Telegram can request the email code and submit it. No secrets are logged."""

from __future__ import annotations

import asyncio

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError

from .const import CONF_CODE, CONF_VEHICLES, DOMAIN


def async_setup_login_services(hass: HomeAssistant) -> None:
    """Register login services even when the car entry is signed out."""

    async def request_login_code(_: ServiceCall) -> dict:
        result = await _request_code(hass)
        return result

    async def submit_login_code(call: ServiceCall) -> dict:
        code = _digits(call.data.get(CONF_CODE))
        return await _submit_code(hass, code)

    async def login_status(_: ServiceCall) -> dict:
        return _status(hass)

    hass.services.async_register(
        DOMAIN,
        "request_login_code",
        request_login_code,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "submit_login_code",
        submit_login_code,
        schema=vol.Schema({vol.Required(CONF_CODE): vol.Any(str, int)}),
        supports_response=SupportsResponse.ONLY,
    )
    async def send_command(call: ServiceCall) -> dict:
        return await _send_command(hass, call)

    async def command_log(_: ServiceCall) -> dict:
        return _command_log(hass)

    hass.services.async_register(
        DOMAIN,
        "login_status",
        login_status,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "send_command",
        send_command,
        schema=vol.Schema({
            vol.Required("action"): str,
            vol.Optional("who"): str,
            vol.Optional("temperature"): vol.Any(int, float, str),
        }),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "command_log",
        command_log,
        supports_response=SupportsResponse.ONLY,
    )


def _digits(value: object) -> str:
    """The emailed code. A bare number is still the code."""
    return "".join(ch for ch in str(value) if ch.isdigit())


def _entry(hass: HomeAssistant):
    entries = hass.config_entries.async_entries(DOMAIN)
    return entries[0] if entries else None


def _flows(hass: HomeAssistant) -> list[dict]:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress()
        if flow["handler"] == DOMAIN and flow.get("context", {}).get("source") == SOURCE_REAUTH
    ]


def _reading(hass: HomeAssistant, key: str) -> str:
    """The state of one sensor on this account, found by its unique id."""
    from homeassistant.helpers import entity_registry as er

    entry = _entry(hass)
    if entry is None:
        return "missing"
    registry = er.async_get(hass)
    suffix = f"_{key}"
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.domain == "sensor" and str(item.unique_id).endswith(suffix):
            state = hass.states.get(item.entity_id)
            return state.state if state else "missing"
    return "missing"


def _status(hass: HomeAssistant) -> dict:
    entry = _entry(hass)
    battery_state = _reading(hass, "battery_pct")
    distance_state = _reading(hass, "range_km")
    loaded = bool(entry and str(entry.state).rsplit(".", 1)[-1].lower() == "loaded")
    signed_in = loaded and battery_state not in ("unavailable", "unknown", "missing")
    if signed_in:
        message = f"Signed in. Battery {battery_state}%, range {distance_state} km."
    elif loaded:
        message = "Signed in, but the car has not reported yet."
    else:
        reason = getattr(entry, "reason", None) if entry else None
        message = "Not signed in."
        if reason:
            message = f"Not signed in. {reason}."
    return {
        "ok": signed_in,
        "signed_in": signed_in,
        "message": message,
        "battery": battery_state,
    }


async def _request_code(hass: HomeAssistant) -> dict:
    status = _status(hass)
    if status["signed_in"]:
        return status
    entry = _entry(hass)
    if entry is None:
        return {"ok": False, "signed_in": False, "message": "Geely is not set up."}
    flows = _flows(hass)
    if flows and flows[0].get("step_id") == "code":
        return {
            "ok": True,
            "signed_in": False,
            "waiting": True,
            "message": "A code is already waiting. Reply with the code from your email.",
        }
    if not flows:
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id},
        )
    else:
        result = {"type": "menu", "step_id": flows[0].get("step_id"), "flow_id": flows[0]["flow_id"]}
    if result.get("step_id") == "sign_in":
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "request_code"}
        )
    if result.get("step_id") == "code" and result.get("type") != "abort":
        return {
            "ok": True,
            "signed_in": False,
            "waiting": True,
            "message": "A new code was emailed. Reply with that code. It replaces any older code.",
        }
    if result.get("type") == "abort":
        return {"ok": False, "signed_in": False, "waiting": False, "message": "Geely did not send a code. Wait a couple of minutes and send /login again."}
    return {
        "ok": False,
        "signed_in": False,
        "waiting": False,
        "message": "Geely did not send a code. Wait a couple of minutes and send /login again.",
    }


async def _submit_code(hass: HomeAssistant, code: str) -> dict:
    if not code.isdigit() or not 4 <= len(code) <= 8:
        return {"ok": False, "signed_in": False, "message": "That does not look like a code. Reply with the digits from the email."}
    flows = _flows(hass)
    if not flows or flows[0].get("step_id") != "code":
        return {"ok": False, "signed_in": False, "message": "No code was requested. Send /login first."}
    result = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], {CONF_CODE: code}
    )
    if result.get("type") == "abort" and result.get("reason") == "reauth_successful":
        entry = _entry(hass)
        if entry is not None:
            for _ in range(20):
                if str(entry.state).rsplit(".", 1)[-1].lower() == "loaded":
                    break
                await asyncio.sleep(0.5)
        return _status(hass)
    if result.get("step_id") == "code":
        return {"ok": False, "signed_in": False, "waiting": True, "message": "That code was not accepted. Reply with the code again, or send /login to request a new one."}
    return {"ok": False, "signed_in": False, "waiting": False, "message": "Sign-in did not finish. Send /login to try again."}


def _coordinator(hass: HomeAssistant):
    entry = _entry(hass)
    if entry is None:
        return None
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None or not hasattr(runtime, "async_command"):
        return None
    return runtime


async def _send_command(hass: HomeAssistant, call: ServiceCall) -> dict:
    """Send one car command and return a line safe to show in Telegram."""
    from .coordinator import _COMMANDS

    action = str(call.data.get("action") or "")
    who = str(call.data.get("who") or "Home Assistant").strip()[:40] or "Home Assistant"
    name = _COMMANDS.get(action)
    if name is None:
        return {"ok": False, "message": "That command is not available."}
    coordinator = _coordinator(hass)
    entry = _entry(hass)
    cars = entry.data.get(CONF_VEHICLES, []) if entry is not None else []
    if coordinator is None or not cars:
        return {"ok": False, "message": "The car is not signed in. Send /login."}
    vin = str(cars[0].get("vin") or "")
    try:
        if action == "fetch":
            message = await coordinator.async_fetch(vin, source=who)
        elif action == "reset_consumption":
            message = await coordinator.async_reset_consumption(vin, source=who)
        else:
            options = {}
            if "temperature" in call.data:
                options["temperature"] = call.data["temperature"]
            message = await coordinator.async_command(vin, action, source=who, **options)
    except ConfigEntryAuthFailed:
        return {"ok": False, "message": "Sign-in expired. Send /login."}
    except HomeAssistantError as err:
        return {"ok": False, "message": str(err)}
    return {"ok": True, "message": message}


def _command_log(hass: HomeAssistant) -> dict:
    coordinator = _coordinator(hass)
    rows = coordinator.command_log() if coordinator is not None else []
    if not rows:
        return {"ok": True, "message": "No commands yet."}
    lines = [
        f"{row.get('t', '')} {row.get('level', '')}: {row.get('message', '')}"
        for row in rows[-20:]
    ]
    return {"ok": True, "message": "\n".join(lines)}
