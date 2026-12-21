"""Port van test/unit/aurora3/adlar3-modbus-service.test.js.

Registerdecodering en schrijfpaden van de Aurora III (storingsbitvelden, aan/uit via Reg 2101, lezen-wijzigen-schrijven
van Reg 2103, dynamische setpointgrenzen, filtering van thermisch vermogen, medium-momentopnamen).
"""
from __future__ import annotations

import re

import pytest

from custom_components.adlar_heatpump.lib.aurora3.protocol.adlar3_modbus_registers import (
    SilentMode,
    decode_code_bits,
    encode_silent_mode,
    set_bit_flag,
)
from custom_components.adlar_heatpump.lib.aurora3.protocol.adlar3_modbus_service import (
    Adlar3ModbusConfig,
    Adlar3ModbusService,
    poll_groups_for_address,
)
from custom_components.adlar_heatpump.lib.aurora3.protocol.modbus_tcp_service import ModbusTcpConfig


def create_service(registers: dict[int, int] | None = None):
    """Service met een gevulde registercache en vastgelegde schrijfacties; opent nooit een verbinding."""
    service = Adlar3ModbusService(Adlar3ModbusConfig(transport=ModbusTcpConfig(host="127.0.0.1")))
    cache = service.get_register_cache()
    for addr, value in (registers or {}).items():
        cache[int(addr)] = value
    writes: list[list[int]] = []
    reads: list[list[int]] = []

    async def write_single_register(addr, value):
        writes.append([addr, value])
        cache[addr] = value & 0xFFFF

    async def read_holding_registers(addr, count, source=None):
        reads.append([addr, count])

    service.tcp.write_single_register = write_single_register
    service.tcp.read_holding_registers = read_holding_registers
    return service, cache, writes, reads


async def rejects(coro, pattern: str | None = None):
    with pytest.raises(Exception) as info:
        await coro
    if pattern:
        assert re.search(pattern, str(info.value)), str(info.value)


def test_decode_code_bits_maps_bit_n_of_register_k_to_code():
    assert decode_code_bits("E", [0x0004, 0x0001]) == ["E03", "E17"]
    assert decode_code_bits("P", [0, 0, 0, 0, 0, 0x8000]) == ["P96"]
    assert decode_code_bits("E", [0, 0]) == []


def test_set_bit_flag_and_encode_silent_mode_preserve_unrelated_bits():
    assert set_bit_flag(0x0040, 0x0008, True) == 0x0048
    assert set_bit_flag(0x0048, 0x0008, False) == 0x0040
    assert encode_silent_mode(0x0068, SilentMode["Level1"]) == 0x0058


async def test_faults_are_decoded_per_bit_from_reg_90_101():
    service, *_ = create_service({90: 0x0004, 97: 0x0001})
    assert service.get_snapshot().status.activeFaults == ["E03", "P17"]


async def test_control_snapshot_decodes_reg_2101_2102_2103_and_reg_9():
    service, *_ = create_service({9: 0x0004, 2100: 2, 2101: 0, 2102: 1, 2103: 0x0068})
    snap = service.get_snapshot()
    assert snap.control.on is False
    assert snap.control.dhwEnabled is True
    assert snap.control.silentMode == 2
    assert snap.control.backupHeaterForced is True
    assert snap.control.disinfectionEnabled is True
    assert snap.status.dhwActive is True


async def test_on_off_falls_back_to_reg_2100_until_reg_2101_has_been_read():
    service, *_ = create_service({2100: 2})
    assert service.get_snapshot().control.on is True


async def test_set_main_switch_writes_0_for_off_and_restores_the_last_zone_value():
    service, _, writes, _ = create_service({2101: 2})
    service.get_snapshot()
    await service.set_main_switch(False)
    await service.set_main_switch(True)
    assert writes == [[2101, 0], [2101, 2]]


async def test_set_main_switch_defaults_to_zone_1_or_both_zones_depending_on_reg_2():
    single, _, single_writes, _ = create_service({2: 0, 2101: 0})
    await single.set_main_switch(True)
    dual, _, dual_writes, _ = create_service({2: 1, 2101: 0})
    await dual.set_main_switch(True)
    assert single_writes == [[2101, 1]]
    assert dual_writes == [[2101, 3]]


async def test_reg_2103_features_reread_the_register_and_keep_other_bits():
    service, _, writes, reads = create_service({2103: 0x0048})
    await service.set_feature("silent_mode", 1)
    await service.set_feature("backup_heater_forced", 0)
    assert reads == [[2103, 1], [2103, 1]]
    assert writes == [[2103, 0x0058], [2103, 0x0050]]
    await rejects(service.set_feature("silent_mode", 3))


