"""Port van test/unit/measured-energy-tracking.test.js (hoofdrepo, Modbus-driver).

Zelfde harnas: een device-stub met store, capabilities, timers en een drempelkaart, een optimizer-stub voor de
prijzen en een vaste klok (node_compat.now_ms).
"""
from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime

import pytest

from custom_components.adlar_heatpump.homey.device import Flow, HomeyFlow
from custom_components.adlar_heatpump.lib.modbus.services.energy_tracking_service import EnergyTrackingService
from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.shared.energy_flow_thresholds import register_energy_flow_thresholds
from custom_components.adlar_heatpump.lib.shared.node_compat import EventEmitter
from custom_components.adlar_heatpump.lib.shared.power_threshold_monitor import register_power_threshold_trigger

START = int(datetime(2026, 11, 19, 12, tzinfo=UTC).timestamp() * 1000)


class Clock:
    def __init__(self, now: int) -> None:
        self.now = now


@pytest.fixture
def clock(monkeypatch):
    c = Clock(START)
    monkeypatch.setattr(node_compat, "now_ms", lambda: c.now)
    return c


class Harness:
    def __init__(self, clock: Clock, initial_store: dict | None = None) -> None:
        self.clock = clock
        self.store = {"cumulative_energy_kwh": 1000, "external_cumulative_energy_kwh": 500, **(initial_store or {})}
        self.values: dict = {"adlar_external_power": None, "measure_power": None, "measure_power.internal": None}
        self.intervals: set[int] = set()
        self.timeouts: set[int] = set()
        self._timer = 0
        self._internal: dict | None = None
        self._price: float | None = None
        self.price_triggers_enabled = False
        self._accumulated_cost = 0.0
        self.cost_calls = 0
        self.threshold_events: list[dict] = []
        self._threshold_args: list[dict] = []
        self._run_listener = None
        self.argument_reads = 0

        harness = self
        self.threshold_card = EventEmitter()

        async def get_argument_values(_device):
            harness.argument_reads += 1
            return harness._threshold_args

        def register_run_listener(listener):
            harness._run_listener = listener

        async def trigger(_device, tokens, state):
            accepted = [await harness._run_listener(args, state) for args in harness._threshold_args]
            harness.threshold_events.append({"power": tokens["current_power"], "threshold": tokens["threshold_power"],
                                             "accepted": accepted})

        self.threshold_card.get_argument_values = get_argument_values
        self.threshold_card.register_run_listener = register_run_listener
        self.threshold_card.trigger = trigger

        class Optimizer:
            def get_current_price(self, _now):
                return None if harness._price is None else {"price": harness._price}

            def get_effective_price(self):
                return harness._price if harness._price is not None else 0

            def accumulate_cost(self, energy):
                harness.cost_calls += 1
                harness._accumulated_cost += energy * harness._price

            def get_accumulated_daily_cost(self):
                return harness._accumulated_cost

            def accumulate_hourly_cost(self, total):
                return (total - 1000) * harness._price

            def get_price_data(self):
                return [{"timestamp": harness.clock.now, "price": harness._price}]

            def get_state(self):
                return {"accumulatedDailyCost": harness._accumulated_cost}

            def reset_daily_cost(self):
                harness._accumulated_cost = 0

        class Clockwork:
            def get_timezone(self):
                return "Europe/Amsterdam"

        class TestFlow(HomeyFlow):
            def get_device_trigger_card(self, card_id):
                if card_id == "power_threshold_exceeded":
                    return harness.threshold_card
                return super().get_device_trigger_card(card_id)

        class Homey:
            clock = Clockwork()
            flow = TestFlow()

            def set_interval(self, fn, ms):
                harness._timer += 1
                harness.intervals.add(harness._timer)
                return harness._timer

            def clear_interval(self, handle):
                harness.intervals.discard(handle)

            def set_timeout(self, fn, ms):
                harness._timer += 1
                harness.timeouts.add(harness._timer)
                return harness._timer

            def clear_timeout(self, handle):
                harness.timeouts.discard(handle)

        class Device:
            homey = Homey()

            def get_setting(self, key):
                if key == "price_optimizer_enabled":
                    return harness.price_triggers_enabled
                return False if key == "enable_intelligent_energy_tracking" else None

            def get_settings(self):
                return {}

            def has_capability(self, _cap):
                return True

            def get_capability_value(self, cap):
                return harness.values.get(cap)

            def set_capability_value(self, cap, value):
                harness.values[cap] = value

            def get_store_value(self, key):
                return harness.store.get(key)

            async def set_store_value(self, key, value):
                harness.store[key] = value

            async def trigger_flow_card(self, *args):
                pass

        self.device = Device()
        register_power_threshold_trigger(self.device.homey.flow)
        register_energy_flow_thresholds(self.device.homey.flow)
        self.service = EnergyTrackingService(device=self.device, energy_price_optimizer=Optimizer(),
                                             read_internal_power=lambda: harness._internal)

    def internal(self, value: float | None, timestamp: int | None = None) -> None:
        self._internal = None if value is None else {
            "value": value, "timestamp": self.clock.now if timestamp is None else timestamp}

    def price(self, value: float) -> None:
        self._price = value

    def set_thresholds(self, *thresholds) -> None:
        self._threshold_args = [{"threshold": t} for t in thresholds]
        self.threshold_card.emit("update")


