"""Port van test/unit/building-model-learner.test.js: de RLS-learner van het gebouwmodel."""
from __future__ import annotations

import math

from custom_components.adlar_heatpump.lib.shared.adaptive.building_model_learner import (
    BUILDING_PROFILES,
    BuildingModelLearner,
    get_dynamic_p_int,
)

FIVE_MIN_MS = 5 * 60 * 1000
T0 = 1700000000000


def create_learner(**overrides) -> BuildingModelLearner:
    return BuildingModelLearner({"forgettingFactor": 0.999, "initialCovariance": 100,
                                 "minSamplesForConfidence": 288, "buildingProfile": "average",
                                 "enableDynamicPInt": False, **overrides})


def measurement(timestamp: int, t_indoor: float, t_outdoor: float, p_heating: float, solar: float = 0) -> dict:
    return {"timestamp": timestamp, "tIndoor": t_indoor, "tOutdoor": t_outdoor, "pHeating": p_heating,
            "solarRadiation": solar, "deltaTPerHour": 0}


def simulate(learner: BuildingModelLearner, c: float, ua: float, p_int: float, samples: int,
             start_indoor: float = 20, start_time: int = T0) -> float:
    """Een gebouw met bekende parameters dat de learner voedt; geeft de laatste binnentemperatuur."""
    t_indoor = start_indoor
    for i in range(samples):
        p_heating = max(0, 2.0 + 1.5 * math.sin(i / 20) + 0.8 * math.sin(i / 7))
        t_outdoor = 5 + 5 * math.sin(i / 60)
        learner.add_measurement(measurement(start_time + i * FIVE_MIN_MS, t_indoor, t_outdoor, p_heating))
        t_indoor += (p_heating - ua * (t_indoor - t_outdoor) + p_int) / c * (5 / 60)
    return t_indoor


def test_converges_towards_true_parameters_from_a_different_profile():
    learner = create_learner(buildingProfile="light")
    simulate(learner, 15, 0.3, 0.3, 8000)
    model = learner.get_model()
    assert abs(model["C"] - 15) / 15 < 0.05
    assert abs(model["UA"] - 0.3) / 0.3 < 0.05
    assert 1.25 <= model["tau"] <= 800
    reverts = learner.get_excitation_diagnostics()["totalReverts"]
    assert isinstance(reverts, int) and reverts >= 0


def test_a_gap_larger_than_dt_max_refreshes_the_baseline_without_learning():
    learner = create_learner()
    learner.add_measurement(measurement(T0, 20, 5, 2))
    learner.add_measurement(measurement(T0 + FIVE_MIN_MS, 20.05, 5, 2))
    before = learner.get_state()["sampleCount"]
    t_gap = T0 + FIVE_MIN_MS + 3 * 3600 * 1000
    learner.add_measurement(measurement(t_gap, 21, 5, 2))
    assert learner.get_state()["sampleCount"] == before
    learner.add_measurement(measurement(t_gap + FIVE_MIN_MS, 21.02, 5, 2))
    assert learner.get_state()["sampleCount"] == before + 1


def test_the_outdoor_temperature_bound_is_minus_25():
    learner = create_learner()
    learner.add_measurement(measurement(T0, 20, -20, 2))
    learner.add_measurement(measurement(T0 + FIVE_MIN_MS, 19.98, -20, 2))
    assert learner.get_state()["sampleCount"] == 2
    learner.add_measurement(measurement(T0 + 2 * FIVE_MIN_MS, 19.96, -30, 2))
    assert learner.get_state()["sampleCount"] == 2


def test_the_covariance_trace_stays_within_bounds():
    learner = create_learner()
    simulate(learner, 15, 0.3, 0.3, 50)
    p = learner.get_state()["P"]
    trace = sum(p[i][i] for i in range(len(p)))
    assert 0 < trace <= BuildingModelLearner.RLS_COVARIANCE["TRACE_MAX"]


def test_confidence_is_0_without_samples_and_grows_with_data():
    learner = create_learner()
    assert learner.get_model()["confidence"] == 0
    simulate(learner, 15, 0.3, 0.3, 300)
    assert 20 < learner.get_model()["confidence"] <= 100


def test_restore_state_rejects_theta_outside_the_bounds():
    learner = create_learner()
    valid = learner.get_state()
    learner.restore_state({**valid, "theta": [1 / 50, 0.3 / 50, 0.5 / 50, 0.3 / 50], "P": valid["P"],
                           "sampleCount": 500, "lastMeasurement": None})
    assert learner.get_state()["sampleCount"] == 0


def test_restore_state_accepts_a_valid_state_and_restores_counters():
    source = create_learner()
    simulate(source, 15, 0.3, 0.3, 100)
    saved = source.get_state()
    target = create_learner()
    target.restore_state(saved)
    assert target.get_state()["sampleCount"] == saved["sampleCount"]
    assert target.get_state()["theta"] == saved["theta"]
    assert isinstance(target.get_excitation_diagnostics()["totalReverts"], int)


def test_soft_reset_halves_the_sample_count_and_reinitializes_the_profile():
    learner = create_learner()
    simulate(learner, 15, 0.3, 0.3, 200)
    before = learner.get_state()["sampleCount"]
    learner.soft_reset("passive")
    assert learner.get_state()["sampleCount"] == before // 2
    assert abs(learner.get_model()["C"] - BUILDING_PROFILES["passive"]["C"]) < 0.01


def test_predict_temperature_approaches_equilibrium_for_large_horizons():
    learner = create_learner()
    model = learner.get_model()
    expected = 5 + (2.0 + model["pInt"]) / model["UA"]
    assert abs(learner.predict_temperature(20, 5, 0, 2.0, 1000) - expected) < 0.1


def test_dynamic_p_int_windows():
    assert get_dynamic_p_int(3, 0.3) == 0.3 * 0.4
    assert get_dynamic_p_int(12, 0.3) == 0.3
    assert get_dynamic_p_int(19, 0.3) == 0.3 * 1.8
    assert get_dynamic_p_int(17, 0.3) == 0.3
    assert get_dynamic_p_int(23, 0.3) == 0.3 * 0.4


def test_excitation_counters_start_at_zero_and_are_exported_in_state():
    learner = create_learner()
    assert learner.get_excitation_diagnostics() == {"consecutiveReverts": 0, "totalReverts": 0,
                                                    "rateLimitActivations": 0, "boundedSteps": 0}
    state = learner.get_state()
    for key in ("consecutiveReverts", "totalReverts", "rateLimitActivations", "boundedSteps"):
        assert state[key] == 0
