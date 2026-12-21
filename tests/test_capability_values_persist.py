"""Capability-waarden blijven bewaard over een herstart, zoals in Homey.

Homey bewaart de waarde van elke capability; de app leest ze na een herstart terug met getCapabilityValue. De
adaptieve regeling slaat bijvoorbeeld elke cyclus over zolang `target_temperature.indoor` leeg is. In Home Assistant
staan de waarden in een eigen Store per config entry (`adlar_heatpump.<entry_id>.values`).
"""
from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant

from custom_components.adlar_heatpump import VALUES_SAVE_DELAY_S, _save_values_periodically, values_store_key
from custom_components.adlar_heatpump.homey.device import HomeyDevice
from custom_components.adlar_heatpump.lib.modbus.services import modbus_connection_service

from .fake_adlar import FakeAdlar
from .test_integration import make_entry, wait_for

INDOOR_TARGET = "number.adlar_heatpump_modbus_target_temperature_indoor"


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations, monkeypatch):
    monkeypatch.setattr(modbus_connection_service, "INITIAL_CONNECT_DELAY_MS", 0)


def make_device(**kwargs) -> HomeyDevice:
    return HomeyDevice(name="test", settings={}, store={}, save_store=lambda _v: None, get_timezone=lambda: "UTC",
                       initial_capabilities=["onoff", "target_temperature.indoor"], **kwargs)


def test_restored_values_only_for_present_capabilities():
    device = make_device(capability_values={"target_temperature.indoor": 21.5, "removed_capability": 3})
    assert device.get_capability_value("target_temperature.indoor") == 21.5
    assert device.capability_values == {"target_temperature.indoor": 21.5}


async def test_changes_are_reported_and_removal_counts():
    device = make_device()
    changes: list[int] = []
    device.on_values_changed = lambda: changes.append(1)
    device.set_capability_value("onoff", True)
    device.set_capability_value("onoff", True)  # geen wijziging
    assert len(changes) == 1
    await device.remove_capability("onoff")
    assert len(changes) == 2
    assert device.capability_values == {}


async def test_values_survive_a_reload_and_go_with_the_entry(hass: HomeAssistant, adlar: FakeAdlar, hass_storage):
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "number.adlar_heatpump_modbus_target_temperature", "45")
    await hass.services.async_call("number", "set_value", {"entity_id": INDOOR_TARGET, "value": 21.5}, blocking=True)
    await wait_for(hass, INDOOR_TARGET, "21.5")

    assert await hass.config_entries.async_unload(entry.entry_id)
    key = values_store_key(entry.entry_id)
    assert hass_storage[key]["data"]["target_temperature.indoor"] == 21.5

    # Zonder warmtepomp: de waarde komt uit de opslag, niet van een poll
    await adlar.stop()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(INDOOR_TARGET).state == "21.5"
    assert entry.runtime_data.device.get_capability_value("target_temperature.indoor") == 21.5

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


def test_polling_does_not_postpone_the_write():
    """Elke poll wijzigt waarden. Er wordt één schrijfactie gepland; pas als die de waarden ophaalt, plant de
    volgende wijziging een nieuwe. Zo valt de schrijfactie VALUES_SAVE_DELAY_S na de eerste wijziging."""
    class FakeStore:
        def __init__(self) -> None:
            self.planned: list[tuple] = []

        def async_delay_save(self, data_func, delay) -> None:
            self.planned.append((data_func, delay))

    device = make_device()
    store = FakeStore()
    _save_values_periodically(device, store)
    for value in (20.0, 20.1, 20.2):
        device.set_capability_value("target_temperature.indoor", value)
    assert len(store.planned) == 1 and store.planned[0][1] == VALUES_SAVE_DELAY_S
    assert store.planned[0][0]() == {"target_temperature.indoor": 20.2}  # de waarden van het moment van schrijven
    device.set_capability_value("target_temperature.indoor", 20.3)
    assert len(store.planned) == 2
