"""Port van lib/tuya/services/dashboard-device.ts en dashboard-error.ts: het geheugen van het Tuya-dashboard per device.

Houdt bij welke DPS binnenkwamen (ruwe waarde, tijden, vorige waarde, intervallen), een begrensde gebeurtenislog en
opdrachten met hun afloop (gevraagd → verzonden → waargenomen, of onbevestigd of mislukt). Ontvangen gegevens openen
nooit een verbinding en schrijven nooit naar Tuya.

In Home Assistant worden de leesroutes van het dashboard acties, zoals bij Modbus (docs/plan.md, fase 7). Wat in Homey
de live-weergave vult (`snapshot()`, met `widget-state-service` en de grafiekgeschiedenis), is niet geport: dat staat
in Home Assistant zelf. Daarom vraagt `command()` de verbindingsstatus aan de adapter (`connection_state()`) in plaats
van via `snapshot().status.connectionState`.
"""
from __future__ import annotations

import asyncio
import math
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from ...shared import node_compat
from ...shared.js_compat import js_json_stringify, js_round
from ..constants_data import DEVICE_CONSTANTS
from ..definitions.adlar_mapping import ALL_CAPABILITIES, DPS, DPS_TO_CAPABILITIES, transform_dps_value

WRITABLE = {
    "onoff", "target_temperature", "adlar_hotwater", "adlar_enum_mode", "adlar_enum_work_mode", "adlar_enum_water_mode",
    "adlar_picker_countdown_set", "adlar_enum_capacity_set",
}
MAX_EVENTS = 500
MAX_INTERVALS = 50
MAX_COMMANDS = 100
COMMAND_TIMEOUT_MS = 30_000


