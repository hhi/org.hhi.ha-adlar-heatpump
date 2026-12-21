"""Port van test/unit/indoor-staleness.test.js: een binnentemperatuur die 12 of 24 uur gelijk blijft (Modbus;
de hoofdrepo test ook Tuya en Aurora III)."""
from __future__ import annotations

import json

from custom_components.adlar_heatpump.homey.device import translate
from custom_components.adlar_heatpump.lib.modbus.services.external_temperature_service import (
    ExternalTemperatureService,
)
from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.shared.adaptive.indoor_staleness import (
    STORE_KEY_INDOOR_CHANGED_AT,
    classify_indoor_staleness,
    same_indoor_reading,
)

from .adaptive_helpers import TestDevice, make_service

HOUR = 60 * 60 * 1000


def test_classify_fresh_below_12h_warn_from_12h_stale_from_24h():
    assert classify_indoor_staleness(None) == "fresh"
    assert classify_indoor_staleness(0) == "fresh"
    assert classify_indoor_staleness(12 * HOUR - 1) == "fresh"
    assert classify_indoor_staleness(12 * HOUR) == "warn"
    assert classify_indoor_staleness(24 * HOUR - 1) == "warn"
    assert classify_indoor_staleness(24 * HOUR) == "stale"


def test_same_indoor_reading():
    assert same_indoor_reading(21.4, 21.4) is True
    assert same_indoor_reading(21.4, 21.5) is False
    assert same_indoor_reading(None, 21.4) is False


def temperature_device(store: dict | None = None, indoor: float | None = None) -> TestDevice:
    device = TestDevice(store=store, capabilities=["measure_temperature.indoor"], with_defaults=False)
    if indoor is not None:
        device.set_capability_value("measure_temperature.indoor", indoor)
    return device


async def test_a_repeated_value_does_not_move_the_time_of_the_last_change():
    device = temperature_device()
    service = ExternalTemperatureService({"device": device})
    await service.receive_external_temperature(21.4)
    first = device.get_store_value(STORE_KEY_INDOOR_CHANGED_AT)
    assert first > 0
    await device.set_store_value(STORE_KEY_INDOOR_CHANGED_AT, first - 13 * HOUR)
    service._last_changed = first - 13 * HOUR
    await service.receive_external_temperature(21.4)
    assert device.get_store_value(STORE_KEY_INDOOR_CHANGED_AT) == first - 13 * HOUR
    assert service.get_indoor_staleness() == "warn"
    await service.receive_external_temperature(21.5)
    assert device.get_store_value(STORE_KEY_INDOOR_CHANGED_AT) >= first
    assert service.get_indoor_staleness() == "fresh"


def test_the_time_of_the_last_change_survives_a_restart():
    device = temperature_device({STORE_KEY_INDOOR_CHANGED_AT: node_compat.now_ms() - 25 * HOUR}, indoor=21.4)
    assert ExternalTemperatureService({"device": device}).get_indoor_staleness() == "stale"


def test_without_a_known_time_of_change_the_clock_starts_now():
    service = ExternalTemperatureService({"device": temperature_device(indoor=21.4)})
    now = node_compat.now_ms()
    assert service.get_indoor_staleness(now) == "fresh"
    assert service.get_indoor_staleness(now + 25 * HOUR) == "stale"


def test_without_an_indoor_temperature_the_state_is_fresh():
    service = ExternalTemperatureService({"device": temperature_device({STORE_KEY_INDOOR_CHANGED_AT: 1})})
    assert service.get_indoor_staleness() == "fresh"


# ── AdaptiveControlService (Modbus) ──

POSITIONAL = {"adaptive_control_mode": "positional_manual", "adaptive_curve_source": "app",
              "adaptive_curve_at_minus15": 40, "adaptive_curve_at_plus15": 25}


class Control:
    def __init__(self, settings: dict | None = None) -> None:
        capabilities = {"target_temperature": 35, "target_temperature.indoor": 21, "adaptive_control_diagnostics": "",
                        "adlar_simulated_target": None}
        self.device = device = TestDevice(settings, capabilities=list(capabilities), with_defaults=False)
        device._name = "Heat pump"
        for capability, value in capabilities.items():
            device._values[capability] = value
        self.service = service = make_service(device)
        service._is_enabled = True
        self.staleness = "stale"
        service._external_temperature = type("T", (), {
            "get_indoor_temperature": lambda _s: 21.4, "get_indoor_staleness": lambda _s: self.staleness})()
        service._get_effective_target_temp = lambda: 35
        self.outdoor = 5

        async def outdoor():
            return self.outdoor

        service._get_effective_outdoor_temp = outdoor

    @property
    def diagnostics(self) -> list[dict]:
        return [json.loads(v) for c, v in self.device.writes if c == "adaptive_control_diagnostics"]

    @property
    def recommendations(self) -> list[dict]:
        return [t for t in self.device.triggers if t["id"] == "temperature_adjustment_recommended"]


async def test_classic_with_an_unchanged_indoor_temperature_skips_the_cycle_with_its_own_reason():
    control = Control()
    await control.service.execute_control_cycle()
    await control.service.execute_control_cycle()
    assert [d.get("cycleSkipped") for d in control.diagnostics] == ["indoor_temperature_unchanged"]
    assert control.recommendations == []
    assert control.device.get_capability_value("adlar_simulated_target") is None


async def test_positional_with_an_unchanged_indoor_temperature_follows_the_bare_curve():
    control = Control(POSITIONAL)
    service, device = control.service, control.device
    service._positional_pi.restore_integral(2)
    await service.execute_control_cycle()
    # app-stooklijn 40 → 25 over −15 → +15 °C, buiten 5 °C: 40 − 0,5·20 = 30; geen correctie
    assert device.get_capability_value("adlar_simulated_target") == 30
    assert service._last_recommended_temp == 30
    assert service._positional_pi.get_integral() == 0
    assert device.get_store_value("adaptive_positional_integral") == 0
    assert control.diagnostics[0]["cycleSkipped"] == "indoor_temperature_unchanged"
    assert len(control.recommendations) == 1
    assert control.recommendations[0]["tokens"]["recommended_temperature"] == 30
    assert control.recommendations[0]["tokens"]["adjustment"] == 0
    await service.execute_control_cycle()
    assert len(control.recommendations) == 1
    control.outdoor = -5
    await service.execute_control_cycle()
    assert device.get_capability_value("adlar_simulated_target") == 35
    assert len(control.recommendations) == 2


def _text(key: str) -> str:
    return f"Heat pump: {translate('en', key)}"


async def test_one_notification_at_12h_one_at_24h_and_one_on_recovery():
    control = Control()
    service, device = control.service, control.device
    control.staleness = "fresh"
    await service.execute_control_cycle()
    assert device.notifications == []
    control.staleness = "warn"
    await service.execute_control_cycle()
    await service.execute_control_cycle()
    assert device.notifications == [_text("adaptive_control.indoor_unchanged_warn")]
    control.staleness = "stale"
    await service.execute_control_cycle()
    await service.execute_control_cycle()
    assert len(device.notifications) == 2
    assert device.notifications[1] == _text("adaptive_control.indoor_unchanged_stale")
    assert device.get_store_value("adaptive_indoor_staleness") == "stale"
    control.staleness = "fresh"
    await service.execute_control_cycle()
    assert device.notifications[2] == _text("adaptive_control.indoor_changed_again")


async def test_a_restart_while_stale_does_not_repeat_the_notification():
    control = Control()
    await control.device.set_store_value("adaptive_indoor_staleness", "stale")
    await control.service.execute_control_cycle()
    assert control.device.notifications == []
