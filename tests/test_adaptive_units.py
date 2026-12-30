"""Ports van de hoofdrepo-tests voor de adaptieve regeling van de Modbus-driver (fase 4).

Per bestand van de hoofdrepo een blok. De hoofdrepo test soms ook de Tuya- of Aurora III-versie; hier alleen de
Modbus-versie en de gedeelde modules. Waar de hoofdrepo een nagemaakt ``this`` gebruikt, draait hier de echte service
op een HomeyDevice (tests/adaptive_helpers.py).
"""
from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.adlar_heatpump.drivers.intelligent_heatpump_modbus.device import AdlarModbusDevice
from custom_components.adlar_heatpump.homey.device import SettingsError
from custom_components.adlar_heatpump.lib.modbus.adaptive.heating_controller import HeatingController
from custom_components.adlar_heatpump.lib.modbus.services.adaptive_control_service import AdaptiveControlService
from custom_components.adlar_heatpump.lib.modbus.services.service_coordinator import ServiceCoordinator
from custom_components.adlar_heatpump.lib.shared.adaptive.optimizer_settings import (
    resolve_cop_min_acceptable,
    resolve_cop_optimizer_settings,
    resolve_cop_strategy,
    resolve_cop_target,
    resolve_max_pre_heat_offset,
)
from custom_components.adlar_heatpump.lib.shared.adaptive.pi_controller_settings import (
    resolve_pi_controller_settings,
    resolve_pi_deadband,
    resolve_pi_ki,
    resolve_pi_kp,
)
from custom_components.adlar_heatpump.lib.shared.adaptive.positional_pi_controller import (
    FIXED_CURVES,
    diy_curve_to_app_curve,
    fixed_curve_for,
)

from custom_components.adlar_heatpump.settings_data import SETTING_DEFAULTS

from .adaptive_helpers import TestDevice, make_service

HOOFDREPO = Path(__file__).resolve().parent.parent / "build" / "hoofdrepo"


# ── test/unit/setpoint-range.test.js (resolver en klem van de adaptieve regeling) ──

def _coordinator(mode: int, limits: dict | None) -> ServiceCoordinator:
    coordinator = object.__new__(ServiceCoordinator)
    coordinator.device = SimpleNamespace(get_capability_value=lambda _cap: mode)
    coordinator._latest_snapshot = (SimpleNamespace(control=SimpleNamespace(heatingLimits=limits))
                                    if limits is not False else None)
    return coordinator


def test_resolver_passes_the_heat_pump_limits_for_heating_and_floor_heating():
    for mode, capability in ((1, "target_temperature"), (3, "target_temperature.floor")):
        setpoint = _coordinator(mode, {"min": 15, "max": 50})._resolve_adaptive_setpoint()
        assert setpoint["capability"] == capability
        assert setpoint["heatPumpLimits"] == {"min": 15, "max": 50}
    assert _coordinator(1, False)._resolve_adaptive_setpoint()["heatPumpLimits"] is None  # nog geen momentopname


def _clamp(settings: dict, active: dict, value: float) -> float:
    service = make_service(TestDevice(settings))
    for key in ("adaptive_min_setpoint", "adaptive_max_setpoint"):
        if key not in settings:
            service._device._settings[key] = None
    service._active_setpoint = active
    return service._clamp_recommendation(value)


def test_clamps_recommendations_to_the_configured_minimum_and_maximum():
    settings = {"adaptive_min_setpoint": 25, "adaptive_max_setpoint": 32}
    floor = {"min": 20, "max": 60}
    assert _clamp(settings, floor, 44) == 32
    assert _clamp(settings, floor, 20) == 25
    assert _clamp(settings, floor, 29) == 29


def test_keeps_the_active_setpoint_range_and_the_hard_maximum_as_outer_limits():
    assert _clamp({"adaptive_max_setpoint": 60}, {"min": 20, "max": 45}, 50) == 45
    assert _clamp({}, {"min": 20, "max": 60}, 70) == 60


