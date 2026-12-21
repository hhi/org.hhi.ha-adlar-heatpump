"""Port van test/unit/building-model-learner.characterization.test.js: invarianten (I) en het gedrag na ADR-062
(N, A5) van de learner. Private namen van de hoofdrepo heten in de port ``_update_rls``, ``_record_residual``,
``_lambda``, ``_sample_count``, ``_consecutive_reverts``, ``_current_timestamp`` en ``_theta_violations``."""
from __future__ import annotations

import json
import math
import re

from custom_components.adlar_heatpump.lib.shared.adaptive.building_model_learner import BuildingModelLearner

from .adaptive_houses import mulberry32

FIVE_MIN_MS = 5 * 60 * 1000
T0 = 1700000000000
IDENTITY_SMALL = [[1e-4, 0, 0, 0], [0, 1e-4, 0, 0], [0, 0, 1e-4, 0], [0, 0, 0, 1e-4]]
IDENTITY = [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]
INDEFINITE = [[1, 0.9, 0.9, 0], [0.9, 1, -0.9, 0], [0.9, -0.9, 1, 0], [0, 0, 0, 1]]
THETA = [1 / 15, 0.3 / 15, 0.5 / 15, 0.3 / 15]
P_FLOOR = BuildingModelLearner.RLS_COVARIANCE["P_FLOOR"]
P_CEILING = BuildingModelLearner.RLS_COVARIANCE["P_CEILING"]


def create_learner(**overrides) -> BuildingModelLearner:
    return BuildingModelLearner({"forgettingFactor": 0.999, "initialCovariance": 100,
                                 "minSamplesForConfidence": 288, "buildingProfile": "average",
                                 "enableDynamicPInt": False, **overrides})


def logged(**overrides) -> tuple[BuildingModelLearner, list[str]]:
    lines: list[str] = []
    return create_learner(logger=lambda msg, *_a: lines.append(str(msg)), **overrides), lines


def measurement(timestamp: float, t_indoor: float, t_outdoor: float = 5, p_heating: float = 2) -> dict:
    return {"timestamp": timestamp, "tIndoor": t_indoor, "tOutdoor": t_outdoor, "pHeating": p_heating,
            "solarRadiation": 0, "deltaTPerHour": 0}


def feed(learner: BuildingModelLearner, samples: int, start: int = T0) -> int:
    """Een eenvoudig 1R1C-gebouw (C 15, UA 0,3, P_int 0,3) in stappen van vijf minuten."""
    t_indoor = 20.0
    for i in range(samples):
        p_heating = max(0, 2.0 + 1.5 * math.sin(i / 20) + 0.8 * math.sin(i / 7))
        t_outdoor = 5 + 5 * math.sin(i / 60)
        learner.add_measurement(measurement(start + i * FIVE_MIN_MS, t_indoor, t_outdoor, p_heating))
        t_indoor += ((p_heating - 0.3 * (t_indoor - t_outdoor) + 0.3) / 15) * (5 / 60)
    return start + samples * FIVE_MIN_MS


def regular(learner: BuildingModelLearner, n: int, start: int = T0, t_indoor=lambda _i: 20,
            p_heating=lambda _i: 2) -> int:
    for i in range(n):
        learner.add_measurement(measurement(start + i * FIVE_MIN_MS, t_indoor(i), 5, p_heating(i)))
    return start + n * FIVE_MIN_MS


def spy_updates(learner: BuildingModelLearner) -> list[dict]:
    calls: list[dict] = []
    original = learner._update_rls

    def spy(x, y):
        calls.append({"X": list(x), "y": y})
        original(x, y)

    learner._update_rls = spy
    return calls


def state_json(learner: BuildingModelLearner) -> str:
    return json.dumps(learner.get_state())


def quad_form(p: list[list[float]], v: list[float]) -> float:
    return sum(vi * sum(p[i][j] * v[j] for j in range(len(v))) for i, vi in enumerate(v))


