"""Port van test/unit/positional-pi-controller.test.js: positionele PI (integraal, grenzen, anti-windup),
presets per afgiftesysteem en de stooklijnbasis."""
from __future__ import annotations

import math

import pytest

from custom_components.adlar_heatpump.lib.shared.adaptive.positional_pi_controller import (
    APP_CURVE_DEFAULTS,
    CURVE_PRESETS,
    RECOMMENDATION_HYSTERESIS_C,
    ROOM_TARGET_SHIFT_LIMIT_C,
    ROOM_TARGET_SHIFT_RATE_C_PER_HOUR,
    PositionalPIController,
    app_curve_slope,
    app_curve_value,
    basis_feedforward,
    limit_target_shift,
    plausible_curve_value,
    resolve_basis,
    resolve_control_params,
    room_target_shift,
    round_recommendation,
)


def near(actual: float, expected: float) -> None:
    assert actual == pytest.approx(expected, abs=1e-9)


def free(error: float, **extra) -> dict:
    """Invoer voor een cyclus waarin niets het integreren tegenhoudt."""
    return {"error": error, "currentSetpoint": 35, "lastRecommendation": 35, "lastRawRecommendation": 35,
            "range": {"min": 20, "max": 60}, **extra}


def test_ki_is_kp_divided_by_ti_in_5_minute_cycles():
    near(PositionalPIController({"kp": 3, "tiHours": 3}).ki, 3 / 36)
    near(PositionalPIController({"kp": 3, "tiHours": 6}).ki, 3 / 72)


def test_output_is_kp_times_e_plus_i_with_the_integral_updated_first():
    step = PositionalPIController({"kp": 3, "tiHours": 3}).step(free(0.5))
    near(step["p"], 1.5)
    near(step["i"], (0.5 * 3) / 36)
    near(step["u"], 1.5 + (0.5 * 3) / 36)
    assert step["integrated"] is True
    assert step["holdReason"] is None


def test_integral_and_output_are_clamped():
    pi = PositionalPIController({"kp": 3, "tiHours": 0.1})
    for _ in range(200):
        step = pi.step(free(2))
    near(step["i"], 6)
    near(step["u"], 8)
    for _ in range(400):
        step = pi.step(free(-2))
    near(step["i"], -6)
    near(step["u"], -8)


def test_no_dead_zone_except_the_integration_threshold():
    pi = PositionalPIController({"kp": 3, "tiHours": 3})
    small = pi.step(free(0.1))
    assert small["holdReason"] == "small_error"
    near(small["u"], 0.3)
    assert pi.step(free(0.2))["integrated"] is True


def test_anti_windup_while_the_flow_lags_behind():
    pi = PositionalPIController({"kp": 3, "tiHours": 3})
    step = pi.step(free(1, currentSetpoint=40, lastRecommendation=38))
    assert step["holdReason"] == "flow_behind"
    near(step["i"], 0)
    assert pi.step(free(1, currentSetpoint=39, lastRecommendation=38))["integrated"] is True


def test_anti_windup_at_a_setpoint_limit_in_the_direction_of_the_error():
    pi = PositionalPIController({"kp": 3, "tiHours": 3})
    assert pi.step(free(1, lastRawRecommendation=61))["holdReason"] == "at_limit"
    assert pi.step(free(-1, lastRawRecommendation=19))["holdReason"] == "at_limit"
    assert pi.step(free(-1, lastRawRecommendation=61))["integrated"] is True


def test_the_caller_can_pause_the_integral():
    pi = PositionalPIController({"kp": 3, "tiHours": 3})
    for pause in ("coast", "defrost", "dhw"):
        step = pi.step(free(1, pause=pause))
        assert step["holdReason"] == pause
        near(step["i"], 0)


def test_restore_integral_clamps_and_output_does_not_integrate():
    pi = PositionalPIController({"kp": 3, "tiHours": 3})
    pi.restore_integral(10)
    near(pi.get_integral(), 6)
    pi.restore_integral(math.nan)
    near(pi.get_integral(), 0)
    pi.restore_integral(1)
    near(pi.output(0.5), 2.5)
    near(pi.get_integral(), 1)


def test_the_control_setting_selects_the_preset():
    assert resolve_control_params({"adaptive_control_mode": "positional_radiator", "adaptive_pos_kp": 5}) == {
        "mode": "positional", "emitter": "radiator", "source": "preset", "kp": 3, "tiHours": 3,
        "coastEnabled": False}
    assert resolve_control_params({"adaptive_control_mode": "positional_floor", "adaptive_coast_enabled": False}) == {
        "mode": "positional", "emitter": "floor", "source": "preset", "kp": 3, "tiHours": 6, "coastEnabled": False}
    assert resolve_control_params({"adaptive_control_mode": "positional_manual", "adaptive_pos_kp": 4,
                                   "adaptive_pos_ti": 1.5, "adaptive_coast_enabled": False}) == {
        "mode": "positional", "emitter": "manual", "source": "manual", "kp": 4, "tiHours": 1.5, "coastEnabled": False}


def test_classic_keeps_its_own_coast_switch():
    assert resolve_control_params({}) == {
        "mode": "classic", "emitter": "manual", "source": "manual", "kp": 3, "tiHours": 3, "coastEnabled": True}
    assert resolve_control_params({"adaptive_control_mode": "classic", "adaptive_coast_enabled": False}) == {
        "mode": "classic", "emitter": "manual", "source": "manual", "kp": 3, "tiHours": 3, "coastEnabled": False}
    assert resolve_control_params({"adaptive_control_mode": "positional"})["mode"] == "classic"


