"""Port van de lees- en schrijfroutes van lib/aurora3/services/dashboard-service.ts, zonder webserver.

Zoals lib/modbus/services/register_actions.py voor Aurora I/II: de acties van de koppeling (services.py) roepen
dezelfde functies aan, met dezelfde controles en foutmeldingen.

| Homey-dashboard (Aurora III)    | Hier                     |
| ------------------------------- | ------------------------ |
| GET  /api/registers             | get_registers            |
| POST /api/expert/read           | read_register (ook FC04) |
| POST /api/expert/write          | write_register           |
| GET  /api/register-changelog    | get_register_changelog   |
| GET  /api/register-cache        | get_register_cache       |
| GET  /api/modbus-stats          | get_modbus_stats         |

Anders dan bij Aurora I/II, zoals in de hoofdrepo: twee registerblokken (input registers 3-NNNN en holding registers
4-NNNN) met Engelse namen, geen parameterbanken en DIY-stooklijn, en schrijven controleert alleen adres en waarde.

Niet overgezet: de pagina's zelf, /api/write en /api/control van het interactieve dashboard (doen de bedienbare
entiteiten), /api/capabilities, de snapshot en het processchema (staan in Home Assistant zelf).
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from ...modbus.services.register_actions import RegisterActionError, _is_number, _without_none
from ...shared.js_compat import js_round
from ..protocol.adlar3_modbus_registers import (
    ALL_HOLDING_REGISTERS,
    ALL_INPUT_REGISTERS,
    CONTROL_REGISTERS,
    SENSOR_REGISTERS,
    register_bit_table,
)
from ..protocol.adlar3_modbus_service import poll_groups_for_address

__all__ = ["Aurora3RegisterActions", "RegisterActionError", "build_register_blocks"]


# ── Registermetadata (buildRegisterBlocks) ────────────────────────────────────

def _is_temperature_def(definition: dict) -> bool:
    return definition.get("unit") == "°C"


def _scale_multiply_for_def(definition: dict, temp_scale: str) -> float:
    if _is_temperature_def(definition):
        return 0.1 if temp_scale == "x10" else 1
    multiply = definition.get("multiply")
    return 1 if multiply is None else multiply


def build_register_blocks(temp_scale: str = "x10") -> list[dict]:
    input_registers = sorted(({
        "key": key,
        "address": d["address"],
        "name": d.get("name"),
        "unit": d.get("unit"),
        "dataType": d.get("dataType"),
        "multiply": d.get("multiply"),
        "scaleMultiply": _scale_multiply_for_def(d, temp_scale),
        "isTemperatureRegister": _is_temperature_def(d),
        "desc": d.get("desc"),
        "readOnly": True,
        "fc": "input",
        "bits": register_bit_table(d["address"], "input"),
        "pollGroups": [] if d.get("name") == "Reserved" else poll_groups_for_address(d["address"], "input"),
    } for key, d in ALL_INPUT_REGISTERS.items()), key=lambda register: register["address"])
    holding_registers = [{
        "key": key,
        "address": d["address"],
        "name": d.get("name"),
        "unit": d.get("unit"),
        "dataType": d.get("dataType"),
        "multiply": d.get("multiply"),
        "scaleMultiply": _scale_multiply_for_def(d, temp_scale),
        "isTemperatureRegister": _is_temperature_def(d),
        "min": d.get("min"),
        "max": d.get("max"),
        "default": d.get("default"),
        "desc": d.get("desc"),
        "readOnly": key == "zone1AutoHeatingSetTemp" or d.get("readOnly") is True,
        "fc": "holding",
        "bits": register_bit_table(d["address"], "holding"),
        "pollGroups": poll_groups_for_address(d["address"], "holding"),
    } for key, d in ALL_HOLDING_REGISTERS.items()]
    return _without_none([
        {"id": "blok1_input", "label": "Aurora III — Input registers (FC04 / 3-NNNN)", "readOnly": True,
         "registers": input_registers},
        {"id": "blok2_control", "label": "Aurora III — Holding registers (FC03/FC06 / 4-NNNN)", "readOnly": False,
         "registers": holding_registers},
    ])


def register_meta_map(temp_scale: str) -> dict[int, dict]:
    meta: dict[int, dict] = {}
    for block in build_register_blocks(temp_scale):
        for register in block["registers"]:
            meta.setdefault(register["address"], register)
    return meta


def decode_register_raw_value(wire_raw_value: int, meta: dict | None) -> int:
    uint16 = js_round(wire_raw_value) & 0xFFFF
    if (meta or {}).get("dataType") == "S16":
        return uint16 - 0x10000 if uint16 > 0x7FFF else uint16
    return uint16


def scale_register_value(raw_value: int, meta: dict | None) -> float | None:
    meta = meta or {}
    if meta.get("isCoil"):
        return None
    scale = meta.get("scaleMultiply")
    if scale is None:
        scale = 1 if meta.get("multiply") is None else meta["multiply"]
    return _js_number(js_round(raw_value * scale * 10) / 10)


# ── De routes ─────────────────────────────────────────────────────────────────

class Aurora3RegisterActions:
    """De dashboardroutes met de callbacks die device.ts in _registerDashboardCallbacks aan het dashboard geeft."""

    def __init__(
        self,
        *,
        read_register: Callable[[int, bool, bool], Awaitable[int]] | None = None,
        write_expert: Callable[[int, int, bool], Awaitable[None]] | None = None,
        get_temperature_scale: Callable[[], str] | None = None,
        get_change_log: Callable[..., dict[int, dict]] | None = None,
        get_response_stats: Callable[[], dict] | None = None,
        get_register_cache: Callable[[], dict[int, int]] | None = None,
    ) -> None:
        self._read_register = read_register
        self._write_expert = write_expert
        self._get_temperature_scale = get_temperature_scale
        self._get_change_log = get_change_log
        self._get_response_stats = get_response_stats
        self._get_register_cache = get_register_cache

    def _temperature_scale(self, default: str) -> str:
        """``this.getTemperatureScale?.() ?? default``."""
        scale = self._get_temperature_scale() if self._get_temperature_scale else None
        return default if scale is None else scale

    def get_registers(self, accept_language: str | None = "en") -> list[dict]:
        """GET /api/registers (Engelse namen, zoals de registerkaart van Aurora III)."""
        return build_register_blocks(self._temperature_scale("x1"))

    async def read_register(self, address: Any, is_coil: Any = False, is_input: Any = False) -> dict[str, Any]:
        """POST /api/expert/read: FC01, FC04 (``is_input``) of FC03."""
        if not self._read_register:
            raise RegisterActionError(503, "Lees-callback niet beschikbaar")
        if not _is_number(address) or address < 0 or address > 0xFFFF:
            raise RegisterActionError(400, "Verplicht veld: address (number 0–65535)")
        coil = is_coil is True
        meta = register_meta_map(self._temperature_scale("x10")).get(address)
        try:
            wire_raw_value = await self._read_register(address, coil, is_input is True)
        except Exception as err:  # noqa: BLE001
            message = str(err)
            raise RegisterActionError(503 if message == "Niet verbonden" else 500, message) from err
        raw_value = decode_register_raw_value(wire_raw_value, meta)
        return {"ok": True, "wireRawValue": wire_raw_value, "rawValue": raw_value,
                "scaledValue": scale_register_value(raw_value, meta)}

    async def write_register(self, address: Any, raw_value: Any, is_coil: Any = False) -> dict[str, Any]:
        """POST /api/expert/write."""
        if not self._write_expert:
            raise RegisterActionError(503, "Expert schrijf-callback niet beschikbaar")
        if not _is_number(address) or address < 0 or address > 0xFFFF:
            raise RegisterActionError(400, "Verplicht veld: address (number 0–65535)")
        if not _is_number(raw_value):
            raise RegisterActionError(400, "Verplicht veld: rawValue (number)")
        coil = is_coil is True
        clamped_raw = js_round(raw_value) & 0xFFFF
        if coil and clamped_raw > 1:
            raise RegisterActionError(400, "Coil waarde moet 0 of 1 zijn")
        try:
            await self._write_expert(address, clamped_raw, coil)
        except Exception as err:  # noqa: BLE001
            raise RegisterActionError(500, str(err)) from err
        return {"ok": True}

    def get_modbus_stats(self) -> dict:
        """GET /api/modbus-stats."""
        if not self._get_response_stats:
            raise RegisterActionError(503, "Not connected")
        return self._get_response_stats()

    def get_register_changelog(self, requested_mode: str | None = None) -> list[dict]:
        """GET /api/register-changelog."""
        if not self._get_change_log:
            raise RegisterActionError(503, "Not connected")
        name_map = _name_map()
        meta_map = register_meta_map(self._temperature_scale("x10"))
        writable = {d["address"] for d in ALL_HOLDING_REGISTERS.values()}
        mode = "cache" if requested_mode == "cache" else "poll"

        def decode_raw(addr: int, raw: int | None) -> float | None:
            if raw is None:
                return None
            meta = meta_map.get(addr)
            scaled = scale_register_value(decode_register_raw_value(raw, meta), meta)
            return None if scaled is None else _js_number(js_round(scaled * 1000) / 1000)

        entries = []
        for addr, entry in self._get_change_log(mode).items():
            intervals = entry["intervals"]
            avg_interval = js_round(sum(intervals) / len(intervals)) if intervals else None
            meta = meta_map.get(addr) or {}
            entries.append({
                "address": addr,
                "addressHex": f"0x{addr:04X}",
                "name": name_map.get(addr) or meta.get("name") or "",
                "unit": meta.get("unit") or "",
                "pollGroup": next(iter(poll_groups_for_address(addr, "input")
                                       or poll_groups_for_address(addr, "holding")), "manual"),
                "mode": mode,
                "writable": addr in writable,
                "firstSeen": entry["firstSeen"],
                "lastChanged": entry["lastChanged"],
                "previousChangedAt": entry["previousChangedAt"],
                "changeCount": entry["changeCount"],
                "pollChangeCount": entry["pollChangeCount"],
                "actionChangeCount": entry["actionChangeCount"],
                "cacheChangeCount": entry["cacheChangeCount"],
                "lastSource": entry["lastSource"],
                "avgInterval": avg_interval,
                "minInterval": min(intervals) if intervals else None,
                "maxInterval": max(intervals) if intervals else None,
                "recommendedGroup": _recommend_poll_group(avg_interval),
                "lastValue": entry["lastValue"],
                "previousValue": entry["previousValue"],
                "lastValueDecoded": decode_raw(addr, entry["lastValue"]),
                "previousValueDecoded": decode_raw(addr, entry["previousValue"]),
            })
        return sorted(entries, key=lambda e: e["address"])

    def get_register_cache(self) -> list[dict]:
        """GET /api/register-cache."""
        if not self._get_register_cache:
            raise RegisterActionError(503, "Not connected")
        meta_map = register_meta_map(self._temperature_scale("x10"))
        change_log = self._get_change_log() if self._get_change_log else {}
        entries = []
        for address, wire_raw_value in self._get_register_cache().items():
            meta = meta_map.get(address)
            raw_value = decode_register_raw_value(wire_raw_value, meta)
            change = change_log.get(address) or {}
            entries.append({
                "address": address,
                "wireRawValue": wire_raw_value,
                "rawValue": raw_value,
                "scaledValue": scale_register_value(raw_value, meta),
                "isCoil": (meta or {}).get("isCoil") or False,
                "fc": (meta or {}).get("fc") or "holding",
                "unit": (meta or {}).get("unit") or "",
                "lastChanged": change.get("lastChanged"),
                "firstSeen": change.get("firstSeen"),
                "changeCount": change.get("changeCount"),
                "source": "cache",
            })
        return sorted(entries, key=lambda e: e["address"])


def _name_map() -> dict[int, str]:
    """Zoals _buildNameMap: een latere tabel overschrijft een eerdere naam."""
    names: dict[int, str] = {}
    for table in (SENSOR_REGISTERS, CONTROL_REGISTERS, ALL_HOLDING_REGISTERS, ALL_INPUT_REGISTERS):
        for d in table.values():
            if d.get("address") is not None and d.get("name"):
                names[d["address"]] = d["name"]
    return names


def _recommend_poll_group(avg_ms: int | None) -> str:
    if avg_ms is None:
        return "?"
    if avg_ms <= 5_000:
        return "superfast"
    if avg_ms <= 15_000:
        return "fast"
    if avg_ms <= 60_000:
        return "medium"
    if avg_ms <= 600_000:
        return "slow"
    return "once"


def _js_number(value: float) -> float | int:
    return int(value) if float(value).is_integer() else value