def eigenvalues(m: list[list[float]]) -> list[float]:
    """Eigenwaarden van een symmetrische 4×4-matrix (cyclische Jacobi), los van de code van de learner."""
    n = len(m)
    a = [[(m[i][j] + m[j][i]) / 2 for j in range(n)] for i in range(n)]
    for _sweep in range(100):
        if sum(a[i][j] ** 2 for i in range(n) for j in range(i + 1, n)) < 1e-30:
            break
        for p in range(n):
            for q in range(p + 1, n):
                if a[p][q] == 0:
                    continue
                phi = 0.5 * math.atan2(2 * a[p][q], a[q][q] - a[p][p])
                c, s = math.cos(phi), math.sin(phi)
                for k in range(n):
                    akp, akq = a[k][p], a[k][q]
                    a[k][p], a[k][q] = c * akp - s * akq, s * akp + c * akq
                for k in range(n):
                    apk, aqk = a[p][k], a[q][k]
                    a[p][k], a[q][k] = c * apk - s * aqk, s * apk + c * aqk
    return [a[i][i] for i in range(n)]


# ── Groep I: invarianten ──

def test_i1_get_state_keeps_the_persisted_fields():
    learner = create_learner()
    feed(learner, 20)
    state = learner.get_state()
    for key in ("theta", "P", "sampleCount", "lastMeasurement", "basePInt", "enableDynamicPInt",
                "consecutiveReverts", "totalReverts", "rateLimitActivations"):
        assert key in state, key
    assert len(state["theta"]) == 4
    assert len(state["P"]) == 4


def test_i2_a_json_round_trip_gives_the_same_model_and_state():
    original = create_learner()
    feed(original, 300)
    copy = create_learner()
    copy.restore_state(json.loads(state_json(original)))
    assert copy.get_model() == original.get_model()
    assert copy.get_state() == original.get_state()


def test_i3_the_first_measurement_is_only_stored():
    learner = create_learner()
    before = list(learner.get_state()["theta"])
    learner.add_measurement(measurement(T0, 20))
    assert learner.get_state()["sampleCount"] == 1
    assert learner.get_state()["theta"] == before


def test_i4_a_measurement_outside_the_bounds_changes_nothing():
    cases = [
        ("dT/dt > 10 °C/h", measurement(T0, 20), measurement(T0 + FIVE_MIN_MS, 21)),
        ("heating power > 20 kW", measurement(T0, 20), measurement(T0 + FIVE_MIN_MS, 20.01, 5, 25)),
        ("indoor temperature < 5 °C", measurement(T0, 4.95), measurement(T0 + FIVE_MIN_MS, 4.9)),
        ("outdoor temperature < −25 °C", measurement(T0, 20), measurement(T0 + FIVE_MIN_MS, 20.01, -26)),
    ]
    for label, first, second in cases:
        learner = create_learner()
        learner.add_measurement(first)
        before = state_json(learner)
        learner.add_measurement(second)
        assert state_json(learner) == before, label


def test_i5_a_time_step_of_zero_or_less_is_ignored():
    learner = create_learner()
    learner.add_measurement(measurement(T0, 20))
    before = state_json(learner)
    learner.add_measurement(measurement(T0, 20.1))
    learner.add_measurement(measurement(T0 - FIVE_MIN_MS, 20.1))
    assert state_json(learner) == before


def test_i6_restore_state_rejects_a_corrupt_state():
    valid = {"theta": THETA, "P": IDENTITY, "sampleCount": 50, "lastMeasurement": None}
    corrupt = [
        ("theta of length 3", {**valid, "theta": THETA[:3]}),
        ("P of 3×3", {**valid, "P": [[1, 0, 0], [0, 1, 0], [0, 0, 1]]}),
        ("trace above 400", {**valid, "P": [[x * 100.25 for x in row] for row in IDENTITY]}),
        ("trace of 0", {**valid, "P": [[0] * 4 for _ in IDENTITY]}),
    ]
    for label, state in corrupt:
        learner = create_learner()
        feed(learner, 2)
        learner.restore_state(state)
        assert learner.get_state()["sampleCount"] == 0, label
        assert learner.get_state()["lastMeasurement"] is None, label


