"""Geleerde gegevens blijven bewaard als Home Assistant zonder afsluiten stopt (stroomuitval, vastloper)."""
from __future__ import annotations

import copy

import pytest

from custom_components.adlar_heatpump.lib.modbus.services import adaptive_control_service as modbus
from custom_components.adlar_heatpump.lib.tuya.services import adaptive_control_service as tuya

from .adaptive_helpers import TestDevice

SERVICES = [modbus.AdaptiveControlService, tuya.AdaptiveControlService]


async def start_service(service_type, store=None):
    capabilities = {
        "target_temperature": 42,
        "target_temperature.indoor": 20,
        "measure_temperature.outlet": 43.5,
        "measure_temperature.ambient": 6.4,
        "measure_frequency.compressor_freq": 60,
        "measure_frequency.compressor_strength": 60,
        "adlar_cop": 4.02,
        "adlar_cop_daily": 3.9,
        "adlar_simulated_target": 42,
    }
    device = TestDevice({
        "adaptive_control_mode": "classic",
        "adaptive_coast_enabled": False,
        "cop_optimizer_enabled": True,
        "price_optimizer_enabled": False,
        "enable_weather_forecast": False,
        "wind_correction_enabled": False,
    }, store=store, capabilities=list(capabilities), with_defaults=False)
    for capability, value in capabilities.items():
        device.set_capability_value(capability, value)
    service = service_type({"device": device, "logger": device.log})
    await service.initialize()
    service._external_temperature.get_indoor_temperature = lambda: 18.5
    service._external_temperature.get_indoor_staleness = lambda: "fresh"
    service._is_enabled = True
    return service, device


@pytest.mark.parametrize("service_type", SERVICES, ids=["modbus", "tuya"])
async def test_learned_measurements_restore_without_destroy(service_type):
    service, device = await start_service(service_type)
    await service.execute_control_cycle()
    await service.on_defrost_complete(1.5, 240)

    # De opslag van dit moment; het afsluiten hieronder ruimt alleen de timers van de test op
    restored, _ = await start_service(service_type, copy.deepcopy(device._store))
    await service.destroy()
    assert restored.get_cop_optimizer().get_diagnostics()["samplesCollected"] == 1
    assert restored._defrost_learner.get_event_count() == 1
    await restored.destroy()


@pytest.mark.parametrize("service_type", SERVICES, ids=["modbus", "tuya"])
async def test_destroy_before_restore_preserves_learned_data(service_type):
    saved = {"history": [{"cop": 4}], "optimalSettings": []}
    device = TestDevice(store={"cop_optimizer_state": saved})
    service = service_type({"device": device})
    await service.destroy()

    assert device.get_store_value("cop_optimizer_state") == saved