def test_keeps_recommendations_within_the_heat_pumps_own_heating_limits():
    floor = {"min": 20, "max": 60, "heatPumpLimits": {"min": 15, "max": 50}}
    assert _clamp({"adaptive_min_setpoint": 18, "adaptive_max_setpoint": 60}, floor, 55) == 50
    assert _clamp({"adaptive_min_setpoint": 25, "adaptive_max_setpoint": 32}, floor, 44) == 32
    assert _clamp({"adaptive_min_setpoint": 18}, {**floor, "heatPumpLimits": None}, 55) == 55


# ── test/unit/diy-app-curve.test.js ───────────────────────────────────────────

def test_the_diy_curve_converts_to_the_two_app_curve_values():
    assert diy_curve_to_app_curve(-0.5, 55) == {"atMinus15": 55, "atPlus15": 40}
    assert diy_curve_to_app_curve(-0.3, 45) == {"atMinus15": 45, "atPlus15": 36}
    assert diy_curve_to_app_curve(-0.35, 52.4) == {"atMinus15": 52, "atPlus15": 42}


def test_a_slope_that_is_not_negative_counts_as_leftover_values():
    assert diy_curve_to_app_curve(0, 40) is None
    assert diy_curve_to_app_curve(0.5, 40) is None
    assert diy_curve_to_app_curve(math.nan, 40) is None


def test_values_outside_the_app_curve_settings_are_rejected():
    assert diy_curve_to_app_curve(-5, 55) is None
    assert diy_curve_to_app_curve(-0.5, 70) is None
    assert diy_curve_to_app_curve(-0.1, 55) is None
    assert diy_curve_to_app_curve(-0.3, 20) is None


def test_coordinator_pending_null_or_values():
    def read(snapshot, polled):
        coordinator = object.__new__(ServiceCoordinator)
        coordinator._latest_snapshot = snapshot
        coordinator._diy_polled = polled
        return coordinator.get_diy_app_curve()

    assert read(None, False) == "pending"
    assert read(SimpleNamespace(diy=None), True) is None
    assert read(SimpleNamespace(diy=SimpleNamespace(active=False, slopeK=-0.5, interceptB=55)), True) == {
        "atMinus15": 55, "atPlus15": 40}


def test_adaptive_control_diy_uses_the_diy_curve_other_ids_the_fixed_curves():
    def pick(curve_id, diy):
        return make_service(resolveDiyAppCurve=lambda: diy)._fixed_curve_from(curve_id)

    assert pick("diy", {"atMinus15": 55, "atPlus15": 40}) == {"atMinus15": 55, "atPlus15": 40}
    assert pick("diy", "pending") is None
    assert pick("diy", None) is None
    assert pick("hh1", None) == FIXED_CURVES["hh1"]
    assert pick("none", None) is None


def _modbus_device(diy_curve) -> AdlarModbusDevice:
    device = AdlarModbusDevice(name="test", settings=dict(SETTING_DEFAULTS), store={}, save_store=lambda _v: None,
                               get_timezone=lambda: "Europe/Amsterdam", initial_capabilities=[])
    device.coordinator = SimpleNamespace(get_diy_app_curve=lambda: diy_curve)
    return device


def test_device_saving_diy_is_rejected_while_the_curve_is_not_read_or_not_usable():
    for curve, key in (("pending", "diy_curve_not_read"), (None, "diy_curve_unusable")):
        with pytest.raises(SettingsError) as err:
            _modbus_device(curve).validate_settings({"adaptive_curve_fixed": "diy"}, ["adaptive_curve_fixed"])
        assert err.value.key == key
        assert "L28" in str(err.value)  # de Engelse tekst uit de locales


