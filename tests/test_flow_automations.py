"""Fase 6 in Home Assistant: de flowkaarten als apparaattriggers, apparaatvoorwaarden en acties (besluit D)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
import voluptuous as vol
from homeassistant.components import automation
from homeassistant.components.device_automation import DeviceAutomationType, async_get_device_automations
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.adlar_heatpump import device_condition, device_trigger, flows
from custom_components.adlar_heatpump.const import DOMAIN
from custom_components.adlar_heatpump.flow_cards_data import ACTIONS, CONDITIONS, TRIGGERS
from custom_components.adlar_heatpump.own_flow_cards import OWN_CONDITIONS, OWN_MODBUS_TRIGGERS

from .fake_adlar import FakeAdlar
from .test_integration import make_entry, wait_for


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations, monkeypatch):
    from custom_components.adlar_heatpump.lib.modbus.services import modbus_connection_service

    monkeypatch.setattr(modbus_connection_service, "INITIAL_CONNECT_DELAY_MS", 0)


async def setup(hass: HomeAssistant, adlar: FakeAdlar):
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "number.adlar_heatpump_modbus_target_temperature", "45")
    device_id = next(d.id for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id))
    return entry, entry.runtime_data.device, device_id


def test_card_counts_match_decision_d():
    assert (len(TRIGGERS), len(CONDITIONS), len(ACTIONS)) == (42, 24, 16)
    assert sum(1 for a in ACTIONS.values() if not a["response"]) == 9
    assert TRIGGERS["total_consumption_milestone"]["args"][0]["step"] == 1
    # Homey 3.16.2: een trendkeuze én "is / is niet" (`COP-trend !{{is|is niet}} [[trend]]`)
    assert CONDITIONS["cop_trend_analysis_modbus"]["outcome"][1]["nl"] == "is niet"
    assert [v["id"] for v in CONDITIONS["cop_trend_analysis_modbus"]["args"][-1]["values"]] == [
        "improving", "stable", "degrading"]
    assert CONDITIONS["device_power_is_modbus"]["outcome"][1]["nl"] == "is niet"


async def test_device_lists_triggers_and_conditions_with_the_card_fields(hass: HomeAssistant, adlar: FakeAdlar):
    entry, _device, device_id = await setup(hass, adlar)
    triggers = (await async_get_device_automations(hass, DeviceAutomationType.TRIGGER, [device_id]))[device_id]
    conditions = (await async_get_device_automations(hass, DeviceAutomationType.CONDITION, [device_id]))[device_id]
    assert {t["type"] for t in triggers if t["domain"] == DOMAIN} == {*TRIGGERS, *OWN_MODBUS_TRIGGERS}
    assert {c["type"] for c in conditions if c["domain"] == DOMAIN} == {*CONDITIONS, *OWN_CONDITIONS["modbus"]}

    capabilities = await device_trigger.async_get_trigger_capabilities(
        hass, {"type": "inlet_temperature_changed_modbus"})
    names = [str(key) for key in capabilities["extra_fields"].schema]
    assert names == ["condition", "temperature"]
    capabilities = await device_condition.async_get_condition_capabilities(hass, {"type": "heating_mode_is_modbus"})
    assert [str(key) for key in capabilities["extra_fields"].schema] == ["outcome", "mode"]
    assert await device_condition.async_get_condition_capabilities(hass, {"type": "fault_active_modbus"}) != {}
    assert await device_trigger.async_get_trigger_capabilities(hass, {"type": "heating_mode_changed"}) == {}

    with pytest.raises(vol.Invalid):  # een schuif houdt het bereik van de kaart aan
        await device_trigger.async_validate_trigger_config(hass, {
            "platform": "device", "domain": DOMAIN, "device_id": device_id,
            "type": "inlet_temperature_changed_modbus", "condition": "above", "temperature": 81})
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_heat_pump_of_a_device_is_found_without_deprecated_calls(hass: HomeAssistant, monkeypatch):
    """Ook bij een oud apparaat-id dat van meer koppelingen was (bijvoorbeeld met een helper erbij)."""
    entries = [MockConfigEntry(domain=domain, unique_id=unique_id)
               for domain, unique_id in (("template", "x"), (DOMAIN, "modbus-192.0.2.1-1"), (DOMAIN, "tuya-1"))]
    for entry in entries:
        entry.add_to_hass(hass)
    devices = {
        "tuya": SimpleNamespace(identifiers={(DOMAIN, "tuya-1")}),
        "met helper": SimpleNamespace(identifiers={("template", "x"), (DOMAIN, "modbus-192.0.2.1-1")}),
        "ander": SimpleNamespace(identifiers={("template", "x")}),
    }
    # Zonder config_entries en config_entry_id: een aanroep daarvan geeft een fout
    monkeypatch.setattr(flows.dr, "async_get", lambda _hass: SimpleNamespace(async_get=devices.get))
    assert flows.entry_id_for_device(hass, "tuya") == entries[2].entry_id
    assert flows.entry_id_for_device(hass, "met helper") == entries[1].entry_id
    assert flows.entry_id_for_device(hass, "ander") is None
    assert flows.entry_id_for_device(hass, "onbekend") is None


async def test_trigger_condition_and_tokens_in_an_automation(hass: HomeAssistant, adlar: FakeAdlar):
    entry, device, device_id = await setup(hass, adlar)
    calls = async_mock_service(hass, "test", "automation")
    assert await async_setup_component(hass, automation.DOMAIN, {automation.DOMAIN: [
        {"alias": "boven 40",
         "triggers": [{"trigger": "device", "domain": DOMAIN, "device_id": device_id,
                       "type": "inlet_temperature_changed_modbus", "condition": "above", "temperature": 40}],
         "conditions": [{"condition": "device", "domain": DOMAIN, "device_id": device_id,
                         "type": "device_power_is_modbus", "state": "on"}],
         "actions": [{"action": "test.automation",
                      "data": {"t": "{{ trigger.tokens.current_temperature }}", "w": "boven"}}]},
        {"alias": "onder 40",
         "triggers": [{"trigger": "device", "domain": DOMAIN, "device_id": device_id,
                       "type": "inlet_temperature_changed_modbus", "condition": "below", "temperature": 40}],
         "conditions": [{"condition": "device", "domain": DOMAIN, "device_id": device_id,
                         "type": "device_power_is_modbus", "outcome": "is_not", "state": "off"}],
         "actions": [{"action": "test.automation", "data": {"w": "onder"}}]},
    ]})
    await wait_for(hass, "switch.adlar_heatpump_modbus_onoff", "on")

    await device.trigger_flow_card("inlet_temperature_changed_modbus", {"current_temperature": 45.5},
                                   {"condition": "above", "temperature": 45.5})
    await hass.async_block_till_done()
    assert [(c.data["w"], c.data.get("t")) for c in calls] == [("boven", 45.5)]

    calls.clear()
    await device.trigger_flow_card("inlet_temperature_changed_modbus", {"current_temperature": 35},
                                   {"condition": "below", "temperature": 35})
    await hass.async_block_till_done()
    assert [c.data["w"] for c in calls] == ["onder"]

    # Verbinding uit: de voorwaarde van de eerste automatisering is niet meer waar
    calls.clear()
    device.set_capability_value("onoff", False)
    await device.trigger_flow_card("inlet_temperature_changed_modbus", {"current_temperature": 45},
                                   {"condition": "above", "temperature": 45})
    await hass.async_block_till_done()
    assert calls == []

    # Het vermogensdrempelfilter leest de velden van de flows (getArgumentValues)
    card = device.homey.flow.get_device_trigger_card("inlet_temperature_changed_modbus")
    assert await card.get_argument_values(device) == [{"condition": "above", "temperature": 40},
                                                      {"condition": "below", "temperature": 40}]
    assert await hass.config_entries.async_unload(entry.entry_id)
    # Een niet-geladen warmtepomp: de voorwaarde is onwaar
    check = device_condition.async_condition_from_config(hass, {
        "condition": "device", "domain": DOMAIN, "device_id": device_id, "type": "fault_active_modbus",
        "outcome": "is_not"})
    assert check(hass, {}) is False


async def test_actions_set_and_compute(hass: HomeAssistant, adlar: FakeAdlar):
    entry, _device, _ = await setup(hass, adlar)

    async def action(name: str, **data):
        return await hass.services.async_call(DOMAIN, name, data, blocking=True,
                                              return_response=ACTIONS[name]["response"])

    await action("set_target_temperature", temperature=41.6, decimal_handling="round")
    assert adlar.get(0x0301) == 42
    with pytest.raises(ServiceValidationError, match="whole number"):
        await action("set_target_temperature", temperature=41.5, decimal_handling="error")
    await action("set_heating_mode", mode="floor_heating")
    assert adlar.get(0x0304) == 3
    await action("set_hotwater_temperature", temperature=55)
    assert adlar.get(0x0302) == 55
    await action("set_device_onoff", state="off")
    assert adlar.get(0x0305) == 0

    assert await action("calculate_curve_value", input_value="12", curve="< 0 : 45\n< 10 : 40\ndefault : 35") == {
        "result_value": 35}
    report = await action("generate_performance_report")
    assert set(report) == {"overall_score", "rating", "summary", "recommendations", "report_json"}
    assert (await action("get_seasonal_mode"))["mode"] in ("heating", "cooling")
    with pytest.raises(ServiceValidationError, match="No matching time range"):
        await action("calculate_time_based_value", schedule="00:00-00:01: 1")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_cop_trend_condition_with_is_not(hass: HomeAssistant, adlar: FakeAdlar):
    """Homey 3.16.2: de COP-trendvoorwaarde heeft een trendkeuze en "is / is niet"."""
    from types import SimpleNamespace

    entry, device, device_id = await setup(hass, adlar)
    capabilities = await device_condition.async_get_condition_capabilities(
        hass, {"type": "cop_trend_analysis_modbus"})
    assert [str(key) for key in capabilities["extra_fields"].schema] == ["outcome", "hours", "trend"]

    rolling = SimpleNamespace(get_trend_analysis=lambda _hours: {"trend": "stable", "strength": 0.1, "trendKey": "x"})
    device.coordinator.get_rolling_cop_calculator = lambda: rolling

    def check(outcome: str, trend: str) -> bool:
        config = device_condition.CONDITION_SCHEMA({
            "condition": "device", "domain": DOMAIN, "device_id": device_id,
            "type": "cop_trend_analysis_modbus", "outcome": outcome, "hours": 24, "trend": trend})
        return device_condition.async_condition_from_config(hass, config)(hass, {})

    assert [check("is", t) for t in ("improving", "stable", "degrading")] == [False, True, False]
    assert [check("is_not", t) for t in ("improving", "stable", "degrading")] == [True, False, True]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_power_threshold_trigger_fires_in_an_automation(hass: HomeAssistant, adlar: FakeAdlar):
    """app.ts registreert de run listener van power_threshold_exceeded; de monitor leest de drempels opnieuw zodra
    een flow met de kaart verandert (Homey: het 'update'-event van de kaart)."""
    entry, device, device_id = await setup(hass, adlar)
    monitor = device.coordinator.get_energy_tracking()._power_threshold_monitor
    await monitor.check(1000, 500)  # nog geen flow
    calls = async_mock_service(hass, "test", "automation")
    assert await async_setup_component(hass, automation.DOMAIN, {automation.DOMAIN: [
        {"alias": "boven 1500 W",
         "triggers": [{"trigger": "device", "domain": DOMAIN, "device_id": device_id,
                       "type": "power_threshold_exceeded", "threshold": 1500}],
         "actions": [{"action": "test.automation", "data": {"p": "{{ trigger.tokens.current_power }}"}}]},
    ]})
    await hass.async_block_till_done()

    await monitor.check(1200, 1_000)
    await monitor.check(1800, 2_000)
    await hass.async_block_till_done()
    assert [c.data["p"] for c in calls] == [1800]
    assert await hass.config_entries.async_unload(entry.entry_id)