def test_app_curve_runs_through_the_two_points():
    near(app_curve_value(40, 25, -15), 40)
    near(app_curve_value(40, 25, 15), 25)
    near(app_curve_value(40, 25, 0), 32.5)


def test_curve_presets_per_emitter_and_the_generic_default():
    assert CURVE_PRESETS["radiator"] == {"atMinus15": 50, "atPlus15": 35}
    assert CURVE_PRESETS["floor"] == {"atMinus15": 35, "atPlus15": 27}
    assert APP_CURVE_DEFAULTS == {"atMinus15": 45, "atPlus15": 30}
    near(app_curve_value(50, 35, 0), 42.5)
    near(app_curve_value(35, 27, 0), 31)


def test_basis_heat_pump_curve_app_curve_or_flat_fallback():
    inputs = {"curveSource": "auto", "heatPumpCurve": 36, "appCurve": {"atMinus15": 40, "atPlus15": 25},
              "outdoorTemp": 0, "flatBasis": 38}
    assert resolve_basis(inputs) == {"value": 36, "source": "heat_pump_curve"}
    assert resolve_basis({**inputs, "heatPumpCurve": 3.6}) == {"value": 32.5, "source": "app_curve"}
    assert resolve_basis({**inputs, "curveSource": "app"}) == {"value": 32.5, "source": "app_curve"}
    assert resolve_basis({**inputs, "curveSource": "app", "outdoorTemp": None}) == {"value": 38, "source": "flat"}
    assert resolve_basis({**inputs, "heatPumpCurve": None, "outdoorTemp": None}) == {"value": 38, "source": "flat"}
    assert resolve_basis({**inputs, "heatPumpCurve": None, "outdoorTemp": None, "flatBasis": None}) is None
    assert plausible_curve_value(80) is None


def test_the_room_target_shift_moves_at_most_0_24_per_hour():
    five_min = 5 * 60 * 1000
    assert ROOM_TARGET_SHIFT_RATE_C_PER_HOUR == 0.24
    near(limit_target_shift(-0.28, 0.45, five_min), 0.43)
    near(limit_target_shift(0.45, 0, five_min), 0.02)
    near(limit_target_shift(0.01, 0, five_min), 0.01)
    near(limit_target_shift(0, 0.015, five_min), 0)
    near(limit_target_shift(-0.28, 0.45, 10 * 60 * 1000), 0.41)
    shift = 0.45
    for _ in range(12):
        shift = limit_target_shift(-0.28, shift, five_min)
    near(shift, 0.21)
    for _ in range(36):
        shift = limit_target_shift(-0.28, shift, five_min)
    near(shift, -0.28)
    assert limit_target_shift(math.nan, 0.3, five_min) == 0
    assert limit_target_shift(0.4, math.nan, five_min) == 0.4
    assert limit_target_shift(0.4, 0, 0) == 0.4


def test_price_and_cop_shift_the_room_target_and_the_basis_follows():
    near(room_target_shift({"efficiency": -0.1, "cost": -0.3}), -0.4)
    assert ROOM_TARGET_SHIFT_LIMIT_C == 1.5
    near(room_target_shift({"efficiency": 2, "cost": 1}), 1.5)
    near(room_target_shift({"efficiency": -2, "cost": -1}), -1.5)
    assert room_target_shift({"efficiency": math.nan, "cost": 0}) == 0

    near(app_curve_slope({"atMinus15": 50, "atPlus15": 35}), 0.5)
    near(app_curve_slope({"atMinus15": 35, "atPlus15": 27}), 8 / 30)
    assert app_curve_slope({"atMinus15": 30, "atPlus15": 35}) == 0
    assert app_curve_slope({"atMinus15": 200, "atPlus15": 20}) == 3

    app_curve = {"atMinus15": 50, "atPlus15": 35}
    near(basis_feedforward(-0.4, {"value": 40, "source": "app_curve"}, app_curve), -0.6)
    near(basis_feedforward(-0.4, {"value": 40, "source": "heat_pump_curve"}, app_curve), -0.6)
    near(basis_feedforward(-0.4, {"value": 40, "source": "flat"}, app_curve), -0.4)


def test_the_recommendation_keeps_its_value_until_0_75_away():
    assert RECOMMENDATION_HYSTERESIS_C == 0.75
    previous = 41
    for raw in (41.4, 41.6, 41.3, 41.7, 41.4, 41.74):
        previous = round_recommendation(raw, previous)
        assert previous == 41, raw
    assert round_recommendation(41.75, 41) == 42
    assert round_recommendation(41.4, 42) == 42
    assert round_recommendation(41.25, 42) == 41
    assert round_recommendation(40.26, 41) == 41
    assert round_recommendation(40.25, 41) == 40


def test_a_real_step_is_followed_at_once():
    assert round_recommendation(44.2, 41) == 44
    assert round_recommendation(36.6, 41) == 37


def test_without_a_previous_recommendation_it_rounds():
    assert round_recommendation(41.6, None) == 42
    assert round_recommendation(41.6, math.nan) == 42
    assert round_recommendation(41.6, 41, 0.5) == 42
    assert round_recommendation(41.6, 41, 1) == 41
