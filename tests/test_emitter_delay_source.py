"""ML Afgiftevertraging in Home Assistant: het attribuut `source` zegt of de waarde geleerd is, per driver."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant

from custom_components.adlar_heatpump.lib.modbus.services import modbus_connection_service

from . import test_aurora3_integration, test_tuya_integration
from .test_integration import make_entry, wait_for
from .test_tuya_integration import tuya_entry

# Fixtures van andere testmodules: pytest vindt ze als naam in deze module
adlar3 = test_aurora3_integration.adlar3
fake = test_tuya_integration.fake
_tuya = test_tuya_integration._tuya

TRANSLATIONS = Path(__file__).resolve().parent.parent / "custom_components" / "adlar_heatpump" / "translations"
SOURCES = {"start_value", "learned"}


@pytest.fixture(autouse=True)
def _no_connect_delay(enable_custom_integrations, monkeypatch):
    monkeypatch.setattr(modbus_connection_service, "INITIAL_CONNECT_DELAY_MS", 0)


async def check_source(hass: HomeAssistant, entry, driver: str) -> None:
    entity_id = f"sensor.adlar_heatpump_{driver}_adlar_building_emitter_delay"
    device = entry.runtime_data.device
    service = device.coordinator.adaptive_control.get_building_model_service()
    start = service.get_learner().get_emitter_delay()
    await wait_for(hass, entity_id, str(start))
    assert hass.states.get(entity_id).attributes["source"] == "start_value"

    # De geleerde waarde is hier gelijk aan de startwaarde: alleen het attribuut verandert
    service._emitter_delay._estimator._learned_minutes = start
    await service._update_model_capabilities()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == str(start)
    assert hass.states.get(entity_id).attributes["source"] == "learned"

    # Een andere startwaarde laat de geleerde waarde vervallen
    settings = {**device.get_settings(), "building_model_buffer_volume": 100}
    await service.apply_learning_settings(settings, ["building_model_buffer_volume"])
    await wait_for(hass, entity_id, str(start + 100))
    assert hass.states.get(entity_id).attributes["source"] == "start_value"
    # Andere sensoren van het gebouwmodel krijgen het attribuut niet
    assert "source" not in hass.states.get(f"sensor.adlar_heatpump_{driver}_adlar_building_tau").attributes
    # Eerst loskoppelen: de nep-warmtepomp wacht bij het stoppen op haar open verbindingen
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_modbus_tells_whether_the_delay_is_learned(hass: HomeAssistant, adlar):
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await check_source(hass, entry, "modbus")


async def test_aurora3_tells_whether_the_delay_is_learned(hass: HomeAssistant, adlar3):
    entry = await test_aurora3_integration.setup_aurora3(hass, adlar3)
    await check_source(hass, entry, "aurora3")


async def test_tuya_tells_whether_the_delay_is_learned(hass: HomeAssistant, fake, monkeypatch):
    entry = tuya_entry(fake, monkeypatch)
    entry.add_to_hass(hass)
    # Tuya toont de sensoren van het gebouwmodel alleen als het leren aan staat
    hass.config_entries.async_update_entry(entry, options={"building_model_enabled": True})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await check_source(hass, entry, "tuya")


@pytest.mark.parametrize("lang", ["en", "nl", "de", "fr"])
def test_the_source_is_translated(lang: str):
    sensors = json.loads((TRANSLATIONS / f"{lang}.json").read_text(encoding="utf-8"))["entity"]["sensor"]
    source = sensors["adlar_building_emitter_delay"]["state_attributes"]["source"]
    assert source["name"] and set(source["state"]) == SOURCES and all(source["state"].values())