def close(a: float, b: float) -> bool:
    return abs(a - b) < 1e-9


async def test_each_flow_threshold_has_its_own_crossing_rearm_and_cooldown(clock):
    h = Harness(clock)
    try:
        h.set_thresholds(1000, 3500, "3500")
        await h.service.initialize()
        await h.service.set_connection_state(True)

        async def record_power(power, elapsed=1000):
            clock.now += elapsed
            h.internal(power)
            await h.service.update_intelligent_power_measurement()

        await record_power(900)
        await record_power(1500)
        await record_power(3600)
        assert h.threshold_events == [
            {"power": 1500, "threshold": 1000, "accepted": [True, False, False]},
            {"power": 3600, "threshold": 3500, "accepted": [False, True, True]},
        ]
        assert h.argument_reads == 1

        await record_power(3400, 300000)
        await record_power(3600)
        assert len(h.threshold_events) == 2
        await record_power(3200)
        await record_power(3600)
        assert len(h.threshold_events) == 3
        await record_power(3200)
        await record_power(3600)
        assert len(h.threshold_events) == 3

        h.set_thresholds(1000, 4000)
        await record_power(3750)
        assert len(h.threshold_events) == 3
        await record_power(4100)
        assert h.threshold_events[3] == {"power": 4100, "threshold": 4000, "accepted": [False, True]}

        h.set_thresholds()
        await record_power(4500)
        assert len(h.threshold_events) == 4
        assert h.argument_reads == 3
    finally:
        h.service.destroy()


async def test_always_on_despite_old_false_setting_totals_survive_and_inactive_periods_are_not_backfilled(clock):
    h = Harness(clock, {"last_energy_update": clock.now - 86400000, "daily_consumption_kwh": 20})
    try:
        h.internal(1000)
        await h.service.initialize()
        await h.service.initialize()
        assert len(h.intervals) == 1
        assert len(h.timeouts) == 1
        assert h.store["cumulative_energy_kwh"] == 1000
        assert h.store["external_cumulative_energy_kwh"] == 500
        assert h.store["daily_consumption_kwh"] == 0
        await h.service.set_connection_state(True)
        assert h.store["cumulative_energy_kwh"] == 1000
        clock.now += 10000
        h.internal(1000)
        await h.service.update_intelligent_power_measurement()
        assert close(h.store["cumulative_energy_kwh"], 1000 + 1 / 360)
    finally:
        h.service.destroy()
    assert len(h.intervals) == 0
    assert len(h.timeouts) == 0