@pytest.mark.skipif(not HOOFDREPO.is_dir(), reason="build/hoofdrepo ontbreekt (sh tools/hoofdrepo.sh)")
def test_the_error_texts_exist_in_all_four_languages():
    for lang in ("en", "nl", "de", "fr"):
        locale = json.loads((HOOFDREPO / "locales" / f"{lang}.json").read_text())
        assert locale["errors"]["diy_curve_not_read"]
        assert locale["errors"]["diy_curve_unusable"]


# ── test/unit/fixed-curve.test.js ─────────────────────────────────────────────

# Trappen uit de handleiding (§4.10.1): koud, mild, buitentemperatuur waar het koude en het milde vlakke deel eindigt
STAIRCASES = {
    "hh1": (55, 50, -17, 15), "hh2": (55, 45, -19, 17), "hh3": (55, 40, -19, 18), "hh4": (50, 45, -18, 17),
    "hh5": (50, 40, -19, 17), "hh6": (45, 40, -18, 15), "hh7": (45, 35, -19, 17), "hh8": (40, 35, -17, 15),
    "hl1": (38, 32, -17, 16), "hl2": (35, 30, -18, 16), "hl3": (33, 30, -17, 14), "hl4": (35, 28, -18, 17),
    "hl5": (33, 28, -17, 16), "hl6": (31, 26, -17, 16), "hl7": (29, 26, -17, 15), "hl8": (29, 24, -18, 16),
}


def test_fixed_curves_are_the_middle_line_of_each_staircase():
    assert sorted(FIXED_CURVES) == sorted(STAIRCASES)
    for curve_id, (cold, mild, start, end) in STAIRCASES.items():
        def middle(t, cold=cold, mild=mild, start=start, end=end):
            return (cold - 0.5) + ((mild + 0.5) - (cold - 0.5)) * ((t - start) / (end - start))

        assert FIXED_CURVES[curve_id] == {"atMinus15": math.floor(middle(-15) + 0.5),
                                          "atPlus15": math.floor(middle(15) + 0.5)}, curve_id


def test_fixed_curve_for_returns_the_values_of_a_known_curve_and_null_otherwise():
    assert fixed_curve_for("hh8") == {"atMinus15": 39, "atPlus15": 36}
    assert fixed_curve_for("hl4") == {"atMinus15": 34, "atPlus15": 29}
    assert fixed_curve_for("none") is None
    assert fixed_curve_for("toString") is None
    assert fixed_curve_for(None) is None


async def _save_curve(new_settings: dict, diy=None) -> tuple[dict, TestDevice]:
    device = TestDevice()
    service = make_service(device, resolveDiyAppCurve=lambda: diy)
    saved: dict = {}

    async def persist(values):
        saved.update(values)

    device.persist_settings = persist
    await service.on_settings({}, {**device.get_settings(), **new_settings}, list(new_settings))
    await asyncio.sleep(0.2)  # setSettings volgt na SETTINGS_DEFER_DELAY_MS
    return saved, device


async def test_a_chosen_fixed_curve_fills_both_fields_and_the_list_returns_to_none():
    saved, device = await _save_curve({"adaptive_curve_fixed": "hh7"})
    assert saved == {"adaptive_curve_at_minus15": 44, "adaptive_curve_at_plus15": 36, "adaptive_curve_fixed": "none"}
    assert device.get_store_value(AdaptiveControlService.STORE_KEY_CURVE_USER_SET) is True


async def test_the_fixed_curve_wins_over_a_mode_preset_and_fields_changed_in_the_same_save():
    saved, _ = await _save_curve({"adaptive_curve_fixed": "hl8", "adaptive_control_mode": "positional_radiator",
                                  "adaptive_curve_at_minus15": 50})
    assert saved["adaptive_curve_at_minus15"] == 28
    assert saved["adaptive_curve_at_plus15"] == 25


async def test_none_changes_nothing():
    saved, device = await _save_curve({"adaptive_curve_fixed": "none"})
    assert saved == {}
    assert device.get_store_value(AdaptiveControlService.STORE_KEY_CURVE_USER_SET) is None


