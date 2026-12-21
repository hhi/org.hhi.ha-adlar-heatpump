"""Port van de lees- en schrijfroutes van lib/modbus/services/dashboard-service.ts, zonder webserver.

In Homey zit dit achter het expertdashboard (poort 8090). In Home Assistant roepen de acties van deze koppeling
(services.py) dezelfde functies aan, met dezelfde controles en foutmeldingen:

| Homey-dashboard                 | Hier                          |
| ------------------------------- | ----------------------------- |
| GET  /api/registers             | get_registers                 |
| POST /api/expert/read           | read_register                 |
| POST /api/expert/write          | write_register                |
| GET/POST /api/parameter-ranges  | get_parameter_ranges / read_parameter_ranges |
| POST /api/parameter-bank-block  | read_parameter_bank_block     |
| POST /api/set-diy-curve         | set_diy_curve                 |
| GET  /api/register-changelog    | get_register_changelog        |
| GET  /api/register-cache        | get_register_cache            |
| GET  /api/modbus-stats          | get_modbus_stats              |

Niet overgezet: de pagina's zelf, /api/write van het interactieve dashboard (doen de bedienbare entiteiten),
snapshot en capabilities (staan in Home Assistant zelf).
"""
from __future__ import annotations

import math
import re
from collections.abc import Awaitable, Callable
from typing import Any

from ...shared.js_compat import js_round
from ..protocol import adlar_modbus_registers as R
from ..protocol.parameter_bank_service import (
    PARAMETER_LIMIT_BANKS,
    ParameterBankRange,
    parameter_bank_addresses,
    parameter_bank_word,
    valid_parameter_bank_read,
)
from ..protocol.parameter_bank_texts import parameter_bank_texts
from ..protocol.parameter_descriptions import (
    parameter_description,
    parameter_name,
    suspected_l_parameter,
    unknown_control_register,
)
from ...shared.node_compat import now_ms
from ..protocol.watched_registers import ADLAR2_WATCHED_SETTING_REGISTERS


