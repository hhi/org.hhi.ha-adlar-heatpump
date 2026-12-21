"""Port van test/unit/building-model-service.persistence.test.js (ADR-061) voor de Modbus-service: de toestand staat na
de eerste meting in de store en komt na een herstart terug, ook onder tien metingen. De Tuya-variant van
building-model-service.test.js is gelijk aan test_modbus_building_model_service.py en vervalt."""
from __future__ import annotations

from .adaptive_helpers import building_device, make_building_model


async def test_the_state_is_persisted_after_the_very_first_sample():
    store: dict = {}
    await make_building_model(building_device(store)).collect_and_learn()
    assert store["building_model_state"]
    assert store["building_model_state"]["sampleCount"] >= 1


async def test_a_restart_with_fewer_than_10_samples_restores_the_sample_count():
    store: dict = {}
    first = make_building_model(building_device(store))
    for _ in range(3):
        await first.collect_and_learn()
    persisted = store["building_model_state"]["sampleCount"]
    assert 1 <= persisted < 10
    second = make_building_model(building_device(store))
    await second.initialize()
    assert second.get_learner().get_state()["sampleCount"] == persisted
    await second.destroy()
