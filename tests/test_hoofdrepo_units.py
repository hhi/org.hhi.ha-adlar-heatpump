"""Ports van unit-tests van de hoofdrepo (test/unit/*.test.js) voor de delen van fase 1.

Per test staat de bron erbij. Tests die diensten van latere fasen gebruiken (adaptieve regeling, dashboard)
volgen met die fasen.
"""
from __future__ import annotations

import pytest

from custom_components.adlar_heatpump.lib.modbus.protocol import adlar_modbus_registers as R
from custom_components.adlar_heatpump.lib.modbus.protocol.adlar2_modbus_service import (
    Adlar2ModbusConfig,
    Adlar2ModbusService,
)
from custom_components.adlar_heatpump.lib.modbus.protocol.modbus_tcp_service import ModbusTcpConfig
from custom_components.adlar_heatpump.lib.modbus.services.service_coordinator import ServiceCoordinator
from custom_components.adlar_heatpump.lib.shared.adaptive.setpoint_range import (
    SETPOINT_RANGE_MIN_GAP,
    is_setpoint_range_valid,
    plausible_heating_limits,
    resolve_effective_range,
    resolve_max_setpoint,
)
from custom_components.adlar_heatpump.lib.shared.defrost_24h_counter import Defrost24hCounter


def make_service(scale: str | None = None) -> Adlar2ModbusService:
    return Adlar2ModbusService(Adlar2ModbusConfig(transport=ModbusTcpConfig(host="127.0.0.1"),
                                                  temperatureRegisterScale=scale))


# ── test/unit/modbus-temperature-scale.test.js ────────────────────────────────

def test_temperature_scale_from_setpoint():
    assert R.temperature_scale_from_setpoint(45) == "x1"
    assert R.temperature_scale_from_setpoint(450) == "x10"
    assert R.temperature_scale_from_setpoint(0) is None
    assert R.temperature_scale_from_setpoint(95) is None


def test_resolve_temperature_scale_r32_decides_x1():
    assert R.resolve_temperature_scale(2, 45, "x1") == {
        "scale": "x1", "source": "refrigerant", "conflict": False, "setpointScale": "x1"}
    assert R.resolve_temperature_scale(2, 450, "x1") == {
        "scale": "x1", "source": "refrigerant", "conflict": True, "setpointScale": "x10"}
    assert R.resolve_temperature_scale(2, None, "x10") == {
        "scale": "x1", "source": "refrigerant", "conflict": False, "setpointScale": None}


def test_resolve_temperature_scale_other_refrigerant_follows_setpoint():
    assert R.resolve_temperature_scale(3, 450, "x1")["scale"] == "x10"
    assert R.resolve_temperature_scale(3, 45, "x10")["scale"] == "x1"
    assert R.resolve_temperature_scale(1, 0, "x1") == {
        "scale": "x1", "source": "unchanged", "conflict": False, "setpointScale": None}


def scale_service(setpoint_raw: int | None, read_fails: bool = False):
    service = make_service()
    writes: list[tuple[int, int]] = []

    async def write(addr, value):
        writes.append((addr, value))

    async def read(*args, **kwargs):
        if read_fails:
            raise TimeoutError("timeout")

    service.tcp.write_single_register = write
    service.tcp.read_holding_registers = read
    if setpoint_raw is not None:
        service.tcp.cache[0x0301] = setpoint_raw
    errors: list[tuple[str, str]] = []
    service.on("error", lambda err, ctx: errors.append((ctx, str(err))))
    return service, writes, errors


async def test_r32_whole_degrees_allows_writes():
    service, writes, errors = scale_service(45)
    await service._detect_temperature_scale(2)
    assert service.active_temperature_scale == "x1"
    assert service.temperature_scale_blocked is None
    await service.set_temperature("heating", 40)
    assert writes == [(0x0301, 40)]
    assert errors == []


async def test_r32_tenths_blocks_temperature_writes():
    service, writes, errors = scale_service(450)
    await service._detect_temperature_scale(2)
    assert service.active_temperature_scale == "x1"
    assert "P119=2" in service.temperature_scale_blocked
    with pytest.raises(PermissionError, match="geblokkeerd"):
        await service.set_temperature("heating", 40)
    with pytest.raises(PermissionError, match="geblokkeerd"):
        await service.set_diy_heating_curve(-0.5, 55)
    with pytest.raises(PermissionError, match="geblokkeerd"):
        await service.write_register(0x0301, 40)
    await service.write_register(0x0304, 1)  # geen temperatuurregister: mag
    assert writes == [(0x0304, 1)]
    assert len(errors) == 1
    assert errors[0][0] == "validate:temperature-scale"


