"""Port van lib/aurora3/protocol/adlar3-modbus-registers.ts: de registerkaart van de Aurora III.

De tabellen (registers, bits, enums, verificatiepunten) staan in ``adlar3_modbus_registers_data.py``, gegenereerd uit
de hoofdrepo. Hier staan de functies, regel voor regel geport. De enums van TypeScript (`SilentMode`, `HvacMode`,
`ZoneControl`) zijn in de data een dict in twee richtingen, zoals het object dat TypeScript ervan maakt.
"""
from __future__ import annotations

from typing import Literal

from .adlar3_modbus_registers_data import *  # noqa: F401,F403  (tabellen, zoals de exports van het TS-bestand)
from .adlar3_modbus_registers_data import (
    EFFECTIVE_MODE_BITS,
    EXTERNAL_HEAT_SOURCE_REQUEST_BITS,
    FUNCTION_A_BITS,
    SILENT_MODE_MASK,
    SILENT_MODE_SHIFT,
    STATUS_BITS,
)

ModbusFC = Literal["input", "holding"]

ERROR_CODE_BASE_ADDRESS = 90
PROTECTION_CODE_BASE_ADDRESS = 96
CODE_REGISTER_COUNT = 6


def ref_of(reg: dict) -> str:
    """Modicon-verwijzing voor logboek en weergave: ``3-50`` (input) of ``4-2107`` (holding)."""
    return f"{'3' if reg['fc'] == 'input' else '4'}-{reg['address']}"


def scale_register_value(raw: float, multiply: float) -> float:
    return raw * multiply


def decode_s16(raw: int) -> int:
    """Een S16-register: 16 bits met teken."""
    return raw - 0x10000 if raw >= 0x8000 else raw


def status_bit_set(reg38_raw: int, bit: int) -> bool:
    return (reg38_raw & bit) != 0


def set_bit_flag(raw: int, mask: int, on: bool) -> int:
    return ((raw | mask) if on else (raw & ~mask)) & 0xFFFF


def decode_silent_mode(reg2103_raw: int) -> int:
    return (reg2103_raw & SILENT_MODE_MASK) >> SILENT_MODE_SHIFT


def encode_silent_mode(current_reg2103_raw: int, new_level: int) -> int:
    cleared = current_reg2103_raw & ~SILENT_MODE_MASK
    return cleared | (new_level << SILENT_MODE_SHIFT)


def register_bit_table(address: int, fc: ModbusFC) -> dict[str, int] | None:
    """De bits van een bitveldregister als naam → masker (voor het dashboard). Meerbitvelden per bit."""
    if fc == "holding":
        if address != 2103:
            return None
        return {
            "FORCED_BACKUP_HEATER": FUNCTION_A_BITS["FORCED_BACKUP_HEATER"],
            "SILENT_MODE_BIT4": 0x0010,
            "SILENT_MODE_BIT5": 0x0020,
            "DISINFECTION_ENABLED": FUNCTION_A_BITS["DISINFECTION_ENABLED"],
        }
    if address == 38:
        return dict(STATUS_BITS)
    if address == 39:
        return dict(EXTERNAL_HEAT_SOURCE_REQUEST_BITS)
    if address == 9:
        return dict(EFFECTIVE_MODE_BITS)
    for prefix, base in (("E", ERROR_CODE_BASE_ADDRESS), ("P", PROTECTION_CODE_BASE_ADDRESS)):
        index = address - base
        if 0 <= index < CODE_REGISTER_COUNT:
            return {f"{prefix}{index * 16 + bit + 1:02d}": 1 << bit for bit in range(16)}
    return None


def decode_code_bits(prefix: str, words: list[int] | tuple[int, ...]) -> list[str]:
    """Opeenvolgende codebitregisters naar codes als ``E03`` of ``P17``."""
    return [f"{prefix}{word_index * 16 + bit + 1:02d}"
            for word_index, word in enumerate(words) for bit in range(16) if word & (1 << bit)]


def delta_t(outlet_temp_c: float, inlet_temp_c: float) -> float:
    """ΔT over de warmtewisselaar (aanvoer − retour), in °C."""
    return outlet_temp_c - inlet_temp_c


def thermal_power_kw(flow_m3h: float, delta_tc: float) -> float:
    """Thermisch vermogen in kW: 1,163 = c_p × ρ van water in kWh/(m³·K); debiet in m³/h."""
    return 1.163 * flow_m3h * delta_tc


def cop(thermal_kw: float, electrical_w: float) -> float | None:
    """COP; geen bij minder dan 50 W opgenomen of geen thermisch vermogen."""
    if electrical_w <= 50 or thermal_kw <= 0:
        return None
    return thermal_kw / (electrical_w / 1000)
