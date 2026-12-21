"""Port van test/unit/wind-correction.test.js (Modbus-service) en weighted-decision-maker.test.js (de hoofdrepo test
de Tuya-beslisser; de Modbus-versie verschilt daarvan alleen in commentaar). test/unit/aurora3/
weighted-decision-maker.test.js is dezelfde test op de Modbus-beslisser, die Aurora III ook gebruikt, en draait
daarmee hier ook."""
from __future__ import annotations

import asyncio
import math

from custom_components.adlar_heatpump.lib.modbus.adaptive.weighted_decision_maker import WeightedDecisionMaker
from custom_components.adlar_heatpump.lib.modbus.services.external_data_actions import ExternalDataActions
from custom_components.adlar_heatpump.lib.modbus.services.wind_correction_service import (
    WIND_REFERENCE_DEFAULT_KMH,
    WindCorrectionService,
    wind_correction_for,
    wind_sensitivity_from,
)

from custom_components.adlar_heatpump.lib.shared import node_compat

from .adaptive_helpers import TestDevice

RADIATOR_CURVE = {"atMinus15": 50, "atPlus15": 35}
CURVE_BASIS = {"value": 40, "source": "app_curve"}


def request(basis: dict | None = CURVE_BASIS) -> dict:
    return {"roomTarget": 21, "outdoorTemp": 1, "basis": basis, "appCurve": RADIATOR_CURVE}


def wind_service(wind: float | None = None, store: dict | None = None, **settings) -> WindCorrectionService:
    device = TestDevice({"wind_correction_enabled": True, "wind_max_correction": 3, **settings}, store=store,
                        capabilities=[], with_defaults=False)
    service = WindCorrectionService({"device": device})
    service.set_weather_forecast_service(type("F", (), {"get_current_wind_speed": lambda _s: wind})())
    return service


def test_wind_correction_for_is_zero_at_the_reference_positive_above_negative_below():
    base = {"referenceWind": 15, "beta": 0.004, "roomTarget": 21, "outdoorTemp": 1, "curveSlope": 0.5,
            "maxCorrection": 3}
    assert wind_correction_for({**base, "windSpeed": 15})["correction"] == 0
    above = wind_correction_for({**base, "windSpeed": 35})
    assert abs(above["outdoorShift"] - 1.6) < 1e-9
    assert abs(above["correction"] - 0.8) < 1e-9
    assert abs(wind_correction_for({**base, "windSpeed": 5})["correction"] + 0.4) < 1e-9


def test_wind_correction_for_is_limited_in_both_directions():
    base = {"referenceWind": 15, "beta": 0.01, "roomTarget": 21, "outdoorTemp": -9, "curveSlope": 1,
            "maxCorrection": 2}
    storm = wind_correction_for({**base, "windSpeed": 80})
    assert storm["correction"] == 2
    assert storm["capped"] is True
    assert wind_correction_for({**base, "windSpeed": 0, "referenceWind": 40})["correction"] == -2


def test_wind_correction_for_needs_heating_demand_slope_and_valid_input():
    base = {"windSpeed": 40, "referenceWind": 15, "beta": 0.01, "roomTarget": 21, "curveSlope": 0.5,
            "maxCorrection": 3}
    assert wind_correction_for({**base, "outdoorTemp": 22})["correction"] == 0
    assert wind_correction_for({**base, "outdoorTemp": 1, "curveSlope": 0})["correction"] == 0
    assert wind_correction_for({**base, "outdoorTemp": math.nan})["correction"] == 0


def test_wind_sensitivity_from_falls_back_to_medium():
    assert wind_sensitivity_from("low") == "low"
    assert wind_sensitivity_from("high") == "high"
    assert wind_sensitivity_from(None) == "medium"
    assert wind_sensitivity_from("storm") == "medium"


def test_no_correction_in_the_classic_mode_or_with_a_flat_basis():
    service = wind_service(40)
    classic = service.calculate_correction(request(None))
    assert classic["correction"] == 0
    assert classic["skipped"] == "classic_mode"
    assert service.calculate_correction(request({"value": 40, "source": "flat"}))["skipped"] == "flat_basis"


def test_switched_off_or_without_wind_data_gives_no_correction():
    assert wind_service(40, wind_correction_enabled=False).calculate_correction(request())["skipped"] == "disabled"
    assert wind_service(None).calculate_correction(request())["skipped"] == "no_wind_data"


