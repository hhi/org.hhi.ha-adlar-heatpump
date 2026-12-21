"""Port van test/unit/aurora3/building-model-service.test.js.

De Aurora III-test van de hoofdrepo is een kopie van test/unit/modbus-building-model-service.test.js (in deze port:
test_modbus_building_model_service.py), met de modus `adlar_mode_aurora3` (2 = verwarmen), zonder de gevallen van
de afgiftevertraging, het buffervat en het oude vastgezette model, en met eigen gevallen: koelen telt niet als
verwarmen of koelen, de tapwaterpoort, opslaan na het eerste monster, herstel vóór tien monsters en de
capability-opties. De gedeelde gevallen draaien hier met de Aurora III-service.
"""
from __future__ import annotations

from typing import Any

import pytest

from custom_components.adlar_heatpump.lib.aurora3.services.building_model_service import BuildingModelService

from . import test_modbus_building_model_service as shared

SHARED_CASES = (
    "test_skips_when_the_indoor_temperature_is_missing",
    "test_does_not_learn_from_an_indoor_temperature_unchanged_for_24h",
    "test_keeps_learning_while_the_indoor_temperature_is_only_12h_unchanged",
    "test_skips_when_the_outdoor_temperature_is_missing",
    "test_skips_defrost_samples",
    "test_skips_a_missing_power_measurement",
    "test_skips_a_missing_or_invalid_cop",
    "test_skips_an_invalid_cop_while_the_compressor_runs",
    "test_learns_with_thermal_power_0_when_the_compressor_is_off",
    "test_skips_auxiliary_heating_when_the_compressor_is_off",
    "test_accepts_a_complete_valid_learning_sample",
    "test_a_blocked_sample_interrupts_the_learning_window_an_accepted_one_does_not",
    "test_initialize_twice_keeps_one_interval_and_destroy_clears_it",
    "test_restore_logs_restored_or_rejected_also_for_0_samples",
    "test_get_diagnostic_status_reports_the_prediction_rmse",
)

_create_device = shared.create_device


def make_aurora3_building_model(device: Any, **config: Any) -> BuildingModelService:
    logs = device.logs
    return BuildingModelService({"device": device, "buildingProfile": "average",
                                 "logger": lambda *a: logs.append(" ".join(map(str, a))), **config})


def create_aurora3_device(values: dict | None = None, **kwargs: Any):
    """Het device van de Aurora III-test: modus 2 (verwarmen) in `adlar_mode_aurora3`."""
    return _create_device(values={"adlar_mode_aurora3": "2", **(values or {})}, **kwargs)


@pytest.fixture
def aurora3(monkeypatch):
    monkeypatch.setattr(shared, "make_building_model", make_aurora3_building_model)
    monkeypatch.setattr(shared, "create_device", create_aurora3_device)


@pytest.mark.parametrize("name", SHARED_CASES)
async def test_shared_with_modbus(name: str, aurora3) -> None:  # noqa: ARG001
    await getattr(shared, name)()


async def test_the_service_is_the_aurora3_one(aurora3) -> None:  # noqa: ARG001
    assert isinstance(shared.service_for(shared.create_device()), BuildingModelService)


async def test_skips_non_heating_cooling_modes(aurora3) -> None:  # noqa: ARG001
    result = await shared.run_collect(values={"adlar_mode_aurora3": "1"})
    assert result["count"] == 0


async def test_skips_samples_while_hot_water_is_being_heated(aurora3) -> None:  # noqa: ARG001
    result = await shared.run_collect(values={"adlar_dhw_active": True})
    assert result["count"] == 0
    assert "Hot water heating active" in result["status"]["blockingReason"]


async def test_persists_state_after_the_first_accepted_sample(aurora3) -> None:  # noqa: ARG001
    result = await shared.run_collect()
    state = result["device"].get_store_value("building_model_state")
    assert state, "building_model_state should be written after sample 1"
    assert state["sampleCount"] == 1


async def test_restores_persisted_state_before_10_samples(aurora3) -> None:  # noqa: ARG001
    first = await shared.run_collect()
    second = await shared.run_collect(store=first["device"]._store)
    assert second["service"].get_learner().get_state()["sampleCount"] == 1


async def test_writes_capability_options_only_when_they_change_and_keeps_other_keys(aurora3) -> None:  # noqa: ARG001
    building = ["adlar_building_c", "adlar_building_ua", "adlar_building_tau", "adlar_building_emitter_delay",
                "adlar_building_g", "adlar_building_pint"]
    device = shared.create_device(values={"adlar_state_defrost_state": True}, capabilities=building)
    options = {"adlar_building_ua": {"insights": True}}
    writes: list[str] = []

    def get_capability_options(cap: str) -> dict:
        if cap not in options:
            raise KeyError("no options")
        return options[cap]

    async def set_capability_options(cap: str, value: dict) -> None:
        writes.append(cap)
        options[cap] = value

    device.get_capability_options = get_capability_options
    device.set_capability_options = set_capability_options
    service = shared.service_for(device)

    await service.collect_and_learn()
    first_writes = len(writes)
    assert first_writes > 0, "first blocked cycle writes the titles"
    assert options["adlar_building_ua"]["insights"] is True, "existing option keys are kept"

    await service.collect_and_learn()
    assert len(writes) == first_writes, "unchanged titles are not written again"