async def test_absent_readings_never_create_standby_consumption_and_return_of_data_starts_a_new_interval(clock):
    h = Harness(clock)
    try:
        await h.service.initialize()
        await h.service.set_connection_state(True)
        clock.now += 600000
        await h.service.update_intelligent_power_measurement()
        assert h.service.get_current_power_measurement() is None
        assert h.store["cumulative_energy_kwh"] == 1000
        h.internal(1000)
        await h.service.update_intelligent_power_measurement()
        assert h.store["cumulative_energy_kwh"] == 1000
        clock.now += 10000
        h.internal(1000)
        await asyncio.gather(*(h.service.update_intelligent_power_measurement() for _ in range(4)))
        assert close(h.store["cumulative_energy_kwh"], 1000 + 1 / 360)
        h.internal(None)
        clock.now += 10000
        await h.service.update_intelligent_power_measurement()
        before = h.store["cumulative_energy_kwh"]
        clock.now += 600000
        h.internal(1000)
        await h.service.update_intelligent_power_measurement()
        assert h.store["cumulative_energy_kwh"] == before
    finally:
        h.service.destroy()


async def test_external_measurement_works_offline_and_zero_stays_valid_without_adding_internal_power(clock):
    h = Harness(clock)
    try:
        await h.service.initialize()
        h.internal(800)
        await h.service.receive_external_power_data(1420)
        assert h.service.get_current_power_measurement()["source"] == "external"
        assert h.service.get_current_power_measurement()["value"] == 1420
        assert h.values["measure_power"] == 1420
        clock.now += 10000
        await h.service.update_intelligent_power_measurement()
        assert close(h.store["cumulative_energy_kwh"], 1000 + 1.42 / 360)
        assert close(h.store["external_cumulative_energy_kwh"], 500 + 1.42 / 360)
        await h.service.receive_external_power_data(0)
        total = h.store["cumulative_energy_kwh"]
        clock.now += 60000
        await h.service.update_intelligent_power_measurement()
        assert h.service.get_current_power_measurement()["value"] == 0
        assert h.store["cumulative_energy_kwh"] == total
        clock.now += 3600001
        await h.service.update_intelligent_power_measurement()
        assert h.service.get_current_power_measurement() is None
        assert h.values["adlar_external_power"] is None
        assert h.store["cumulative_energy_kwh"] == total
        with pytest.raises(ValueError, match="non-negative"):
            await h.service.receive_external_power_data(-1)
        with pytest.raises(ValueError, match="finite"):
            await h.service.receive_external_power_data(math.nan)
    finally:
        h.service.destroy()


async def test_stale_internal_readings_are_unknown_and_long_gaps_are_not_charged_at_a_later_power_value(clock):
    h = Harness(clock)
    try:
        h.internal(1000, clock.now - 60001)
        await h.service.initialize()
        await h.service.set_connection_state(True)
        assert h.service.get_current_power_measurement() is None
        h.internal(1000)
        await h.service.update_intelligent_power_measurement()
        clock.now += 3600000
        h.internal(2000)
        await h.service.update_intelligent_power_measurement()
        assert h.store["cumulative_energy_kwh"] == 1000
        clock.now += 10000
        h.internal(0)
        await h.service.update_intelligent_power_measurement()
        total = h.store["cumulative_energy_kwh"]
        assert close(total, 1000 + 2 / 360)
        assert h.service.get_current_power_measurement()["value"] == 0
        clock.now += 10000
        h.internal(0)
        await h.service.update_intelligent_power_measurement()
        assert h.store["cumulative_energy_kwh"] == total
    finally:
        h.service.destroy()


async def test_expired_external_reading_switches_to_a_fresh_internal_reading_without_reusing_external_watts(clock):
    h = Harness(clock)
    try:
        h.internal(800)
        await h.service.initialize()
        await h.service.set_connection_state(True)
        await h.service.receive_external_power_data(1420)
        clock.now += 3600001
        h.internal(800)
        await h.service.update_intelligent_power_measurement()
        assert h.service.get_current_power_measurement()["source"] == "internal"
        assert h.values["measure_power"] == 800
        assert h.values["adlar_external_power"] is None
        assert h.store["cumulative_energy_kwh"] == 1000
        clock.now += 10000
        h.internal(800)
        await h.service.update_intelligent_power_measurement()
        assert close(h.store["cumulative_energy_kwh"], 1000 + 0.8 / 360)
    finally:
        h.service.destroy()


