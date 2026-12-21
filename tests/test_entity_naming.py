"""Entity-ID's scheiden integratie en apparaat: <platform>.adlar_heatpump_<driver>_<capability>.

Zonder driver kregen twee koppelingen dezelfde naam en zette Home Assistant er
_2 achter. Bestaande entiteiten met de oude naam worden bij het opstarten hernoemd; een zelfgekozen naam blijft.
"""
from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.adlar_heatpump.const import DOMAIN
from custom_components.adlar_heatpump.lib.modbus.services import modbus_connection_service

from .fake_adlar import FakeAdlar
from .test_integration import make_entry, wait_for


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations, monkeypatch):
    monkeypatch.setattr(modbus_connection_service, "INITIAL_CONNECT_DELAY_MS", 0)


async def test_new_entities_carry_the_driver(hass: HomeAssistant, adlar: FakeAdlar):
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "sensor.adlar_heatpump_modbus_measure_temperature_outlet", "35")
    registry = er.async_get(hass)
    ids = [e.entity_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)]
    assert ids and all(i.split(".", 1)[1].startswith("adlar_heatpump_modbus_") for i in ids)
    assert "switch.adlar_heatpump_modbus_adaptive_control_enabled" in ids  # ook instellingen


async def test_old_names_are_renamed_once(hass: HomeAssistant, adlar: FakeAdlar):
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)

    def old(platform: str, key: str, object_id: str) -> None:
        registry.async_get_or_create(platform, DOMAIN, f"{entry.entry_id}_{key}", config_entry=entry,
                                     suggested_object_id=object_id)

    old("sensor", "measure_temperature.outlet", "adlar_heatpump_measure_temperature_outlet_2")  # de tweede koppeling
    old("number", "target_temperature", "adlar_heatpump_target_temperature")
    old("number", "target_temperature.indoor", "adlar_heatpump_target_temperature_indoor")
    old("switch", "adaptive_control_enabled", "adlar_heatpump_adaptive_control_enabled")  # een instelling
    old("switch", "onoff", "mijn_warmtepomp")  # zelf gekozen: blijft

    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "sensor.adlar_heatpump_modbus_measure_temperature_outlet", "35")

    for entity_id in ("sensor.adlar_heatpump_modbus_measure_temperature_outlet",
                      "number.adlar_heatpump_modbus_target_temperature",
                      "number.adlar_heatpump_modbus_target_temperature_indoor",
                      "switch.adlar_heatpump_modbus_adaptive_control_enabled",
                      "switch.mijn_warmtepomp"):
        assert registry.async_get(entity_id) is not None, entity_id
    for entity_id in ("sensor.adlar_heatpump_measure_temperature_outlet_2",
                      "number.adlar_heatpump_target_temperature",
                      "number.adlar_heatpump_target_temperature_indoor",
                      "switch.adlar_heatpump_adaptive_control_enabled",
                      "switch.adlar_heatpump_modbus_onoff"):
        assert registry.async_get(entity_id) is None, entity_id


async def test_returning_entity_gets_the_driver_name(hass: HomeAssistant, adlar: FakeAdlar):
    """Home Assistant onthoudt de entity_id van een verwijderde entiteit en geeft die terug als ze terugkomt.

    Een functie die onder de oude naam uitging, kwam daardoor zonder driver terug tot de volgende herstart.
    """
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "sensor.adlar_heatpump_modbus_measure_temperature_outlet", "35")
    registry = er.async_get(hass)
    device = entry.runtime_data.device

    async def away_and_back(capability: str, entity_id: str, old_entity_id: str) -> None:
        registry.async_update_entity(entity_id, new_entity_id=old_entity_id)
        await hass.async_block_till_done()
        await device.remove_capability(capability)
        await hass.async_block_till_done()
        assert registry.async_get(old_entity_id) is None
        await device.add_capability(capability)
        await hass.async_block_till_done()

    outlet = "sensor.adlar_heatpump_modbus_measure_temperature_outlet"
    old = "sensor.adlar_heatpump_measure_temperature_outlet"
    await away_and_back("measure_temperature.outlet", outlet, old)
    assert registry.async_get(old) is None and hass.states.get(old) is None
    assert registry.async_get(outlet) is not None and hass.states.get(outlet) is not None
    assert registry.async_get(outlet).device_id is not None

    await away_and_back("measure_temperature.outlet", outlet, "sensor.mijn_aanvoer")  # zelf gekozen: blijft
    assert registry.async_get("sensor.mijn_aanvoer") is not None and registry.async_get(outlet) is None


async def test_returning_entity_gets_the_driver_name_after_reload(hass: HomeAssistant, adlar: FakeAdlar):
    """Verwijderd onder de oude naam, en terug bij het laden van de koppeling (zoals na een herstart)."""
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    outlet = "sensor.adlar_heatpump_modbus_measure_temperature_outlet"
    old = "sensor.adlar_heatpump_measure_temperature_outlet"
    await wait_for(hass, outlet, "35")
    registry = er.async_get(hass)
    registry.async_update_entity(outlet, new_entity_id=old)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    registry.async_remove(old)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, outlet, "35")
    assert registry.async_get(old) is None and hass.states.get(old) is None
