"""Port van test/unit/modbus-confirmed-read.test.js: een gepolde wijziging van een beschrijfbaar register, en de
eerste lezing na een start, telt pas als het direct herlezen van het blok dezelfde waarde geeft."""
from __future__ import annotations

import pytest

from custom_components.adlar_heatpump.lib.modbus.protocol.modbus_tcp_service import (
    ModbusResponseMismatchError,
    ModbusTcpConfig,
    ModbusTcpService,
    WatchedRegisterConfig,
)
from custom_components.adlar_heatpump.lib.modbus.protocol.watched_registers import ADLAR2_CONFIRMED_REGISTERS

from .fake_bridge import FakeBridge

# P255 Smart Grid en P256 peak grid-looptijd, gepolld als één blok van 2. Op 2026-12-11 las het blok één ronde 0 en
# 0, het antwoord van een andere lezing van 2 registers terwijl de compressor stilstond.
SMART_GRID = 0x01FF
PEAK_RUNTIME = 0x0200
SENSOR = 0x004F


@pytest.fixture
async def bridge(socket_enabled):
    fake = FakeBridge()
    await fake.start()
    yield fake
    await fake.stop()


@pytest.fixture
async def make(bridge):
    services: list[ModbusTcpService] = []

    async def connected(load=None, save=None) -> ModbusTcpService:
        service = ModbusTcpService(ModbusTcpConfig(
            host="127.0.0.1", port=bridge.port, timeoutMs=200, batchDelayMs=0, mismatchPauseMs=0,
            watchedRegisters=WatchedRegisterConfig(addresses={SMART_GRID, PEAK_RUNTIME}, loadBaseline=load,
                                                   saveBaseline=save),
            confirmRegisters={SMART_GRID, PEAK_RUNTIME}))
        service.on("error", lambda *args: None)
        services.append(service)
        await service.connect()
        bridge.values.update({SMART_GRID: 1, PEAK_RUNTIME: 30})
        return service

    yield connected
    for service in services:
        await service.destroy()


async def poll_smart_grid(service: ModbusTcpService) -> dict:
    await service._read_holding_registers_and_detect_change(SMART_GRID, 2)
    return service.get_change_log("poll").get(SMART_GRID)


async def test_a_swapped_answer_of_the_same_length_is_not_confirmed_and_changes_nothing(bridge, make):
    service = await make()
    await poll_smart_grid(service)
    reads_before = bridge.reads

    bridge.answers.append([0, 0])
    entry = await poll_smart_grid(service)

    assert bridge.reads - reads_before == 2, "the block is read twice"
    assert service.cache[SMART_GRID] == 1
    assert service.cache[PEAK_RUNTIME] == 30
    assert entry["changeCount"] == 0
    assert entry["lastOrigin"] == "baseline"
    assert service.get_change_log("cache")[SMART_GRID]["changeCount"] == 0
    stats = service.get_response_stats()
    assert stats["unconfirmed"] == 1
    assert stats["mismatches"] == 0
    assert isinstance(stats["lastUnconfirmed"].pop("at"), int)
    assert stats["lastUnconfirmed"] == {"start": SMART_GRID, "count": 2, "address": SMART_GRID, "previous": 1,
                                        "first": 0, "second": 1}


async def test_a_real_change_is_confirmed_by_the_second_read_and_labelled_external(bridge, make):
    service = await make()
    await poll_smart_grid(service)
    bridge.values[SMART_GRID] = 0
    entry = await poll_smart_grid(service)
    assert service.cache[SMART_GRID] == 0
    assert entry["changeCount"] == 1
    assert entry["previousValue"] == 1
    assert entry["lastOrigin"] == "external"
    assert service.get_response_stats()["unconfirmed"] == 0


async def test_a_third_value_on_the_second_read_leaves_the_old_value_for_the_next_poll(bridge, make):
    service = await make()
    await poll_smart_grid(service)
    bridge.answers.extend([[0, 0], [2, 30]])
    entry = await poll_smart_grid(service)
    assert service.cache[SMART_GRID] == 1
    assert entry["changeCount"] == 0
    assert service.get_response_stats()["lastUnconfirmed"]["second"] == 2
    # De volgende poll leest de echte waarde weer.
    assert (await poll_smart_grid(service))["changeCount"] == 0
    assert service.get_response_stats()["unconfirmed"] == 1


async def test_an_error_on_the_second_read_is_passed_on_and_changes_nothing(bridge, make):
    service = await make()
    await poll_smart_grid(service)
    bridge.answers.extend([[0, 0], [0, 0, 250]])
    with pytest.raises(ModbusResponseMismatchError):
        await service._read_holding_registers_and_detect_change(SMART_GRID, 2)
    assert service.cache[SMART_GRID] == 1
    assert service.get_change_log("poll")[SMART_GRID]["changeCount"] == 0
    assert service.get_response_stats()["mismatches"] == 1


