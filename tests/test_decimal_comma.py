"""Een getal met een komma ("21,5") in een tekstveld van een actie is 21,5 en geen 21."""
from __future__ import annotations

import pytest

from custom_components.adlar_heatpump.lib.modbus.services import modbus_connection_service

from . import test_aurora3_integration, test_tuya_integration
from .test_integration import make_entry, wait_for

adlar3 = test_aurora3_integration.adlar3
fake = test_tuya_integration.fake
_tuya = test_tuya_integration._tuya

CURVE = "> 21.2 : 30, default : 40"


@pytest.fixture(autouse=True)
def _no_connect_delay(enable_custom_integrations, monkeypatch):
    monkeypatch.setattr(modbus_connection_service, "INITIAL_CONNECT_DELAY_MS", 0)


async def check(hass, entry, curve_card: str) -> None:
    device = entry.runtime_data.device
    await hass.services.async_call("adlar_heatpump", "receive_external_indoor_temperature",
                                   {"temperature_value": "21,5"}, blocking=True)
    assert device.coordinator.get_adaptive_control().get_external_temperature_service().get_indoor_temperature() == 21.5
    for value, expected in (("21,5", 30), ("21.5", 30), (21.5, 30), ("21,1", 40)):
        result = await device.homey.flow.get_action_card(curve_card).run({"input_value": value, "curve": CURVE})
        assert result == {"result_value": expected}, value
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_modbus(hass, adlar):
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "number.adlar_heatpump_modbus_target_temperature", "45")
    await check(hass, entry, "calculate_curve_value_modbus")


async def test_aurora3(hass, adlar3):
    await check(hass, await test_aurora3_integration.setup_aurora3(hass, adlar3), "calculate_curve_value_aurora3")


async def test_tuya(hass, fake, monkeypatch):
    entry = test_tuya_integration.tuya_entry(fake, monkeypatch)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "number.adlar_heatpump_tuya_target_temperature", "45")
    await check(hass, entry, "calculate_curve_value")
