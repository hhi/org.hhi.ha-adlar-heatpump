"""Met de standaardinstellingen schrijft de integratie niets naar de warmtepomp.

Dat is de voorwaarde voor een veilige eerste test op een echte warmtepomp: alleen lezen, tot iemand zelf iets bedient.
Elke driver draait enkele poll-rondes (echte tijd, korte intervallen) tegen de nep-warmtepomp; de test telt de schrijfopdrachten (Modbus FC05/FC06/FC15/FC16, Tuya CONTROL). De tijd vooruitzetten
kan niet: de bewakingstimers lopen dan een uur verder dan de socket, waardoor de verbinding wegvalt en "niets
geschreven" niets meer bewijst. Daarom eindigt elke test met de controle dat de verbinding nog staat en er gelezen is.

De adaptieve regeling (standaard uit) schrijft het setpoint ook niet zelf: ze geeft een advies, dat de gebruiker met
een automatisering uitvoert. Schrijven (flow, settings, dashboard, bediening) begint dus bij een gebruiker.
"""
from __future__ import annotations

import asyncio

import pytest
from homeassistant.core import HomeAssistant

from custom_components.adlar_heatpump.lib.modbus.services import modbus_connection_service
from custom_components.adlar_heatpump.lib.tuya.services import tuya_connection_service as module
from custom_components.adlar_heatpump.lib.tuya.services.tuya_connection_service import TuyaConnectionService
from custom_components.adlar_heatpump.lib.tuya.tuya_link import TuyaLink

from .fake_adlar import FakeAdlar, _Device, aurora2_registers
from .fake_adlar3 import FakeAdlar3
from .fake_tuya import CONTROL, DP_QUERY, FakeTuyaDevice
from .test_aurora3_integration import setup_aurora3
from .test_integration import make_entry, wait_for
from .test_tuya_integration import tuya_entry


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations, monkeypatch):
    monkeypatch.setattr(modbus_connection_service, "INITIAL_CONNECT_DELAY_MS", 0)
    monkeypatch.setattr(TuyaConnectionService, "STARTUP_DELAY_MS", 0)
    monkeypatch.setitem(module.DC, "CONNECTION_ATTEMPT_TIMEOUT_MS", 2000)
    monkeypatch.setattr(TuyaLink, "SOCKET_TIMEOUT_S", 1.0)


POLLS = {"poll_superfast_s": 2, "poll_fast_s": 5, "poll_medium_s": 15}
RUN_S = 8
def connected(driver: str) -> str:
    return f"binary_sensor.adlar_heatpump_{driver}_adlar_connection_active"


class Traffic:
    def __init__(self) -> None:
        self.reads = 0
        self.writes: list[tuple[int, int, list]] = []


@pytest.fixture
def modbus(monkeypatch) -> Traffic:
    traffic = Traffic()
    read, write = _Device.async_getValues, _Device.async_setValues

    async def recording_read(self, func_code, address, count=1):
        traffic.reads += 1
        return await read(self, func_code, address, count)

    async def recording_write(self, func_code, address, values):
        traffic.writes.append((func_code, address, list(values)))
        return await write(self, func_code, address, values)

    monkeypatch.setattr(_Device, "async_getValues", recording_read)
    monkeypatch.setattr(_Device, "async_setValues", recording_write)
    return traffic


async def run_polls(hass: HomeAssistant, driver: str) -> None:
    for _ in range(RUN_S * 10):
        await asyncio.sleep(0.1)
        await hass.async_block_till_done()
    assert hass.states.get(connected(driver)).state == "on"


async def test_aurora2_modbus_only_reads(hass: HomeAssistant, socket_enabled, modbus: Traffic):
    unit = FakeAdlar(aurora2_registers(), coils={0x1000: 0, 0x1001: 0})
    await unit.start()
    try:
        entry = make_entry(unit, **POLLS)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await wait_for(hass, "sensor.adlar_heatpump_modbus_adlar_firmware_mcu", "v4.3.3", timeout=30)
        reads = modbus.reads
        await run_polls(hass, "modbus")
        assert modbus.reads > reads
        assert modbus.writes == []
        assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await unit.stop()


async def test_aurora3_modbus_only_reads(hass: HomeAssistant, socket_enabled, modbus: Traffic):
    unit = FakeAdlar3()
    await unit.start()
    try:
        entry = await setup_aurora3(hass, unit, poll_superfast_s=2)
        reads = modbus.reads
        await run_polls(hass, "aurora3")
        assert modbus.reads > reads
        assert modbus.writes == []
        assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await unit.stop()


async def test_tuya_only_reads(hass: HomeAssistant, socket_enabled, monkeypatch):
    fake = FakeTuyaDevice({"1": True, "2": "heating_mode", "4": 45, "21": 32, "22": 30, "26": 5, "104": 25000})
    await fake.start()
    try:
        entry = tuya_entry(fake, monkeypatch)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await wait_for(hass, connected("tuya"), "on", timeout=10)
        await run_polls(hass, "tuya")
        # Tuya pusht wijzigingen: na de statusvraag bij het verbinden volgen alleen heartbeats
        assert any(cmd == DP_QUERY for cmd, _body in fake.received)
        assert [body for cmd, body in fake.received if cmd == CONTROL] == []
        assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()
