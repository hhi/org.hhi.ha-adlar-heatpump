"""Port van test/unit/building-model-fase3.test.js (ADR-062 fase 3): P volgt de stap van θ (B13), instellingen zijn
leidend (A5), lokale tijd en zonnetijd (F2/F3) en de mijlpaal van 70% (A6)."""
from __future__ import annotations

from datetime import UTC, datetime

from custom_components.adlar_heatpump.lib.shared.adaptive.building_model_learner import BuildingModelLearner
from custom_components.adlar_heatpump.lib.shared.utils.time_format import get_solar_hour, get_zoned_hour

from .adaptive_helpers import TestDevice, make_building_model


def diag(v: float) -> list[list[float]]:
    return [[v if i == j else 0 for j in range(4)] for i in range(4)]


def create_learner(**overrides) -> BuildingModelLearner:
    return BuildingModelLearner({"forgettingFactor": 0.999, "initialCovariance": 100,
                                 "minSamplesForConfidence": 288, "buildingProfile": "average",
                                 "enableDynamicPInt": False, **overrides})


def classic_p(p: list[list[float]], x: list[float], lam: float) -> list[list[float]]:
    """De vroegere covariantie-update (P − K·Xᵀ·P) / λ met dezelfde PSD-projectie."""
    px = [sum(v * x[j] for j, v in enumerate(row)) for row in p]
    den = lam + sum(v * px[i] for i, v in enumerate(x))
    k = [v / den for v in px]
    xtp = [sum(x[i] * p[i][j] for i in range(4)) for j in range(4)]
    out = [[(p[i][j] - k[i] * xtp[j]) / lam for j in range(4)] for i in range(4)]
    return BuildingModelLearner._project_covariance(out)


def rls_step(p: list[list[float]], dy: float) -> tuple[BuildingModelLearner, list[list[float]]]:
    learner = create_learner()
    learner._p = [list(row) for row in p]
    x = [2, -15, 0, 1]
    learner._update_rls(x, sum(t * x[i] for i, t in enumerate(learner._theta)) + dy)
    return learner, classic_p(p, x, learner._lambda)


def test_b13_without_a_shortened_step_the_joseph_form_equals_the_former_update():
    learner, expected = rls_step(diag(1e-3), 0.001)
    assert learner._rate_limit_activations == 0
    for i in range(4):
        for j in range(4):
            assert abs(learner._p[i][j] - expected[i][j]) < 1e-12, (i, j)


def test_b13_a_rate_limited_component_keeps_more_uncertainty():
    learner, expected = rls_step(diag(1e-3), 0.5)
    assert learner._rate_limit_activations == 1
    assert learner._p[1][1] > expected[1][1] + 1e-6


def test_a5_the_forgetting_factor_can_be_set_directly_with_the_clamp():
    learner = create_learner()
    learner.set_forgetting_factor(0.9992)
    assert learner._lambda == 0.9992
    learner.set_forgetting_factor(0.9)
    assert learner._lambda == 0.9985


def test_a5_switching_dynamic_p_int_soft_resets_unless_the_caller_resets_itself():
    learner = create_learner()
    learner._sample_count = 100
    assert learner.set_dynamic_p_int(False, "average") is False
    assert learner._sample_count == 100
    assert learner.set_dynamic_p_int(True, "average") is True
    assert learner._sample_count == 50
    assert learner.set_dynamic_p_int(False, "average", False) is True
    assert learner._sample_count == 50
    assert learner.get_state()["enableDynamicPInt"] is False


def test_f2_the_p_int_windows_use_the_wall_clock_of_the_timezone():
    at = int(datetime(2026, 10, 24, 17, 30, tzinfo=UTC).timestamp() * 1000)  # 19:30 Amsterdam, 17:30 UTC
    amsterdam = create_learner(enableDynamicPInt=True, timeZone="Europe/Amsterdam").p_int_multiplier_at(at)
    assert abs(amsterdam - 1.8) < 1e-9
    assert abs(create_learner(enableDynamicPInt=True, timeZone="UTC").p_int_multiplier_at(at) - 1.0) < 1e-9


def test_f2_f3_zoned_hour_and_mean_solar_time():
    assert get_zoned_hour(datetime(2026, 10, 24, 18, 30, tzinfo=UTC), "Europe/Amsterdam") == 20.5
    assert get_zoned_hour(datetime(2026, 12, 24, 18, 30, tzinfo=UTC), "Europe/Amsterdam") == 19.5
    assert abs(get_solar_hour(datetime(2026, 10, 24, 11, 40, tzinfo=UTC), 5) - 12) < 1e-9
    assert abs(get_solar_hour(datetime(2026, 10, 24, 23, 30, tzinfo=UTC), 15) - 0.5) < 1e-9


def create_service(store: dict | None = None):
    device = TestDevice(store=store, capabilities=[], with_defaults=False)
    service = make_building_model(device, enableDynamicPInt=False)
    return service, device


def with_confidence(service, confidence: float) -> None:
    model = service._learner.get_model()
    service._learner.get_model = lambda: {**model, "confidence": confidence}


def milestones(device: TestDevice) -> list[dict]:
    return [t for t in device.triggers if t["id"] == "learning_milestone_reached"]


async def test_a6_the_milestone_fires_once_when_the_confidence_crosses_70():
    service, device = create_service()
    service._last_confidence = 60
    with_confidence(service, 72)
    await service._update_model_capabilities()
    with_confidence(service, 73)
    await service._update_model_capabilities()
    assert len(milestones(device)) == 1
    assert device.get_store_value("building_model_milestone_70") is True
    service._last_confidence = 60
    await service._update_model_capabilities()
    assert len(milestones(device)) == 1


async def test_a6_a_restored_model_above_70_does_not_fire_and_a_soft_reset_clears_the_flag():
    service, device = create_service({"building_model_milestone_70": True})
    service._last_confidence = 95
    with_confidence(service, 95)
    await service._update_model_capabilities()
    assert milestones(device) == []
    await service.soft_reset("average")
    assert device.get_store_value("building_model_milestone_70") is False
