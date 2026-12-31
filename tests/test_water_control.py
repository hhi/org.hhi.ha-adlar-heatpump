"""Waterregeling (P116, register 0x0174): op welke watertemperatuur Aurora I/II via Modbus regelt."""
from __future__ import annotations

import asyncio

import pytest
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.adlar_heatpump.driver_registry import DRIVERS
from custom_components.adlar_heatpump.lib.modbus.services import modbus_connection_service

from .fake_adlar import FakeAdlar
from .test_integration import make_entry, wait_for

P116 = 0x0174
ENTITY = "select.adlar_heatpump_modbus_adlar_water_control"
SETPOINT = "number.adlar_heatpump_modbus_target_temperature"


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations, monkeypatch):
    monkeypatch.setattr(modbus_connection_service, "INITIAL_CONNECT_DELAY_MS", 0)


async def start(hass: HomeAssistant, adlar: FakeAdlar):
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "binary_sensor.adlar_heatpump_modbus_adlar_connection_active", "on")
    return entry


async def select(hass: HomeAssistant, option: str) -> None:
    await hass.services.async_call("select", "select_option", {"entity_id": ENTITY, "option": option}, blocking=True)


async def test_the_choice_shows_and_writes_p116_and_leaves_the_setpoint_alone(hass: HomeAssistant, adlar: FakeAdlar):
    adlar.set(P116, 0)
    entry = await start(hass, adlar)
    await wait_for(hass, ENTITY, "inlet", timeout=40)
    assert hass.states.get(ENTITY).attributes["options"] == ["inlet", "outlet"]
    before = dict(adlar.device.registers)

    await select(hass, "outlet")
    assert hass.states.get(ENTITY).state == "outlet"
    assert {a: v for a, v in adlar.device.registers.items() if before[a] != v} == {P116: 1}
    await select(hass, "inlet")
    assert adlar.device.registers == before

    # De actie write_register schrijft hetzelfde register; de keuzelijst volgt bij de eerstvolgende medium-poll
    await hass.services.async_call("adlar_heatpump", "write_register",
                                   {"config_entry_id": entry.entry_id, "address": P116, "raw_value": 1}, blocking=True)
    await wait_for(hass, ENTITY, "outlet", timeout=40)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_failed_write_is_reported_and_keeps_the_old_choice(hass: HomeAssistant, adlar: FakeAdlar):
    adlar.set(P116, 0)
    entry = await start(hass, adlar)
    await wait_for(hass, ENTITY, "inlet", timeout=40)
    del adlar.device.registers[P116]
    with pytest.raises(HomeAssistantError):
        await select(hass, "outlet")
    assert hass.states.get(ENTITY).state == "inlet"
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("value", [None, 7])
async def test_a_missing_or_unknown_value_stays_unknown(hass: HomeAssistant, adlar: FakeAdlar, value):
    if value is None:
        adlar.device.registers.pop(P116, None)
    else:
        adlar.set(P116, value)
    entry = await start(hass, adlar)
    await wait_for(hass, "sensor.adlar_heatpump_modbus_measure_voltage", "230.0", timeout=40)
    await asyncio.sleep(1)
    assert hass.states.get(ENTITY).state == STATE_UNKNOWN
    assert await hass.config_entries.async_unload(entry.entry_id)


def test_only_aurora_1_2_over_modbus_has_the_choice():
    assert [key for key, driver in DRIVERS.items() if "adlar_water_control" in driver.capabilities] == ["modbus"]