class DashboardError(Exception):
    """Fout van een dashboardroute: de HTTP-status van de hoofdrepo en een code."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


class DashboardAdapter(Protocol):
    def name(self) -> str: ...
    def values(self) -> dict[str, Any]: ...
    def options(self, capability: str) -> dict: ...
    def connection_state(self) -> str: ...
    def adaptive_enabled(self) -> bool: ...
    def write(self, capability: str, value: Any) -> Awaitable[Any]: ...


class DashboardTimers(Protocol):
    def set_timeout(self, fn: Callable[[], Any], ms: float) -> Any: ...
    def clear_timeout(self, handle: Any) -> None: ...


def _now() -> int:
    return node_compat.now_ms()


def _dps_id(key: Any) -> int | None:
    """`Number(key)` als geheel getal van 1 t/m 255, anders None."""
    if isinstance(key, bool):
        return None
    try:
        number = float(key)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or not number.is_integer():
        return None
    number = int(number)
    return number if 1 <= number <= 255 else None


def _entries(dps: dict) -> list[tuple[str, Any]]:
    """`Object.entries(dps)`: sleutels als tekst, eerst de array-indexen oplopend, dan de rest in volgorde."""
    items = [(str(key), value) for key, value in dps.items()]
    index = sorted(((k, v) for k, v in items if k.isdigit() and (k == "0" or not k.startswith("0"))),
                   key=lambda item: int(item[0]))
    rest = [(k, v) for k, v in items if not (k.isdigit() and (k == "0" or not k.startswith("0")))]
    return index + rest


def _js_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    return "object"


def _strict_equal(a: Any, b: Any) -> bool:
    """`a === b` voor waarden uit een DPS: gelijk type (een boolean is geen getal) en gelijke waarde."""
    if _js_type(a) != _js_type(b):
        return False
    if _js_type(a) == "object":
        return a is b
    return a == b


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class TuyaDashboardDevice:
    """Alleen geheugen per device."""

    def __init__(self, adapter: Any, metadata: dict[str, dict], timers: DashboardTimers,
                 logger: Callable[[str, Any], None] | None = None) -> None:
        self.adapter = adapter
        self._metadata = metadata
        self._timers = timers
        self._logger = logger or (lambda _message, _error: None)
        self._cache: dict[int, dict] = {}
        self._events: list[dict] = []
        self.commands: dict[str, dict] = {}
        self._timeouts: dict[str, Any] = {}
        self._connected: bool | None = None
        self._disposed = False
        self._reported_option_errors: set[str] = set()

    def _record(self, event: dict) -> None:
        self._events.append(event)
        if len(self._events) > MAX_EVENTS:
            self._events.pop(0)

    def receive(self, dps: dict, at: int | None = None) -> None:
        if self._disposed:
            return
        at = _now() if at is None else at
        for key, raw in _entries(dps):
            dps_id = _dps_id(key)
            if dps_id is None:
                continue
            previous = self._cache.get(dps_id)
            changed = previous is None or js_json_stringify(previous["raw"]) != js_json_stringify(raw)
            entry = previous if previous is not None else {
                "raw": raw, "receivedAt": at, "changedAt": at, "firstSeen": at, "previousRaw": None,
                "previousChangedAt": None, "changeCount": 0, "intervals": [],
            }
            if previous is not None and changed:
                entry["previousRaw"] = previous["raw"]
                entry["previousChangedAt"] = previous["changedAt"]
                entry["intervals"].append(max(0, at - previous["changedAt"]))
                if len(entry["intervals"]) > MAX_INTERVALS:
                    entry["intervals"].pop(0)
                entry["changeCount"] += 1
                entry["changedAt"] = at
            if changed:
                event = {"at": at, "kind": "dps" if previous is not None else "initial", "key": key}
                if previous is not None:
                    event["previous"] = previous["raw"]
                event["value"] = raw
                self._record(event)
            entry["raw"] = raw
            entry["receivedAt"] = at
            self._cache[dps_id] = entry
            for command in list(self.commands.values()):
                if command["dps"] != dps_id or command["id"] not in self._timeouts:
                    continue
                if _strict_equal(transform_dps_value(dps_id, raw), command["value"]):
                    command["observedAt"] = at
                    if command["status"] == "sent":
                        self._finish(command, "observed")

    def connection(self, value: bool) -> None:
        if self._disposed or value == self._connected:
            return
        self._record({"at": _now(), "kind": "connection", "key": "connection", "previous": self._connected,
                      "value": value})
        self._connected = value

    def capabilities(self) -> list[dict]:
        result = []
        for cap_id, value in self.adapter.values().items():
            runtime_options: dict = {}
            options_unavailable = False
            try:
                runtime_options = self.adapter.options(cap_id) or {}
            except Exception as err:  # noqa: BLE001 - zoals de hoofdrepo: terug naar de manifestgegevens
                options_unavailable = True
                if cap_id not in self._reported_option_errors:
                    self._reported_option_errors.add(cap_id)
                    self._logger(f"Tuya dashboard: capability options unavailable for {cap_id}; using manifest", err)
            meta = {**(self._metadata.get(cap_id) or {}), **runtime_options}
            if cap_id == "onoff":
                meta["type"] = "boolean"
            # DPS 10 is een keuze 0/1 zonder eenheid; de oude capability heeft eenheid L
            if cap_id == "adlar_enum_water_mode":
                meta["unit"] = ""
                meta["units"] = ""
            if cap_id == "target_temperature":
                meta.update({"type": "number", "min": DEVICE_CONSTANTS["MIN_TARGET_TEMPERATURE"],
                             "max": DEVICE_CONSTANTS["MAX_TARGET_TEMPERATURE"], "step": 1})
            if cap_id == "adlar_hotwater":
                meta.update({"min": DEVICE_CONSTANTS["MIN_HOTWATER_TEMPERATURE"],
                             "max": DEVICE_CONSTANTS["MAX_HOTWATER_TEMPERATURE"], "step": 1})
            dps_list = ALL_CAPABILITIES.get(cap_id)
            dps = dps_list[0] if dps_list else None
            # measure_power kan door de energieservice gekozen of geschat zijn: niet de leeftijd van DPS 104
            cached = self._cache.get(dps) if dps is not None and cap_id != "measure_power" else None
            result.append({
                "id": cap_id, "value": value, **meta, "dps": dps,
                "receivedAt": cached["receivedAt"] if cached else None,
                "writable": cap_id in WRITABLE and dps is not None,
                "optionsUnavailable": options_unavailable,
            })
        return result

    def datapoints(self) -> list[dict]:
        capabilities = self.capabilities()
        ids = {int(key[4:]) for key in DPS} | set(self._cache)
        rows = []
        for dps_id in sorted(ids):
            entry = self._cache.get(dps_id)
            definition = DPS.get(f"dps_{dps_id}")
            mapped = [cap for cap in capabilities if cap["dps"] == dps_id]
            units: Any = ""
            if mapped:
                first = mapped[0]
                units = first.get("units") if first.get("units") is not None else first.get("unit")
                units = "" if units is None else units
            rows.append({
                "id": dps_id,
                "name": {"en": definition["name"], "nl": definition["adlar"]} if definition else None,
                "raw": entry["raw"] if entry else None,
                "value": transform_dps_value(dps_id, entry["raw"]) if entry else None,
                "receivedAt": entry["receivedAt"] if entry else None,
                "changedAt": entry["changedAt"] if entry else None,
                "capabilities": list(DPS_TO_CAPABILITIES.get(dps_id, [])),
                "units": units,
                "writable": [cap["id"] for cap in mapped if cap["writable"]],
            })
        return rows

    def change_overview(self) -> list[dict]:
        rows = []
        for dp in self.datapoints():
            entry = self._cache.get(dp["id"])
            intervals = entry["intervals"] if entry else []
            changed = bool(entry and entry["changeCount"] > 0)
            rows.append({
                **dp,
                "firstSeen": entry["firstSeen"] if entry else None,
                "previousRaw": entry["previousRaw"] if entry else None,
                "previousValue": transform_dps_value(dp["id"], entry["previousRaw"]) if changed else None,
                "previousChangedAt": entry["previousChangedAt"] if entry else None,
                "changeCount": entry["changeCount"] if entry else 0,
                "lastChanged": entry["changedAt"] if changed else None,
                "avgInterval": js_round(sum(intervals) / len(intervals)) if intervals else None,
                "minInterval": min(intervals) if intervals else None,
                "maxInterval": max(intervals) if intervals else None,
            })
        return rows

    def heating_curve(self) -> dict:
        values = self.adapter.values()
        slope = values.get("heating_curve_slope")
        intercept = values.get("heating_curve_intercept")
        valid = (_is_number(slope) and math.isfinite(slope) and _is_number(intercept) and math.isfinite(intercept))
        return {
            "heating": values.get("adlar_enum_countdown_set"),
            "hotWater": values.get("adlar_sensor_capacity_set"),
            "ambient": values.get("measure_temperature.around_temp"),
            "setpoint": values.get("target_temperature"),
            "recommendation": values.get("adlar_simulated_target"),
            "adaptiveEnabled": self.adapter.adaptive_enabled(),
            # De lineaire stooklijn van de app, niet de H/L-curves van Tuya
            "appCurve": {"slope": slope, "intercept": intercept} if valid else None,
            "presetCurve": None,
        }

    def get_events(self) -> list[dict]:
        return list(self._events)

    def get_command(self, command_id: str) -> dict | None:
        return self.commands.get(command_id)

    def command(self, capability: Any, value: Any) -> dict:
        if self._disposed:
            raise DashboardError(503, "unavailable")
        meta = next((cap for cap in self.capabilities() if cap["id"] == capability and cap["writable"]), None)
        if meta is None or meta["dps"] is None:
            raise DashboardError(400, "unsupported")
        if not self._valid(meta, value):
            raise DashboardError(400, "invalid_value")
        if self.adapter.connection_state() != "online":
            raise DashboardError(503, "offline")
        if any(cmd["dps"] == meta["dps"] and cmd["id"] in self._timeouts for cmd in self.commands.values()):
            raise DashboardError(409, "busy")
        if len(self.commands) >= MAX_COMMANDS:
            oldest = next((cmd_id for cmd_id in self.commands if cmd_id not in self._timeouts), None)
            if oldest is None:
                raise DashboardError(429, "busy")
            del self.commands[oldest]
        command = {"id": str(uuid.uuid4()), "capability": meta["id"], "dps": meta["dps"], "value": value,
                   "status": "requested", "requestedAt": _now()}
        self.commands[command["id"]] = command
        self._record({"at": command["requestedAt"], "kind": "requested", "key": meta["id"], "value": value,
                      "commandId": command["id"]})
        self._timeouts[command["id"]] = self._timers.set_timeout(lambda: self._finish(command, "unconfirmed"),
                                                                 COMMAND_TIMEOUT_MS)
        # Meteen teruggeven; verzenden en waarnemen lopen los daarvan
        node_compat.spawn(self._send(command, meta["id"], value))
        return command

    async def _send(self, command: dict, capability: str, value: Any) -> None:
        await asyncio.sleep(0)  # de microtaak van Promise.resolve().then
        if self._disposed:
            return
        try:
            await self.adapter.write(capability, command["value"])
        except Exception:  # noqa: BLE001 - de fouttekst komt niet in de log (kan geheimen bevatten)
            if not self._disposed and command["id"] in self._timeouts:
                self._finish(command, "failed")
            return
        if self._disposed or command["id"] not in self._timeouts:
            return
        command["status"] = "sent"
        self._record({"at": _now(), "kind": "sent", "key": capability, "value": value, "commandId": command["id"]})
        if "observedAt" in command:
            self._finish(command, "observed")

    @staticmethod
    def _valid(meta: dict, value: Any) -> bool:
        kind = meta.get("type")
        if kind == "boolean":
            return isinstance(value, bool)
        if kind == "enum":
            return isinstance(value, str) and any(item.get("id") == value for item in meta.get("values") or [])
        if kind == "number":
            low, high, step = meta.get("min"), meta.get("max"), meta.get("step")
            if not (_is_number(value) and math.isfinite(value) and _is_number(low) and _is_number(high)):
                return False
            if not low <= value <= high:
                return False
            if not step:
                return True
            ratio = (value - low) / step
            return abs(ratio - js_round(ratio)) < 1e-7
        return False

    def _finish(self, command: dict, status: str) -> None:
        handle = self._timeouts.pop(command["id"], None)
        if handle is not None:
            self._timers.clear_timeout(handle)
        command["status"] = status
        self._record({"at": _now(), "kind": status, "key": command["capability"], "value": command["value"],
                      "commandId": command["id"]})

    def destroy(self) -> None:
        self._disposed = True
        for handle in self._timeouts.values():
            self._timers.clear_timeout(handle)
        self._timeouts.clear()
        self.commands.clear()
        self._events = []
        self._cache.clear()
        self._reported_option_errors.clear()

