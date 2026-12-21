"""Port van lib/modbus/protocol/adlar-modbus-registers.ts.

De tabellen (registers, bits, opties, poll groups) staan in ``adlar_modbus_registers_data.py``, gegenereerd uit
de hoofdrepo. Hier staan de functies, regel voor regel geport.
"""
from __future__ import annotations

from typing import Literal, TypedDict

from ...shared.js_compat import js_round
from .adlar_modbus_registers_data import *  # noqa: F401,F403  (tabellen, zoals de exports van het TS-bestand)
from .adlar_modbus_registers_data import (
    ADLAR2_TEMPERATURE_REGISTER_ADDRESSES,
    EXPECTED_REFRIGERANT,
    FAN_RPM_MULTIPLIER,
    FAULT_1_BITS,
    FAULT_2_BITS,
    FAULT_3_BITS,
    MIN_PROTOCOL_COIL_SUPPORT,
    REFRIGERANT_OPTIONS,
    RELAY_1_BITS,
    RELAY_2_BITS,
    RELAY_3_BITS,
    RELAY_4_BITS,
    SYS1_DRIVE_FAULT_1_BITS,
    SYS1_DRIVE_FAULT_2_BITS,
    SYS1_DRIVE_FAULT_3_BITS,
    SYS1_FAULT_1_BITS,
    SYS1_FAULT_2_BITS,
    TEMP_MULTIPLY,
)

# Configureerbare schaalfactor voor temperatuurregisters
TemperatureRegisterScale = Literal["x1", "x10"]


def is_adlar2_temperature_register(address: int, definition: dict) -> bool:
    return definition.get("unit") == "°C" and address in ADLAR2_TEMPERATURE_REGISTER_ADDRESSES


def decode_temperature_raw(raw: float, scale: TemperatureRegisterScale) -> float:
    return raw * 0.1 if scale == "x10" else raw


def encode_temperature_raw(temp_c: float, scale: TemperatureRegisterScale) -> int:
    return js_round(temp_c * 10) if scale == "x10" else js_round(temp_c)


def temperature_scale_from_setpoint(raw: int) -> TemperatureRegisterScale | None:
    """Temperatuurschaal uit het verwarmingssetpoint (0x0301): 10–90 → x1, 100–900 → x10, anders onbekend."""
    if 10 <= raw <= 90:
        return "x1"
    if 100 <= raw <= 900:
        return "x10"
    return None


class TemperatureScaleDecision(TypedDict):
    scale: TemperatureRegisterScale
    # refrigerant: P119 = R32 bepaalt x1; setpoint: 0x0301 bepaalt; unchanged: geen bruikbare bron
    source: Literal["refrigerant", "setpoint", "unchanged"]
    # P119 zegt R32 (hele graden) maar het setpoint staat in tienden
    conflict: bool
    setpointScale: TemperatureRegisterScale | None


def resolve_temperature_scale(
    p119: int | None, setpoint_raw: int | None, current: TemperatureRegisterScale,
) -> TemperatureScaleDecision:
    """Temperatuurschaal uit twee bronnen. R32 (P119 = 2, getest) bepaalt x1 en het setpoint controleert:
    wijst dat op tienden, dan is er een conflict. Bij een ander koelmiddel beslist het setpoint; is dat
    niet bruikbaar, dan blijft de huidige schaal."""
    setpoint_scale = None if setpoint_raw is None else temperature_scale_from_setpoint(setpoint_raw)
    if p119 == 2:
        return {"scale": "x1", "source": "refrigerant", "conflict": setpoint_scale == "x10",
                "setpointScale": setpoint_scale}
    if setpoint_scale:
        return {"scale": setpoint_scale, "source": "setpoint", "conflict": False, "setpointScale": setpoint_scale}
    return {"scale": current, "source": "unchanged", "conflict": False, "setpointScale": setpoint_scale}


def scale_register_value(address: int, raw: float, temp_scale: TemperatureRegisterScale, multiply: float = 1) -> float:
    """Canonieke scaling: temperatuurregisters via de runtime-schaal, overige via de multiply-factor."""
    if address in ADLAR2_TEMPERATURE_REGISTER_ADDRESSES:
        return decode_temperature_raw(raw, temp_scale)
    return raw * multiply


def decode_faults(fault1: int, fault2: int, fault3: int, sys1_fault1: int = 0, sys1_fault2: int = 0,
                  sys1_drive1: int = 0, sys1_drive2: int = 0, sys1_drive3: int = 0) -> list[str]:
    """Decode alle actieve faults uit de storingsregisters 0x0002–0x0009: de drie globale registers (F1–F3) en
    compressor en aandrijving van systeem 1 (SYS1_F1, SYS1_F2, SYS1_D1–SYS1_D3)."""
    active: list[str] = []

    def check(value: int, bits: dict[str, int], prefix: str) -> None:
        for name, mask in bits.items():
            if value & mask:
                active.append(f"{prefix}.{name}")

    check(fault1, FAULT_1_BITS, "F1")
    check(fault2, FAULT_2_BITS, "F2")
    check(fault3, FAULT_3_BITS, "F3")
    check(sys1_fault1, SYS1_FAULT_1_BITS, "SYS1_F1")
    check(sys1_fault2, SYS1_FAULT_2_BITS, "SYS1_F2")
    check(sys1_drive1, SYS1_DRIVE_FAULT_1_BITS, "SYS1_D1")
    check(sys1_drive2, SYS1_DRIVE_FAULT_2_BITS, "SYS1_D2")
    check(sys1_drive3, SYS1_DRIVE_FAULT_3_BITS, "SYS1_D3")
    return active


