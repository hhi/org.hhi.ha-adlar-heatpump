"""Port van test/unit/modbus-building-model-service.test.js: de vangrails van collect_and_learn, het leervenster,
de timer, het herstel en de afgiftevertraging van de Modbus-BuildingModelService."""
from __future__ import annotations

import re

from .adaptive_helpers import building_device, make_building_model

IDENTITY = [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]
_UNSET = object()


def create_device(settings: dict | None = None, values: dict | None = None, store: dict | None = None,
                  indoor=20, staleness: str = "fresh", power=_UNSET, outdoor=5, capabilities: list[str] | None = None):
    device = building_device(store, {"enable_dynamic_pint": False, **(settings or {})}, indoor=indoor,
                             staleness=staleness, outdoor=outdoor, values={"adlar_cop": 3, **(values or {})})
    measurement = {"value": 2000} if power is _UNSET else power
    device.coordinator.get_energy_tracking = lambda: type(
        "E", (), {"get_current_power_measurement": lambda _s: measurement})()
    if capabilities:
        device._capabilities.extend(capabilities)
    return device


def service_for(device, lines: list[str] | None = None):
    service = make_building_model(device, enableDynamicPInt=False)
    if lines is not None:
        service._logger = lambda msg, *_a: lines.append(str(msg))
    return service


async def run_collect(**overrides) -> dict:
    device = create_device(**overrides)
    service = service_for(device)
    await service.collect_and_learn()
    return {"service": service, "device": device, "count": service.get_learner().get_state()["sampleCount"],
            "status": await service.get_diagnostic_status()}


async def test_skips_when_the_indoor_temperature_is_missing():
    result = await run_collect(indoor=None)
    assert result["count"] == 0
    assert re.search("No indoor temperature", result["status"]["blockingReason"])


async def test_does_not_learn_from_an_indoor_temperature_unchanged_for_24h():
    result = await run_collect(staleness="stale")
    assert result["count"] == 0
    assert "Indoor temperature unchanged for 24 h" in result["status"]["blockingReason"]
    assert result["status"]["blockingReasonKey"] == "building_model.blocked_indoor_temp_unchanged"


async def test_keeps_learning_while_the_indoor_temperature_is_only_12h_unchanged():
    result = await run_collect(staleness="warn")
    assert "unchanged" not in (result["status"]["blockingReason"] or "")


async def test_skips_when_the_outdoor_temperature_is_missing():
    result = await run_collect(outdoor=None)
    assert result["count"] == 0
    assert "No outdoor temperature" in result["status"]["blockingReason"]


async def test_skips_non_heating_modes():
    result = await run_collect(values={"adlar_mode": "2"})
    assert result["count"] == 0
    assert "Not in heating mode" in result["status"]["blockingReason"]


async def test_skips_defrost_samples():
    result = await run_collect(values={"adlar_state_defrost_state": True})
    assert result["count"] == 0
    assert "Defrost cycle active" in result["status"]["blockingReason"]


async def test_skips_a_missing_power_measurement():
    result = await run_collect(power=None)
    assert result["count"] == 0
    assert "No valid power measurement" in result["status"]["blockingReason"]


async def test_skips_a_missing_or_invalid_cop():
    result = await run_collect(values={"adlar_cop": 0})
    assert result["count"] == 0
    assert "No valid COP" in result["status"]["blockingReason"]


async def test_skips_an_invalid_cop_while_the_compressor_runs():
    result = await run_collect(values={"adlar_cop": 0, "adlar_state_compressor_state": True})
    assert result["count"] == 0
    assert result["status"]["blockingReasonKey"] == "building_model.blocked_no_cop"


async def test_learns_with_thermal_power_0_when_the_compressor_is_off():
    result = await run_collect(values={"adlar_cop": 0, "adlar_state_compressor_state": False}, power={"value": 60})
    assert result["count"] == 1
    assert result["status"]["blockingReasonKey"] is None


async def test_skips_auxiliary_heating_when_the_compressor_is_off():
    result = await run_collect(values={"adlar_cop": 0, "adlar_state_compressor_state": False},
                               power={"value": 3000})
    assert result["count"] == 0
    assert result["status"]["blockingReasonKey"] == "building_model.blocked_aux_heating"


async def test_accepts_a_complete_valid_learning_sample():
    result = await run_collect()
    assert result["count"] == 1
    assert result["device"].get_store_value("building_model_state")["sampleCount"] == 1
    assert "Collecting initial samples" in result["status"]["blockingReason"]


async def test_a_blocked_sample_interrupts_the_learning_window_an_accepted_one_does_not():
    for values, expected in (({"adlar_state_defrost_state": True}, 1), ({}, 0)):
        service = service_for(create_device(values=values))
        learner = service.get_learner()
        original = learner.interrupt_window
        calls = []

        def interrupt(original=original, calls=calls):
            calls.append(1)
            original()

        learner.interrupt_window = interrupt
        await service.collect_and_learn()
        assert len(calls) == expected, values