def test_default_reference_until_24_hourly_means_then_their_average():
    early = wind_service(30, {"wind_reference_hours": [30] * 23}, wind_sensitivity="high").calculate_correction(
        request())
    assert early["referenceSource"] == "default"
    assert early["referenceWind"] == WIND_REFERENCE_DEFAULT_KMH
    assert abs(early["correction"] - 1.5) < 1e-9
    later = wind_service(30, {"wind_reference_hours": [30] * 24}, wind_sensitivity="high").calculate_correction(
        request())
    assert later["referenceSource"] == "measured"
    assert later["referenceWind"] == 30
    assert later["correction"] == 0


async def test_wind_from_an_action_is_used_immediately_and_expires(monkeypatch):
    now = 1_800_000_000_000
    monkeypatch.setattr(node_compat, "now_ms", lambda: now)
    device = TestDevice(capabilities=["adlar_external_wind_speed", "adlar_last_wind_received"])
    service = WindCorrectionService({"device": device})
    service.set_weather_forecast_service(type("F", (), {"get_current_wind_speed": lambda _s: 15})())

    async def unused(_value):
        raise AssertionError("Only wind input is expected")

    actions = ExternalDataActions(device, device.log, unused, unused)
    assert service.get_wind_speed() == 15
    await actions.receive_external_wind_data(25)
    assert service.get_wind_speed() == 25
    now += service.FLOW_CARD_TTL_MS
    assert service.get_wind_speed() == 15
    await service.destroy()


async def test_hourly_means_join_the_reference_window_at_most_7_days():
    service = wind_service(20, {"wind_reference_hours": [10] * 168})
    hour = 3_600_000
    service._record_wind_sample(20, 100 * hour + 60_000)
    service._record_wind_sample(40, 100 * hour + 120_000)
    service._record_wind_sample(0, 101 * hour + 60_000)
    await asyncio.sleep(0)
    hours = service._device.get_store_value("wind_reference_hours")
    assert len(hours) == 168
    assert hours[-1] == 30


async def test_the_old_alpha_learning_store_values_are_removed():
    service = wind_service(store={"wind_learned_alpha": 0.006, "wind_learning_count": 3})
    await asyncio.sleep(0)
    assert service._device.get_store_value("wind_learned_alpha") is None
    assert service._device.get_store_value("wind_learning_count") is None


# ── WeightedDecisionMaker ──

PRIORITIES = {"comfort": 0.6, "efficiency": 0.25, "cost": 0.15}
FULL_CONFIDENCE = {"copConfidence": 1.0, "buildingModelConfidence": 1.0, "priceDataAvailable": True}
NO_CONFIDENCE = {"copConfidence": 0.0, "buildingModelConfidence": 0.0, "priceDataAvailable": False}


def heating(adjustment: float) -> dict:
    return {"temperatureAdjustment": adjustment, "reason": "test PI", "priority": "medium", "controller": "heating"}


def cop(action: str, magnitude: float) -> dict:
    return {"action": action, "magnitude": magnitude, "reason": "test COP", "priority": "low"}


def price(action: str, magnitude: float, priority: str = "medium") -> dict:
    return {"action": action, "magnitude": magnitude, "reason": "test price", "priority": priority}


def test_comfort_contribution_is_invariant_under_optimizer_confidence():
    dm = WeightedDecisionMaker(PRIORITIES)
    full = dm.combine_actions_with_thermal(heating(2.0), None, None, None, FULL_CONFIDENCE, None)
    none = dm.combine_actions_with_thermal(heating(2.0), None, None, None, NO_CONFIDENCE, None)
    assert full["breakdown"]["comfort"] == none["breakdown"]["comfort"]
    assert abs(full["breakdown"]["comfort"] - 2.0 * 0.6) < 1e-9


def test_unavailable_optimizers_do_not_redistribute_weight_to_comfort():
    result = WeightedDecisionMaker(PRIORITIES).combine_actions_with_thermal(heating(1.0), None, None, None,
                                                                             NO_CONFIDENCE, None)
    weights = result["effectiveWeights"]
    assert abs(weights["comfort"] - 0.6) < 1e-9
    assert weights["efficiency"] == 0 and weights["cost"] == 0 and weights["thermal"] == 0
    assert abs(result["finalAdjustment"] - 0.6) < 1e-9


