"""De Tuya-driver in Home Assistant tegen de nep-warmtepomp op localhost: koppelen, entiteiten, opties, acties en
apparaatautomatiseringen per driver."""
from __future__ import annotations

import asyncio

import pytest
import voluptuous as vol
from homeassistant.components.device_automation import DeviceAutomationType, async_get_device_automations
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.adlar_heatpump.const import DOMAIN
from custom_components.adlar_heatpump.driver_registry import DRIVERS
from custom_components.adlar_heatpump.drivers.intelligent_heat_pump.device import AdlarTuyaDevice
from custom_components.adlar_heatpump.lib.tuya.services import tuya_connection_service as module
from custom_components.adlar_heatpump.lib.tuya.services.tuya_connection_service import TuyaConnectionService
from custom_components.adlar_heatpump.lib.tuya.tuya_link import TuyaLink
from custom_components.adlar_heatpump.services import INPUT_ACTIONS

from .fake_tuya import DEVICE_ID, LOCAL_KEY, FakeTuyaDevice
from .test_integration import start_pairing, wait_for

TUYA = DRIVERS["tuya"]


@pytest.fixture
async def fake(socket_enabled):
    device = FakeTuyaDevice({"1": True, "2": "heating_mode", "4": 45, "21": 32, "22": 30, "26": 5, "104": 25000})
    await device.start()
    yield device
    await device.stop()


@pytest.fixture(autouse=True)
def _tuya(enable_custom_integrations, monkeypatch):
    monkeypatch.setattr(TuyaConnectionService, "STARTUP_DELAY_MS", 0)
    monkeypatch.setitem(module.DC, "CONNECTION_ATTEMPT_TIMEOUT_MS", 2000)
    monkeypatch.setattr(TuyaLink, "SOCKET_TIMEOUT_S", 1.0)


def tuya_entry(fake: FakeTuyaDevice, monkeypatch) -> MockConfigEntry:
    # De nep-warmtepomp luistert niet op de vaste Tuya-poort 6668
    monkeypatch.setattr(AdlarTuyaDevice, "create_link",
                        lambda _self, **kwargs: TuyaLink(port=fake.port, **kwargs), raising=False)
    return MockConfigEntry(
        domain=DOMAIN, title="Intelligent Heat Pump", unique_id=f"tuya-{DEVICE_ID}",
        data={"driver": "tuya", "device_id": DEVICE_ID, "local_key": LOCAL_KEY, "ip_address": "127.0.0.1",
              "protocol_version": "3.3"})


async def until(condition, timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.05)):
        if condition():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("voorwaarde niet bereikt")


