"""Port van test/unit/rolling-cop-persistence.test.js: export en import via JSON (zoals de store), en de flowkaarten van
de gemiddelde COP."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import MappingProxyType

import pytest

from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.shared.services.rolling_cop_calculator import RollingCOPCalculator

SECOND = 1000
HOUR = 3600 * SECOND
START = int(datetime(2026, 12, 20, 8, tzinfo=UTC).timestamp() * 1000)
HEATING = {"thermalOutput": 4000, "electricalPower": 1000}


class Clock:
    now = START


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(node_compat, "now_ms", lambda: c.now)
    return c


class Device:
    def __init__(self) -> None:
        self.triggered: list = []

    async def trigger_flow_card(self, card_id, tokens, state=None):
        self.triggered.append((card_id, tokens, state))

    def get_capability_value(self, capability):
        return 3.5


def run(calculator: RollingCOPCalculator, clock: Clock, seconds: int, sample: dict) -> None:
    for _ in range(0, seconds, 30):
        calculator.add_sample(sample)
        clock.now += 30 * SECOND
    calculator.add_sample(None)


def via_store(calculator: RollingCOPCalculator) -> dict:
    return json.loads(json.dumps(calculator.export_data()))


def test_the_averages_and_the_recording_time_survive_a_restart(clock):
    before = RollingCOPCalculator()
    run(before, clock, 3600, HEATING)
    run(before, clock, 3600, {"estimatedCOP": 3})
    clock.now += 4 * 24 * HOUR
    run(before, clock, 3600, {"thermalOutput": 3000, "electricalPower": 1000})

    after = RollingCOPCalculator()
    after.import_data(via_store(before))
    assert after.get_daily_cop() == before.get_daily_cop()
    assert after.get_weekly_cop() == before.get_weekly_cop() is not None
    assert after.export_data() == before.export_data()


def test_a_run_counts_in_the_daily_cop_until_all_of_it_is_older_than_24_hours(clock):
    calculator = RollingCOPCalculator()
    clock.now = START + 4 * HOUR + 10 * 60 * SECOND
    run(calculator, clock, 40 * 60, HEATING)
    for minutes, expected in ((-1 / 60, 4), (0, 4), (10, 4), (30, 4), (49, 4), (60, None)):
        clock.now = START + 28 * HOUR + round(minutes * 60 * SECOND)
        daily = calculator.get_daily_cop()
        assert (daily and daily["averageCOP"]) == expected, minutes


def test_the_oldest_hour_fades_out_of_the_average_instead_of_leaving_at_once(clock):
    calculator = RollingCOPCalculator()
    run(calculator, clock, 3600, {"thermalOutput": 5000, "electricalPower": 1000})
    run(calculator, clock, 3600, {"thermalOutput": 3000, "electricalPower": 1000})
    for hours, expected in ((24, 4), (24.5, 3.67), (25, 3)):  # na 24,5 uur: (5 × ½ + 3) / 1½
        clock.now = START + round(hours * HOUR)
        assert calculator.get_daily_cop()["averageCOP"] == expected, hours


def test_the_time_the_app_was_stopped_does_not_count(clock):
    before = RollingCOPCalculator()
    run(before, clock, 3600, HEATING)
    before.add_sample(HEATING)
    after = RollingCOPCalculator()
    after.import_data(via_store(before))
    clock.now += 5 * HOUR
    after.add_sample(HEATING)
    assert after.get_daily_cop()["runtimeHours"] == 1


def test_read_only_data_as_the_homey_sdk_gives_it_is_restored(clock):
    before = RollingCOPCalculator()
    run(before, clock, 3600, HEATING)
    stored = via_store(before)
    after = RollingCOPCalculator()
    after.import_data(MappingProxyType({**stored, "hours": tuple(tuple(hour) for hour in stored["hours"])}))
    assert after.get_daily_cop() == before.get_daily_cop() is not None


@pytest.mark.parametrize("data", [
    None, {}, [], {"version": 2}, {"version": 2, "hours": [[1, 2], None, ["a", 1, 1, 1, 1, 1]]},
    {"dataPoints": [{"timestamp": START, "cop": 3.1, "method": "test", "confidence": "high"}], "config": {"device": {}}},
])
def test_data_of_an_older_version_or_damaged_data_gives_an_empty_start(clock, data):
    calculator = RollingCOPCalculator()
    calculator.import_data(data)
    assert calculator.export_data() == {"version": 2, "recordingSince": None, "hours": []}


def test_30_full_days_stay_within_40_kb_and_older_hours_are_removed(clock):
    calculator = RollingCOPCalculator()
    for _ in range(35 * 24):
        calculator.add_sample({"thermalOutput": 12345.678, "electricalPower": 2345.678}, HOUR)
        clock.now += HOUR
    exported = calculator.export_data()
    assert 719 <= len(exported["hours"]) <= 720
    assert len(json.dumps(exported)) < 40000


def test_only_new_totals_ask_for_a_write(clock):
    calculator = RollingCOPCalculator()
    assert not calculator.has_unsaved_data()
    run(calculator, clock, 60, HEATING)
    assert calculator.has_unsaved_data()
    calculator.export_data()
    clock.now += HOUR
    calculator.add_sample(None)
    assert not calculator.has_unsaved_data()


async def test_the_flow_cards_also_fire_on_a_slow_change_per_0_2_since_the_last_time():
    device = Device()
    calculator = RollingCOPCalculator({"device": device})
    for cop in (4, 3.93, 3.86, 3.79, 3.72, 3.65, 3.58, None, 3.65, 3.72, 3.79):
        calculator.check_and_trigger_cop_changes(cop)
    await asyncio.sleep(0)
    assert [(card.split("_")[0], tokens["change"], state["condition"]) for card, tokens, state in device.triggered] == [
        ("daily", -0.21, "below"), ("daily", -0.21, "below"), ("daily", 0.21, "above")]
    device.triggered.clear()
    for cop in (3.5, 3.59, 3.45, 3.6, 3.7):  # op en neer binnen 0,2 is geen verandering
        calculator.check_and_trigger_cop_changes(None, cop)
    await asyncio.sleep(0)
    assert [(card.split("_")[0], tokens["change"]) for card, tokens, _state in device.triggered] == [("monthly", 0.2)]


async def test_flow_cards_fire_after_a_restart_only_when_something_changes(clock):
    before = RollingCOPCalculator()
    run(before, clock, 3600, HEATING)
    device = Device()
    after = RollingCOPCalculator({"device": device})
    after.import_data(via_store(before))

    after.check_and_trigger_trend_change({"trend": "stable", "strength": 0.01, "trendKey": "stable"})
    after.check_and_trigger_cop_changes(4.0, 3.6)
    after.check_and_trigger_cop_changes(4.1, 3.6)
    after.check_and_trigger_trend_change(None)
    await asyncio.sleep(0)
    assert device.triggered == []

    after.check_and_trigger_trend_change({"trend": "improving", "strength": 0.4, "trendKey": "strong_improvement"})
    after.check_and_trigger_cop_changes(4.3, 3.4)
    await asyncio.sleep(0)
    assert device.triggered == [
        ("cop_trend_detected", {"trend_direction": "improving", "trend_strength": 0.4,
                                "trend_description": "Strong improvement in efficiency", "current_daily_cop": 3.5},
         {"trend": "improving"}),
        ("daily_cop_efficiency_changed", {"current_daily_cop": 4.3, "previous_daily_cop": 4.0, "change": 0.3},
         {"condition": "above", "cop_value": 4.3}),
        ("monthly_cop_efficiency_changed", {"current_monthly_cop": 3.4, "previous_monthly_cop": 3.6, "change": -0.2},
         {"condition": "below", "cop_value": 3.4}),
    ]
