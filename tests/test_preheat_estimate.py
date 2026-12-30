"""Port van test/unit/preheat-estimate.test.js: fysische voorverwarmschatting, vermogensgeschiedenis en de
omstandigheden uit het gebouwmodel (Modbus; de hoofdrepo test hier ook Tuya en Aurora III)."""
from __future__ import annotations

import json
import math
from datetime import UTC, datetime

from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.shared.adaptive.heating_power_history import HeatingPowerHistory
from custom_components.adlar_heatpump.lib.shared.utils.preheat_calculator import (
    PREHEAT_GOAL_MARGIN,
    calculate_pre_heat_duration,
    estimate_pre_heat_duration,
)

from .adaptive_helpers import building_device, make_building_model

HOUR = 3600 * 1000
TAU = 50
CONDITIONS = {"UA": 0.3, "pInt": 0.3, "outdoorTemp": 5, "maxHeatingPowerKw": 8}


def physical_hours(t_in: float, target: float, c: dict = CONDITIONS) -> float:
    t_eq = c["outdoorTemp"] + (c["maxHeatingPowerKw"] + c["pInt"]) / c["UA"]
    goal = target - PREHEAT_GOAL_MARGIN
    return TAU * math.log((t_eq - t_in) / (t_eq - goal))


def test_without_conditions_the_empirical_classes_apply():
    assert estimate_pre_heat_duration(TAU, 19, 21, None) == calculate_pre_heat_duration(TAU, 2)
    assert estimate_pre_heat_duration(15, 20, 21, None) == 4


def test_invalid_conditions_fall_back_to_the_classes():
    for bad in ({**CONDITIONS, "UA": 0}, {**CONDITIONS, "maxHeatingPowerKw": 0},
                {**CONDITIONS, "outdoorTemp": math.nan}):
        assert estimate_pre_heat_duration(TAU, 19, 21, bad) == calculate_pre_heat_duration(TAU, 2)


def test_no_rise_needed_gives_0_hours():
    assert estimate_pre_heat_duration(TAU, 21, 21, CONDITIONS) == 0
    assert estimate_pre_heat_duration(TAU, 22, 21, CONDITIONS) == 0


def test_up_to_half_a_degree_the_classes_alone_apply():
    assert estimate_pre_heat_duration(TAU, 20.75, 21, CONDITIONS) == calculate_pre_heat_duration(TAU, 0.25)
    assert estimate_pre_heat_duration(TAU, 20.5, 21, CONDITIONS) == calculate_pre_heat_duration(TAU, 0.5)


def test_from_1_5_degrees_the_physical_estimate_applies():
    hours = estimate_pre_heat_duration(TAU, 17, 21, CONDITIONS)
    assert abs(hours - physical_hours(17, 21)) < 1e-9
    assert 13 < hours < 14


def test_between_0_5_and_1_5_degrees_the_estimate_blends():
    blend = 0.5 * calculate_pre_heat_duration(TAU, 1) + 0.5 * physical_hours(20, 21)
    hours = estimate_pre_heat_duration(TAU, 20, 21, CONDITIONS)
    assert hours >= blend - 1e-9
    assert hours < calculate_pre_heat_duration(TAU, 1)


def test_a_larger_rise_never_gives_a_shorter_time():
    for ua in (0.15, 0.3, 0.6):
        for outdoor in (-5, 5, 12):
            for power in (3, 6, 10):
                c = {**CONDITIONS, "UA": ua, "outdoorTemp": outdoor, "maxHeatingPowerKw": power}
                for tau in (5, 25, 60):
                    previous = 0.0
                    delta = 0.1
                    while delta <= 4.001:
                        hours = estimate_pre_heat_duration(tau, 21 - delta, 21, c)
                        assert hours >= previous - 1e-9, (delta, tau, c)
                        previous = hours
                        delta += 0.1


def test_a_goal_the_measured_power_cannot_reach_gives_the_maximum():
    weak = {**CONDITIONS, "maxHeatingPowerKw": 1}
    assert estimate_pre_heat_duration(TAU, 18, 21, weak) == 48
    assert estimate_pre_heat_duration(TAU, 18, 21, weak, 24) == 24


# ── HeatingPowerHistory ──

def fill_hours(history: HeatingPowerHistory, start_ms: int, hours: int, kw_at=lambda _h, _i: 4) -> None:
    for h in range(hours):
        for i in range(12):
            history.add_sample(start_ms + h * HOUR + i * 5 * 60 * 1000, kw_at(h, i))


def test_history_keeps_the_hourly_mean_including_compressor_off_samples():
    history = HeatingPowerHistory()
    start = 1000 * HOUR
    fill_hours(history, start, 25, lambda _h, i: 6 if i < 6 else 0)
    history.add_sample(start + 25 * HOUR, 0)
    assert history.get_hour_count() == 25
    assert history.get_max_hourly_mean_kw(start + 25 * HOUR) == 3