async def test_diy_heating_curve_fills_both_fields_from_l28_l29():
    saved, device = await _save_curve({"adaptive_curve_fixed": "diy"}, diy={"atMinus15": 55, "atPlus15": 40})
    assert saved == {"adaptive_curve_at_minus15": 55, "adaptive_curve_at_plus15": 40, "adaptive_curve_fixed": "none"}
    assert device.get_store_value(AdaptiveControlService.STORE_KEY_CURVE_USER_SET) is True


# ── test/unit/pi-controller-settings.test.js ──────────────────────────────────

CUSTOM_PI = {"adaptive_pi_kp": 8, "adaptive_pi_ki": 0.5, "adaptive_pi_deadband": 0.6}


def _pi_values(service: AdaptiveControlService) -> dict:
    status = service._heating_controller.get_status()
    return {key: status[key] for key in ("Kp", "Ki", "deadband")}


def test_a_missing_or_unusable_pi_setting_falls_back_to_the_default():
    assert resolve_pi_kp(None) == 5
    assert resolve_pi_kp(math.nan) == 5
    assert resolve_pi_kp("8") == 5
    assert resolve_pi_kp(0) == 5
    assert resolve_pi_kp(8) == 8
    assert resolve_pi_ki(None) == 1.5
    assert resolve_pi_ki(11) == 1.5
    assert resolve_pi_ki(0.5) == 0.5
    assert resolve_pi_deadband(None) == 0.3
    assert resolve_pi_deadband(0.05) == 0.3
    assert resolve_pi_deadband(0.6) == 0.6
    assert resolve_pi_controller_settings(CUSTOM_PI.get) == {"Kp": 8, "Ki": 0.5, "deadband": 0.6}
    assert resolve_pi_controller_settings(lambda _key: None) == {"Kp": 5, "Ki": 1.5, "deadband": 0.3}


async def test_the_controller_uses_the_dead_zone_setting_only_without_a_ua():
    controller = HeatingController({"deadband": 0.6})
    data = {"indoorTemp": 20.5, "targetTemp": 21, "timestamp": 0}
    assert await controller.calculate_action(data) is None
    controller.set_dynamic_deadband_ua(0.19)  # max(0.3, 0.19 × 0.5 + 0.25) = 0.345
    assert await controller.calculate_action(data)
    controller.set_dynamic_deadband_ua(0)
    assert await controller.calculate_action(data) is None


async def test_pi_settings_reach_the_controller_survive_a_restart_and_follow_a_change():
    service = make_service(TestDevice(CUSTOM_PI, with_defaults=False))
    assert _pi_values(service) == {"Kp": 8, "Ki": 0.5, "deadband": 0.6}
    assert _pi_values(make_service(TestDevice(CUSTOM_PI, with_defaults=False))) == {"Kp": 8, "Ki": 0.5,
                                                                                      "deadband": 0.6}
    await service.on_settings({}, {**CUSTOM_PI, "adaptive_pi_kp": 3}, ["adaptive_pi_kp"])
    assert _pi_values(service) == {"Kp": 3, "Ki": 0.5, "deadband": 0.6}
    assert _pi_values(make_service(TestDevice(with_defaults=False))) == {"Kp": 5, "Ki": 1.5, "deadband": 0.3}


class Stub(SimpleNamespace):
    """Een nagemaakt onderdeel: alleen de genoemde methoden; een andere aanroep faalt duidelijk."""


