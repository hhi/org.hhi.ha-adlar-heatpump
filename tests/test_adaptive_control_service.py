"""Port van test/unit/adaptive-control-service.test.js naar de Modbus-service. De hoofdrepo test de Tuya-service; de
gevallen gelden ook voor Aurora II, met één verschil: de harde bovengrens is hier ADAPTIVE_MAX_SETPOINT (60 °C)
in plaats van 65 °C."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from custom_components.adlar_heatpump.lib.modbus.constants_data import DEVICE_CONSTANTS
from custom_components.adlar_heatpump.lib.shared.adaptive.building_model_learner import BUILDING_PROFILES

from .adaptive_helpers import TestDevice, make_service


class Stub(SimpleNamespace):
    """Een nagemaakt onderdeel: alleen de genoemde methoden."""


SETTINGS = {"adaptive_min_setpoint": 18, "adaptive_cooldown_hysteresis": 0.3, "adaptive_cooldown_offset": 1.0,
            "adaptive_cooldown_strength": 0.8, "adaptive_cooldown_max_cycles": 24, "price_optimizer_enabled": False,
            "cop_optimizer_enabled": False, "wind_correction_enabled": False, "enable_weather_forecast": False}
CAPABILITIES = {"target_temperature": 35, "target_temperature.indoor": 20, "measure_temperature.outlet": 43.5,
                "adlar_simulated_target": 35}


def create_device(**settings) -> TestDevice:
    device = TestDevice({**SETTINGS, **settings}, capabilities=list(CAPABILITIES), with_defaults=False)
    device._values.update(CAPABILITIES)
    device.get_outdoor_temperature_with_fallback = lambda: 5
    return device


async def _noop(*_args, **_kwargs):
    return None


def decision(final: float, comfort: float | None = None, cost: float = 0, cost_weight: float = 0) -> dict:
    return {"finalAdjustment": final, "priority": "medium", "reasoning": ["test decision"],
            "breakdown": {"comfort": final if comfort is None else comfort, "efficiency": 0, "cost": cost,
                          "thermal": 0, "coast": 0, "wind": 0},
            "effectiveWeights": {"comfort": 0.6, "efficiency": 0, "cost": cost_weight, "thermal": 0, "coast": 0}}


def create_service(device: TestDevice, adjustments: list[float] | None = None, indoor: float = 20):
    service = make_service(device)
    service._is_enabled = True
    service._external_temperature = Stub(get_indoor_temperature=lambda: indoor, get_indoor_staleness=lambda: "fresh")
    service._weather_forecast = Stub(get_temp_at=lambda *_a: None, is_location_user_set=lambda: False,
                                     has_fresh_forecast=lambda: True, update_forecast=_noop,
                                     calculate_advice=lambda *_a: None)

    async def status():
        return {"enabled": False, "confidence": 0}  # de echte status heeft altijd "enabled"

    service._building_model = Stub(
        get_diagnostic_status=status,
        get_learner=lambda: Stub(get_model=lambda: {"C": 15, "UA": 0.3, "g": 0.5, "pInt": 0.3, "tau": 50,
                                                    "confidence": 0}),
        calculate_thermal_adjustment=lambda *_a, **_k: {"adjustment": 0, "reason": "test thermal",
                                                        "priority": "low"},
        apply_learning_settings=_noop)
    service._energy_optimizer = Stub(get_price_data=lambda: [], calculate_action=lambda *_a, **_k: None,
                                     set_thermal_capacity=lambda *_a: None)
    service._wind_correction = Stub(calculate_correction=lambda *_a, **_k: {
        "correction": 0, "windSpeed": 0, "deltaT": 0, "alpha": 0, "alphaSource": "test", "capped": False})
    service._cop_optimizer = Stub(
        calculate_action=lambda *_a, **_k: None, add_measurement=lambda *_a, **_k: None,
        get_diagnostics=lambda: {"samplesCollected": 0, "historyCapacity": 1000, "fillPercentage": 0,
                                 "bucketsLearned": 0, "bucketDetails": [], "configuration": {
                                     "minAcceptableCOP": 2.5, "targetCOP": 3.5, "strategy": "balanced",
                                     "tempRange": "test"}})
    sequence = adjustments or [0]
    counter = {"i": 0}

    def combine(*_args, **_kwargs):
        final = sequence[min(counter["i"], len(sequence) - 1)]
        counter["i"] += 1
        return decision(final)

    service._decision_maker = Stub(combine_actions_with_thermal=combine)
    return service


def set_value(device: TestDevice, capability: str, value) -> None:
    device._values[capability] = value


# ── Klassiek: accumulator en verrekening ──

async def test_accumulates_fractional_advice_and_settles_applied_recommendations():
    device = create_device()
    service = create_service(device, [0.4, 0.4, 0])
    await service.execute_control_cycle()
    assert abs(service._accumulated_adjustment - 0.4) < 1e-9
    assert service._last_recommended_temp == 35
    await service.execute_control_cycle()
    assert abs(service._accumulated_adjustment - 0.8) < 1e-9
    assert service._last_recommended_temp == 36
    assert device.get_capability_value("adlar_simulated_target") == 36
    set_value(device, "target_temperature", 36)
    await service.execute_control_cycle()
    assert abs(service._accumulated_adjustment + 0.2) < 1e-9


async def test_leaves_the_accumulator_untouched_on_manual_setpoint_changes():
    device = create_device()
    service = create_service(device)
    service._accumulated_adjustment = 1.2
    service._last_observed_setpoint = 35
    service._last_recommended_temp = 36
    set_value(device, "target_temperature", 38)
    await service.execute_control_cycle()
    assert abs(service._accumulated_adjustment - 1.2) < 1e-9


def test_coast_helpers_enforce_activation_step_limit_and_exits():
    device = create_device()
    service = create_service(device)
    service._record_indoor_temp(21.35)
    assert service._is_cooldown_confirmed(21.35, 21.0) is False
    service._record_indoor_temp(21.42)
    assert service._is_cooldown_confirmed(21.42, 21.0) is True
    set_value(device, "target_temperature", 45)
    set_value(device, "measure_temperature.outlet", 60)
    coast = service._compute_coast_adjustment(45)
    assert -1.5 <= coast["adj"] <= 0
    assert service._is_cooldown_exit_condition(21.1, 21.0) is True
    service._indoor_temp_history = [21.6, 21.4, 21.2]
    assert service._is_stale_coast(-0.2) is True
    assert service._is_stale_coast(-0.8) is False


async def test_caps_recommendations_at_adaptive_max_setpoint():
    device = create_device(adaptive_max_setpoint=36)
    service = create_service(device, [2, 0])
    await service.execute_control_cycle()
    assert service._last_recommended_temp == 36
    assert device.get_capability_value("adlar_simulated_target") == 36


async def test_falls_back_to_the_hard_maximum_without_adaptive_max_setpoint():
    hard_max = DEVICE_CONSTANTS["ADAPTIVE_MAX_SETPOINT"]
    device = create_device()
    set_value(device, "target_temperature", hard_max - 1)
    service = create_service(device, [2, 0])
    await service.execute_control_cycle()
    assert service._last_recommended_temp == hard_max


async def test_passes_a_changed_adaptive_max_setpoint_to_the_cop_optimizer():
    service = create_service(create_device())
    received: list[float] = []
    service._cop_optimizer.update_max_supply_temp = received.append
    await service.on_settings({}, {"adaptive_max_setpoint": 32}, ["adaptive_max_setpoint"])
    await service.on_settings({}, {"adaptive_max_setpoint": 65}, ["adaptive_max_setpoint"])
    assert received == [32, 55]


# ── Positionele stand (ADR-065) ──

def pass_through(heating, *_rest, **_kwargs) -> dict:
    comfort = ((heating or {}).get("temperatureAdjustment") or 0) * 0.6
    return decision(comfort)


def create_positional_service(device: TestDevice, indoor: float):
    if device.get_setting("adaptive_control_mode") is None:
        device._settings["adaptive_control_mode"] = "positional_manual"
    service = create_service(device, indoor=indoor)
    service._decision_maker = Stub(get_comfort_anchor=lambda: 0.6, combine_actions_with_thermal=pass_through)
    return service


async def test_positional_advice_is_basis_plus_pi_output_without_the_accumulator():
    device = create_device(adaptive_control_mode="positional_radiator")
    service = create_positional_service(device, 19.5)
    service._get_effective_outdoor_temp = _noop  # geen buitentemperatuur: vlakke basis
    await service.execute_control_cycle()
    # vlakke basis = setpoint 35 bij activeren; u = 3·0,5 + 0,5·3/36 ≈ 1,54 → 36,54 → 37
    assert service._last_recommended_temp == 37
    assert device.get_capability_value("adlar_simulated_target") == 37
    assert device.get_store_value("adaptive_positional_flat_basis") == 35
    assert abs(device.get_store_value("adaptive_positional_integral") - (0.5 * 3) / 36) < 1e-9
    assert service._accumulated_adjustment == 0


async def test_switching_from_classic_to_positional_resets_the_accumulator():
    device = create_device()
    service = create_service(device, [0.4])
    await service.execute_control_cycle()
    assert service._accumulated_adjustment > 0.39
    device._settings["adaptive_control_mode"] = "positional_manual"
    service._decision_maker = Stub(get_comfort_anchor=lambda: 0.6, combine_actions_with_thermal=pass_through)
    await service.execute_control_cycle()
    assert service._accumulated_adjustment == 0
    assert device.get_store_value("adaptive_accumulated_adjustment") == 0
    assert device.get_store_value("adaptive_control_mode_last") == "positional"


async def test_both_presets_keep_coast_off_and_manual_follows_the_coast_switch():
    for emitter, expected in (("radiator", False), ("floor", False), ("manual", True)):
        device = create_device(adaptive_control_mode=f"positional_{emitter}")
        service = create_positional_service(device, 21.5)
        for _ in range(3):
            await service.execute_control_cycle()
        assert service._coast_active is expected, emitter


APP_CURVE = {"adaptive_curve_source": "app", "adaptive_curve_at_minus15": 40, "adaptive_curve_at_plus15": 25}


async def test_the_app_heating_curve_as_basis():
    service = create_positional_service(create_device(**APP_CURVE), 20)
    await service.execute_control_cycle()
    assert service._last_recommended_temp == 30  # buiten 5 °C: 40 − 0,5·20
    assert service._last_basis["source"] == "app_curve"


def price_decision_maker(cost: float, calls: list[dict]) -> Stub:
    def combine(heating, _cop, _price, thermal, metrics, *_rest, **_kwargs):
        calls.append({"heating": heating, "thermal": thermal, "metrics": metrics})
        comfort = ((heating or {}).get("temperatureAdjustment") or 0) * 0.6
        return decision(comfort + cost, comfort=comfort, cost=cost, cost_weight=0.4)

    return Stub(get_comfort_anchor=lambda: 0.6, combine_actions_with_thermal=combine)


async def test_price_shifts_the_room_target_the_basis_follows_and_the_thermal_component_stays_out():
    device = create_device(**APP_CURVE)
    service = create_positional_service(device, 20)
    calls: list[dict] = []
    service._decision_maker = price_decision_maker(-0.4, calls)
    await service.execute_control_cycle()
    # ADR-067 D10: een nieuwe verschuiving nadert met 0,24 °C per uur
    assert abs(service._last_target_shift + 0.02) < 1e-9
    assert abs(service._last_feedforward + 0.03) < 1e-9
    service._last_target_shift = -0.4
    service._last_recommended_temp = None
    service._last_raw_recommendation = None
    await device.set_store_value("adaptive_positional_integral", 0)
    service._positional_pi.reset()
    calls.clear()
    await service.execute_control_cycle()
    # basis 30; ruimtedoel 20 − 0,4: P −1,2, I −0,4·3/36; de basis volgt −0,6 → 28,17 → 28
    assert service._last_recommended_temp == 28
    assert abs(service._last_target_shift + 0.4) < 1e-9
    assert abs(service._last_feedforward + 0.6) < 1e-9
    assert abs(device.get_store_value("adaptive_positional_integral") + (0.4 * 3) / 36) < 1e-9
    assert len(calls) == 2
    assert calls[0]["heating"] is None
    assert all(c["thermal"] is None and c["metrics"].get("thermalExcluded") is True for c in calls)
    control = service._get_control_diagnostics()
    assert control["targetShift"] == -0.4
    assert control["feedforward"] == -0.6


async def test_classic_keeps_the_optimizers_on_the_recommendation_and_the_thermal_component():
    service = create_service(create_device())
    calls: list[dict] = []
    service._decision_maker = price_decision_maker(-0.4, calls)
    await service.execute_control_cycle()
    assert len(calls) == 1
    assert calls[0]["thermal"] is not None
    assert "thermalExcluded" not in calls[0]["metrics"]
    assert service._last_target_shift == 0


async def test_model_parameters_reach_the_price_optimizer_only_from_50_percent_confidence():
    for confidence, expected_c in ((30, BUILDING_PROFILES["average"]["C"]), (80, 15)):
        service = create_service(create_device())

        async def status(confidence=confidence):
            return {"enabled": False, "confidence": confidence}

        service._building_model.get_diagnostic_status = status
        capacity: list[float] = []
        service._energy_optimizer.set_thermal_capacity = capacity.append
        await service.execute_control_cycle()
        assert capacity[-1] == expected_c, confidence


async def test_choosing_a_positional_preset_prefills_the_app_curve_until_the_user_sets_it():
    device = create_device()
    # Zoals de hoofdrepo-test: het uitgestelde opslaan (setTimeout) draait meteen
    device.homey.set_timeout = lambda fn, _ms: fn()
    service = create_service(device)

    async def on_settings(new: dict, changed: list[str]) -> None:
        await service.on_settings({}, new, changed)
        await asyncio.sleep(0)

    await on_settings({"adaptive_control_mode": "positional_floor"}, ["adaptive_control_mode"])
    assert device.get_setting("adaptive_curve_at_minus15") == 35
    assert device.get_setting("adaptive_curve_at_plus15") == 27
    await on_settings({"adaptive_control_mode": "positional_radiator"}, ["adaptive_control_mode"])
    assert device.get_setting("adaptive_curve_at_minus15") == 50
    await on_settings({"adaptive_curve_at_minus15": 55}, ["adaptive_curve_at_minus15"])
    device._settings["adaptive_curve_at_minus15"] = 55
    await on_settings({"adaptive_control_mode": "positional_floor"}, ["adaptive_control_mode"])
    assert device.get_setting("adaptive_curve_at_minus15") == 55
    assert device.get_store_value("adaptive_curve_user_set") is True


async def test_the_cop_optimizer_gets_the_cop_of_the_day_not_the_cop_of_the_moment():
    device = create_device(cop_optimizer_enabled=True)
    service = create_service(device, [0, 0, 0])

    async def outdoor():
        return 5

    service._get_effective_outdoor_temp = outdoor
    calls: list[tuple] = []

    def calculate(*args, **_kwargs):
        calls.append(args)

    service._cop_optimizer.calculate_action = calculate
    await service.execute_control_cycle()  # nog niets berekend
    set_value(device, "adlar_cop", 1.5)  # net gestart
    set_value(device, "adlar_cop_daily", 3.4)
    await service.execute_control_cycle()
    set_value(device, "adlar_cop", 0)  # compressor uit
    await service.execute_control_cycle()
    assert [args[:2] for args in calls] == [(0, 5), (3.4, 5), (3.4, 5)]