def test_optimizers_renormalize_within_their_own_budget():
    result = WeightedDecisionMaker(PRIORITIES).combine_actions_with_thermal(
        heating(0), cop("decrease", 1.0), price("maintain", 0),
        {"adjustment": 0.5, "reason": "thermal", "priority": "low"}, FULL_CONFIDENCE, None)
    w = result["effectiveWeights"]
    optimizer_sum = w["efficiency"] + w["cost"] + w["thermal"]
    assert abs(optimizer_sum - 0.4) < 1e-9
    assert abs(w["comfort"] + optimizer_sum - 1.0) < 1e-9


def test_cost_multiplier_shifts_weight_within_the_optimizer_budget():
    dm = WeightedDecisionMaker(PRIORITIES)
    normal = dm.combine_actions_with_thermal(heating(1.0), cop("decrease", 0.5), price("maintain", 0), None,
                                             FULL_CONFIDENCE, None)
    boosted = dm.combine_actions_with_thermal(heating(1.0), cop("decrease", 0.5), price("reduce", -1.0, "high"),
                                              None, FULL_CONFIDENCE, None)
    assert normal["effectiveWeights"]["comfort"] == boosted["effectiveWeights"]["comfort"]
    assert boosted["effectiveWeights"]["cost"] > normal["effectiveWeights"]["cost"]


def test_active_coast_displaces_and_zero_coast_adjust_does_not():
    dm = WeightedDecisionMaker(PRIORITIES)
    coast = {"adjustment": -1.2, "reason": "coast", "priority": "high", "strength": 0.8}
    active = dm.combine_actions_with_thermal(heating(1.0), None, None, None, FULL_CONFIDENCE, coast)
    assert abs(active["effectiveWeights"]["coast"] - 0.8) < 1e-9
    assert abs(active["effectiveWeights"]["comfort"] - 0.6 * 0.2) < 1e-9
    inactive = dm.combine_actions_with_thermal(heating(1.0), None, None, None, FULL_CONFIDENCE,
                                               {**coast, "adjustment": 0})
    assert inactive["effectiveWeights"]["coast"] == 0
    assert abs(inactive["effectiveWeights"]["comfort"] - 0.6) < 1e-9


def test_anchor_stays_0_6_when_a_thermal_priority_is_configured():
    result = WeightedDecisionMaker({**PRIORITIES, "thermal": 0.20}).combine_actions_with_thermal(
        heating(1.0), None, None, None, NO_CONFIDENCE, None)
    assert abs(result["effectiveWeights"]["comfort"] - 0.6) < 1e-9
    assert abs(result["finalAdjustment"] - 0.6) < 1e-9


def test_thermal_component_needs_a_building_model_confidence_of_at_least_half():
    thermal = {"adjustment": 0.5, "reason": "thermal boost", "priority": "medium"}
    low = {"copConfidence": 0, "buildingModelConfidence": 0.4, "priceDataAvailable": False}
    result = WeightedDecisionMaker(PRIORITIES).combine_actions_with_thermal(heating(0), None, None, thermal, low,
                                                                             None)
    assert result["effectiveWeights"]["thermal"] == 0
    assert result["finalAdjustment"] == 0


def test_thermal_excluded_gives_its_budget_to_price_and_cop():
    dm = WeightedDecisionMaker({**PRIORITIES, "thermal": 0.20})
    thermal = {"adjustment": 0.5, "reason": "thermal boost", "priority": "medium"}
    metrics = {"copConfidence": 0, "buildingModelConfidence": 1, "priceDataAvailable": True}
    with_thermal = dm.combine_actions_with_thermal(heating(0), None, price("reduce", -1), thermal, metrics, None)
    excluded = dm.combine_actions_with_thermal(heating(0), None, price("reduce", -1), thermal,
                                               {**metrics, "thermalExcluded": True}, None)
    assert with_thermal["effectiveWeights"]["thermal"] > 0
    assert excluded["effectiveWeights"]["thermal"] == 0
    assert excluded["breakdown"]["thermal"] == 0
    assert abs(excluded["effectiveWeights"]["cost"] - 0.4) < 1e-9
    assert "Thermal (0%): not used in the positional mode" in excluded["reasoning"]
