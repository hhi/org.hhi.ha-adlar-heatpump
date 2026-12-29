"""Geleerde gegevens blijven bewaard als Home Assistant zonder afsluiten stopt (stroomuitval, vastloper)."""
from __future__ import annotations

import copy

import pytest

from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.modbus.services import adaptive_control_service as modbus
from custom_components.adlar_heatpump.lib.tuya.services import adaptive_control_service as tuya

from .adaptive_helpers import TestDevice

SERVICES = [modbus.AdaptiveControlService, tuya.AdaptiveControlService]


async def start_service(service_type, store=None):
    capabilities = {
        "target_temperature": 42,
        "target_temperature.indoor": 20,
        "measure_temperature.outlet": 43.5,
        "measure_temperature.temp_bottom": 43.5,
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


@pytest.fixture
def clock(monkeypatch):
    now = {"ms": 1_797_000_000_000}
    monkeypatch.setattr(node_compat, "now_ms", lambda: now["ms"])
    return now


async def compressor_run(service, device, clock) -> None:
    """Stilstand, een run van 30 minuten in cycli van 5 minuten, en weer stilstand."""
    for frequency in (0, *[60] * 7, 0):
        device.set_capability_value("measure_frequency.compressor_freq", frequency)
        device.set_capability_value("measure_frequency.compressor_strength", frequency)
        device.set_capability_value("adlar_cop", 4.02 if frequency else 0)
        await service.execute_control_cycle()
        clock["ms"] += 5 * 60_000


@pytest.mark.parametrize("service_type", SERVICES, ids=["modbus", "tuya"])
async def test_learned_runs_restore_without_destroy(service_type, clock):
    service, device = await start_service(service_type)
    await compressor_run(service, device, clock)
    [run] = device.store_data["cop_optimizer_state"]["history"]
    assert (run["cop"], run["minutes"]) == (4.02, 30)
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


@pytest.mark.parametrize("service_type", SERVICES, ids=["modbus", "tuya"])
async def test_the_cop_optimizer_learns_on_the_set_temperature_and_skips_hot_water(service_type, clock):
    service, device = await start_service(service_type)
    await compressor_run(service, device, clock)  # ingesteld op 42 °C, de aanvoer is 43,5 °C
    # Een aanvoer ver boven de ingestelde temperatuur is tapwater
    device.set_capability_value("measure_temperature.outlet", 55)
    device.set_capability_value("measure_temperature.temp_bottom", 55)
    await compressor_run(service, device, clock)
    history = device.get_store_value("cop_optimizer_state")["history"]
    assert [run["setpoint"] for run in history] == [42]
    await service.destroy()


@pytest.mark.parametrize("service_type", SERVICES, ids=["modbus", "tuya"])
async def test_without_an_outdoor_temperature_the_cycle_advises_but_learns_nothing_with_it(service_type):
    service, device = await start_service(service_type)
    device.get_outdoor_temperature_with_fallback = lambda: None
    device._settings["wind_correction_enabled"] = True
    used = []
    service._building_model.calculate_thermal_adjustment = lambda *_args: used.append("thermal")
    service._wind_correction.calculate_correction = lambda *_args: used.append("wind")
    service._cop_optimizer.calculate_action = lambda *_args: used.append("cop")
    device.set_capability_value("adlar_simulated_target", None)
    assert await service._get_effective_outdoor_temp() is None
    await service.execute_control_cycle()
    assert used == []
    assert device.get_store_value("cop_optimizer_state") is None
    assert device.get_capability_value("adlar_simulated_target") > 0
    await service.destroy()


async def test_defrost_data_that_an_older_version_stored_at_0_degrees_is_not_used():
    history = [{"timestamp": 1_797_000_000_000 + hour * 3_600_000, "outdoorTemp": 0, "humidity": None,
                "durationSec": 300} for hour in range(3)]
    store = {"defrost_learning_state": {"history": history, "bucketMap": []}}
    service, _device = await start_service(tuya.AdaptiveControlService, store)
    assert service._defrost_learner.get_event_count() == 0
    await service.destroy()