async def test_missing_prices_do_not_become_free_energy_and_zero_and_negative_prices_are_valid(clock):
    h = Harness(clock)
    try:
        h.internal(1000)
        await h.service.initialize()
        await h.service.set_connection_state(True)
        clock.now += 10000
        h.internal(1000)
        await h.service.update_intelligent_power_measurement()
        assert h.cost_calls == 0
        h.price(0)
        clock.now += 10000
        h.internal(1000)
        await h.service.update_intelligent_power_measurement()
        assert h.cost_calls == 1
        h.price(-0.1)
        clock.now += 10000
        h.internal(1000)
        await h.service.update_intelligent_power_measurement()
        assert h.cost_calls == 2
        assert h.values["adlar_energy_cost_daily"] < 0
    finally:
        h.service.destroy()


async def test_energy_flows_cross_their_own_thresholds_and_reset_at_local_midnight(clock):
    h = Harness(clock, {"cumulative_energy_kwh": 249.5, "triggered_energy_milestones": [100, 200]})
    h.price_triggers_enabled = True
    h.price(2.5)
    calls = {}
    registry = h.device.homey.flow.registry
    for card, argument, thresholds in [
        ("daily_consumption_threshold", "threshold", (1, 2)),
        ("daily_cost_threshold", "threshold", (2.5, 3)),
        ("total_consumption_milestone", "milestone", (250, 253)),
    ]:
        for threshold in thresholds:
            calls[card, threshold] = []
            registry.add(card, Flow({argument: threshold}, calls[card, threshold].append))

    async def measure(kwh: float) -> None:
        clock.now += 60_000
        # Eén minuut gemeten vermogen. De stub houdt het verbruik zonder afronding bij.
        await h.service._update_cumulative_energy(
            {"value": kwh * 60_000, "timestamp": clock.now - 60_000, "source": "internal"}, clock.now)

    await h.service.initialize()
    await measure(1)
    assert calls["daily_consumption_threshold", 1][0]["threshold_value"] == 1
    assert calls["daily_consumption_threshold", 2] == []
    assert calls["daily_cost_threshold", 2.5] == []
    assert calls["total_consumption_milestone", 250][0]["milestone_value"] == 250
    assert calls["total_consumption_milestone", 253] == []

    await measure(0.125)
    assert calls["daily_cost_threshold", 2.5] == [
        {"daily_cost": 2.8125, "daily_consumption": 1.125, "average_price": 2.5}]
    assert calls["daily_cost_threshold", 3] == []

    h.service.destroy()
    h.service = EnergyTrackingService(device=h.device, energy_price_optimizer=h.service._energy_price_optimizer)
    await h.service.initialize()
    h.price(-4)
    await measure(0.5)
    h.price(3)
    await measure(0.875)
    assert len(calls["daily_cost_threshold", 2.5]) == 1
    assert len(calls["daily_cost_threshold", 3]) == 1
    assert len(calls["daily_consumption_threshold", 2]) == 1

    await measure(1)
    assert len(calls["total_consumption_milestone", 250]) == 1
    assert len(calls["total_consumption_milestone", 253]) == 1
    assert h.store["triggered_energy_milestones"] == [100, 200, 250, 253]

    clock.now = int(datetime(2026, 11, 19, 23, 0, tzinfo=UTC).timestamp() * 1000)
    h.price(2.5)
    await measure(1.25)
    assert h.store["energy_tracking_day"] == "2026-11-20"
    assert len(calls["daily_consumption_threshold", 1]) == 2
    assert len(calls["daily_cost_threshold", 2.5]) == 2
    assert calls["daily_cost_threshold", 2.5][-1]["daily_cost"] == 3.125
    await h.service._perform_daily_reset()
    assert h.store["daily_consumption_kwh"] == 1.25
    h.service.destroy()


async def test_restore_after_midnight_clears_the_saved_cost_accumulator(clock):
    state = {"accumulatedDailyCost": 9, "lastEnergyTotal": 97, "priceMode": "market"}
    h = Harness(clock, {"energy_tracking_day": "2026-11-18", "daily_consumption_kwh": 8,
                        "daily_cost_cache": 9, "energy_optimizer_state": state})
    await h.service.initialize()
    assert h.store["daily_consumption_kwh"] == h.store["daily_cost_cache"] == 0
    assert h.store["energy_optimizer_state"] == {
        "accumulatedDailyCost": 0, "lastEnergyTotal": 0, "priceMode": "market"}
    h.service.destroy()
