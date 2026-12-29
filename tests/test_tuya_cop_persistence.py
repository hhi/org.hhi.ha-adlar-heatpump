"""Port van test/unit/tuya-cop-persistence.test.js: het Tuya-device bewaart de
totalen van de gemiddelde COP elke vijf minuten en de SCOP-uurmetingen gebundeld, en schrijft bij afsluiten weg wat nog
openstaat."""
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

HEATING = {"electricalPower": 1000, "waterFlowRate": 10, "inletTemperature": 30, "outletTemperature": 35,
           "ambientTemperature": 5, "compressorFrequency": 40, "systemMode": "heating"}
COP = 3.49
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
        device._check_cop_efficiency_triggers = lambda _result: None
        device._trigger = lambda *_args: None
        device.cop_settings = {"enableCOP": True}
        device._is_device_connected = lambda: self.connected
        self.connected = True
        self.measured: dict[str, Any] = {**HEATING}
        device._gather_device_data_sources = lambda: dict(self.measured)
        device._get_external_device_data = dict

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

    async def run(self, clock: Clock, minutes: float) -> None:
        """De COP-berekening loopt elke 30 seconden."""
        for _ in range(int(minutes * 2)):
            await self.device._calculate_and_update_cop()
            clock.now += 30_000

    def value(self, capability: str) -> Any:
        return self.device.get_capability_value(capability)


async def test_stores_the_totals_every_five_minutes_and_scop_separately(monkeypatch):
    clock = Clock(monkeypatch)
    rig = await Rig().start()
    await rig.run(clock, 11)
    assert rig.writes == ["rolling_cop_data", "rolling_cop_data"]
    restarted = (await Rig(rig.store).start()).device
    assert restarted.rolling_cop_calculator.export_data() == rig.store["rolling_cop_data"]
    assert rig.store["rolling_cop_data"]["hours"][0][3] == 600

    assert len(rig.timers) == 1
    assert rig.fire_timer() == 60_000
    await rig.device._cop_save_in_progress
    assert rig.writes[2:] == ["scop_daily_data"]
    assert len(rig.store["scop_daily_data"]["dailyData"][0][1]["measurements"]) == 1
    after_checkpoint = (await Rig(rig.store).start()).device
    assert after_checkpoint.scop_calculator.export_data() == rig.store["scop_daily_data"]


async def test_averages_count_defrosting_but_not_standstill_or_a_lost_connection(monkeypatch):
    clock = Clock(monkeypatch)
    rig = await Rig().start()
    await rig.run(clock, 20)
    assert rig.value("adlar_cop_daily") is None
    await rig.run(clock, 40)
    assert rig.value("adlar_cop_daily") == pytest.approx(COP, abs=0.01)
    assert rig.value("adlar_cop_weekly") is None
    assert rig.value("adlar_cop_trend") is None

    rig.connected = False
    rig.measured["outletTemperature"] = 32
    await rig.run(clock, 30)
    rig.connected = True
    rig.measured["compressorFrequency"] = 0
    await rig.run(clock, 120)
    assert rig.value("adlar_cop_daily") == pytest.approx(COP, abs=0.01)
    writes = len(rig.writes)
    await rig.run(clock, 30)
    assert len(rig.writes) == writes

    rig.measured.update(compressorFrequency=40, outletTemperature=28, isDefrosting=True)
    await rig.run(clock, 10)
    rig.measured.update(outletTemperature=35, isDefrosting=False)
    await rig.run(clock, 6)
    assert rig.value("adlar_cop_daily") < COP - 0.5


async def test_averages_older_than_the_period_become_unknown_during_standstill(monkeypatch):
    clock = Clock(monkeypatch)
    rig = await Rig().start()
    await rig.run(clock, 60)
    rig.measured["compressorFrequency"] = 0
    await rig.run(clock, 6)
    assert rig.value("adlar_cop_daily") is not None
    clock.now += 25 * 60 * 60 * 1000
    await rig.run(clock, 1)
    assert rig.value("adlar_cop_daily") is None


async def test_restored_averages_are_shown_after_a_restart(monkeypatch):
    clock = Clock(monkeypatch)
    rig = await Rig().start()
    await rig.run(clock, 61)
    await rig.device.on_uninit()
    restarted = await Rig(rig.store).start()
    restarted.device._update_rolling_cop_capabilities()
    assert restarted.value("adlar_cop_daily") == pytest.approx(COP, abs=0.01)


