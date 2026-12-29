"""Port van test/unit/emitter-delay.test.js: filter in de learner (D1), startwaarde (D2), schatter (D3),
instellen (D4/D5) en herstart vanaf het profiel (D7)."""
from __future__ import annotations

import json
import math
from datetime import UTC, datetime

import pytest

from custom_components.adlar_heatpump.lib.shared.adaptive.building_model_learner import BuildingModelLearner
from custom_components.adlar_heatpump.lib.shared.adaptive.emitter_delay import (
    EmitterDelayEstimator,
    emitter_delay_start_minutes,
    resolve_emitter_type,
)

from .adaptive_houses import emitter_house

T0 = int(datetime(2026, 11, 2, tzinfo=UTC).timestamp() * 1000)
FIVE_MIN = 5 * 60000


def learner(emitter_delay_minutes: float) -> BuildingModelLearner:
    return BuildingModelLearner({"forgettingFactor": 0.999, "initialCovariance": 100, "minSamplesForConfidence": 288,
                                 "buildingProfile": "average", "enableDynamicPInt": False, "timeZone": "UTC",
                                 "emitterDelayMinutes": emitter_delay_minutes})


def sample(k: int, p_heating: float) -> dict:
    return {"timestamp": T0 + k * FIVE_MIN, "tIndoor": 21, "tOutdoor": 5, "pHeating": p_heating,
            "solarRadiation": 0, "deltaTPerHour": 0}


def house(days: float, lag_min: float, seed: int = 7) -> list[dict]:
    return emitter_house(T0, days, lag_min, seed)


# ── D1: filter in de learner ──

def test_d1_without_a_delay_the_learner_keeps_the_measured_power():
    learn = learner(0)
    learn.add_measurement(sample(0, 0))
    learn.add_measurement(sample(1, 4))
    assert learn.get_state()["lastMeasurement"]["pHeating"] == 4


def test_d1_a_step_in_power_reaches_63_percent_after_one_delay():
    learn = learner(60)
    learn.add_measurement(sample(0, 0))
    for k in range(1, 13):
        learn.add_measurement(sample(k, 4))
    assert abs(learn.get_state()["lastMeasurement"]["pHeating"] - 4 * (1 - math.exp(-1))) < 1e-9


def test_d1_after_a_gap_above_60_minutes_the_filter_restarts():
    learn = learner(120)
    learn.add_measurement(sample(0, 0))
    learn.add_measurement(sample(1, 0))
    learn.add_measurement(sample(20, 3))
    assert learn.get_state()["lastMeasurement"]["pHeating"] == 3


def test_d1_the_filter_continues_after_a_restore():
    learn = learner(60)
    learn.add_measurement(sample(0, 0))
    learn.add_measurement(sample(1, 4))
    restored_learner = learner(60)
    restored_learner.restore_state(json.loads(json.dumps(learn.get_state())))
    restored_learner.add_measurement(sample(2, 4))
    learn.add_measurement(sample(2, 4))
    assert (restored_learner.get_state()["lastMeasurement"]["pHeating"]
            == learn.get_state()["lastMeasurement"]["pHeating"])


def test_d4_set_emitter_delay_clamps_and_keeps_theta():
    learn = learner(0)
    theta = list(learn.get_state()["theta"])
    learn.set_emitter_delay(500)
    assert learn.get_emitter_delay() == 360
    learn.set_emitter_delay(-5)
    assert learn.get_emitter_delay() == 0
    assert learn.get_state()["theta"] == theta


# ── D2: startwaarde ──

def test_d2_emitter_type_from_setting_control_mode_and_heat_pump_mode():
    assert resolve_emitter_type("floor", "positional_radiator", "1") == "floor"
    assert resolve_emitter_type("auto", "positional_floor", "1") == "floor"
    assert resolve_emitter_type("auto", "classic", "7") == "floor"
    assert resolve_emitter_type("auto", "classic", "5") == "radiator"
    assert resolve_emitter_type("auto", "classic", "floor_heatign_and_hot_water") == "floor"
    assert resolve_emitter_type("auto", "classic", "heating") == "radiator"
    assert resolve_emitter_type("auto", "classic", None) == "unknown"
    assert resolve_emitter_type(None, None, "2") == "unknown"


