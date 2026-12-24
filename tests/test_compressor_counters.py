"""Compressorstarts, draaitijd en geleverde warmte (lib/shared/compressor_counters.py en compressor_tracker.py)."""
from __future__ import annotations

import json

import pytest

from custom_components.adlar_heatpump.homey.device import HomeyDevice
from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.shared.compressor_counters import WINDOW_MS, CompressorCounters
from custom_components.adlar_heatpump.lib.shared.services.compressor_tracker import (
    AVERAGE_RUN_24H,
    HEAT_TOTAL,
    HOURS_TOTAL,
    STARTS_24H,
    STARTS_TOTAL,
    STORE_KEY,
    CompressorTracker,
)

T0 = 1_760_000_000_000
SECOND = 1000
MINUTE = 60 * SECOND
HOUR = 60 * MINUTE


class Pump:
    """Meet elke tien seconden, zoals de fast-poll."""

    def __init__(self, counters: CompressorCounters | None = None, now: int = T0) -> None:
        self.counters = counters or CompressorCounters()
        self.now = now

    def run(self, compressor_on: bool, duration: int, *, defrosting: bool = False) -> Pump:
        for _ in range(duration // (10 * SECOND)):
            self.now += 10 * SECOND
            self.counters.observe(compressor_on, defrosting, self.now)
        return self

    def offline(self, duration: int) -> Pump:
        self.now += duration
        return self

    @property
    def stats(self) -> dict:
        return self.counters.get_stats(self.now)


def test_counts_starts_runtime_and_average_run():
    pump = Pump().run(False, 5 * MINUTE).run(True, 30 * MINUTE).run(False, 10 * MINUTE)
    pump.run(True, 10 * MINUTE).run(False, 10 * MINUTE)

    assert pump.stats["starts"] == pump.stats["starts24h"] == 2
    assert pump.stats["runtimeHours"] == pytest.approx(40 / 60)
    assert pump.stats["averageRunMinutes"] == pytest.approx(20)


def test_running_at_first_sight_is_no_start_and_no_complete_run():
    pump = Pump().run(True, 20 * MINUTE).run(False, 5 * MINUTE)

    assert pump.stats["starts"] == 0
    assert pump.stats["runtimeHours"] == pytest.approx(20 / 60, abs=0.01)
    assert pump.stats["averageRunMinutes"] is None


def test_current_run_is_not_in_the_average():
    pump = Pump().run(False, MINUTE).run(True, 2 * HOUR)

    assert pump.stats["starts"] == 1
    assert pump.stats["averageRunMinutes"] is None


def test_one_wrong_reading_is_no_stop():
    pump = Pump().run(False, 5 * MINUTE).run(True, 10 * MINUTE).run(False, 20 * SECOND).run(True, 10 * MINUTE)
    pump.run(False, 5 * MINUTE)

    assert pump.stats["starts"] == 1
    assert pump.stats["averageRunMinutes"] == pytest.approx(20, abs=0.5)


def test_stop_during_defrost_is_no_new_start():
    pump = Pump().run(False, 5 * MINUTE).run(True, 30 * MINUTE).run(False, 2 * MINUTE, defrosting=True)
    pump.run(True, 4 * MINUTE, defrosting=True).run(False, 50 * SECOND).run(True, 30 * MINUTE)

    assert pump.stats["starts"] == 1


def test_a_defrost_flag_that_sticks_does_not_hide_a_stop():
    pump = Pump().run(False, 5 * MINUTE).run(True, 30 * MINUTE).run(False, HOUR, defrosting=True)
    pump.run(True, 5 * MINUTE)

    assert pump.stats["starts"] == 2


def test_lost_connection_while_running_is_no_start_and_no_runtime():
    pump = Pump().run(False, 5 * MINUTE).run(True, 10 * MINUTE).offline(3 * HOUR).run(True, 10 * MINUTE)
    pump.run(False, 5 * MINUTE)

    assert pump.stats["starts"] == 1
    assert pump.stats["runtimeHours"] == pytest.approx(20 / 60, abs=0.01)
    assert pump.stats["averageRunMinutes"] is None  # de lengte van deze looptijd is onbekend


def test_started_while_offline_counts_as_start():
    pump = Pump().run(False, 5 * MINUTE).offline(HOUR).run(True, 10 * MINUTE).run(False, 5 * MINUTE)

    assert pump.stats["starts"] == 1
    assert pump.stats["averageRunMinutes"] is None


def test_stopped_and_started_again_while_offline():
    pump = Pump().run(False, 5 * MINUTE).run(True, 10 * MINUTE).run(False, 10 * SECOND).offline(HOUR)
    pump.run(True, 10 * MINUTE)

    assert pump.stats["starts"] == 2


def test_clock_set_back_does_not_reduce_runtime():
    pump = Pump().run(False, MINUTE).run(True, 10 * MINUTE)
    before = pump.stats["runtimeHours"]
    pump.offline(-HOUR).run(True, 10 * SECOND)

    assert pump.stats["runtimeHours"] == before


def test_24_hour_values_expire_but_totals_stay():
    pump = Pump().run(False, 5 * MINUTE).run(True, 30 * MINUTE).run(False, 10 * MINUTE).offline(WINDOW_MS)

    assert pump.stats["starts24h"] == 0
    assert pump.stats["averageRunMinutes"] is None
    assert pump.stats["starts"] == 1
    assert pump.stats["runtimeHours"] == pytest.approx(0.5)


def test_longer_poll_interval_is_no_gap():
    counters = CompressorCounters()
    for index in range(1, 5):
        counters.observe(True, False, T0 + index * 5 * MINUTE, 10 * MINUTE)

    assert counters.get_stats(T0 + 20 * MINUTE)["runtimeHours"] == pytest.approx(0.25)


def test_restart_keeps_everything():
    pump = Pump().run(False, 5 * MINUTE).run(True, 30 * MINUTE).run(False, 10 * MINUTE).run(True, 10 * MINUTE)
    pump.counters.add_heat(5000)
    stored = json.loads(json.dumps(pump.counters.export_data()))

    after = Pump(CompressorCounters.restore(stored, pump.now), pump.now)
    assert after.stats == pump.stats
    # Snel weer gestart: dezelfde looptijd loopt door
    after.run(True, 10 * MINUTE).run(False, 5 * MINUTE)
    assert after.stats["starts"] == 2
    assert after.stats["averageRunMinutes"] == pytest.approx(25)


@pytest.mark.parametrize("data", [
    None, [], "x", {}, {"version": 2, "starts": 4},
    {"version": 1, "starts": "4", "runtime_ms": None, "start_times": 3, "runs": [[1], None, ["a", 2]], "running": True},
    {"version": 1, "starts": float("nan"), "running": "ja", "seen_at": 5},
])
def test_damaged_store_starts_clean(data):
    counters = CompressorCounters.restore(data, T0)

    assert counters.get_stats(T0) == {"starts": 0, "starts24h": 0, "runtimeHours": 0, "averageRunMinutes": None,
                                      "heatKwh": None}
    counters.observe(True, False, T0)


def test_defrosting_lowers_the_heat():
    counters = CompressorCounters()
    counters.add_heat(3000)
    counters.add_heat(-500)

    assert counters.get_stats(T0)["heatKwh"] == 2.5


# ── CompressorTracker ──────────────────────────────────────────────────────────

@pytest.fixture
def clock(monkeypatch):
    now = {"ms": T0}
    monkeypatch.setattr(node_compat, "now_ms", lambda: now["ms"])
    return now


def make_device(store: dict) -> HomeyDevice:
    return HomeyDevice(name="Test", settings={}, store=store, save_store=lambda _store: None,
                       get_timezone=lambda: "Europe/Amsterdam", initial_capabilities=[])


async def test_tracker_adds_capabilities_and_saves(clock):
    store: dict = {}
    device = make_device(store)
    tracker = CompressorTracker(device)
    await tracker.start()
    assert device.get_capability_value(STARTS_TOTAL) == 0
    assert device.get_capability_value(HEAT_TOTAL) is None

    for compressor_on in [False] * 7 + [True] * 361 + [False] * 7:
        clock["ms"] += 10 * SECOND
        tracker.observe(compressor_on, False)
    tracker.add_heat(8040)
    assert store[STORE_KEY]["starts"] == 1  # een start staat meteen in de store
    await tracker.stop()

    assert device.get_capability_value(STARTS_24H) == 1
    assert device.get_capability_value(HOURS_TOTAL) == 1.0
    assert device.get_capability_value(AVERAGE_RUN_24H) == 60

    again = make_device(store)
    restarted = CompressorTracker(again)
    await restarted.start()
    assert again.get_capability_value(STARTS_TOTAL) == 1
    assert again.get_capability_value(HEAT_TOTAL) == 8.0
    await restarted.stop()


async def test_tracker_ignores_readings_when_not_started(clock):
    store = {STORE_KEY: {"version": 1, "starts": 7}}
    tracker = CompressorTracker(make_device(store))
    tracker.observe(True, False)
    tracker.add_heat(100)
    await tracker.stop()

    assert store[STORE_KEY] == {"version": 1, "starts": 7}  # niet overschreven met een lege stand