async def test_block_lifts_when_sources_agree():
    service, writes, _ = scale_service(450)
    await service._detect_temperature_scale(2)
    service.tcp.cache[0x0301] = 45
    await service._detect_temperature_scale(2)
    assert service.temperature_scale_blocked is None
    await service.set_temperature("heating", 40)
    assert writes == [(0x0301, 40)]


async def test_r32_unreadable_setpoint_x1_with_message():
    service, _, errors = scale_service(None, read_fails=True)
    await service._detect_temperature_scale(2)
    assert service.active_temperature_scale == "x1"
    assert service.temperature_scale_blocked is None
    assert [ctx for ctx, _ in errors] == ["validate:temperature-scale"]


async def test_r290_follows_setpoint_tenths():
    service, writes, _ = scale_service(450)
    await service._detect_temperature_scale(3)
    assert service.active_temperature_scale == "x10"
    assert service.temperature_scale_blocked is None
    await service.set_temperature("heating", 40)
    assert writes == [(0x0301, 400)]


# ── test/unit/modbus-status-bits.test.js ──────────────────────────────────────

def status_for(service: Adlar2ModbusService, status1: int, compressor_freq: int):
    service.tcp.cache[0x0000] = status1
    service.tcp.cache[0x0040] = compressor_freq
    return service.get_snapshot().status


async def test_running_follows_machine_run():
    status = status_for(make_service(), R.STATUS_1_BITS["MACHINE_RUN"], 0)
    assert status.running is True
    assert status.compressorOn is False


async def test_running_falls_back_to_compressor():
    status = status_for(make_service(), R.STATUS_1_BITS["CONST_TEMP_SHUTDOWN"], 45)
    assert status.running is True
    assert status.compressorOn is True


async def test_running_false_without_machine_run_and_compressor():
    status = status_for(make_service(), R.STATUS_1_BITS["CONST_TEMP_SHUTDOWN"], 0)
    assert status.running is False
    assert status.compressorOn is False


async def test_defrosting_follows_system_defrost_only():
    assert status_for(make_service(), 0, 45).defrosting is False
    assert status_for(make_service(), R.STATUS_1_BITS["SYSTEM_DEFROST"], 45).defrosting is True


# ── test/unit/setpoint-range.test.js (de delen zonder adaptieve regeling) ─────

def test_is_setpoint_range_valid():
    assert SETPOINT_RANGE_MIN_GAP == 2
    assert is_setpoint_range_valid(25, 27) is True
    assert is_setpoint_range_valid(25, 26) is False
    assert is_setpoint_range_valid(30, 25) is False


def test_resolve_max_setpoint():
    assert resolve_max_setpoint(32, 60) == 32
    assert resolve_max_setpoint(65, 60) == 60
    assert resolve_max_setpoint(None, 60) == 60


def test_plausible_heating_limits():
    assert plausible_heating_limits(15, 50) == {"min": 15, "max": 50}
    assert plausible_heating_limits(None, 50) is None
    assert plausible_heating_limits(0, 0) is None
    assert plausible_heating_limits(1.5, 5) is None
    assert plausible_heating_limits(150, 500) is None
    assert plausible_heating_limits(50, 15) is None


def test_resolve_effective_range():
    register = {"min": 20, "max": 60}
    assert resolve_effective_range(register, {"min": 15, "max": 50}, {"min": 18, "max": 60}) == {
        "min": 20, "max": 50, "minSource": "register", "maxSource": "heat_pump"}
    assert resolve_effective_range(register, {"min": 15, "max": 50}, {"min": 25, "max": 32}) == {
        "min": 25, "max": 32, "minSource": "setting", "maxSource": "setting"}
    assert resolve_effective_range(register, None, {"min": 18, "max": 60}) == {
        "min": 20, "max": 60, "minSource": "register", "maxSource": "setting"}


@pytest.mark.parametrize(("scale", "lower", "upper"), [("x1", 15, 50), ("x10", 150, 500)])
async def test_snapshot_heating_limits_both_scales(scale, lower, upper):
    service = make_service(scale)
    assert service.get_snapshot().control.heatingLimits is None
    service.tcp.cache[0x00FA] = upper
    service.tcp.cache[0x00FB] = lower
    assert service.get_snapshot().control.heatingLimits == {"min": 15, "max": 50}


