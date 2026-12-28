"""Een reset van het gebouwmodel wist ook de geleerde afgiftevertraging en haar uren, bij elke driver."""
from __future__ import annotations

import pytest

from custom_components.adlar_heatpump.lib.aurora3.services.building_model_service import BuildingModelService as Aurora3Service
from custom_components.adlar_heatpump.lib.modbus.services.building_model_service import BuildingModelService as ModbusService
from custom_components.adlar_heatpump.lib.shared.adaptive.emitter_delay import EmitterDelayEstimator
from custom_components.adlar_heatpump.lib.tuya.services.building_model_service import BuildingModelService as TuyaService

from .adaptive_helpers import building_device

HOUR = 3_600_000
T0 = 1_798_000_000_000 // HOUR


def learned_state() -> dict:
    """Een bewaarde schatter die 90 minuten geleerd heeft."""
    p = [2] * len(EmitterDelayEstimator.CANDIDATES)
    return {"version": 1, "learnedMinutes": 90, "filters": None, "last": {"timestamp": (T0 + 80) * HOUR, "tIndoor": 20},
            "current": None, "hoursSinceEvaluation": 0, "evaluationPending": False, "lastEvaluation": None,
            "rows": [{"hour": T0 + i, "p": p, "d": -15, "s": 0, "m": 1, "dT": 0} for i in range(80)]}


@pytest.mark.parametrize("service_class", [TuyaService, ModbusService, Aurora3Service],
                         ids=["tuya", "modbus", "aurora3"])
async def test_a_building_model_reset_also_restarts_learning_the_emitter_delay(service_class):
    device = building_device({"building_model_emitter_delay": learned_state()},
                             {"building_model_emitter_type": "radiator", "building_model_buffer_volume": 0})
    device._capabilities.append("adlar_building_emitter_delay")
    service = service_class({"device": device, "buildingProfile": "average", "enableDynamicPInt": False,
                             "logger": lambda *_a: None})
    await service.initialize()
    assert service.get_learner().get_emitter_delay() == 90

    await service.reset()

    assert service.get_learner().get_emitter_delay() == 30
    assert device.get_capability_value("adlar_building_emitter_delay") == 30
    stored = device.get_store_value("building_model_emitter_delay")
    assert stored["learnedMinutes"] is None
    assert stored["rows"] == []
    await service.destroy()