# Afkortingen in de bitnamen die als hoofdletters blijven staan
_FAULT_ACRONYMS = {"AC", "AHS", "DC", "DSP", "EEPROM", "HW", "HX", "IPM", "PFC", "PIM"}


def describe_fault(code: str) -> str:
    """Leesbare omschrijving van een storingscode uit decode_faults: de bitnaam uit de registerkaart.
    ``F1.WRONG_PHASE`` → ``Wrong phase``, ``SYS1_D1.IPM_OVERCURRENT`` → ``IPM overcurrent``."""
    name = code.split(".", 1)[-1]
    words = [w if w in _FAULT_ACRONYMS else w.lower() for w in name.split("_")]
    text = " ".join(words)
    return text[:1].upper() + text[1:]


def decode_relay_status(relay1: int, relay2: int, relay3: int | None = None, relay4: int | None = None) -> list[str]:
    """Decode relay status naar leesbare actieve componenten."""
    active: list[str] = []

    def check(value: int, bits: dict[str, int]) -> None:
        for name, mask in bits.items():
            if value & mask:
                active.append(name.lower().replace("_", " "))

    check(relay1, RELAY_1_BITS)
    check(relay2, RELAY_2_BITS)
    if relay3 is not None:
        check(relay3, RELAY_3_BITS)
    if relay4 is not None:
        check(relay4, RELAY_4_BITS)
    return active


def fan_freq_to_rpm(frequency_hz: float) -> float:
    return frequency_hz * FAN_RPM_MULTIPLIER


def fan_rpm_to_freq(rpm: float) -> int:
    return js_round(rpm / FAN_RPM_MULTIPLIER)


def validate_refrigerant(p119_value: int) -> dict:
    """True als P119 overeenkomt met het verwachte koelmiddel van de Aurora II (R32 = 2)."""
    name = REFRIGERANT_OPTIONS.get(p119_value, f"Unknown({p119_value})")
    return {"valid": p119_value == EXPECTED_REFRIGERANT, "type": p119_value, "name": name,
            "expected": REFRIGERANT_OPTIONS[EXPECTED_REFRIGERANT]}


def get_active_min_freq_param(mode: Literal["heating", "hotwater"], ambient_temp: float) -> str:
    if mode == "heating":
        if ambient_temp > 0:
            return "P57_heatingMinFreq_above0"
        if ambient_temp >= -10:
            return "P58_heatingMinFreq_neg10to0"
        return "P59_heatingMinFreq_below10"
    if ambient_temp > 0:
        return "P63_hotWaterMinFreq_above0"
    if ambient_temp >= -10:
        return "P64_hotWaterMinFreq_neg10to0"
    return "P65_hotWaterMinFreq_below10"


def protocol_supports_coils(protocol_version: int) -> bool:
    return protocol_version >= MIN_PROTOCOL_COIL_SUPPORT


def calculate_diy_curve_temp(k: float, b: float, ambient_temp: float) -> float:
    """Stooklijntemperatuur via de native DIY-formule (L28 = k, L29 = b)."""
    return k * (ambient_temp + 15) + b


def encode_temperature(temp_celsius: float) -> int:
    return js_round(temp_celsius / TEMP_MULTIPLY)


def decode_temperature(raw_value: float) -> float:
    return raw_value * TEMP_MULTIPLY


def interpolate_calibration(raw_value: float, curve: list[dict]) -> float:
    """Interpoleer een niet-lineaire kalibratiecurve (acInputCurrent 0x0045); buiten bereik lineair extrapoleren."""
    if not curve:
        return raw_value
    if raw_value <= curve[0]["raw"]:
        return curve[0]["actual"]
    if raw_value >= curve[-1]["raw"]:
        last, prev = curve[-1], curve[-2]
        slope = (last["actual"] - prev["actual"]) / (last["raw"] - prev["raw"])
        return last["actual"] + slope * (raw_value - last["raw"])
    for i in range(len(curve) - 1):
        if curve[i]["raw"] <= raw_value <= curve[i + 1]["raw"]:
            t = (raw_value - curve[i]["raw"]) / (curve[i + 1]["raw"] - curve[i]["raw"])
            return curve[i]["actual"] + t * (curve[i + 1]["actual"] - curve[i]["actual"])
    return raw_value