def test_d2_start_value_is_base_plus_one_minute_per_litre():
    assert emitter_delay_start_minutes("radiator", 0) == 30
    assert emitter_delay_start_minutes("radiator", 120) == 150
    assert emitter_delay_start_minutes("floor", 0) == 180
    assert emitter_delay_start_minutes("unknown", None) == 60
    assert emitter_delay_start_minutes("floor", 500) == 360
    assert emitter_delay_start_minutes("radiator", -10) == 30


# ── D3: schatter ──

def test_d3_the_estimator_learns_a_long_delay():
    est = EmitterDelayEstimator(60)
    for s in house(7, 150):
        est.add_sample(s)
    diagnostics = est.get_diagnostics()
    assert diagnostics["source"] == "learned"
    assert 120 <= diagnostics["delayMinutes"] <= 180


def test_d3_the_estimator_learns_a_short_delay():
    est = EmitterDelayEstimator(180)
    for s in house(7, 30):
        est.add_sample(s)
    diagnostics = est.get_diagnostics()
    assert diagnostics["source"] == "learned"
    assert diagnostics["delayMinutes"] <= 90


def test_d3_below_72_usable_hours_the_start_value_stays():
    est = EmitterDelayEstimator(150)
    for s in house(2, 30):
        est.add_sample(s)
    assert est.get_source() == "start"
    assert est.get_delay_minutes() == 150


def test_d3_without_heating_nothing_is_learned():
    est = EmitterDelayEstimator(60)
    for s in house(5, 150):
        est.add_sample({**s, "pHeating": 0.1})
    assert est.get_source() == "start"
    assert est.get_diagnostics()["lastEvaluation"]["reason"] == "low_power"


def test_d3_an_interrupted_hour_is_not_stored():
    est = EmitterDelayEstimator(60)
    samples = house(1, 30)
    for s in samples[:13]:
        est.add_sample(s)
    assert est.get_diagnostics()["usableHours"] == 1
    est.interrupt()
    for s in samples[13:25]:
        est.add_sample(s)
    assert est.get_diagnostics()["usableHours"] == 1


def give_residuals(monkeypatch, residuals: dict[int, float]) -> None:
    """De uren zijn echt, de restfout per kandidaat is gegeven: alleen de keuze wordt getoetst."""
    monkeypatch.setattr(EmitterDelayEstimator, "_fit_residual", staticmethod(
        lambda _rows, i: residuals.get(EmitterDelayEstimator.CANDIDATES[i], 2)))


def test_d3_a_start_value_that_fits_equally_well_stays(monkeypatch):
    give_residuals(monkeypatch, {0: 1, 15: 1, 30: 1.001, 45: 1.001})
    est = EmitterDelayEstimator(30)
    for s in house(4, 30):
        est.add_sample(s)
    assert est.get_delay_minutes() == 30
    assert est.get_source() == "start"
    assert est.get_diagnostics()["lastEvaluation"]["reason"] == "kept"


def test_d3_a_start_value_between_two_candidates_is_judged_by_the_closest_one(monkeypatch):
    give_residuals(monkeypatch, {60: 1, 90: 1})
    est = EmitterDelayEstimator(100)
    for s in house(4, 30):
        est.add_sample(s)
    assert est.get_delay_minutes() == 100


def test_d3_0_minutes_is_never_chosen_not_even_as_the_best_fit(monkeypatch):
    give_residuals(monkeypatch, {0: 0.5, 15: 1})
    est = EmitterDelayEstimator(60)
    for s in house(4, 30):
        est.add_sample(s)
    assert est.get_delay_minutes() == 15
    assert est.get_source() == "learned"
    assert est.get_diagnostics()["lastEvaluation"]["sseZero"] == 0.5


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5, 6])
def test_d3_a_house_with_a_short_delay_never_ends_at_0_minutes(seed):
    est = EmitterDelayEstimator(30)
    for s in house(5, 15, seed):
        est.add_sample(s)
        assert est.get_delay_minutes() >= 15