def track_intervals(device) -> list:
    active: list = []

    def set_interval(_fn, _ms):
        handle = {"id": len(active) + 1}
        active.append(handle)
        return handle

    def clear_interval(handle):
        if handle in active:
            active.remove(handle)

    device.homey.set_interval = set_interval
    device.homey.clear_interval = clear_interval
    return active


async def test_initialize_twice_keeps_one_interval_and_destroy_clears_it():
    device = create_device()
    active = track_intervals(device)
    service = service_for(device)
    await service.initialize()
    await service.initialize()
    assert len(active) == 1
    await service.destroy()
    assert active == []


async def test_restore_logs_restored_or_rejected_also_for_0_samples():
    cases = [
        ({"theta": [0.1, 0.16, 0.04, 0.03], "P": IDENTITY, "sampleCount": 0, "lastMeasurement": None},
         r"State REJECTED on restore \(was 0 samples\): UA 1\.600 kW/°C outside \[0\.03, 1\.5\]"),
        ({"theta": [1 / 15, 0.3 / 15, 0.5 / 15, 0.3 / 15], "P": IDENTITY, "sampleCount": 5, "lastMeasurement": None},
         r"State RESTORED from store — 5 samples"),
    ]
    for state, expected in cases:
        lines: list[str] = []
        device = create_device(store={"building_model_state": state})
        track_intervals(device)
        service = service_for(device, lines)
        await service.initialize()
        await service.destroy()
        assert re.search(expected, "\n".join(lines))


async def test_get_diagnostic_status_reports_the_prediction_rmse():
    result = await run_collect()
    assert "predictionRmse24h" in result["status"]
    assert result["status"]["predictionRmse24h"] is None


def test_the_start_value_of_the_emitter_delay_comes_from_the_settings_and_the_mode():
    cases = [
        ({"building_model_emitter_type": "auto", "building_model_buffer_volume": 120}, {"adlar_mode": "1"}, 150),
        ({"building_model_emitter_type": "auto", "building_model_buffer_volume": 0}, {"adlar_mode": "3"}, 180),
        ({"building_model_emitter_type": "radiator", "building_model_buffer_volume": 0}, {"adlar_mode": "7"}, 30),
        ({}, {"adlar_mode": "1"}, 30),
    ]
    for settings, values, expected in cases:
        device = create_device(settings=settings, values=values, capabilities=["adlar_mode"])
        assert service_for(device).get_learner().get_emitter_delay() == expected, (settings, values)


async def test_a_changed_buffer_tank_setting_updates_the_learner_and_the_diagnostics():
    device = create_device(settings={"building_model_emitter_type": "radiator", "building_model_buffer_volume": 0})
    service = service_for(device)
    assert service.get_learner().get_emitter_delay() == 30
    await service.apply_learning_settings({"building_model_emitter_type": "radiator",
                                           "building_model_buffer_volume": 200}, ["building_model_buffer_volume"])
    assert service.get_learner().get_emitter_delay() == 230
    diagnostics = await service.get_diagnostics()
    assert diagnostics["emitterDelay"]["delayMinutes"] == 230
    assert diagnostics["emitterDelay"]["source"] == "start"
    assert device.get_store_value("building_model_emitter_delay")


async def test_a_mode_without_a_heating_circuit_keeps_the_emitter_type_found_before():
    device = create_device(settings={"building_model_emitter_type": "auto", "building_model_buffer_volume": 0},
                           values={"adlar_mode": "3"}, capabilities=["adlar_mode"])
    service = service_for(device)
    assert service.get_learner().get_emitter_delay() == 180
    settings = {"building_model_emitter_type": "auto", "building_model_buffer_volume": 0}
    device._values["adlar_mode"] = "2"
    await service.apply_learning_settings(settings, ["adaptive_control_mode"])
    assert service.get_learner().get_emitter_delay() == 180
    device._values["adlar_mode"] = "1"
    await service.apply_learning_settings(settings, ["adaptive_control_mode"])
    assert service.get_learner().get_emitter_delay() == 30


async def test_a_pinned_model_from_before_3_7_restarts_from_the_profile_at_start_up():
    pinned = [1 / 39.9, 0.2 / 39.9, 4.8 / 39.9, 1.4 / 39.9]
    lines: list[str] = []
    device = create_device(
        settings={"building_profile": "average", "building_model_emitter_type": "radiator",
                  "building_model_buffer_volume": 0},
        store={"building_model_state": {"theta": pinned, "P": IDENTITY, "sampleCount": 2600,
                                        "lastMeasurement": None}})
    track_intervals(device)
    service = service_for(device, lines)
    await service.initialize()
    await service.destroy()
    assert re.search(r"model from before 3\.7\.0 pinned at the bounds — soft reset to profile 'average'",
                     "\n".join(lines))
    stored = device.get_store_value("building_model_state")
    assert abs(stored["theta"][0] - 1 / 15) < 1e-12
    assert stored["emitterDelayMinutes"] == 30
    assert stored["sampleCount"] == 1300