# ── test/unit/defrost-24h-counter.test.js ─────────────────────────────────────

HOUR = 3600 * 1000
T0 = 1794139200000  # 2026-11-08 12:00 UTC


def test_defrost_counter_past_24_hours():
    counter = Defrost24hCounter()
    counter.record(300, T0 - 2 * HOUR)
    counter.record(150, T0 - HOUR)
    assert counter.get_stats(T0) == {"count": 2, "minutes": 7.5}


def test_defrost_events_older_than_24_hours_drop_out():
    counter = Defrost24hCounter()
    counter.record(300, T0 - 25 * HOUR)
    counter.record(120, T0 - HOUR)
    assert counter.get_stats(T0) == {"count": 1, "minutes": 2}
    assert counter.get_stats(T0 + 24 * HOUR) == {"count": 0, "minutes": 0}


def test_defrost_restore_keeps_valid_recent_events():
    raw = [
        {"timestamp": T0 - HOUR, "durationSec": 240},
        {"timestamp": T0 - 30 * HOUR, "durationSec": 240},
        {"timestamp": "x", "durationSec": 60},
        {"timestamp": T0, "durationSec": -5},
        None,
    ]
    counter = Defrost24hCounter.restore(raw, T0)
    assert counter.get_events() == [{"timestamp": T0 - HOUR, "durationSec": 240}]
    assert Defrost24hCounter.restore(None, T0).get_stats(T0) == {"count": 0, "minutes": 0}


def test_defrost_invalid_duration_not_recorded():
    counter = Defrost24hCounter()
    counter.record(float("nan"), T0)
    counter.record(-1, T0)
    assert counter.get_stats(T0)["count"] == 0


async def test_completed_defrost_updates_capabilities_and_store():
    capabilities = {"adlar_defrost_count_24h": None, "adlar_defrost_minutes_24h": None}
    store: dict = {}

    class Homey:
        def spawn(self, awaitable):
            import asyncio
            return asyncio.ensure_future(awaitable)

    class Device:
        homey = Homey()

        def has_capability(self, key):
            return key in capabilities

        def set_capability_value(self, key, value):
            capabilities[key] = value

        async def set_store_value(self, key, value):
            store[key] = value

    coordinator = ServiceCoordinator.__new__(ServiceCoordinator)
    coordinator.logger = lambda *args: None
    coordinator.defrost24h = Defrost24hCounter()
    coordinator.device = Device()
    coordinator._record_defrost24h(360)
    import asyncio
    await asyncio.sleep(0)
    assert capabilities["adlar_defrost_count_24h"] == 1
    assert capabilities["adlar_defrost_minutes_24h"] == 6
    assert len(store["defrost_24h_history"]) == 1


# ── test/unit/modbus-parameter-banks.test.js (de delen zonder referentiedata en dashboard) ──

async def test_l28_decodes_and_encodes_once():
    service = make_service()
    try:
        service.tcp.cache[0x810] = 0
        service.tcp.cache[0x811] = 0xFFFB  # -5 (zoals L28 in de referentiedata)
        service.tcp.cache[0x812] = 55
        diy = service.get_snapshot().diy
        assert diy.slopeK == -0.5
        assert diy.calcSetpoint(0) == 47.5
        writes: list[tuple[int, int]] = []

        async def write(address, raw):
            writes.append((address, raw))

        service.tcp.write_single_register = write
        await service.set_diy_heating_curve(-0.5, 55)
        assert writes == [(0x810, 0), (0x811, -5), (0x812, 55)]
        with pytest.raises(ValueError):
            await service.set_diy_heating_curve(-5.1, 55)
        with pytest.raises(ValueError):
            await service.set_diy_heating_curve(-0.5, 81)
        assert len(writes) == 3
        assert [R.L_PARAMETERS["L28_heatingCurveCoeffK"]["min"], R.L_PARAMETERS["L28_heatingCurveCoeffK"]["max"]] == [-50, 0]
        assert "multiply" not in R.L_PARAMETERS["L28_heatingCurveCoeffK"]
    finally:
        await service.destroy()


def test_parameter_banks_never_polled():
    for group in (R.POLL_GROUP_FAST, R.POLL_GROUP_MEDIUM, R.POLL_GROUP_SLOW, R.POLL_GROUP_ONCE):
        for block in group["reads"]:
            for address in range(block["start"], block["start"] + block["count"]):
                assert not (0x370 <= address <= 0x7FF) and not (0x840 <= address <= 0x8CF), (
                    f"{group['name']}: {address:x}")