async def test_config_flow_pairs_a_tuya_heat_pump_like_homey(hass: HomeAssistant):
    result = await start_pairing(hass, "tuya")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"device_id": DEVICE_ID, "local_key": " ", "ip_address": "192.0.2.20",
                            "protocol_version": "3.3"})
    assert result["errors"] == {"base": "credentials_required"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"device_id": f" {DEVICE_ID} ", "local_key": LOCAL_KEY, "ip_address": "192.0.2.20",
                            "protocol_version": "3.4"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Naam en id zoals list_devices van de Homey-driver
    assert result["title"] == "Intelligent Heat Pump"
    assert result["data"] == {"driver": "tuya", "device_id": DEVICE_ID, "local_key": LOCAL_KEY,
                              "ip_address": "192.0.2.20", "protocol_version": "3.4"}
    assert result["result"].unique_id == f"tuya-{DEVICE_ID}"
    await hass.config_entries.async_unload(result["result"].entry_id)

    again = await start_pairing(hass, "tuya")
    again = await hass.config_entries.flow.async_configure(
        again["flow_id"], {"device_id": DEVICE_ID, "local_key": LOCAL_KEY, "ip_address": "192.0.2.21",
                           "protocol_version": "3.3"})
    assert again["type"] is FlowResultType.ABORT
    assert again["reason"] == "already_configured"


async def test_tuya_entry_runs_the_tuya_driver(hass: HomeAssistant, fake: FakeTuyaDevice, monkeypatch):
    entry = tuya_entry(fake, monkeypatch)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "number.adlar_heatpump_tuya_target_temperature", "45")
    runtime = entry.runtime_data
    device = runtime.device
    assert isinstance(device, AdlarTuyaDevice)
    # Het koppelen in Homey zet de inloggegevens ook in de store van het device
    assert device.get_store_value("device_id") == DEVICE_ID
    assert device.get_setting("protocol_version") == "3.3"

    # Entiteiten: de capabilities van het device en de twee configuratie-entiteiten
    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert {e.unique_id for e in entities} == {
        f"{entry.entry_id}_{key}" for key in [*device.get_capabilities(), *TUYA.config_entities]}
    setpoint = hass.states.get("number.adlar_heatpump_tuya_target_temperature")
    assert (setpoint.attributes["min"], setpoint.attributes["max"]) == (5, 75)
    # Tuya noemt de setpoint anders dan Modbus: een eigen vertaalsleutel
    assert registry.async_get("number.adlar_heatpump_tuya_target_temperature").translation_key == "tuya_target_temperature"
    assert registry.async_get("sensor.adlar_heatpump_tuya_measure_temperature_temp_top").translation_key \
        == "measure_temperature_temp_top"
    device_id = registry.async_get("number.adlar_heatpump_tuya_target_temperature").device_id
    assert dr.async_get(hass).async_get(device_id).model == "Aurora I/II via Tuya"

    # Opties: de groepen van de Tuya-driver; de verbinding mag niet leeg
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["menu_options"] == [group["id"] for group in TUYA.settings_groups]
    assert result["menu_options"][0] == "tuya_connection"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "tuya_connection"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device_id": "", "local_key": LOCAL_KEY, "ip_address": "127.0.0.1",
                            "protocol_version": "3.3"})
    assert result["errors"] == {"base": "credentials_required"}

    # Een gedeelde actie controleert met de kaart van de Tuya-driver (5–75 °C, Modbus 15–60 °C)
    await hass.services.async_call(DOMAIN, "set_target_temperature", {"temperature": 70, "decimal_handling": "round"},
                                   blocking=True)
    await until(lambda: fake.dps["4"] == 70)
    # Buiten het ruimste bereik weigert het schema van de actie al
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, "set_target_temperature",
                                       {"temperature": 80, "decimal_handling": "round"}, blocking=True)
    # Alleen Modbus: registers en de instelactie per modus
    with pytest.raises(ServiceValidationError, match="Modbus"):
        await hass.services.async_call(DOMAIN, "get_registers", {}, blocking=True, return_response=True)
    with pytest.raises(ServiceValidationError, match="bestaat niet"):
        await hass.services.async_call(DOMAIN, "set_setpoint_for_mode", {"target": "heating", "temperature": 40,
                                                                         "decimal_handling": "round"},
                                       blocking=True)

    # De routes van het Tuya-dashboard als acties; de datapunten zijn wat de warmtepomp meldde
    fake.push({"4": 70})

    async def setpoint_dps() -> object:
        rows = await hass.services.async_call(DOMAIN, "tuya_get_datapoints", {}, blocking=True, return_response=True)
        return next(row for row in rows["items"] if row["id"] == 4)["value"]

    for _ in range(100):
        if await setpoint_dps() == 70:
            break
        await asyncio.sleep(0.05)
    assert await setpoint_dps() == 70
    command = await hass.services.async_call(DOMAIN, "tuya_send_command",
                                             {"capability": "target_temperature", "value": 47}, blocking=True,
                                             return_response=True)
    assert command["status"] == "requested"
    await until(lambda: fake.dps["4"] == 47)
    with pytest.raises(ServiceValidationError, match="invalid_value"):
        await hass.services.async_call(DOMAIN, "tuya_send_command", {"capability": "target_temperature", "value": 99},
                                       blocking=True, return_response=True)

    # Elke voorwaarde- en actiekaart van de Tuya-driver heeft een run listener (app.ts, flow-helpers en de
    # flowkaartservice), ook de invoeracties
    flow = device.homey.flow
    assert [card for card in TUYA.conditions if flow.get_condition_card(card)._run_listener is None] == []
    assert [name for name, card in TUYA.actions.items()
            if flow.get_action_card(card["card"])._run_listener is None] == []
    assert [name for name in INPUT_ACTIONS if flow.get_action_card(name)._run_listener is None] == []

    # Apparaatautomatiseringen: de kaarten van de Tuya-driver
    triggers = await async_get_device_automations(hass, DeviceAutomationType.TRIGGER, [device_id])
    assert {t["type"] for t in triggers[device_id] if t["domain"] == DOMAIN} == set(TUYA.triggers)
    conditions = await async_get_device_automations(hass, DeviceAutomationType.CONDITION, [device_id])
    assert {c["type"] for c in conditions[device_id] if c["domain"] == DOMAIN} == set(TUYA.conditions)

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_modbus_rejects_a_setpoint_only_tuya_allows(hass: HomeAssistant, adlar):
    """De gedeelde actie set_target_temperature: het schema neemt 5–75 °C, de Modbus-kaart controleert 15–60 °C."""
    from .test_integration import make_entry

    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "number.adlar_heatpump_modbus_target_temperature", "45", timeout=30)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "set_target_temperature",
                                       {"temperature": 70, "decimal_handling": "round"}, blocking=True)
    with pytest.raises(ServiceValidationError, match="Tuya"):
        await hass.services.async_call(DOMAIN, "tuya_get_events", {}, blocking=True, return_response=True)
    assert await hass.config_entries.async_unload(entry.entry_id)
