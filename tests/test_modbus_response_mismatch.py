"""Port van test/unit/modbus-response-mismatch.test.js (Aurora I/II; Aurora III volgt met fase 8).

Een gateway die een antwoord aan het verkeerde verzoek koppelt: verkeerd aantal registers of een afwijkende
schrijfecho wordt verworpen, telt mee in de statistiek en laat cache en wijzigingslog ongemoeid.
"""
from __future__ import annotations

import time

import pytest

from custom_components.adlar_heatpump.lib.modbus.protocol.modbus_tcp_service import (
    ModbusBlockError,
    ModbusResponseMismatchError,
    ModbusTcpConfig,
    ModbusTcpService,
    PollGroup,
)

from .fake_bridge import FakeBridge, changed_echo, coil_response, register_response

# Het geval van 2026-12-10: het lezen van L27–L29 (0x0810, 3 registers) kreeg het antwoord van de FAST-lezing op
# 0x0040 (19 registers: 0 Hz, ventilator 0, EEV 250, ...).
FAST_ANSWER = [0, 0, 250, *([7] * 16)]


@pytest.fixture
async def bridge(socket_enabled):
    fake = FakeBridge()
    await fake.start()
    yield fake
    await fake.stop()


async def connected(bridge: FakeBridge, **extra):
    service = ModbusTcpService(ModbusTcpConfig(host="127.0.0.1", port=bridge.port, timeoutMs=200, batchDelayMs=0,
                                               **{"mismatchPauseMs": 0, **extra}))
    errors: list = []
    service.on("error", lambda err, context: errors.append((err, context)))
    await service.connect()
    return service, errors


async def test_a_read_answered_with_too_many_registers_is_rejected(bridge):
    service, _ = await connected(bridge)
    try:
        bridge.values.update({0x0810: 0, 0x0811: 0xFFFB, 0x0812: 55})
        await service._read_holding_registers_and_detect_change(0x0810, 3)

        bridge.override = lambda request: register_response(request, FAST_ANSWER) if request[7] == 3 else None
        with pytest.raises(ModbusResponseMismatchError, match="3 gevraagd, 19 ontvangen"):
            await service._read_holding_registers_and_detect_change(0x0810, 3)

        assert service.cache[0x0811] == 0xFFFB
        assert service.cache[0x0812] == 55
        assert service.get_change_log("poll")[0x0812]["changeCount"] == 0
        stats = service.get_response_stats()
        assert stats["mismatches"] == 1
        assert isinstance(stats["lastMismatch"].pop("at"), int)
        assert stats["lastMismatch"] == {"fc": 3, "start": 0x0810, "kind": "length", "expected": 3, "received": 19}
    finally:
        await service.destroy()


async def test_a_read_answered_with_too_few_registers_writes_no_silent_zeros(bridge):
    service, _ = await connected(bridge)
    try:
        bridge.override = lambda request: register_response(request, [11, 12])
        with pytest.raises(ModbusResponseMismatchError):
            await service.read_holding_registers(0x0040, 5)
        for addr in range(0x0040, 0x0045):
            assert not service.has(addr)
    finally:
        await service.destroy()


async def test_a_mismatch_during_a_poll_is_a_block_error_with_code_mismatch(bridge):
    service, errors = await connected(bridge)
    try:
        bridge.override = lambda request: register_response(request, FAST_ANSWER)
        await service._run_poll_group(PollGroup(name="medium", intervalMs=30_000,
                                                blocks=[{"start": 0x0810, "count": 3}]))
        block_error = next((e for e in errors if isinstance(e[0], ModbusBlockError)), None)
        assert block_error, "expected a ModbusBlockError"
        assert block_error[0].code == "mismatch"
        assert block_error[1] == "poll:medium:block:0x810"
    finally:
        await service.destroy()


async def test_after_a_mismatch_the_next_request_waits_for_the_pause(bridge):
    service, _ = await connected(bridge, mismatchPauseMs=120)
    try:
        bridge.override = lambda request: register_response(request, FAST_ANSWER)
        with pytest.raises(ModbusResponseMismatchError):
            await service.read_holding_registers(0x0810, 3)
        bridge.override = None
        started = time.monotonic()
        await service.read_holding_registers(0x0810, 3)
        assert (time.monotonic() - started) * 1000 >= 100
    finally:
        await service.destroy()


async def test_a_write_with_a_different_echo_is_rejected_and_the_cache_keeps_the_old_value(bridge):
    service, _ = await connected(bridge)
    try:
        bridge.values[0x0812] = 55
        await service.read_holding_registers(0x0812, 1)
        bridge.override = lambda request: changed_echo(request, value=250) if request[7] == 6 else None
        with pytest.raises(ModbusResponseMismatchError, match="verstuurd 60, echo 250"):
            await service.write_single_register(0x0812, 60)
        assert service.cache[0x0812] == 55
        assert service.get_change_log("cache").get(0x0812, {}).get("lastSource") != "expert-write"
        assert service.get_response_stats()["lastMismatch"]["kind"] == "echo"
        assert service.get_response_stats()["lastMismatch"]["receivedAddress"] == 0x0812
    finally:
        await service.destroy()


async def test_a_write_echo_for_another_address_is_rejected(bridge):
    service, _ = await connected(bridge)
    try:
        bridge.override = lambda request: changed_echo(request, address=0x0040) if request[7] == 6 else None
        with pytest.raises(ModbusResponseMismatchError, match=r"FC06 0x0812 \(echo voor 0x0040\)"):
            await service.write_single_register(0x0812, 60)
        assert service.get_response_stats()["lastMismatch"]["receivedAddress"] == 0x0040
    finally:
        await service.destroy()


async def test_a_coil_write_for_another_address_and_a_coil_read_with_too_many_bytes_are_rejected(bridge):
    service, _ = await connected(bridge)
    try:
        bridge.override = lambda request: changed_echo(request, address=0x0004) if request[7] == 5 else None
        with pytest.raises(ModbusResponseMismatchError):
            await service.write_single_coil(0x0003, True)
        bridge.override = lambda request: coil_response(request, [1, 0]) if request[7] == 1 else None
        with pytest.raises(ModbusResponseMismatchError):
            await service.read_single_coil(0x0003)
        assert service.get_response_stats()["mismatches"] == 2
    finally:
        await service.destroy()


async def test_correct_answers_pass_unchanged_and_count_no_mismatch(bridge):
    service, _ = await connected(bridge)
    try:
        bridge.values.update({0x0810: 1, 0x0811: 0xFFF1, 0x0812: 52})
        await service.read_holding_registers(0x0810, 3)
        await service.write_single_register(0x0812, 53)
        await service.write_single_coil(0x0003, True)
        assert service.cache[0x0811] == 0xFFF1
        assert service.cache[0x0812] == 53
        assert service.get_response_stats() == {"mismatches": 0, "lastMismatch": None, "unconfirmed": 0,
                                                 "lastUnconfirmed": None}
    finally:
        await service.destroy()


async def test_get_response_stats_returns_a_copy(bridge):
    service, _ = await connected(bridge)
    try:
        bridge.override = lambda request: register_response(request, FAST_ANSWER)
        with pytest.raises(ModbusResponseMismatchError):
            await service.read_holding_registers(0x0810, 3)
        stats = service.get_response_stats()
        stats["lastMismatch"]["start"] = 0
        assert service.get_response_stats()["lastMismatch"]["start"] == 0x0810
    finally:
        await service.destroy()