def test_i7_after_a_restore_without_last_measurement_the_next_counts_as_the_first():
    learner = create_learner()
    learner.restore_state({"theta": THETA, "P": IDENTITY, "sampleCount": 100, "lastMeasurement": None})
    learner.add_measurement(measurement(T0, 20))
    assert learner.get_state()["sampleCount"] == 101
    assert learner.get_state()["theta"] == THETA


def test_i8_get_model_converts_theta():
    learner = create_learner()
    learner.restore_state({"theta": THETA, "P": IDENTITY_SMALL, "sampleCount": 300, "lastMeasurement": None})
    m = learner.get_model()
    for key, expected in (("C", 15), ("UA", 0.3), ("g", 0.5), ("pInt", 0.3), ("tau", 50)):
        assert abs(m[key] - expected) < 1e-9, key


# ── Groep N: gedrag na ADR-062 ──

def test_n1_no_update_before_60_minutes_then_dt_over_the_window():
    learner = create_learner()
    calls = spy_updates(learner)
    regular(learner, 12, t_indoor=lambda i: 20 + 0.01 * i, p_heating=lambda i: 1 + 0.1 * i)
    assert calls == []
    regular(learner, 1, start=T0 + 12 * FIVE_MIN_MS, t_indoor=lambda _i: 20.12, p_heating=lambda _i: 2.2)
    assert len(calls) == 1
    assert abs(calls[0]["y"] - 0.12) < 1e-9
    assert abs(calls[0]["X"][0] - 1.55) < 1e-9
    assert abs(calls[0]["X"][1] - (5 - 20.055)) < 1e-9
    assert calls[0]["X"][3] == 1
    assert learner.get_state()["sampleCount"] == 13


def test_n2_a_short_gap_continues_the_window_a_10_minute_gap_starts_a_new_one():
    kept = create_learner()
    kept.add_measurement(measurement(T0, 20))
    kept.add_measurement(measurement(T0 + 7.5 * 60000, 20.01))
    assert kept.get_state()["sampleCount"] == 2
    restarted = create_learner()
    calls = spy_updates(restarted)
    restarted.add_measurement(measurement(T0, 20))
    ref = T0 + 10 * 60000
    restarted.add_measurement(measurement(ref, 20.01))
    assert restarted.get_state()["sampleCount"] == 1
    assert restarted.get_state()["lastMeasurement"]["timestamp"] == ref
    regular(restarted, 11, start=ref + FIVE_MIN_MS)
    assert calls == []
    regular(restarted, 1, start=ref + 12 * FIVE_MIN_MS)
    assert len(calls) == 1


def test_n3_interrupt_window_makes_the_next_measurement_a_new_reference():
    learner = create_learner()
    calls = spy_updates(learner)
    nxt = regular(learner, 12)
    learner.interrupt_window()
    before = learner.get_state()["sampleCount"]
    learner.add_measurement(measurement(nxt, 20))
    assert learner.get_state()["sampleCount"] == before
    regular(learner, 11, start=nxt + FIVE_MIN_MS)
    assert calls == []
    regular(learner, 1, start=nxt + 12 * FIVE_MIN_MS)
    assert len(calls) == 1


def test_n4_inputs_are_weighted_by_the_length_of_each_sub_interval():
    learner = create_learner()
    calls = spy_updates(learner)
    t = T0
    for i in range(13):
        learner.add_measurement(measurement(t, 20, 5, 1 if i % 2 == 0 else 3))
        t += (4 if i % 2 == 0 else 6) * 60000
    assert len(calls) == 1
    assert abs(calls[0]["X"][0] - 2.2) < 1e-9


def test_n5_a_measurement_outside_the_bounds_restarts_the_window():
    learner = create_learner()
    nxt = regular(learner, 6)
    before = state_json(learner)
    learner.add_measurement(measurement(nxt, 20, 5, 25))
    assert state_json(learner) == before
    count = learner.get_state()["sampleCount"]
    learner.add_measurement(measurement(nxt + FIVE_MIN_MS, 20))
    assert learner.get_state()["sampleCount"] == count


