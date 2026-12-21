"""Port van test/unit/tuya-indoor-temperature-capabilities.test.js: de binnentemperatuur-capabilities van de Tuya-driver.

De warmtepomp heeft geen binnensensor; de flowkaart `receive_external_indoor_temperature` levert de waarde in
`measure_temperature.indoor`. Zoals in de hoofdrepo draait de echte code op één device zonder verbinding:
- de capability-groepen van `handle_optional_capabilities()`,
- de invoer van de flowkaart via `AdaptiveControlService.receive_external_temperature()`,
- de leerstap van `BuildingModelService.collect_and_learn()`,
- het aanzetten via `AdaptiveControlService.on_settings()`.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from custom_components.adlar_heatpump.drivers.intelligent_heat_pump.device import AdlarTuyaDevice
from custom_components.adlar_heatpump.lib.tuya.indoor_temperature_capabilities import (
    is_received_indoor_temperature,
    keep_indoor_measurement,
    keep_indoor_target,
)
from custom_components.adlar_heatpump.lib.tuya.services.adaptive_control_service import AdaptiveControlService

INDOOR = "measure_temperature.indoor"
TARGET = "target_temperature.indoor"
NO_INDOOR = "No indoor temperature (external sensor flow not running)"
LEGACY = "adlar_external_indoor_temperature"
REFUSED = "Cannot start adaptive control: no external indoor temperature configured"


class Coordinator:
    def __init__(self, adaptive: AdaptiveControlService) -> None:
        self._adaptive = adaptive
        self.settings_seen = None

    def get_adaptive_control(self) -> AdaptiveControlService:
        return self._adaptive

    def get_energy_tracking(self):
        class Energy:
            def get_current_power_measurement(self):
                return {"value": 2000}

        return Energy()

    async def on_settings(self, old, new, changed) -> None:
        if self.settings_seen is not None:
            self.settings_seen(old, new, changed)


def create_device(settings: dict, store: dict | None = None) -> tuple[AdlarTuyaDevice, AdaptiveControlService]:
    # Capabilities zoals de migraties van v1.4.0/v2.3.5 ze achterlaten voordat handle_optional_capabilities() draait
    device = AdlarTuyaDevice(
        name="Warmtepomp", settings=dict(settings), store=dict(store or {}), save_store=lambda _s: None,
        get_timezone=lambda: "UTC",
        initial_capabilities=["target_temperature", INDOOR, TARGET, LEGACY, "adlar_last_indoor_temp_received",
                              "adlar_simulated_target", "adaptive_control_diagnostics"])
    device.set_capability_value("target_temperature", 35)
    device.set_capability_value(TARGET, 20)
    device.timeouts = []
    device.homey.set_timeout = lambda fn, ms: device.timeouts.append((fn, ms)) or object()
    device.homey.clear_timeout = lambda _handle: None
    device.homey.set_interval = lambda _fn, _ms: object()
    device.homey.clear_interval = lambda _handle: None
    device.get_outdoor_temperature_with_fallback = lambda: 5
    device.logs = []
    adaptive = AdaptiveControlService({"device": device, "logger": lambda *args: device.logs.append(
        json.dumps([str(arg) for arg in args]))})
    device.coordinator = Coordinator(adaptive)
    return device, adaptive


async def device_with(settings: dict, received: float | None = None):
    device, adaptive = create_device(settings, {"external_indoor_temp": received} if received is not None else None)
    await device.handle_optional_capabilities()
    return device, adaptive


async def learn_once(adaptive: AdaptiveControlService):
    model = adaptive.get_building_model_service()
    await model.collect_and_learn()
    return model._last_blocking_reason, await model.get_diagnostic_status()


async def enable_adaptive_control(device: AdlarTuyaDevice, adaptive: AdaptiveControlService,
                                  get_setting_returns_new: bool) -> None:
    """In de volgorde van on_settings: eerst de capability-groepen, dan de services; daarna bewaart Homey de waarde."""
    if get_setting_returns_new:
        device._settings["adaptive_control_enabled"] = True
    await device.handle_optional_capabilities()
    await adaptive.on_settings({"adaptive_control_enabled": False}, {"adaptive_control_enabled": True},
                               ["adaptive_control_enabled"])
    device._settings["adaptive_control_enabled"] = True  # Homey bewaart de wijziging
    # Alleen de timer van 100 ms die de schakelaar na een mislukte start terugzet, niet de eerste regelcyclus
    for fn, ms in [item for item in device.timeouts if item[1] == 100]:
        fn()
    for _ in range(5):
        await asyncio.sleep(0)


def test_keep_indoor_measurement_while_a_reader_is_on_or_a_value_was_received():
    for adaptive in (False, True):
        for model in (False, True):
            for insights in (False, True):
                for received in (False, True):
                    state = {"adaptiveControl": adaptive, "buildingModel": model, "buildingInsights": insights,
                             "indoorTemperatureReceived": received}
                    assert keep_indoor_measurement(state) is (adaptive or model or insights or received), state
                    assert keep_indoor_target(state) is (adaptive or insights), state


def test_only_a_finite_number_counts_as_received():
    assert is_received_indoor_temperature(20) is True
    assert is_received_indoor_temperature(0) is True
    assert is_received_indoor_temperature(None) is False
    assert is_received_indoor_temperature(float("nan")) is False


async def test_building_model_on_adaptive_control_off_the_flow_value_reaches_the_model():
    device, adaptive = await device_with({"building_model_enabled": True, "adaptive_control_enabled": False})
    assert device.has_capability(INDOOR), "de binnentemperatuur blijft voor het gebouwmodel"
    assert not device.has_capability(TARGET), "het model gebruikt de gewenste binnentemperatuur niet"

    await adaptive.receive_external_temperature(20)
    assert adaptive.get_external_temperature_service().get_indoor_temperature() == 20

    blocking_reason, status = await learn_once(adaptive)
    assert blocking_reason != NO_INDOOR
    assert status["hasIndoorTemp"] is True
    assert status["indoorTempValue"] == 20


async def test_building_insights_only_indoor_and_desired_temperature_stay():
    device, _ = await device_with({"building_insights_enabled": True})
    assert device.has_capability(INDOOR)
    assert device.has_capability(LEGACY)
    assert device.has_capability(TARGET)


async def test_building_insights_visibility_follows_new_settings_before_the_toggle_is_saved():
    device, _ = await device_with({"building_insights_enabled": True, "building_model_enabled": True})
    insights = ["building_insight_insulation", "building_insight_preheating", "building_insight_thermal_storage",
                "building_insight_profile", "building_insights_diagnostics"]
    visibility = []
    device.coordinator.settings_seen = lambda *_: visibility.append([device.has_capability(cap) for cap in insights])

    for enabled in (False, True):
        old_settings = {**device.get_settings(), "building_insights_enabled": not enabled}
        new_settings = {**device.get_settings(), "building_insights_enabled": enabled}
        await device.on_settings(old_settings, new_settings, ["building_insights_enabled"])
        for capability in insights:
            assert device.has_capability(capability) is enabled, capability
        assert device.has_capability(INDOOR), "het gebouwmodel gebruikt de binnentemperatuur nog"
        await device.set_settings({"building_insights_enabled": enabled})

    assert visibility == [[False] * len(insights), [True] * len(insights)]


async def test_everything_on_the_model_sees_the_flow_value():
    device, adaptive = await device_with({"building_model_enabled": True, "building_insights_enabled": True,
                                          "adaptive_control_enabled": True})
    assert device.has_capability(INDOOR)
    assert device.has_capability(TARGET)

    await adaptive.receive_external_temperature(20)
    blocking_reason, status = await learn_once(adaptive)
    assert blocking_reason != NO_INDOOR
    assert status["indoorTempValue"] == 20


async def test_all_features_off_a_value_was_received_before_the_indoor_temperature_stays():
    device, _ = await device_with({}, received=20)
    assert device.has_capability(INDOOR)
    assert device.has_capability(LEGACY)
    assert not device.has_capability(TARGET)


async def test_all_features_off_never_received_the_indoor_capabilities_are_removed():
    device, _ = await device_with({})
    assert not device.has_capability(INDOOR)
    assert not device.has_capability(LEGACY)
    assert not device.has_capability(TARGET)


async def test_a_flow_value_adds_the_missing_indoor_capability_and_lands_in_it():
    device, adaptive = await device_with({})
    assert not device.has_capability(INDOOR)

    await adaptive.receive_external_temperature(20)
    assert device.get_capability_value(INDOOR) == 20, "de waarde wordt niet meer stil overgeslagen"
    assert adaptive.get_external_temperature_service().get_indoor_temperature() == 20

    await device.handle_optional_capabilities()  # volgende start
    assert device.has_capability(INDOOR), "en blijft na een herstart"


@pytest.mark.parametrize("get_setting_returns_new", [False, True])
async def test_enabling_adaptive_control_after_flow_values_were_received_works(get_setting_returns_new):
    device, adaptive = await device_with({"building_model_enabled": True, "adaptive_control_enabled": False})
    await adaptive.receive_external_temperature(20)

    await enable_adaptive_control(device, adaptive, get_setting_returns_new)

    assert adaptive.is_adaptive_control_enabled() is True
    assert device.get_setting("adaptive_control_enabled") is True
    assert not any(REFUSED in line for line in device.logs)


async def test_enabling_adaptive_control_from_all_off_with_an_earlier_flow_value_works():
    device, adaptive = await device_with({}, received=20)
    await adaptive.receive_external_temperature(20.5)

    await enable_adaptive_control(device, adaptive, False)

    assert adaptive.is_adaptive_control_enabled() is True
    assert device.get_setting("adaptive_control_enabled") is True


async def test_enabling_adaptive_control_without_any_indoor_temperature_is_still_refused():
    device, adaptive = await device_with({"building_model_enabled": True})

    await enable_adaptive_control(device, adaptive, False)

    assert adaptive.is_adaptive_control_enabled() is False
    assert device.get_setting("adaptive_control_enabled") is False, "schakelaar terug op uit"
    assert any(REFUSED in line for line in device.logs), "geweigerd omdat de binnentemperatuur ontbreekt"