async def test_uninit_cancels_the_queued_scop_timer_and_saves_scop_before_releasing_the_calculators(monkeypatch):
    clock = Clock(monkeypatch)
    rig = await Rig().start()
    await rig.run(clock, 1)
    assert rig.writes == []
    stops = []

    class Coordinator:
        async def destroy(self) -> None:
            assert rig.store["rolling_cop_data"]["hours"][0][3] == 30
            assert len(rig.store["scop_daily_data"]["dailyData"][0][1]["measurements"]) == 1
            stops.append(1)

    rig.device.coordinator = Coordinator()
    await asyncio.gather(rig.device.on_uninit(), rig.device.on_deleted())
    assert stops == [1]
    assert rig.timers == {}
    assert sorted(rig.writes) == ["rolling_cop_data", "scop_daily_data"]
    assert rig.device.rolling_cop_calculator is None
    assert rig.device.scop_calculator is None


async def test_retries_a_failed_checkpoint_while_retaining_the_other_series(monkeypatch):
    clock = Clock(monkeypatch)
    rig = await Rig().start()

    async def failing(key: str, value: Any) -> None:
        if key == "rolling_cop_data":
            raise OSError("Temporary store error")
        await rig.write(key, value)

    rig.device.set_store_value = failing
    await rig.run(clock, 6)
    assert rig.writes == []
    rig.fire_timer()
    await rig.device._cop_save_in_progress
    assert rig.writes == ["scop_daily_data"]
    assert len(rig.timers) == 1

    rig.device.set_store_value = rig.write
    await rig.device.on_uninit()
    assert rig.timers == {}
    assert rig.writes == ["scop_daily_data", "rolling_cop_data"]
    assert rig.store["rolling_cop_data"]["hours"][0][3] == 330


async def test_writes_overlapping_totals_in_order_with_separate_snapshots(monkeypatch):
    clock = Clock(monkeypatch)
    rig = await Rig().start()
    calculator = rig.device.rolling_cop_calculator
    release = asyncio.Event()
    snapshots: list[dict] = []

    async def slow_first(key: str, value: Any) -> None:
        snapshots.append(value)
        if len(snapshots) == 1:
            await release.wait()
        await rig.write(key, value)

    def heat() -> None:
        calculator.add_sample({"thermalOutput": 4000, "electricalPower": 1000})
        clock.now += 30_000

    rig.device.set_store_value = slow_first
    heat()
    heat()
    first = rig.device._save_rolling_cop_data()
    await asyncio.sleep(0)
    heat()
    second = rig.device._save_rolling_cop_data()
    await asyncio.sleep(0)
    queued = list(snapshots)
    release.set()
    await asyncio.gather(first, second)

    assert len(queued) == 1
    assert queued[0]["hours"][0][3] == 30
    assert rig.store["rolling_cop_data"]["hours"][0][3] == 60


def test_the_save_delay_matches_the_hoofdrepo():
    assert cop_module.COP_SAVE_DELAY_MS == 60 * 1000


@pytest.mark.parametrize("method", ["direct_thermal", "carnot_estimation", "temperature_difference",
                                    "refrigerant_circuit", "valve_correlation", "power_module", "power_estimation"])
async def test_a_fixed_method_without_its_measurements_gives_no_cop_and_no_error(monkeypatch, method):
    """De oude COP blijft niet staan en de gemiddelden worden bijgewerkt."""
    clock = Clock(monkeypatch)
    rig = await Rig().start()
    errors: list[tuple] = []
    rig.device.error = lambda *args: errors.append(args)
    await rig.run(clock, 1)
    assert rig.value("adlar_cop") == pytest.approx(COP, abs=0.01)
    rig.device.cop_settings = {"enableCOP": True, "calculationMethod": method}
    rig.measured = {"compressorFrequency": 40, "systemMode": "heating"}
    clock.now += 10 * 60_000
    updates: list[int] = []
    rig.device._update_rolling_cop_capabilities = lambda: updates.append(clock.now)
    await rig.run(clock, 0.5)
    assert errors == []
    assert rig.value("adlar_cop") is None
    assert len(updates) == 1


async def test_scop_follows_the_cop_over_the_whole_hour_not_that_just_after_a_start(monkeypatch):
    clock = Clock(monkeypatch)
    rig = await Rig().start()
    normal = dict(rig.measured)
    for _ in range(8):
        rig.measured.update(normal, outletTemperature=31)
        await rig.run(clock, 1)
        rig.measured.update(normal)
        await rig.run(clock, 39)
        rig.measured.update(compressorFrequency=0)
        await rig.run(clock, 50)
    rig.device._update_scop_capabilities()
    assert rig.value("adlar_cop_daily") > 3
    assert rig.value("adlar_scop") == pytest.approx(rig.value("adlar_cop_daily"), abs=0.1)