def test_n6_a_jump_above_10_degrees_per_hour_is_rejected_and_restarts_the_window():
    learner = create_learner()
    nxt = regular(learner, 6)
    before = state_json(learner)
    learner.add_measurement(measurement(nxt, 21))
    assert state_json(learner) == before
    count = learner.get_state()["sampleCount"]
    learner.add_measurement(measurement(nxt + FIVE_MIN_MS, 20))
    assert learner.get_state()["sampleCount"] == count


def test_n7_after_a_restore_the_window_continues_unless_the_gap_is_too_large():
    source = create_learner()
    nxt = regular(source, 20)
    state = json.loads(state_json(source))
    soon = create_learner()
    soon.restore_state(state)
    soon.add_measurement(measurement(nxt, 20))
    assert soon.get_state()["sampleCount"] == state["sampleCount"] + 1
    late = create_learner()
    late.restore_state(state)
    late.add_measurement(measurement(nxt + 25 * 60000, 20))
    assert late.get_state()["sampleCount"] == state["sampleCount"]


def test_n8_the_counterexample_leaves_p_positive_semi_definite():
    learner = create_learner()
    theta = learner.get_state()["theta"]
    x = [5, -15, 0.2, 1]
    learner._update_rls(x, sum(xi * theta[i] for i, xi in enumerate(x)))
    p = learner.get_state()["P"]
    assert quad_form(p, [1, -1, 1, 1]) >= 0
    eig = eigenvalues(p)
    assert min(eig) >= P_FLOOR * (1 - 1e-6)
    assert max(eig) <= P_CEILING * (1 + 1e-6)


def test_n9_p_stays_symmetric_with_bounded_eigenvalues_over_2000_updates():
    learner = create_learner(buildingProfile="light")
    rnd = mulberry32(42)
    negative = 0
    applied = 0
    for i in range(2000):
        x = [rnd() * 8, -5 - rnd() * 25, rnd() * 0.8, 0.4 + rnd() * 1.4]
        reverts = learner.get_state()["totalReverts"]
        learner._update_rls(x, (rnd() - 0.5) * 4)
        reverted = learner.get_state()["totalReverts"] > reverts
        if not reverted:
            applied += 1
        p = learner.get_state()["P"]
        for r in range(4):
            for c in range(r + 1, 4):
                assert abs(p[r][c] - p[c][r]) < 1e-12, f"asymmetric at update {i}"
        eig = eigenvalues(p)
        assert min(eig) >= P_FLOOR * (1 - 1e-6), i
        if not reverted:
            assert max(eig) <= P_CEILING * (1 + 1e-6), i
        if quad_form(p, x) <= 0:
            negative += 1
    assert negative == 0
    assert applied > 500


def test_n10_restore_projects_an_indefinite_p_and_keeps_a_valid_p():
    assert min(eigenvalues(INDEFINITE)) < 0
    projected = create_learner()
    projected.restore_state({"theta": THETA, "P": INDEFINITE, "sampleCount": 100, "lastMeasurement": None})
    assert projected.get_state()["sampleCount"] == 100
    assert min(eigenvalues(projected.get_state()["P"])) >= P_FLOOR * (1 - 1e-6)
    fresh = [[100, 0, 0, 0], [0, 100, 0, 0], [0, 0, 100, 0], [0, 0, 0, 100]]
    kept = create_learner()
    kept.restore_state({"theta": THETA, "P": fresh, "sampleCount": 1, "lastMeasurement": None})
    assert kept.get_state()["P"] == fresh


def restore_theta(theta0: float, theta1: float) -> tuple[BuildingModelLearner, str]:
    learner, lines = logged()
    learner.restore_state({"theta": [theta0, theta1, 0.04, 0.03], "P": IDENTITY, "sampleCount": 100,
                           "lastMeasurement": None})
    return learner, "\n".join(lines)