async def test_a_readback_that_differs_from_the_own_write_is_confirmed_then_pump_adjusted(bridge, make):
    service = await make()
    await poll_smart_grid(service)
    await service.write_single_register(PEAK_RUNTIME, 45)
    bridge.values[PEAK_RUNTIME] = 40  # de pomp begrenst de waarde
    reads_before = bridge.reads
    await poll_smart_grid(service)
    entry = service.get_change_log("poll")[PEAK_RUNTIME]
    assert bridge.reads - reads_before == 2
    assert service.cache[PEAK_RUNTIME] == 40
    assert entry["lastOrigin"] == "pump-adjusted"


async def test_a_change_in_a_register_outside_the_confirm_set_costs_no_extra_read(bridge, make):
    service = await make()
    bridge.values.update({SENSOR: 380, SENSOR + 1: 420})
    await service._read_holding_registers_and_detect_change(SENSOR, 2)
    reads_before = bridge.reads
    bridge.values[SENSOR] = 385
    await service._read_holding_registers_and_detect_change(SENSOR, 2)
    assert bridge.reads - reads_before == 1
    assert service.cache[SENSOR] == 385


async def test_the_stored_value_is_compared_after_a_restart_and_only_moves_on_confirmation(bridge, make):
    saved: list = []
    service = await make(
        load=lambda: {str(SMART_GRID): {"value": 1, "seenAt": 1000}, str(PEAK_RUNTIME): {"value": 30, "seenAt": 1000}},
        save=saved.append)
    bridge.answers.append([0, 0])
    await service._read_holding_registers_and_detect_change(SMART_GRID, 2)
    assert service.get_response_stats()["unconfirmed"] == 1
    assert service.get_change_log("poll").get(SMART_GRID) is None
    assert saved == []

    entry = await poll_smart_grid(service)
    assert "lastOrigin" not in entry, "unchanged since the stored value: no origin"
    assert entry["changeCount"] == 0


async def test_another_group_does_not_see_the_candidate_value_while_the_block_is_read_again(bridge, make):
    service = await make()
    await poll_smart_grid(service)
    seen: list = []
    bridge.on_read = lambda _reads: seen.append(service.cache.get(SMART_GRID))
    bridge.values[SMART_GRID] = 0
    await poll_smart_grid(service)
    bridge.on_read = None
    assert seen == [1, 1], "the cache holds the confirmed value during both reads"
    assert service.cache[SMART_GRID] == 0


async def test_the_first_read_after_a_start_is_read_again_before_it_counts(bridge, make):
    service = await make()
    entry = await poll_smart_grid(service)
    assert bridge.reads == 2, "no reference yet: the block is read twice"
    assert service.cache[SMART_GRID] == 1
    assert entry["lastOrigin"] == "baseline"
    assert service.get_response_stats()["unconfirmed"] == 0
    await poll_smart_grid(service)
    assert bridge.reads == 3, "with a reference an unchanged block is read once"


async def test_a_swapped_first_read_after_a_start_is_not_confirmed_and_leaves_no_reference(bridge, make):
    service = await make()
    bridge.answers.append([0, 0])
    await service._read_holding_registers_and_detect_change(SMART_GRID, 2)
    assert not service.has(SMART_GRID)
    assert service.get_change_log("poll").get(SMART_GRID) is None
    stats = service.get_response_stats()
    assert stats["unconfirmed"] == 1
    assert stats["lastUnconfirmed"]["previous"] is None
    assert stats["lastUnconfirmed"]["first"] == 0
    assert stats["lastUnconfirmed"]["second"] == 1
    # De volgende poll leest de echte waarden twee keer en neemt ze als eerste waarneming.
    entry = await poll_smart_grid(service)
    assert service.cache[PEAK_RUNTIME] == 30
    assert entry["changeCount"] == 0
    assert entry["lastOrigin"] == "baseline"


def test_the_confirm_set_holds_the_polled_setting_registers_but_no_sensors_or_self_changing_registers():
    for addr in (0x0300, 0x0301, 0x0304, 0x0305, 0x0314, 0x0174, 0x01FF, 0x011A, 0x0810, 0x0814):
        assert addr in ADLAR2_CONFIRMED_REGISTERS, f"0x{addr:x} should be confirmed"
    for addr in (0x0000, 0x0040, 0x004F, 0x00FA, 0x0309, 0x0317, 0x0319, 0x0813):
        assert addr not in ADLAR2_CONFIRMED_REGISTERS, f"0x{addr:x} should not be confirmed"
