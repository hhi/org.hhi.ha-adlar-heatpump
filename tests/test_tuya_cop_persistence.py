"""Port van test/unit/tuya-cop-persistence.test.js (hoofdrepo 3.16.3/3.16.4): het Tuya-device bewaart elk rolling-COP-punt
direct en de SCOP-uurmetingen gebundeld, en schrijft bij afsluiten weg wat nog openstaat."""
from __future__ import annotations

import asyncio
import copy
from datetime import UTC, datetime
from typing import Any

import pytest

from custom_components.adlar_heatpump.drivers.intelligent_heat_pump import cop as cop_module
from custom_components.adlar_heatpump.drivers.intelligent_heat_pump.device import DRIVER_CAPABILITIES, AdlarTuyaDevice
from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.tuya.services.scop_calculator import SCOPCalculator

SAMPLE = {"cop": 3.2, "method": "direct_thermal", "confidence": "high"}
MEASURED = {"ambientTemperature": 5, "compressorFrequency": 40}
START = int(datetime(2026, 12, 16, 11, tzinfo=UTC).timestamp() * 1000)


class Clock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = START
        monkeypatch.setattr(node_compat, "now_ms", lambda: self.now)


class Rig:
    """Het device met vastgelegde timers en schrijfacties, zoals makeDevice in de hoofdrepotest."""

    def __init__(self, store: dict | None = None) -> None:
        self.store: dict[str, Any] = store if store is not None else {}
        self.writes: list[str] = []
        self.timers: dict[object, tuple[float, Any]] = {}
        self.device = AdlarTuyaDevice(name="Warmtepomp", settings={}, store={}, save_store=lambda _s: None,
                                      get_timezone=lambda: "UTC", initial_capabilities=DRIVER_CAPABILITIES)
        device = self.device
        device.get_store_value = lambda key: copy.deepcopy(self.store.get(key))
        device.set_store_value = self.write
        device.homey.set_timeout = self.set_timeout
        device.homey.clear_timeout = lambda handle: self.timers.pop(handle, None)
        device._update_rolling_cop_capabilities = lambda: None

    async def write(self, key: str, value: Any) -> None:
        self.writes.append(key)
        self.store[key] = copy.deepcopy(value)

    def set_timeout(self, callback: Any, ms: float) -> object:
        handle = object()
        self.timers[handle] = (ms, callback)
        return handle

    async def start(self) -> Rig:
        self.device.scop_calculator = SCOPCalculator(self.device.homey)
        self.device._restore_scop_data()
        await self.device._initialize_rolling_cop()
        return self

    def fire_timer(self) -> float:
        handle, (ms, callback) = next(iter(self.timers.items()))
        del self.timers[handle]
        callback()
        return ms


async def measure(device: AdlarTuyaDevice) -> None:
    await device._add_cop_measurement_to_rolling(SAMPLE, MEASURED)
    device._add_cop_measurement_to_scop(SAMPLE, MEASURED)


async def test_restores_the_last_rolling_point_without_shutdown_and_checkpoints_scop_separately(monkeypatch):
    clock = Clock(monkeypatch)
    rig = await Rig().start()
    await measure(rig.device)
    clock.now += 30_000
    await measure(rig.device)

    assert rig.writes == ["rolling_cop_data", "rolling_cop_data"]
    restarted = (await Rig(rig.store).start()).device
    assert restarted.rolling_cop_calculator.export_data() == rig.store["rolling_cop_data"]
    assert [p["timestamp"] for p in rig.store["rolling_cop_data"]["dataPoints"]] == [clock.now, clock.now - 30_000]

    assert len(rig.timers) == 1
    assert rig.fire_timer() == 60_000
    await rig.device._cop_save_in_progress

    assert rig.writes == ["rolling_cop_data", "rolling_cop_data", "scop_daily_data"]
    assert len(rig.store["scop_daily_data"]["dailyData"][0][1]["measurements"]) == 1
    after_checkpoint = (await Rig(rig.store).start()).device
    assert after_checkpoint.scop_calculator.export_data() == rig.store["scop_daily_data"]


