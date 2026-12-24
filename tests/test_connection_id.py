"""Het id van de koppeling volgt de verbinding; het apparaat in Home Assistant blijft daarbij hetzelfde."""
from __future__ import annotations

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.adlar_heatpump as integration
from custom_components.adlar_heatpump.const import DOMAIN

from .test_ip_in_title import NEW, OLD, change, device_of, make_entry, start

pytestmark = pytest.mark.usefixtures("enable_custom_integrations", "geen_verbinding")

TITLE = f"Aurora I/II Modbus ({OLD})"


def second_entry(host: str) -> MockConfigEntry:
    return MockConfigEntry(domain=DOMAIN, title="Tweede", unique_id=f"modbus-{host}-1", data={
        "driver": "modbus", "modbus_host": host, "modbus_port": 502, "modbus_unit_id": 1})


async def pair(hass, host: str, driver: str = "modbus") -> dict:
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flow.async_configure(result["flow_id"], {"next_step_id": driver})
    result = await flow.async_configure(result["flow_id"], {"modbus_host": host, "modbus_port": 502,
                                                            "modbus_unit_id": 1})
    await hass.async_block_till_done()
    return result


async def unload(hass) -> None:
    for entry in hass.config_entries.async_entries(DOMAIN):
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("driver", ["modbus", "aurora3"])
async def test_device_stays_the_same_when_the_connection_changes(hass, driver):
    entry = make_entry(driver, "Warmtepomp")
    await start(hass, entry)
    device_id = device_of(hass, entry).id
    dr.async_get(hass).async_update_device(device_id, name_by_user="Buitenunit")
    entities = {reg.entity_id for reg in er.async_entries_for_device(er.async_get(hass), device_id)}
    assert entities

    for values, expected in (({"modbus_host": NEW}, f"modbus-{NEW}-1"), ({"modbus_unit_id": 7}, f"modbus-{NEW}-7"),
                             ({"modbus_host": OLD, "modbus_unit_id": 1}, f"modbus-{OLD}-1")):
        await change(hass, entry, **values)
        assert entry.unique_id == expected
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        device = device_of(hass, entry)
        assert device.id == device_id
        assert device.name_by_user == "Buitenunit"
        assert device.identifiers == {(DOMAIN, expected)}
        assert {reg.entity_id for reg in er.async_entries_for_device(er.async_get(hass), device_id)} == entities
    await unload(hass)


async def test_pairing_after_a_new_address(hass):
    entry = make_entry("modbus", TITLE)
    await start(hass, entry)
    await change(hass, entry, modbus_host=NEW)
    for driver in ("modbus", "aurora3"):
        assert (await pair(hass, NEW, driver))["reason"] == "already_configured"
    # Het oude adres is vrij voor een andere warmtepomp, met een eigen apparaat
    other = (await pair(hass, OLD))["result"]
    assert other.unique_id == f"modbus-{OLD}-1"
    assert device_of(hass, other).id != device_of(hass, entry).id
    assert entry.unique_id == f"modbus-{NEW}-1"
    await unload(hass)


async def test_options_refuse_the_address_of_another_heat_pump(hass):
    entry = make_entry("modbus", TITLE)
    await start(hass, entry)
    await start(hass, second_entry(NEW))
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    group = next(step for step in result["menu_options"] if "connection" in step)
    result = await flow.async_configure(result["flow_id"], {"next_step_id": group})
    values = {str(key): key.default() for key in result["data_schema"].schema}
    result = await flow.async_configure(result["flow_id"], {**values, "modbus_host": NEW})
    assert result["errors"] == {"base": "already_configured"}
    result = await flow.async_configure(result["flow_id"], {**values, "modbus_host": "192.0.2.30"})
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.unique_id == "modbus-192.0.2.30-1"
    await unload(hass)


async def test_connection_changed_with_an_earlier_version_is_corrected_at_start(hass):
    entry = make_entry("modbus", TITLE, modbus_host=NEW)
    entry.add_to_hass(hass)
    old = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id,
                                                 identifiers={(DOMAIN, f"modbus-{OLD}-1")}, name=TITLE)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.unique_id == f"modbus-{NEW}-1"
    assert device_of(hass, entry).id == old.id
    await unload(hass)


async def test_already_paired_twice_keeps_both_and_warns(hass, monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(integration._LOGGER, "warning", lambda text, *args: warnings.append(text % args))
    second = second_entry(NEW)
    await start(hass, second)
    entry = make_entry("modbus", TITLE, modbus_host=NEW)
    await start(hass, entry)
    assert (entry.unique_id, second.unique_id) == (f"modbus-{OLD}-1", f"modbus-{NEW}-1")
    assert device_of(hass, entry).id != device_of(hass, second).id
    assert len(warnings) == 1
    assert "twee keer gekoppeld" in warnings[0]
    await unload(hass)


async def test_tuya_follows_the_device_id_and_not_the_address(hass):
    entry = MockConfigEntry(domain=DOMAIN, title="Intelligent Heat Pump", unique_id="tuya-een", data={
        "driver": "tuya", "device_id": "een", "local_key": "sleutel", "ip_address": OLD, "protocol_version": "3.3"})
    await start(hass, entry)
    device_id = device_of(hass, entry).id
    await change(hass, entry, ip_address=NEW)
    assert entry.unique_id == "tuya-een"
    await change(hass, entry, device_id="twee")
    assert entry.unique_id == "tuya-twee"
    assert device_of(hass, entry).id == device_id
    await unload(hass)


async def test_refused_connection_leaves_the_id(hass, monkeypatch):
    entry = make_entry("modbus", TITLE)
    await start(hass, entry)

    async def refuse(*_args, **_kwargs) -> None:
        raise ValueError("geweigerd")

    monkeypatch.setattr(type(entry.runtime_data.device), "on_settings", refuse)
    await change(hass, entry, modbus_host=NEW)
    assert entry.unique_id == f"modbus-{OLD}-1"
    await unload(hass)
