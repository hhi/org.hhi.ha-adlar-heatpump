"""Het IP-adres in de naam volgt de instelling; een zelf gekozen naam blijft staan."""
from __future__ import annotations

import pytest
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.adlar_heatpump.const import DOMAIN
from custom_components.adlar_heatpump.homey.device import HomeyDevice

pytestmark = pytest.mark.usefixtures("enable_custom_integrations", "geen_verbinding")

OLD, NEW = "192.0.2.10", "192.0.2.20"
SENSOR = {"modbus": "sensor.adlar_heatpump_modbus_measure_temperature_outlet",
          "aurora3": "sensor.adlar_heatpump_aurora3_measure_temperature_outlet"}


def make_entry(driver: str, title: str, **options) -> MockConfigEntry:
    return MockConfigEntry(domain=DOMAIN, title=title, unique_id=f"modbus-{OLD}-1", options=options, data={
        "driver": driver, "modbus_host": OLD, "modbus_port": 502, "modbus_unit_id": 1})


async def start(hass, entry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def change(hass, entry, **values) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, **values})
    await hass.async_block_till_done()


def device_of(hass, entry) -> dr.DeviceEntry:
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1  # geen tweede apparaat door het nieuwe adres
    return devices[0]


@pytest.mark.parametrize(("driver", "model"), [("modbus", "Aurora I/II"), ("aurora3", "Aurora III")])
async def test_name_follows_every_new_address(hass, driver, model):
    entry = make_entry(driver, f"{model} Modbus ({OLD})")
    await start(hass, entry)
    device_id = device_of(hass, entry).id
    entity_ids = {reg.entity_id for reg in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
    assert SENSOR[driver] in entity_ids

    for host in (NEW, "warmtepomp.local", OLD):
        await change(hass, entry, modbus_host=host)
        name = f"{model} Modbus ({host})"
        assert entry.title == name
        assert device_of(hass, entry).name == name
        assert device_of(hass, entry).id == device_id
        assert hass.states.get(SENSOR[driver]).attributes["friendly_name"].startswith(name)
        homey: HomeyDevice = entry.runtime_data.device
        assert homey.get_name() == name
    assert entity_ids == {reg.entity_id
                          for reg in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("title", ["Warmtepomp", f"Schuur {OLD}", f"Aurora I/II Modbus ({OLD}) zolder",
                                   "Aurora I/II Modbus (zolder)", f"Aurora III Modbus ({OLD})"])
async def test_own_name_stays(hass, title):
    entry = make_entry("modbus", title)
    await start(hass, entry)
    await change(hass, entry, modbus_host=NEW)
    assert entry.title == title
    assert device_of(hass, entry).name == title
    assert await hass.config_entries.async_unload(entry.entry_id)

    again = make_entry("modbus", title, modbus_host=NEW)
    again = MockConfigEntry(domain=DOMAIN, title=title, unique_id="modbus-tweede-1", data=again.data,
                            options=again.options)
    await start(hass, again)
    assert again.title == title
    assert await hass.config_entries.async_unload(again.entry_id)


async def test_own_device_name_stays(hass):
    entry = make_entry("modbus", f"Aurora I/II Modbus ({OLD})")
    await start(hass, entry)
    dr.async_get(hass).async_update_device(device_of(hass, entry).id, name_by_user="Warmtepomp")
    await change(hass, entry, modbus_host=NEW)
    assert device_of(hass, entry).name_by_user == "Warmtepomp"
    assert hass.states.get(SENSOR["modbus"]).attributes["friendly_name"].startswith("Warmtepomp ")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_address_changed_with_an_earlier_version_is_corrected_at_start(hass):
    entry = make_entry("modbus", f"Aurora I/II Modbus ({OLD})", modbus_host=NEW)
    await start(hass, entry)
    assert entry.title == f"Aurora I/II Modbus ({NEW})"
    assert device_of(hass, entry).name == entry.title
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_other_setting_or_refused_address_leaves_the_name(hass, monkeypatch):
    entry = make_entry("modbus", f"Aurora I/II Modbus ({OLD})")
    await start(hass, entry)
    await change(hass, entry, poll_fast_s=20)
    assert entry.title == f"Aurora I/II Modbus ({OLD})"

    async def refuse(*_args, **_kwargs) -> None:
        raise ValueError("geweigerd")

    monkeypatch.setattr(type(entry.runtime_data.device), "on_settings", refuse)
    await change(hass, entry, modbus_host=NEW)
    assert entry.options["modbus_host"] == OLD
    assert entry.title == f"Aurora I/II Modbus ({OLD})"
    assert await hass.config_entries.async_unload(entry.entry_id)
