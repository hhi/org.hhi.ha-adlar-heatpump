"""De registerkaart van de Aurora III (lib/aurora3/protocol/adlar3-modbus-registers.ts)."""
from __future__ import annotations

from custom_components.adlar_heatpump.lib.aurora3.protocol import adlar3_modbus_registers as R


def test_register_map_covers_the_official_125_registers():
    inputs = R.ALL_INPUT_REGISTERS
    assert sorted(reg["address"] for reg in inputs.values()) == list(range(110))
    assert all(reg["fc"] == "input" for reg in inputs.values())
    assert sorted(reg["address"] for reg in R.ALL_HOLDING_REGISTERS.values()) == list(range(2100, 2115))
    assert len(inputs) + len(R.ALL_HOLDING_REGISTERS) == 125


def test_enums_have_both_directions_like_typescript():
    assert R.SilentMode["Level2"] == 2 and R.SilentMode[2] == "Level2"
    assert R.ZoneControl["AllOff"] == 0


def test_functions():
    assert R.ref_of({"address": 50, "fc": "input"}) == "3-50"
    assert R.ref_of({"address": 2107, "fc": "holding"}) == "4-2107"
    assert R.decode_s16(0xFFF6) == -10 and R.decode_s16(250) == 250
    assert R.set_bit_flag(0x0001, 0x8000, True) == 0x8001 and R.set_bit_flag(0xFFFF, 0x0001, False) == 0xFFFE
    assert R.decode_silent_mode(0x0028) == 2
    assert R.encode_silent_mode(0x0048, 1) == 0x0058
    assert R.decode_code_bits("E", [0b101, 0, 1 << 15]) == ["E01", "E03", "E48"]
    assert R.register_bit_table(97, "input")["P17"] == 1
    assert R.register_bit_table(2103, "holding")["SILENT_MODE_BIT5"] == 0x0020
    assert R.register_bit_table(2104, "holding") is None
    assert R.register_bit_table(38, "input") == R.STATUS_BITS
    assert R.thermal_power_kw(1.2, 5) == 1.163 * 1.2 * 5
    assert R.cop(5.0, 50) is None and R.cop(0, 1000) is None and R.cop(4.0, 1000) == 4.0