def test_n11_restore_checks_tau_and_ua():
    for label, theta0, theta1 in (("tau 800 h, UA 0.05", 1 / 40, 0.05 / 40), ("UA 0.85", 0.1, 0.085),
                                  ("UA 1.2", 0.1, 0.12)):
        assert restore_theta(theta0, theta1)[0].get_state()["sampleCount"] == 100, label
    assert abs(restore_theta(1 / 40, 0.05 / 40)[0].get_model()["tau"] - 800) < 1e-6
    for label, theta0, theta1, reason in (
            ("UA 1.6", 0.1, 0.16, r"UA 1\.600 kW/°C outside \[0\.03, 1\.5\]"),
            ("UA 0.018", 0.2, 0.0036, r"UA 0\.018 kW/°C outside \[0\.03, 1\.5\]"),
            ("tau 1000 h", 1 / 40, 0.001, r"τ 1000\.0h outside \[1\.25, 800\]")):
        learner, text = restore_theta(theta0, theta1)
        assert learner.get_state()["sampleCount"] == 0, label
        assert re.search(reason, text), label
    passive = create_learner(buildingProfile="passive")
    feed(passive, 48)
    copy = create_learner(buildingProfile="passive")
    copy.restore_state(json.loads(state_json(passive)))
    assert copy.get_state()["sampleCount"] == 48


def test_n12_the_tau_estimate_log_line_on_a_revert():
    learner, lines = logged()
    theta = list(learner.get_state()["theta"])
    x, y = [5, -15, 0.2, 1], 9.5
    p = learner.get_state()["P"]
    px = [sum(p[i][j] * x[j] for j in range(4)) for i in range(4)]
    den = 0.999 + sum(x[i] * px[i] for i in range(4))
    err = y - sum(x[i] * theta[i] for i in range(4))
    candidate = theta[1] + (px[1] / den) * err
    learner._update_rls(x, y)
    text = "\n".join(lines)
    assert "RLS DIVERGENCE DETECTED" in text
    assert learner.get_state()["theta"] == theta
    logged_tau = float(re.search(r"τ estimate: ([\d.e+-]+)h \[valid: 1\.25 - 800\]", text).group(1))
    expected = 1 / candidate
    assert abs(logged_tau - expected) <= max(0.1, abs(expected) * 1e-3)


def test_n13_a_poorly_insulated_house_converges_from_light():
    learner = create_learner(buildingProfile="light")
    c, ua, p_int = 10, 1.0, 0.3
    t_indoor = 20.0
    for i in range(8000):
        p_heating = max(0, 15 + 5 * math.sin(i / 20) + 3 * math.sin(i / 7))
        t_outdoor = 5 + 5 * math.sin(i / 60)
        learner.add_measurement(measurement(T0 + i * FIVE_MIN_MS, t_indoor, t_outdoor, p_heating))
        t_indoor += ((p_heating - ua * (t_indoor - t_outdoor) + p_int) / c) * (5 / 60)
    model = learner.get_model()
    assert abs(model["C"] - c) / c < 0.1
    assert abs(model["UA"] - ua) / ua < 0.1


def test_n14_lambda_is_the_configured_value_and_clamped_below_0_9985():
    learner, lines = logged()
    learner._sample_count = 100
    learner._update_rls([2, -15, 0, 1], 9)
    lambda_line = next((line for line in lines if line.startswith("BuildingModelLearner: λ=")), None)
    assert lambda_line
    assert re.search(r"λ=0\.9990 ", lambda_line)
    assert not any("VFF" in line for line in lines)
    for configured, expected in ((0.99, 0.9985), (0.995, 0.9985), (0.9985, 0.9985), (0.9995, 0.9995),
                                 (None, 0.999)):
        clamped, log = logged(forgettingFactor=configured)
        assert clamped._lambda == expected, configured
        assert any("clamped" in line for line in log) == (configured is not None and configured != expected)


def test_n15_restore_state_returns_the_outcome():
    assert create_learner().restore_state({"theta": THETA, "P": IDENTITY, "sampleCount": 100,
                                           "lastMeasurement": None}) == \
        {"restored": True, "reasons": [], "covarianceProjected": False}
    rejected = create_learner().restore_state({"theta": [0.1, 0.16, 0.04, 0.03], "P": IDENTITY, "sampleCount": 0,
                                               "lastMeasurement": None})
    assert rejected["restored"] is False
    assert rejected["covarianceProjected"] is False
    assert re.search(r"UA 1\.600 kW/°C outside", "; ".join(rejected["reasons"]))
    assert create_learner().restore_state({"theta": THETA, "P": INDEFINITE, "sampleCount": 100,
                                           "lastMeasurement": None}) == \
        {"restored": True, "reasons": [], "covarianceProjected": True}