async def test_uninit_cancels_the_queued_scop_timer_and_saves_scop_before_releasing_the_calculators(monkeypatch):
    Clock(monkeypatch)
    rig = await Rig().start()
    await measure(rig.device)
    stops = []

    class Coordinator:
        async def destroy(self) -> None:
            assert len(rig.store["rolling_cop_data"]["dataPoints"]) == 1
            assert len(rig.store["scop_daily_data"]["dailyData"][0][1]["measurements"]) == 1
            stops.append(1)

    rig.device.coordinator = Coordinator()
    await asyncio.gather(rig.device.on_uninit(), rig.device.on_deleted())
    assert stops == [1]
    assert rig.timers == {}
    assert rig.writes == ["rolling_cop_data", "scop_daily_data"]
    assert rig.device.rolling_cop_calculator is None
    assert rig.device.scop_calculator is None


async def test_retries_a_failed_checkpoint_while_retaining_the_other_series(monkeypatch):
    Clock(monkeypatch)
    rig = await Rig().start()

    async def failing(key: str, value: Any) -> None:
        if key == "rolling_cop_data":
            raise OSError("Temporary store error")
        await rig.write(key, value)

    rig.device.set_store_value = failing
    await measure(rig.device)
    assert rig.writes == []
    rig.fire_timer()
    await rig.device._cop_save_in_progress
    assert rig.writes == ["scop_daily_data"]
    assert len(rig.timers) == 1

    rig.device.set_store_value = rig.write
    await rig.device.on_uninit()
    assert rig.timers == {}
    assert rig.writes == ["scop_daily_data", "rolling_cop_data"]
    assert len(rig.store["rolling_cop_data"]["dataPoints"]) == 1


async def test_writes_overlapping_rolling_measurements_in_order_with_separate_snapshots(monkeypatch):
    clock = Clock(monkeypatch)
    first_time = clock.now
    rig = await Rig().start()
    release = asyncio.Event()
    snapshots: list[dict] = []

    async def slow_first(key: str, value: Any) -> None:
        snapshots.append(value)
        if len(snapshots) == 1:
            await release.wait()
        await rig.write(key, value)

    rig.device.set_store_value = slow_first
    first = asyncio.ensure_future(rig.device._add_cop_measurement_to_rolling(SAMPLE, MEASURED))
    await asyncio.sleep(0)
    clock.now += 1
    second = asyncio.ensure_future(rig.device._add_cop_measurement_to_rolling(SAMPLE, MEASURED))
    await asyncio.sleep(0)
    queued = list(snapshots)
    release.set()
    await asyncio.gather(first, second)

    assert len(queued) == 1
    assert [p["timestamp"] for p in queued[0]["dataPoints"]] == [first_time]
    assert [p["timestamp"] for p in rig.store["rolling_cop_data"]["dataPoints"]] == [clock.now, first_time]


async def test_waits_for_the_rolling_write_before_publishing_a_valid_cop(monkeypatch):
    clock = Clock(monkeypatch)
    rig = await Rig().start()
    device = rig.device
    device.cop_settings = {"enableCOP": True}
    device._gather_device_data_sources = lambda: {**MEASURED, "electricalPower": 1_000, "waterFlowRate": 10,
                                                  "inletTemperature": 30, "outletTemperature": 35}
    device._get_external_device_data = lambda: {}
    device._check_cop_efficiency_triggers = lambda _result: None
    published: list[float] = []
    set_value = device.set_capability_value

    def capture(capability: str, value: Any) -> None:
        if capability == "adlar_cop":
            published.append(value)
        set_value(capability, value)

    device.set_capability_value = capture
    release, started = asyncio.Event(), asyncio.Event()

    async def slow(key: str, value: Any) -> None:
        started.set()
        await release.wait()
        await rig.write(key, value)

    device.set_store_value = slow
    measurement = asyncio.ensure_future(device._calculate_and_update_cop())
    try:
        await asyncio.wait({asyncio.ensure_future(started.wait()), measurement},
                           return_when=asyncio.FIRST_COMPLETED)
        assert published == []
        assert "rolling_cop_data" not in rig.store
    finally:
        release.set()
        await measurement
    [stored] = rig.store["rolling_cop_data"]["dataPoints"]
    assert published == [round(stored["cop"] * 100) / 100]
    assert stored["timestamp"] == clock.now


def test_the_save_delay_matches_the_hoofdrepo():
    assert cop_module.COP_SAVE_DELAY_MS == 60 * 1000