class RegisterActionError(Exception):
    """Fout zoals het dashboard hem met een HTTP-status teruggaf."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


# ── Registermetadata (buildRegisterBlocks) ────────────────────────────────────

POLL_GROUPS = (R.POLL_GROUP_SUPERFAST, R.POLL_GROUP_FAST, R.POLL_GROUP_MEDIUM, R.POLL_GROUP_SLOW, R.POLL_GROUP_ONCE)


def _poll_groups_for_address(address: int) -> list[str]:
    return [group["name"] for group in POLL_GROUPS
            if any(read["start"] <= address < read["start"] + read["count"] for read in group["reads"])]


def _parameter_id_from_key(key: str) -> str | None:
    match = re.match(r"^([PL]\d+)_", key)
    return match.group(1) if match else None


def _serialize_bits(definition: dict) -> dict[str, int] | None:
    bits = definition.get("bits")
    return {k: int(v) for k, v in bits.items()} if bits else None


def _is_temperature_def(definition: dict) -> bool:
    return R.is_adlar2_temperature_register(definition["address"], definition)


def _scale_multiply_for_def(definition: dict, temp_scale: str) -> float:
    if _is_temperature_def(definition):
        return 0.1 if temp_scale == "x10" else 1
    multiply = definition.get("multiply")
    return 1 if multiply is None else multiply


def _parameter_register(key: str, d: dict, temp_scale: str, service_only: bool = True) -> dict:
    register = {
        "key": key, "registerId": _parameter_id_from_key(key), "address": d["address"], "name": d.get("name"),
        "unit": d.get("unit"), "multiply": d.get("multiply"), "scaleMultiply": _scale_multiply_for_def(d, temp_scale),
        "isTemperatureRegister": _is_temperature_def(d), "min": d.get("min"), "max": d.get("max"),
        "default": d.get("default"), "desc": d.get("desc"),
    }
    if service_only:
        register["serviceOnly"] = d.get("serviceOnly")
    register["pollGroups"] = _poll_groups_for_address(d["address"])
    return register


def _uncharted(prefix: str, first_number: int, start: int, length: int) -> list[dict]:
    registers = []
    for i in range(length):
        address = start + i
        label = f"{prefix}{first_number + i}"
        registers.append({
            "key": f"{label}_unknown", "registerId": label, "address": address, "name": f"{label} (ongedocumenteerd)",
            "scaleMultiply": 1, "isTemperatureRegister": False, "pollGroups": _poll_groups_for_address(address),
        })
    return registers


def build_register_blocks(temp_scale: str = "x1") -> list[dict]:
    blocks: list[dict] = [
        {
            "id": "blok1_status", "label": "Blok 1 — Status & Fault (0x0000–0x0028)", "readOnly": True,
            "registers": [{
                "key": key, "address": d["address"], "name": d.get("name") or key, "unit": d.get("unit"),
                "readOnly": True, "bits": _serialize_bits(d), "pollGroups": _poll_groups_for_address(d["address"]),
            } for key, d in R.STATUS_REGISTER_MAP.items()],
        },
        {
            "id": "blok2_sensors", "label": "Blok 2 — Sensoren (0x0040–0x00FF)", "readOnly": True,
            "registers": [{
                "key": key, "address": d["address"], "name": d.get("name"), "unit": d.get("unit"),
                "multiply": d.get("multiply"), "scaleMultiply": _scale_multiply_for_def(d, temp_scale),
                "isTemperatureRegister": _is_temperature_def(d), "readOnly": True,
                "pollGroups": _poll_groups_for_address(d["address"]),
            } for key, d in R.SENSOR_REGISTERS.items()],
        },
        {
            "id": "blok3_control", "label": "Blok 3 — User Control (0x0300–0x032F)", "readOnly": False,
            "registers": [{
                "key": key, "address": d["address"], "name": d.get("name"), "unit": d.get("unit"),
                "multiply": d.get("multiply"), "scaleMultiply": _scale_multiply_for_def(d, temp_scale),
                "isTemperatureRegister": _is_temperature_def(d), "min": d.get("min"), "max": d.get("max"),
                "default": d.get("default"), "desc": d.get("desc"),
                "pollGroups": _poll_groups_for_address(d["address"]),
            } for key, d in R.CONTROL_REGISTERS.items()],
        },
        {
            "id": "blok4_pparams", "label": "Blok 4 — P-Parameters (0x0100–0x020B)", "readOnly": False,
            "registers": sorted(
                (_parameter_register(key, d, temp_scale)
                 for key, d in [*R.P_PARAMETERS.items(), *R.P_PARAMETERS_EXTRA.items()]),
                key=lambda register: register["address"]),
        },
        {
            "id": "blok5_lparams", "label": "Blok 5 — L-Parameters (0x0800–0x0819)", "readOnly": False,
            "registers": [_parameter_register(key, d, temp_scale) for key, d in R.L_PARAMETERS.items()],
        },
        {
            "id": "blok6_coils", "label": "Blok 6 — Coils (0x1000–0x1023)", "readOnly": False,
            "registers": [{
                "key": key, "address": d["address"], "name": d.get("name"), "isCoil": True,
                "serviceOnly": d.get("serviceOnly"), "pollGroups": [],
            } for key, d in R.COIL_ADDRESSES.items()],
        },
        {
            "id": "blok7_commands", "label": "Blok 7 — User Commands (0x0330–0x0345)", "readOnly": False,
            "registers": [{
                "key": key, "address": d["address"], "name": d.get("name"), "unit": d.get("unit"),
                "min": d.get("min"), "max": d.get("max"), "desc": d.get("desc"), "serviceOnly": d.get("serviceOnly"),
                "bits": _serialize_bits(d), "pollGroups": _poll_groups_for_address(d["address"]),
            } for key, d in R.USER_COMMANDS_REGISTERS.items()],
        },
        {
            "id": "blok8_version", "label": "Blok 8 — Versie Info (0x0360–0x0363)", "readOnly": True,
            "registers": [{
                "key": key, "address": d["address"], "name": d.get("name"), "desc": d.get("desc"), "readOnly": True,
                "pollGroups": _poll_groups_for_address(d["address"]),
            } for key, d in R.VERSION_REGISTERS.items()],
        },
        {
            "id": "blok9_workingcond", "label": "Blok 9 — Working Condition P-registers (0x01B8–0x01FD)",
            "readOnly": False,
            "registers": [_parameter_register(key, d, temp_scale, service_only=False)
                          for key, d in R.P_WORKING_CONDITIONS.items()],
        },
        {
            "id": "blok10_p_uncharted", "label": "Blok 10 — P-registers ongedocumenteerd (0x0207–0x0235)",
            "readOnly": True, "registers": _uncharted("P", 263, 0x0207, 47),
        },
        {
            "id": "blok11_l_uncharted", "label": "Blok 11 — L-registers ongedocumenteerd (0x081A–0x0831)",
            "readOnly": True, "registers": _uncharted("L", 37, 0x081A, 24),
        },
    ]
    control_block = next(block for block in blocks if block["id"] == "blok3_control")
    control_block["registers"].append({
        "key": "heatPumpClock", "address": 0x0309, "name": "Heat pump clock",
        "desc": "Observed clock: value = hour * 256 + minute; 0x1523 = 21:35. Read-only display.",
        "readOnly": True, "valueFormat": "hourMinute", "pollGroups": _poll_groups_for_address(0x0309),
    })
    known_control = {}
    for register in control_block["registers"]:
        known_control[register["address"]] = register  # Map: de laatste met hetzelfde adres wint
    control_block["registers"] = [
        known_control.get(address) or {
            "key": f"unknownControl_{address:x}", "address": address, **unknown_control_register(),
            "readOnly": True, "meaningUnknown": True, "pollGroups": _poll_groups_for_address(address),
        }
        for address in range(0x0300, 0x0330)
    ]
    parameters: dict[int, dict] = {}
    for block in blocks:
        for register in block["registers"]:
            if parameter_bank_addresses(register["address"]):
                parameters[register["address"]] = register
    for bank in PARAMETER_LIMIT_BANKS:
        registers = []
        for index in range(bank["count"]):
            parameter_address = bank["parameterStart"] + index
            parameter = parameters.get(parameter_address)
            register_id = f"P{index:03d}" if bank["kind"] == "P" else f"L{index + 11}"
            registers.append({
                "key": f"{register_id}_{bank['role']}", "registerId": register_id, "address": bank["start"] + index,
                "name": f"{register_id} {bank['role']}", "desc": parameter.get("name") if parameter else None,
                "unit": parameter.get("unit") if parameter else None, "signed": True, "readOnly": True,
                "parameterAddress": parameter_address, "unconfirmedParameter": bank["kind"] == "L" and index >= 50,
                "bankRole": bank["role"], "pollGroups": [],
            })
        blocks.append({
            "id": f"definition_{bank['id']}", "label": parameter_bank_texts("nl")[bank["id"]], "readOnly": True,
            "definitionBank": dict(bank), "registers": registers,
        })
    return _without_none(blocks)


def _without_none(value: Any) -> Any:
    """Zoals JSON.stringify: velden met undefined vallen weg."""
    if isinstance(value, dict):
        return {k: _without_none(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_without_none(v) for v in value]
    return value


def localized_register_blocks(temp_scale: str, accept_language: str | None) -> list[dict]:
    """GET /api/registers: de registerblokken met namen en omschrijvingen in de gevraagde taal."""
    blocks = build_register_blocks(temp_scale)
    texts = parameter_bank_texts(accept_language)
    for block in blocks:
        bank = block.get("definitionBank")
        if bank:
            block["label"] = texts[bank["id"]]
            for register in block["registers"]:
                register["name"] = (f"{register['registerId']} — "
                                    f"{texts['minimum' if register.get('bankRole') == 'min' else 'maximum']}")
                if register.get("unconfirmedParameter"):
                    register["name"] += f" — {texts['unconfirmedPosition']}"
                    register["desc"] = texts["unconfirmedPositionHelp"]
        for register in block["registers"]:
            if register.get("meaningUnknown"):
                register.update(unknown_control_register(accept_language))
            name = parameter_name(register["address"], accept_language)
            if name is not None:
                register["name"] = name
            desc = parameter_description(register["address"], accept_language)
            if desc is not None:
                register["desc"] = desc
            annotation = suspected_l_parameter(register.get("parameterAddress", register["address"]),
                                               accept_language)
            if annotation:
                if not bank:
                    register["name"] = annotation["name"]
                register["desc"] = annotation["name"] if bank else annotation["desc"]
    return blocks


def register_meta_map(temp_scale: str) -> dict[int, dict]:
    meta: dict[int, dict] = {}
    for block in build_register_blocks(temp_scale):
        for register in block["registers"]:
            meta.setdefault(register["address"], register)
    return meta


# ── De routes ─────────────────────────────────────────────────────────────────

class RegisterActions:
    """De dashboardroutes met de callbacks die device.ts in _registerDashboardCallbacks aan het dashboard geeft."""

    def __init__(
        self,
        *,
        read_register: Callable[[int, bool], Awaitable[int]] | None = None,
        write_expert: Callable[[int, int, bool], Awaitable[None]] | None = None,
        set_diy_heating_curve: Callable[[float, float], Awaitable[None]] | None = None,
        get_temperature_scale: Callable[[], str] | None = None,
        read_parameter_ranges: Callable[[list[int], bool], Awaitable[list[ParameterBankRange]]] | None = None,
        get_parameter_ranges: Callable[[], list[ParameterBankRange]] | None = None,
        read_parameter_bank_words: Callable[[int, int], Awaitable[list[int]]] | None = None,
        get_change_log: Callable[[str | None], dict[int, dict]] | None = None,
        get_response_stats: Callable[[], dict] | None = None,
        get_register_cache: Callable[[], dict[int, int]] | None = None,
        logger: Callable[..., None] | None = None,
    ) -> None:
        self._read_register = read_register
        self._write_expert = write_expert
        self._set_diy_heating_curve = set_diy_heating_curve
        self._get_temperature_scale_cb = get_temperature_scale
        self._read_parameter_ranges = read_parameter_ranges
        self._get_parameter_ranges = get_parameter_ranges
        self._read_parameter_bank_words = read_parameter_bank_words
        self._get_change_log = get_change_log
        self._get_response_stats = get_response_stats
        self._get_register_cache = get_register_cache
        self._logger = logger or (lambda *args: None)

    def _get_temperature_scale(self) -> str:
        """Metadata moet ook tijdens herverbinden werken; zonder schaal geldt de standaard x1."""
        try:
            return (self._get_temperature_scale_cb() if self._get_temperature_scale_cb else None) or "x1"
        except Exception as err:  # noqa: BLE001
            self._logger("DashboardService: temperatuursschaal niet beschikbaar; x1 wordt gebruikt:", str(err))
            return "x1"

    def get_registers(self, accept_language: str | None = "en") -> list[dict]:
        return localized_register_blocks(self._get_temperature_scale(), accept_language)

    def get_parameter_ranges(self, accept_language: str | None = "en") -> dict[str, Any]:
        """GET /api/parameter-ranges: alleen de cache, nooit naar de warmtepomp."""
        return {
            "ranges": self._get_parameter_ranges() if self._get_parameter_ranges else [],
            "supported": self._read_parameter_ranges is not None,
            "texts": parameter_bank_texts(accept_language),
        }

    async def read_parameter_ranges(self, addresses: Any, refresh: Any = False,
                                    accept_language: str | None = "en") -> dict[str, Any]:
        texts = parameter_bank_texts(accept_language)
        if not self._read_parameter_ranges:
            raise RegisterActionError(503, texts["unavailable"])
        known = register_meta_map(self._get_temperature_scale())
        if (not isinstance(addresses, list) or len(addresses) == 0 or len(addresses) > 32
                or any(not _is_number(a) or not parameter_bank_addresses(a) or a not in known for a in addresses)):
            raise RegisterActionError(400, texts["error"])
        try:
            ranges = await self._read_parameter_ranges(addresses, refresh is True)
        except Exception as err:  # noqa: BLE001
            raise RegisterActionError(503, texts["unavailable"]) from err
        return {"ranges": ranges}

    async def read_parameter_bank_block(self, start: Any, count: Any,
                                        accept_language: str | None = "en") -> dict[str, Any]:
        texts = parameter_bank_texts(accept_language)
        if not self._read_parameter_bank_words:
            raise RegisterActionError(503, texts["unavailable"])
        if not _is_number(start) or not _is_number(count) or not valid_parameter_bank_read(start, count):
            raise RegisterActionError(400, texts["error"])
        try:
            words = await self._read_parameter_bank_words(start, count)
        except Exception as err:  # noqa: BLE001
            raise RegisterActionError(503, texts["unavailable"]) from err
        return {"words": words}

    async def read_register(self, address: Any, is_coil: Any = False, multiply: Any = None,
                            include_parameter_range: Any = True) -> dict[str, Any]:
        """POST /api/expert/read."""
        if not self._read_register:
            raise RegisterActionError(503, "Lees-callback niet beschikbaar")
        if not _is_number(address) or address < 0 or address > 0xFFFF:
            raise RegisterActionError(400, "Verplicht veld: address (number 0–65535)")
        coil = is_coil is True
        multiply_factor = multiply if _is_number(multiply) else 1
        temp_scale = self._get_temperature_scale()
        try:
            raw_value = await self._read_register(address, coil)
            scaled_value = js_round(R.scale_register_value(address, raw_value, temp_scale, multiply_factor) * 10) / 10
            pair = None if coil else parameter_bank_addresses(address)
            parameter_range = None
            if pair and self._get_parameter_ranges:
                parameter_range = next((r for r in self._get_parameter_ranges() if r.get("address") == address), None)
            if pair and include_parameter_range is not False and self._read_parameter_ranges:
                try:
                    parameter_range = (await self._read_parameter_ranges([address], False))[0]
                except Exception:  # noqa: BLE001 — ontbrekende metadata maakt een geslaagde lezing niet fout
                    parameter_range = {"address": address, **pair, "status": "unavailable", "readAt": now_ms()}
            result = {"ok": True, "rawValue": raw_value, "wireRawValue": raw_value & 0xFFFF,
                      "scaledValue": _js_number(scaled_value)}
            if parameter_range is not None:
                result["parameterRange"] = parameter_range
            return result
        except RegisterActionError:
            raise
        except Exception as err:  # noqa: BLE001
            message = str(err)
            raise RegisterActionError(503 if message == "Niet verbonden" else 500, message) from err

    async def write_register(self, address: Any, raw_value: Any, is_coil: Any = False,
                             accept_language: str | None = "en") -> dict[str, Any]:
        """POST /api/expert/write."""
        if not self._write_expert:
            raise RegisterActionError(503, "Expert schrijf-callback niet beschikbaar")
        if not _is_number(address) or address < 0 or address > 0xFFFF:
            raise RegisterActionError(400, "Verplicht veld: address (number 0–65535)")
        if not _is_number(raw_value):
            raise RegisterActionError(400, "Verplicht veld: rawValue (number)")
        coil = is_coil is True
        if not coil and address == 0x0309:
            raise RegisterActionError(403, parameter_description(address, accept_language))
        if (not coil and 0x0300 <= address <= 0x032F
                and not any(d["address"] == address for d in R.CONTROL_REGISTERS.values())):
            raise RegisterActionError(403, unknown_control_register(accept_language)["desc"])
        if not coil and parameter_bank_word(address):
            raise RegisterActionError(403, parameter_bank_texts(accept_language)["readOnly"])
        clamped_raw = js_round(raw_value) & 0xFFFF
        if coil and clamped_raw > 1:
            raise RegisterActionError(400, "Coil waarde moet 0 of 1 zijn")
        try:
            await self._write_expert(address, clamped_raw, coil)
        except Exception as err:  # noqa: BLE001
            raise RegisterActionError(500, str(err)) from err
        return {"ok": True}

    async def set_diy_curve(self, slope: Any, intercept: Any) -> dict[str, Any]:
        """POST /api/set-diy-curve: L27/L28/L29."""
        if not self._set_diy_heating_curve:
            raise RegisterActionError(503, "DIY stooklijn callback niet beschikbaar")
        if not _is_finite(slope):
            raise RegisterActionError(400, "Verplicht veld: slope (number, bijv. -0.5)")
        if not _is_finite(intercept):
            raise RegisterActionError(400, "Verplicht veld: intercept (number, bijv. 55)")
        if slope < -5.0 or slope > 0.0:
            raise RegisterActionError(400, "slope buiten bereik: min=-5.0, max=0.0")
        if intercept < 30 or intercept > 80:
            raise RegisterActionError(400, "intercept buiten bereik: min=30, max=80")
        try:
            await self._set_diy_heating_curve(slope, intercept)
        except Exception as err:  # noqa: BLE001
            raise RegisterActionError(500, str(err)) from err
        return {"ok": True}

    def get_modbus_stats(self) -> dict:
        """GET /api/modbus-stats: verworpen en niet bevestigde Modbus-antwoorden (teller en laatste geval)."""
        if not self._get_response_stats:
            raise RegisterActionError(503, "Not connected")
        return self._get_response_stats()

    def get_register_changelog(self, requested_mode: str | None = None) -> list[dict]:
        """GET /api/register-changelog: per register hoe vaak en wanneer het veranderde, met de herkomst."""
        if not self._get_change_log:
            raise RegisterActionError(503, "Not connected")
        temp_scale = self._get_temperature_scale()
        bank_ranges = self._bank_ranges()
        poll_group_map = _poll_group_map()
        name_map = _name_map()
        meta_map = register_meta_map(temp_scale)
        writable = _writable_addresses()
        mode = "cache" if requested_mode == "cache" else "poll"
        log = self._get_change_log(mode)

        def decode_raw(addr: int, raw: int | None) -> float | None:
            # Zoals 3.16.2: dezelfde tekenregel als de registercache, en de factor van het register
            if raw is None:
                return None
            meta = meta_map.get(addr) or {}
            value = _signed_raw(raw, meta, bank_ranges.get(addr))
            multiply = 1 if meta.get("multiply") is None else meta["multiply"]
            return js_round(R.scale_register_value(addr, value, temp_scale, multiply) * 1000) / 1000

        entries = []
        for addr, entry in log.items():
            intervals = entry["intervals"]
            meta = meta_map.get(addr) or {}
            watched = addr in ADLAR2_WATCHED_SETTING_REGISTERS
            avg_interval = js_round(sum(intervals) / len(intervals)) if intervals else None
            entries.append({
                "address": addr,
                "addressHex": f"0x{addr:04X}",
                "name": name_map.get(addr) or meta.get("name") or "",
                "unit": meta.get("unit") or "",
                "pollGroup": poll_group_map.get(addr, "manual"),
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
                "lastWriter": entry.get("lastWriter"),
                "watched": watched,
                "lastOrigin": entry.get("lastOrigin") if watched else None,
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
        """GET /api/register-cache: de bekende registerwaarden uit de cache, met de laatste wijziging."""
        if not self._get_register_cache:
            raise RegisterActionError(503, "Not connected")
        temp_scale = self._get_temperature_scale()
        register_meta = register_meta_map(temp_scale)
        bank_ranges = self._bank_ranges()
        change_log = self._get_change_log(None) if self._get_change_log else {}
        entries = []
        for address, wire_raw_value in self._get_register_cache().items():
            meta = register_meta.get(address) or {}
            multiply = 1 if meta.get("multiply") is None else meta["multiply"]
            raw_value = _signed_raw(wire_raw_value, meta, bank_ranges.get(address))
            scaled_value = None if meta.get("isCoil") else js_round(
                R.scale_register_value(address, raw_value, temp_scale, multiply) * 10) / 10
            change = change_log.get(address) or {}
            watched = address in ADLAR2_WATCHED_SETTING_REGISTERS
            entries.append({
                "address": address,
                "wireRawValue": wire_raw_value,
                "rawValue": raw_value,
                "scaledValue": scaled_value,
                "isCoil": meta.get("isCoil") or False,
                "unit": meta.get("unit") or "",
                "lastChanged": change.get("lastChanged"),
                "firstSeen": change.get("firstSeen"),
                "changeCount": change.get("changeCount"),
                "watched": watched,
                "lastOrigin": change.get("lastOrigin") if watched else None,
                "previousRawValue": change.get("previousValue"),
                "source": "cache",
            })
        return sorted(entries, key=lambda e: e["address"])

    def _bank_ranges(self) -> dict[int, ParameterBankRange]:
        return {r["address"]: r for r in (self._get_parameter_ranges() if self._get_parameter_ranges else [])}


def _signed_raw(wire_raw_value: int, meta: dict, bank_range: ParameterBankRange | None) -> int:
    """Het ruwe woord als signed als het register negatief kan zijn (regel van GET /api/register-cache)."""
    is_signed = (meta.get("signed") is True or (bank_range or {}).get("status") == "available"
                 or meta.get("isTemperatureRegister") is True or (meta.get("min") is not None and meta["min"] < 0))
    return wire_raw_value - 0x10000 if is_signed and wire_raw_value > 0x7FFF else wire_raw_value


def _name_map() -> dict[int, str]:
    names = {d["address"]: key for key, d in R.STATUS_REGISTER_MAP.items()}
    for table in (R.SENSOR_REGISTERS, R.CONTROL_REGISTERS, R.P_PARAMETERS, R.P_PARAMETERS_EXTRA,
                  R.P_WORKING_CONDITIONS, R.L_PARAMETERS, R.USER_COMMANDS_REGISTERS, R.VERSION_REGISTERS):
        for d in table.values():
            if d.get("address") is not None and d.get("name"):
                names[d["address"]] = d["name"]
    return names


def _writable_addresses() -> set[int]:
    return {register["address"] for block in build_register_blocks() if not block["readOnly"]
            for register in block["registers"] if not register.get("readOnly")}


def _poll_group_map() -> dict[int, str]:
    groups: dict[int, str] = {}
    for group in POLL_GROUPS:
        for read in group["reads"]:
            for addr in range(read["start"], read["start"] + read["count"]):
                groups.setdefault(addr, group["name"])
    return groups


def _recommend_poll_group(avg_ms: int | None) -> str:
    if avg_ms is None:
        return "?"
    if avg_ms < 10_000:
        return "superfast"
    if avg_ms < 30_000:
        return "fast"
    if avg_ms < 300_000:
        return "medium"
    if avg_ms < 1_800_000:
        return "slow"
    return "once"


def _is_number(value: Any) -> bool:
    """typeof value === 'number' (bool telt in JavaScript niet als getal)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_finite(value: Any) -> bool:
    return _is_number(value) and math.isfinite(value)


def _js_number(value: float) -> float | int:
    return int(value) if float(value).is_integer() else value