def test_n16_prediction_rmse_over_24_hours_none_before_12_updates():
    learner = create_learner()
    assert learner.get_prediction_rmse_24h() is None
    spy: list[dict] = []
    original = learner._record_residual

    def record(error):
        spy.append({"timestamp": learner._current_timestamp, "error": error})
        original(error)

    learner._record_residual = record
    feed(learner, 23)
    assert len(spy) == 11
    assert learner.get_prediction_rmse_24h() is None
    feed(learner, 600, T0 + 23 * FIVE_MIN_MS)
    last = spy[-1]["timestamp"]
    recent = [r for r in spy if r["timestamp"] >= last - 24 * 3600 * 1000]
    assert len(recent) < len(spy)
    expected = math.sqrt(sum(r["error"] ** 2 for r in recent) / len(recent))
    assert abs(learner.get_prediction_rmse_24h() - expected) < 1e-12
    learner.restore_state(learner.get_state())
    assert learner.get_prediction_rmse_24h() is None


def test_n17_soft_reset_empties_the_prediction_errors():
    learner = create_learner()
    feed(learner, 60)
    assert learner.get_prediction_rmse_24h() is not None
    learner.soft_reset("heavy")
    assert learner.get_prediction_rmse_24h() is None


def stuck_learner(reverts: int) -> tuple[BuildingModelLearner, list[str]]:
    learner, lines = logged()
    learner._consecutive_reverts = reverts
    return learner, lines


STUCK_X, STUCK_Y = [5, -15, 0.2, 1], 9.5


def test_n18_below_12_reverts_in_a_row_a_step_outside_the_bounds_is_reverted():
    learner, _ = stuck_learner(11)
    before = json.loads(state_json(learner))
    learner._update_rls(STUCK_X, STUCK_Y)
    after = learner.get_state()
    assert after["theta"] == before["theta"]
    assert after["P"] == before["P"]
    assert learner.get_excitation_diagnostics()["consecutiveReverts"] == 12
    assert learner.get_excitation_diagnostics()["boundedSteps"] == 0


def test_n19_after_12_reverts_in_a_row_the_step_is_shortened_to_the_bounds():
    learner, lines = stuck_learner(12)
    before = json.loads(state_json(learner))
    learner._update_rls(STUCK_X, STUCK_Y)
    after = learner.get_state()
    assert after["theta"] != before["theta"]
    assert BuildingModelLearner._theta_violations(after["theta"]) == []
    assert after["P"] != before["P"]
    excitation = learner.get_excitation_diagnostics()
    assert excitation["consecutiveReverts"] == 0
    assert excitation["boundedSteps"] == 1
    assert excitation["totalReverts"] == 0
    assert any(re.search(r"Bounded step \(α=0\.\d{3}\) after 12 reverts in a row", line) for line in lines)


def test_n20_bounded_steps_survives_a_round_trip_and_an_older_state_restores_it_as_0():
    learner, _ = stuck_learner(12)
    learner._update_rls(STUCK_X, STUCK_Y)
    copy = create_learner()
    copy.restore_state(json.loads(state_json(learner)))
    assert copy.get_excitation_diagnostics()["boundedSteps"] == 1
    older = json.loads(state_json(learner))
    assert older.pop("boundedSteps") == 1
    legacy = create_learner()
    legacy.restore_state(older)
    assert legacy.get_excitation_diagnostics()["boundedSteps"] == 0


def test_a5_the_configured_dynamic_p_int_wins_over_the_state():
    from_state = create_learner(enableDynamicPInt=True)
    from_state.restore_state({"theta": THETA, "P": IDENTITY, "sampleCount": 10, "lastMeasurement": None,
                              "enableDynamicPInt": False})
    assert from_state.get_state()["enableDynamicPInt"] is True
    legacy = create_learner(enableDynamicPInt=True)
    legacy.restore_state({"theta": THETA, "P": IDENTITY, "sampleCount": 10, "lastMeasurement": None})
    assert legacy.get_state()["enableDynamicPInt"] is True
