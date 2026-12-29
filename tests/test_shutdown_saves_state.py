"""Bij het stoppen van Home Assistant bewaart de integratie wat ze geleerd heeft, zoals bij het uitladen.

De apps bewaren een deel van hun gegevens pas in onUninit: de metingen van de COP-optimalisatie, het ontdooileren en
bij Modbus ook de rolling COP en SCOP. Home Assistant laadt de config entries bij een herstart niet uit, dus zonder
luisteraar op het stoppen begon dat leren na elke herstart opnieuw.
"""
from __future__ import annotations

import asyncio

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CoreState, HomeAssistant

from custom_components.adlar_heatpump import _async_stop_device, values_store_key
from custom_components.adlar_heatpump.const import DOMAIN
from custom_components.adlar_heatpump.drivers.intelligent_heat_pump.device import AdlarTuyaDevice
from custom_components.adlar_heatpump.lib.modbus.services import modbus_connection_service

from .fake_adlar import FakeAdlar
from .fake_tuya import FakeTuyaDevice
from .test_integration import make_entry, wait_for
from . import test_tuya_integration
from .test_tuya_integration import tuya_entry

# De Tuya-fixtures van test_tuya_integration: pytest vindt ze als naam in deze module
fake = test_tuya_integration.fake
_tuya = test_tuya_integration._tuya

LEARNED_RUN = {"timestamp": 1500000, "outdoorTemp": 6.4, "setpoint": 44, "cop": 4.02, "minutes": 20}


@pytest.fixture(autouse=True)
def _no_connect_delay(enable_custom_integrations, monkeypatch):
    monkeypatch.setattr(modbus_connection_service, "INITIAL_CONNECT_DELAY_MS", 0)


async def stop_home_assistant(hass: HomeAssistant) -> None:
    """De stappen van HomeAssistant.async_stop die de opslag raken."""
    hass.set_state(CoreState.stopping)
    hass.bus.async_fire_internal(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    hass.set_state(CoreState.final_write)
    hass.bus.async_fire_internal(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()


async def learn_and_stop(hass: HomeAssistant, entry, hass_storage, setpoint: str) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, setpoint, "45")
    runtime = entry.runtime_data
    if runtime.init_task:
        await runtime.init_task
    optimizer = runtime.device.coordinator.get_adaptive_control().get_cop_optimizer()
    optimizer.compressor_stopped(0)
    for minute in range(5, 30, 5):
        optimizer.add_measurement({"timestamp": minute * 60000, "outdoorTemp": 6.4, "setpoint": 44, "cop": 4.02})
    optimizer.compressor_stopped(30 * 60000)
    await runtime.device.set_store_value("vlak_voor_het_stoppen", 1)

    await stop_home_assistant(hass)

    stored = hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]
    assert stored["cop_optimizer_state"]["history"] == [LEARNED_RUN]
    assert stored["vlak_voor_het_stoppen"] == 1
    assert hass_storage[values_store_key(entry.entry_id)]["data"]["target_temperature"] == 45


async def test_tuya_keeps_what_it_learned(hass: HomeAssistant, fake: FakeTuyaDevice, monkeypatch,
                                          hass_storage):
    await learn_and_stop(hass, tuya_entry(fake, monkeypatch), hass_storage,
                         "number.adlar_heatpump_tuya_target_temperature")


async def test_modbus_keeps_what_it_learned(hass: HomeAssistant, adlar: FakeAdlar, hass_storage):
    await learn_and_stop(hass, make_entry(adlar), hass_storage, "number.adlar_heatpump_modbus_target_temperature")


async def recover_and_unload(hass: HomeAssistant, entry, setpoint: str) -> None:
    """Een capability herstelt vlak voor het uitladen. De flowkaarten zijn dan al opnieuw geregistreerd; gebeurde dat pas
    na het afsluiten, dan bleef de uurtimer van het prestatierapport lopen."""
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, setpoint, "45")
    runtime = entry.runtime_data
    if runtime.init_task:
        await runtime.init_task
    runtime.device.emit("capability:health-recovered", {"capability": "measure_power"})
    await _async_stop_device(runtime)
    await asyncio.sleep(0)
    assert runtime.device.homey.timer_provider._intervals == []
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_tuya_starts_no_timer_after_unloading(hass: HomeAssistant, fake: FakeTuyaDevice, monkeypatch):
    await recover_and_unload(hass, tuya_entry(fake, monkeypatch), "number.adlar_heatpump_tuya_target_temperature")


async def test_modbus_starts_no_timer_after_unloading(hass: HomeAssistant, adlar: FakeAdlar):
    await recover_and_unload(hass, make_entry(adlar), "number.adlar_heatpump_modbus_target_temperature")


async def test_stopping_during_startup_leaves_the_saved_state_alone(
        hass: HomeAssistant, fake: FakeTuyaDevice, monkeypatch, hass_storage):
    """Een lege stand van vóór het terugzetten mag de opgeslagen metingen niet overschrijven."""
    async def slow_init(_self) -> None:
        await asyncio.sleep(60)

    monkeypatch.setattr(AdlarTuyaDevice, "on_init", slow_init)
    uninit: list[int] = []

    async def on_uninit(_self) -> None:
        uninit.append(1)

    monkeypatch.setattr(AdlarTuyaDevice, "on_uninit", on_uninit)
    entry = tuya_entry(fake, monkeypatch)
    key = f"{DOMAIN}.{entry.entry_id}"
    saved = {"device_id": "x", "cop_optimizer_state": {"history": [LEARNED_RUN], "optimalSettings": []}}
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": saved}
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)

    await stop_home_assistant(hass)

    assert uninit == []
    assert hass_storage[key]["data"]["cop_optimizer_state"]["history"] == [LEARNED_RUN]
    entry.runtime_data.init_task.cancel()