def _prepare_cycle(service: AdaptiveControlService, building_model_on: bool) -> list[float]:
    async def noop(*_args, **_kwargs):
        return None

    async def status():
        return {"enabled": building_model_on, "confidence": 80}

    service._is_enabled = True
    service._external_temperature = Stub(get_indoor_temperature=lambda: 20, get_indoor_staleness=lambda: "fresh")
    service._weather_forecast = Stub(get_temp_at=lambda _h: None, is_location_user_set=lambda: False,
                                     has_fresh_forecast=lambda: True, update_forecast=noop,
                                     calculate_advice=lambda *_a: None)
    model = {"C": 15, "UA": 0.19, "g": 0.5, "pInt": 0.3, "tau": 79, "confidence": 80}
    service._building_model = Stub(
        get_diagnostic_status=status, get_learner=lambda: Stub(get_model=lambda: model),
        calculate_thermal_adjustment=lambda *_a, **_k: {"adjustment": 0, "reason": "test thermal", "priority": "low"},
        apply_learning_settings=noop)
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
    service._decision_maker = Stub(combine_actions_with_thermal=lambda *_a, **_k: {
        "finalAdjustment": 0, "priority": "low", "reasoning": ["test decision"],
        "breakdown": {"comfort": 0, "efficiency": 0, "cost": 0, "thermal": 0, "coast": 0, "wind": 0},
        "effectiveWeights": {"comfort": 0.6, "efficiency": 0, "cost": 0, "thermal": 0, "coast": 0}})
    passed: list[float] = []
    original = service._heating_controller.set_dynamic_deadband_ua

    def spy(ua):
        passed.append(ua)
        original(ua)

    service._heating_controller.set_dynamic_deadband_ua = spy
    return passed


async def test_the_ua_reaches_the_controller_only_while_the_building_model_is_on():
    for building_model_on in (True, False):
        device = TestDevice({"adaptive_min_setpoint": 18, "price_optimizer_enabled": False,
                             "cop_optimizer_enabled": False, "wind_correction_enabled": False,
                             "enable_weather_forecast": False}, with_defaults=False)
        for capability, value in (("target_temperature", 35), ("target_temperature.indoor", 20),
                                  ("measure_temperature.outlet", 43.5), ("adlar_simulated_target", 35),
                                  ("adlar_mode", "1")):
            device.set_capability_value(capability, value)
        service = make_service(device, resolveActiveSetpoint=lambda: {
            "capability": "target_temperature", "min": 15, "max": 60, "label": "heating setpoint 0x0301",
            "heatPumpLimits": None})
        passed = _prepare_cycle(service, building_model_on)
        await service.execute_control_cycle()
        assert passed == [0.19 if building_model_on else 0], building_model_on


# ── test/unit/optimizer-settings.test.js ──────────────────────────────────────

def _optimizer_values(service: AdaptiveControlService) -> dict:
    configuration = service._cop_optimizer.get_diagnostics()["configuration"]
    return {"minAcceptableCOP": configuration["minAcceptableCOP"], "targetCOP": configuration["targetCOP"],
            "strategy": configuration["strategy"],
            "maxPreHeatOffset": service._energy_optimizer._config["maxPreHeatOffset"]}


def test_a_missing_or_unusable_optimizer_setting_falls_back_to_the_default():
    assert resolve_cop_min_acceptable(None) == 2.5
    assert resolve_cop_min_acceptable(math.nan) == 2.5
    assert resolve_cop_min_acceptable(3.1) == 3.1
    assert resolve_cop_target(None) == 3.5
    assert resolve_cop_target("4") == 3.5
    assert resolve_cop_target(4.2) == 4.2
    assert resolve_cop_strategy(None) == "balanced"
    assert resolve_cop_strategy("fast") == "balanced"
    assert resolve_cop_strategy("aggressive") == "aggressive"
    assert resolve_cop_strategy("conservative") == "conservative"
    assert resolve_max_pre_heat_offset(None) == 1.5
    assert resolve_max_pre_heat_offset(0) == 0
    assert resolve_max_pre_heat_offset(3) == 3
    assert resolve_max_pre_heat_offset(-1) == 0


def test_resolve_cop_optimizer_settings_reads_the_three_cop_settings():
    settings = {"cop_min_acceptable": 2.0, "cop_target": 4.0, "cop_strategy": "conservative"}
    assert resolve_cop_optimizer_settings(settings.get) == {"minAcceptableCOP": 2.0, "targetCOP": 4.0,
                                                            "strategy": "conservative"}
    assert resolve_cop_optimizer_settings(lambda _k: None) == {"minAcceptableCOP": 2.5, "targetCOP": 3.5,
                                                               "strategy": "balanced"}