async def test_dhw_on_off_writes_reg_2102():
    service, _, writes, _ = create_service()
    await service.set_feature("dhw_enabled", 1)
    await service.set_feature("dhw_enabled", 0)
    assert writes == [[2102, 1], [2102, 0]]


async def test_dhw_setpoint_follows_active_limits_reg_14_15_with_static_fallback():
    limited, _, limited_writes, _ = create_service({14: 550, 15: 300})
    await rejects(limited.set_temperature("dhw", 60), "actief bereik 30–55")
    await limited.set_temperature("dhw", 50)
    await rejects(limited.write_register(2105, 600), "actief bereik")
    assert limited_writes == [[2105, 500]]

    fallback, *_ = create_service()
    await fallback.set_temperature("dhw", 70)
    await rejects(fallback.set_temperature("dhw", 80))


async def test_implausible_limit_registers_are_ignored():
    service, _, writes, _ = create_service({14: 0, 15: 0})
    await service.set_temperature("dhw", 50)
    assert writes == [[2105, 500]]


async def test_thermal_power_is_0_during_defrost_and_with_low_flow():
    base = {42: 300, 43: 350, 64: 12, 74: 230, 75: 50, 79: 50}
    heating = create_service(base)[0].get_snapshot().cop
    assert heating.thermalMode == "heating"
    assert 6.9 < heating.thermalPowerKw < 7.0
    assert heating.valid is True

    defrost = create_service({**base, 38: 0x0002, 42: 350, 43: 300})[0].get_snapshot().cop
    assert defrost.thermalPowerKw == 0
    assert defrost.valid is False

    low_flow = create_service({**base, 64: 2})[0].get_snapshot().cop
    assert low_flow.thermalPowerKw == 0
    assert low_flow.valid is False


async def test_zero_ac_voltage_current_while_compressor_runs_invalidates_cop_with_a_reason():
    cop = create_service({42: 300, 43: 350, 64: 12, 74: 0, 75: 0, 79: 50})[0].get_snapshot().cop
    assert cop.valid is False
    assert re.search(r"74/75", cop.reason)


async def test_medium_poll_emits_a_medium_snapshot_once_a_fast_snapshot_exists():
    service, *_ = create_service({2101: 1})
    sources: list[str] = []
    service.on("data", lambda snap: sources.append(snap.sourcePollGroup))
    service.on("poll-group-succeeded", lambda *_: None)
    service.tcp.emit("poll-complete", "medium")
    service.tcp.emit("poll-complete", "fast")
    service.tcp.emit("poll-complete", "medium")
    service.tcp.emit("poll-partial", "medium")
    assert sources == ["fast", "medium", "medium"]


async def test_control_snapshot_reports_the_allowed_dhw_setpoint_range():
    assert create_service({14: 550, 15: 300})[0].get_snapshot().control.dhwSetpointRange == {"min": 30, "max": 55}
    assert create_service()[0].get_snapshot().control.dhwSetpointRange == {"min": 20, "max": 75}


async def test_silent_mode_level_2_is_only_written_on_r290_units():
    r32, _, r32_writes, _ = create_service({7: 0, 2103: 0})
    await rejects(r32.set_feature("silent_mode", 2), "R290")
    await r32.set_feature("silent_mode", 1)
    assert r32_writes == [[2103, 0x0010]]
    assert r32.get_snapshot().control.silentLevel2Allowed is False

    unknown, *_ = create_service({2103: 0})
    await rejects(unknown.set_feature("silent_mode", 2), "R290")

    r290, _, r290_writes, _ = create_service({7: 1, 2103: 0})
    await r290.set_feature("silent_mode", 2)
    assert r290_writes == [[2103, 0x0020]]
    assert r290.get_snapshot().control.silentLevel2Allowed is True


# ── Aanvullend (geen tegenhanger in de hoofdrepo) ───────────────────────────────────────────────────────────────


async def test_register_2109_and_coils_are_blocked():
    service, _, writes, _ = create_service()
    await rejects(service.write_register(2109, 400), "2109")
    await rejects(service.write_coil(1, True), "coil")
    await rejects(service.set_mode(0), "niet vrijgegeven")
    assert writes == []


async def test_sensors_carry_their_fastest_poll_group():
    service, *_ = create_service({42: 300, 40: 0xFFF6, 64: 12})
    sensors = service.get_snapshot().sensors
    assert sensors["retourTE1"].pollGroup == "superfast"
    assert sensors["roomTemp"].value == pytest.approx(-1.0) and sensors["roomTemp"].raw == -10
    assert poll_groups_for_address(2103, "holding") == ["medium"]
    assert poll_groups_for_address(9, "input") == ["medium", "once"]