def test_history_gives_none_below_one_day_of_hours():
    history = HeatingPowerHistory()
    start = 1000 * HOUR
    fill_hours(history, start, 23)
    history.add_sample(start + 23 * HOUR, 4)
    assert history.get_hour_count() == 23
    assert history.get_max_hourly_mean_kw(start + 23 * HOUR) is None


def test_an_hour_with_fewer_than_6_samples_does_not_count():
    history = HeatingPowerHistory()
    start = 1000 * HOUR
    for i in range(5):
        history.add_sample(start + i * 5 * 60 * 1000, 9)
    assert history.add_sample(start + HOUR, 1) is False
    assert history.get_hour_count() == 0


def test_add_sample_reports_a_completed_hour():
    history = HeatingPowerHistory()
    start = 1000 * HOUR
    fill_hours(history, start, 1)
    assert history.add_sample(start + HOUR, 4) is True
    assert history.add_sample(start + HOUR + 5 * 60 * 1000, 4) is False


def test_hours_older_than_a_week_drop_out():
    history = HeatingPowerHistory()
    start = 1000 * HOUR
    fill_hours(history, start, 200, lambda h, _i: 9 if h < 24 else 4)
    now = start + 200 * HOUR
    history.add_sample(now, 4)
    assert history.get_max_hourly_mean_kw(now) == 4
    assert history.get_hour_count() <= HeatingPowerHistory.MAX_HOURS


def test_thermal_power_is_capped_at_a_plausible_cop_and_power():
    assert HeatingPowerHistory.thermal_power_kw(1000, 3.5) == 3.5
    assert HeatingPowerHistory.thermal_power_kw(1000, 25) == 8
    assert HeatingPowerHistory.thermal_power_kw(4000, 7) == 20
    assert HeatingPowerHistory.thermal_power_kw(1000, None) == 0
    assert HeatingPowerHistory.thermal_power_kw(1000, 0) == 0


def test_history_state_survives_a_round_trip_and_invalid_state_is_rejected():
    history = HeatingPowerHistory()
    fill_hours(history, 1000 * HOUR, 30)
    restored = HeatingPowerHistory()
    assert restored.restore_state(json.loads(json.dumps(history.get_state()))) is True
    assert restored.get_state() == history.get_state()
    empty = HeatingPowerHistory()
    assert empty.restore_state(None) is False
    assert empty.restore_state({"hours": [{"hour": "x", "meanKw": 3}, {"hour": 5, "meanKw": -1}]}) is False
    assert empty.get_hour_count() == 0


# ── BuildingModelService (Modbus) ──

async def test_accepted_samples_fill_the_power_history_which_is_persisted_and_restored(monkeypatch):
    store: dict = {}
    start = int(datetime(2026, 11, 2, tzinfo=UTC).timestamp() * 1000)
    clock = {"ms": start}
    monkeypatch.setattr(node_compat, "now_ms", lambda: clock["ms"])
    service = make_building_model(building_device(store))
    assert service.get_pre_heat_conditions() is None
    for i in range(24 * 12 + 1):
        clock["ms"] = start + i * 5 * 60 * 1000
        await service.collect_and_learn()
    assert len(store["preheat_power_history"]["hours"]) == 24
    conditions = service.get_pre_heat_conditions()
    assert conditions
    assert abs(conditions["maxHeatingPowerKw"] - 4.2) < 1e-9  # 1200 W × COP 3,5
    assert conditions["outdoorTemp"] == 5
    restarted = make_building_model(building_device(store))
    await restarted.initialize()
    assert abs(restarted.get_pre_heat_conditions()["maxHeatingPowerKw"] - 4.2) < 1e-9
    await restarted.destroy()


def test_pre_heat_conditions_combine_the_model_the_outdoor_temperature_and_the_history(monkeypatch):
    now = (node_compat.now_ms() // HOUR) * HOUR
    monkeypatch.setattr(node_compat, "now_ms", lambda: now)
    service = make_building_model(building_device(outdoor=-2))
    fill_hours(service._power_history, now - 30 * HOUR, 30, lambda h, _i: 7 if h == 10 else 3)
    service.get_pre_heat_model = lambda: {"C": 15, "UA": 0.25, "pInt": 0.4}
    assert service.get_pre_heat_conditions() == {"UA": 0.25, "pInt": 0.4, "outdoorTemp": -2, "maxHeatingPowerKw": 7}
    service._device.get_outdoor_temperature_with_fallback = lambda: None
    assert service.get_pre_heat_conditions() is None