def test_a_new_service_starts_with_the_stored_optimizer_settings():
    service = make_service(TestDevice({"cop_min_acceptable": 2.1, "cop_target": 4.4, "cop_strategy": "aggressive",
                                       "price_max_preheat_offset": 2.5}, with_defaults=False))
    assert _optimizer_values(service) == {"minAcceptableCOP": 2.1, "targetCOP": 4.4, "strategy": "aggressive",
                                          "maxPreHeatOffset": 2.5}
    assert _optimizer_values(make_service(TestDevice(with_defaults=False))) == {
        "minAcceptableCOP": 2.5, "targetCOP": 3.5, "strategy": "balanced", "maxPreHeatOffset": 1.5}


async def test_a_changed_optimizer_setting_is_read_from_the_new_settings():
    service = make_service(TestDevice(with_defaults=False))
    await service.on_settings({}, {"cop_min_acceptable": 3.0, "cop_target": 4.5, "cop_strategy": "conservative",
                                   "price_max_preheat_offset": 0.5},
                              ["cop_min_acceptable", "cop_target", "cop_strategy", "price_max_preheat_offset"])
    assert _optimizer_values(service) == {"minAcceptableCOP": 3.0, "targetCOP": 4.5, "strategy": "conservative",
                                          "maxPreHeatOffset": 0.5}


async def test_the_strategy_sets_the_step_below_the_minimum_cop():
    service = make_service(TestDevice({"cop_strategy": "aggressive"}, with_defaults=False))
    now = 1_797_000_000_000
    service._cop_optimizer.restore_state({"history": [
        {"timestamp": now, "outdoorTemp": 5, "setpoint": 40, "cop": 2, "minutes": 40}]})
    assert service._cop_optimizer.calculate_action(2.0, 5, 40, now)["magnitude"] == 3
    await service.on_settings({}, {"cop_strategy": "balanced"}, ["cop_strategy"])
    assert service._cop_optimizer.calculate_action(2.0, 5, 40, now)["magnitude"] == 2


def test_the_positional_recommendation_holds_around_a_half_and_respects_the_range():
    service = make_service()
    service._last_recommended_temp = 41
    service._clamp_recommendation = lambda value: min(value, 45)

    def recommend(basis, correction):
        return service._positional_recommendation({"value": basis, "source": "app_curve"}, correction)

    assert recommend(45.6, -4.0) == 41
    assert service._last_raw_recommendation == 45.6 - 4.0
    assert recommend(45.6, -3.8) == 42
    service._last_recommended_temp = None
    assert recommend(45.6, -4.0) == 42
    service._last_recommended_temp = 47
    assert recommend(50, -3.4) == 45


async def test_the_stored_threshold_mode_is_loaded_and_a_missing_one_counts_as_fixed():
    auto = make_service(TestDevice({"price_threshold_mode": "auto"}, with_defaults=False))
    await auto._load_price_settings()
    assert auto._energy_optimizer.get_threshold_mode() == "auto"
    missing = make_service(TestDevice(with_defaults=False))
    await missing._load_price_settings()
    assert missing._energy_optimizer.get_threshold_mode() == "fixed"


async def test_a_changed_threshold_mode_is_read_from_the_new_settings():
    service = make_service(TestDevice({"price_threshold_mode": "fixed"}, with_defaults=False))
    await service._load_price_settings()
    await service.on_settings({}, {"price_threshold_mode": "auto"}, ["price_threshold_mode"])
    assert service._energy_optimizer.get_threshold_mode() == "auto"
    await service.on_settings({}, {"price_threshold_mode": "fixed"}, ["price_threshold_mode"])
    assert service._energy_optimizer.get_threshold_mode() == "fixed"