def test_d5_a_new_start_value_is_judged_right_away_without_a_jump_back():
    est = EmitterDelayEstimator(60)
    for s in house(7, 150):
        est.add_sample(s)
    hours = est.get_diagnostics()["usableHours"]
    assert est.get_source() == "learned"
    est.set_start_minutes(30)
    assert 120 <= est.get_delay_minutes() <= 180
    assert est.get_source() == "learned"
    assert est.get_diagnostics()["startMinutes"] == 30
    assert est.get_diagnostics()["usableHours"] == hours


def test_d5_with_too_few_hours_a_new_start_value_applies():
    est = EmitterDelayEstimator(60)
    for s in house(2, 150):
        est.add_sample(s)
    assert est.set_start_minutes(240) is True
    assert est.get_delay_minutes() == 240
    assert est.get_source() == "start"


def test_d3_a_stored_delay_of_0_minutes_is_judged_again_after_the_update():
    est = EmitterDelayEstimator(30)
    for s in house(5, 30):
        est.add_sample(s)
    stored = json.loads(json.dumps({**est.get_state(), "learnedMinutes": 0}))
    again = EmitterDelayEstimator(30)
    assert again.restore_state(stored) is True
    assert again.get_delay_minutes() >= 15
    few = EmitterDelayEstimator(30)
    assert few.restore_state({**stored, "rows": stored["rows"][-10:]}) is True
    assert few.get_delay_minutes() == 30


def test_d3_state_survives_a_save_and_restore_and_a_corrupt_state_is_ignored():
    est = EmitterDelayEstimator(60)
    for s in house(4, 150):
        est.add_sample(s)
    copy = EmitterDelayEstimator(60)
    assert copy.restore_state(json.loads(json.dumps(est.get_state()))) is True
    assert copy.get_delay_minutes() == est.get_delay_minutes()
    assert copy.get_diagnostics()["usableHours"] == est.get_diagnostics()["usableHours"]
    fresh = EmitterDelayEstimator(60)
    assert fresh.restore_state({"version": 1, "rows": [{"hour": 1, "p": [1], "d": 0, "s": 0, "dT": 0}]}) is False
    assert fresh.restore_state(None) is False
    assert fresh.get_diagnostics()["usableHours"] == 0


# ── D7: herstart vanaf het profiel ──

PROFILE_THETA0 = 1 / 15
IDENTITY = [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]
PINNED_THETA = [1 / 39.9, 0.2 / 39.9, 4.8 / 39.9, 1.4 / 39.9]
HEALTHY_THETA = [1 / 18, 0.14 / 18, 1 / 18, 0.35 / 18]


def restored(theta: list[float], **extra) -> BuildingModelLearner:
    learn = learner(0)
    result = learn.restore_state({"theta": theta, "P": IDENTITY, "sampleCount": 1000, "lastMeasurement": None,
                                  **extra})
    assert result["restored"] is True
    return learn


def test_d7_a_pinned_model_from_before_3_7_restarts_from_the_profile():
    learn = restored(PINNED_THETA)
    assert learn.apply_emitter_delay(30, "average") == "legacy_suspect"
    assert abs(learn.get_state()["theta"][0] - PROFILE_THETA0) < 1e-12
    assert learn.get_state()["sampleCount"] == 500
    assert learn.get_state()["emitterDelayMinutes"] == 30


def test_d7_a_healthy_model_from_before_3_7_keeps_theta_with_a_small_delay():
    learn = restored(HEALTHY_THETA)
    assert learn.apply_emitter_delay(30, "average") is None
    assert learn.get_state()["theta"] == HEALTHY_THETA


def test_d7_a_jump_of_60_minutes_or_more_restarts():
    learn = restored(HEALTHY_THETA, emitterDelayMinutes=120)
    assert learn.apply_emitter_delay(150, "average") is None
    assert learn.get_state()["theta"] == HEALTHY_THETA
    assert learn.apply_emitter_delay(240, "average") == "jump"
    assert abs(learn.get_state()["theta"][0] - PROFILE_THETA0) < 1e-12


def test_d7_an_old_model_gets_a_jump_when_the_buffer_tank_is_filled_in():
    assert restored(HEALTHY_THETA).apply_emitter_delay(150, "average") == "jump"


def test_d7_the_pinned_check_applies_only_once():
    learn = restored(PINNED_THETA, emitterDelayMinutes=150)
    assert learn.apply_emitter_delay(150, "average") is None
    assert learn.get_state()["theta"] == PINNED_THETA
