"""De koppeling in Home Assistant tegen een Aurora II op localhost: config flow, entiteiten, opties, unload."""
from __future__ import annotations

import asyncio
import json

import pytest
from homeassistant import config_entries
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.adlar_heatpump.const import DOMAIN
from custom_components.adlar_heatpump.homey.capabilities_data import CAPABILITIES
from custom_components.adlar_heatpump.homey.own_capabilities import OWN_AURORA2_CAPABILITIES, OWN_CAPABILITIES, OWN_MODBUS_CAPABILITIES
from custom_components.adlar_heatpump.lib.modbus.services import modbus_connection_service
from custom_components.adlar_heatpump.settings_data import CONFIG_ENTITIES

from .fake_adlar import FakeAdlar, aurora2_registers


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations, monkeypatch):
    monkeypatch.setattr(modbus_connection_service, "INITIAL_CONNECT_DELAY_MS", 0)


def make_entry(unit: FakeAdlar, **options) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN, title="Aurora I/II Modbus (127.0.0.1)", unique_id="modbus-127.0.0.1-1",
        data={"modbus_host": "127.0.0.1", "modbus_port": unit.port, "modbus_unit_id": 1}, options=options)


async def wait_for(hass: HomeAssistant, entity_id: str, expected: str, timeout: float = 5) -> None:
    for _ in range(int(timeout / 0.05)):
        await hass.async_block_till_done()
        state = hass.states.get(entity_id)
        if state and state.state == expected:
            return
        await asyncio.sleep(0.05)
    state = hass.states.get(entity_id)
    raise AssertionError(f"{entity_id} = {state.state if state else None}, verwacht {expected}")


async def start_pairing(hass: HomeAssistant, driver: str) -> dict:
    """Eerst de keuze van de driver (zoals "apparaat toevoegen" in Homey), dan het koppelscherm van die driver."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["modbus", "aurora3", "tuya"]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": driver})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == driver
    return result


async def test_config_flow_creates_entry_like_homey_pairing(hass: HomeAssistant):
    result = await start_pairing(hass, "modbus")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"modbus_host": "  ", "modbus_port": 502, "modbus_unit_id": 1})
    assert result["errors"] == {"modbus_host": "host_required"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"modbus_host": " 192.0.2.10 ", "modbus_port": 502, "modbus_unit_id": 1})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Aurora I/II Modbus (192.0.2.10)"
    assert result["data"] == {"driver": "modbus", "modbus_host": "192.0.2.10", "modbus_port": 502,
                              "modbus_unit_id": 1}
    assert result["result"].unique_id == "modbus-192.0.2.10-1"

    again = await start_pairing(hass, "modbus")
    again = await hass.config_entries.flow.async_configure(
        again["flow_id"], {"modbus_host": "192.0.2.10", "modbus_port": 502, "modbus_unit_id": 1})
    assert again["type"] is FlowResultType.ABORT
    assert again["reason"] == "already_configured"
    await hass.config_entries.async_unload(result["result"].entry_id)


async def test_entities_follow_the_heat_pump(hass: HomeAssistant, adlar: FakeAdlar):
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)

    # Metingen (fast/superfast), bediening (medium) en versie (once)
    await wait_for(hass, "sensor.adlar_heatpump_modbus_measure_temperature_outlet", "35")
    await wait_for(hass, "number.adlar_heatpump_modbus_target_temperature", "45")
    await wait_for(hass, "switch.adlar_heatpump_modbus_onoff", "on")
    await wait_for(hass, "select.adlar_heatpump_modbus_adlar_mode", "1")
    # ONCE-groep: de eerste lezing van beschrijfbare registers na een start wordt herlezen (bevestiging)
    await wait_for(hass, "sensor.adlar_heatpump_modbus_adlar_firmware_mcu", "v4.3.3", timeout=30)
    await wait_for(hass, "binary_sensor.adlar_heatpump_modbus_adlar_connection_active", "on")
    await wait_for(hass, "sensor.adlar_heatpump_modbus_measure_voltage", "230.0")

    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    # alle 117 + 7 interne vermogenscapabilities, die van de koppeling zelf, en de twee instellingen met een entiteit
    keys = [*CAPABILITIES, *OWN_CAPABILITIES, *OWN_MODBUS_CAPABILITIES, *OWN_AURORA2_CAPABILITIES,
            *CONFIG_ENTITIES]
    assert len(entities) == len(keys)
    assert {e.unique_id for e in entities} == {f"{entry.entry_id}_{key}" for key in keys}

    outlet = hass.states.get("sensor.adlar_heatpump_modbus_measure_temperature_outlet")
    assert outlet.attributes["unit_of_measurement"] == "°C"
    assert outlet.attributes["device_class"] == "temperature"
    mode = hass.states.get("select.adlar_heatpump_modbus_adlar_mode")
    assert "7" in mode.attributes["options"]
    setpoint = hass.states.get("number.adlar_heatpump_modbus_target_temperature")
    assert (setpoint.attributes["min"], setpoint.attributes["max"], setpoint.attributes["step"]) == (15, 60, 1)

    # Een waarde die verandert, komt bij de volgende fast/superfast-poll door
    adlar.set(0x0050, 37)
    await wait_for(hass, "sensor.adlar_heatpump_modbus_measure_temperature_outlet", "37", timeout=12)

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_versions_appear_when_another_block_of_the_same_poll_fails(hass: HomeAssistant, adlar: FakeAdlar):
    """De pollgroep `once` meldt niets als een ander blok erin mislukt; de groep `medium` toont de versies alsnog."""
    del adlar.device.registers[0x0100]  # P00–P10
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "sensor.adlar_heatpump_modbus_adlar_firmware_mcu", "v4.3.3", timeout=45)
    assert hass.states.get("sensor.adlar_heatpump_modbus_adlar_protocol_version").state.startswith("v")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_fan_is_a_frequency_and_replaces_the_old_rpm_label(hass: HomeAssistant, adlar: FakeAdlar):
    """Register 0x0041 is in Hz. Een bestaande sensor houdt haar entity-ID en krijgt de nieuwe eenheid en naam."""
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    entity_id = "sensor.adlar_heatpump_modbus_adlar_fan_speed"
    registry.async_get_or_create("sensor", DOMAIN, f"{entry.entry_id}_adlar_fan_speed", config_entry=entry,
                                 suggested_object_id="adlar_heatpump_modbus_adlar_fan_speed",
                                 unit_of_measurement="RPM", translation_key="adlar_fan_speed")
    adlar.set(0x0041, 34)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, entity_id, "34")

    state = hass.states.get(entity_id)
    assert state.attributes["unit_of_measurement"] == "Hz"
    assert state.attributes["device_class"] == "frequency"
    assert state.attributes["friendly_name"].endswith("Fan frequency")
    assert registry.async_get(entity_id).unit_of_measurement == "Hz"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_cop_and_energy_like_homey(hass: HomeAssistant, adlar: FakeAdlar, hass_storage):
    """COP per poll (direct thermisch: 20 l/min, 30 → 35 °C, 1200 W), gemeten vermogen en opslag bij unload."""
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)

    await wait_for(hass, "sensor.adlar_heatpump_modbus_adlar_cop", "5.81")
    await wait_for(hass, "sensor.adlar_heatpump_modbus_adlar_cop_method", "Direct Thermal 🟢")  # taal van HA: Engels
    await wait_for(hass, "sensor.adlar_heatpump_modbus_measure_power", "1200")

    # Zonder geldige COP (geen temperatuurverschil) zet de service null: de sensor wordt 'unknown'
    adlar.set(0x0050, 30)
    await wait_for(hass, "sensor.adlar_heatpump_modbus_adlar_cop", "unknown", timeout=12)

    assert await hass.config_entries.async_unload(entry.entry_id)
    stored = hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]
    rolling = stored["rolling_cop_data"]
    assert rolling["version"] == 2
    assert sum(hour[1] for hour in rolling["hours"]) > sum(hour[2] for hour in rolling["hours"]) > 0
    # Het uur staat klaar en telt voor SCOP zodra het gemiddelde bekend is (eens per 5 minuten)
    [scop_hour] = stored["scop_data"]["dailyData"][0][1]["measurements"]
    assert scop_hour["runtimeHours"] == 0
    assert stored["energy_tracking_day"]
    assert stored["last_energy_update"] > 0


async def test_faults_with_description_and_sys1(hass: HomeAssistant, socket_enabled):
    """Storing in 0x0002 en in 0x0007 (aandrijving): omschrijving uit de bitnaam, SYS1 telt mee in fout 3."""
    unit = FakeAdlar({**aurora2_registers(), 0x0002: 0x0001, 0x0007: 0x0001}, coils={0x1000: 0, 0x1001: 0})
    await unit.start()
    try:
        entry = make_entry(unit)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await wait_for(hass, "sensor.adlar_heatpump_modbus_adlar_fault_active", "Wrong phase; IPM overcurrent")
        await wait_for(hass, "sensor.adlar_heatpump_modbus_adlar_fault", "2")
        await wait_for(hass, "binary_sensor.adlar_heatpump_modbus_adlar_fault_1", "on")
        await wait_for(hass, "binary_sensor.adlar_heatpump_modbus_adlar_fault_3", "on")
        assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await unit.stop()


async def test_power_measurements_option_removes_and_restores_entities(hass: HomeAssistant, adlar: FakeAdlar):
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "sensor.adlar_heatpump_modbus_measure_voltage", "230.0")
    registry = er.async_get(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "features"})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"enable_power_measurements": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    coordinator = entry.runtime_data.device.coordinator
    await hass.async_block_till_done()
    for _ in range(100):
        if registry.async_get("sensor.adlar_heatpump_modbus_measure_voltage") is None:
            break
        await asyncio.sleep(0.05)
    assert registry.async_get("sensor.adlar_heatpump_modbus_measure_voltage") is None
    assert registry.async_get("sensor.adlar_heatpump_modbus_measure_temperature_outlet") is not None

    hass.config_entries.async_update_entry(entry, options={"enable_power_measurements": True})
    await hass.async_block_till_done()
    # Zoals Homey: de entiteit is er meteen weer, de waarde volgt bij de volgende poll, zonder herstart van de coördinator
    assert registry.async_get("sensor.adlar_heatpump_modbus_measure_voltage") is not None
    assert entry.runtime_data.device.coordinator is coordinator
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_settings_reach_the_services_without_restart(hass: HomeAssistant, adlar: FakeAdlar):
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "sensor.adlar_heatpump_modbus_measure_temperature_outlet", "35")
    device = entry.runtime_data.device
    coordinator = device.coordinator
    adaptive = coordinator.get_adaptive_control()
    assert hass.states.get("switch.adlar_heatpump_modbus_adaptive_control_enabled").state == "off"
    assert hass.states.get("select.adlar_heatpump_modbus_adaptive_control_mode").state == "classic"

    # Configuratie-entiteiten: via de opties naar onSettings
    await hass.services.async_call("switch", "turn_on",
                                   {"entity_id": "switch.adlar_heatpump_modbus_adaptive_control_enabled"}, blocking=True)
    await hass.services.async_call("select", "select_option", {
        "entity_id": "select.adlar_heatpump_modbus_adaptive_control_mode", "option": "positional_floor"}, blocking=True)
    await hass.async_block_till_done()
    assert device.get_setting("adaptive_control_mode") == "positional_floor"
    assert hass.states.get("select.adlar_heatpump_modbus_adaptive_control_mode").state == "positional_floor"
    assert device.coordinator is coordinator
    # Zonder binnentemperatuur start de regeling niet; zoals in Homey gaat de instelling na 100 ms weer uit
    for _ in range(40):
        await asyncio.sleep(0.05)
        if entry.options.get("adaptive_control_enabled") is False:
            break
    await hass.async_block_till_done()
    assert entry.options["adaptive_control_enabled"] is False
    assert hass.states.get("switch.adlar_heatpump_modbus_adaptive_control_enabled").state == "off"
    assert not adaptive.is_adaptive_control_enabled()

    # setSettings door de app: bewaard in de opties, zonder onSettings
    calls: list[list[str]] = []
    original = device.on_settings

    async def spy(old, new, changed):
        calls.append(changed)
        await original(old, new, changed)

    device.on_settings = spy
    await device.set_settings({"price_threshold_mode": "fixed"})
    await hass.async_block_till_done()
    assert entry.options["price_threshold_mode"] == "fixed"
    assert calls == []

    # Pollen gewijzigd: de coördinator herstart, de koppeling blijft geladen
    hass.config_entries.async_update_entry(entry, options={**entry.options, "poll_slow_s": 600})
    await hass.async_block_till_done()
    assert calls == [["poll_slow_s"]]
    assert device.coordinator is not coordinator
    assert entry.state is ConfigEntryState.LOADED
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_options_reject_a_too_small_setpoint_range(hass: HomeAssistant, adlar: FakeAdlar):
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "adaptive_control"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {
        "adaptive_control_enabled": False, "adaptive_control_mode": "classic",
        "adaptive_min_setpoint": 30, "adaptive_max_setpoint": 31})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "adaptive_setpoint_range"}
    assert "adaptive_max_setpoint" not in entry.options
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unreachable_heat_pump_keeps_setup_running(hass: HomeAssistant, socket_enabled):
    unit = FakeAdlar({})
    await unit.start()
    port = unit.port
    await unit.stop()
    entry = MockConfigEntry(domain=DOMAIN, title="Aurora I/II Modbus (127.0.0.1)", unique_id="modbus-127.0.0.1-1",
                            data={"modbus_host": "127.0.0.1", "modbus_port": port, "modbus_unit_id": 1})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    state = hass.states.get("sensor.adlar_heatpump_modbus_measure_temperature_outlet")
    assert state is not None and state.state == "unknown"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_controls_write_to_the_heat_pump_like_homey(hass: HomeAssistant, adlar: FakeAdlar):
    from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "number.adlar_heatpump_modbus_target_temperature", "45")

    async def call(domain: str, service: str, entity_id: str, **data):
        await hass.services.async_call(domain, service, {"entity_id": entity_id, **data}, blocking=True)

    await call("number", "set_value", "number.adlar_heatpump_modbus_target_temperature", value=40)
    assert adlar.get(0x0301) == 40
    assert hass.states.get("number.adlar_heatpump_modbus_target_temperature").state == "40.0"
    await call("number", "set_value", "number.adlar_heatpump_modbus_target_temperature_dhw", value=55)
    assert adlar.get(0x0302) == 55
    await call("number", "set_value", "number.adlar_heatpump_modbus_target_temperature_indoor", value=21.5)
    assert hass.states.get("number.adlar_heatpump_modbus_target_temperature_indoor").state == "21.5"
    with pytest.raises(ServiceValidationError):  # buiten de grenzen van de capability
        await call("number", "set_value", "number.adlar_heatpump_modbus_target_temperature", value=61)
    assert adlar.get(0x0301) == 40

    await call("switch", "turn_off", "switch.adlar_heatpump_modbus_onoff")
    assert adlar.get(0x0305) == 0
    await call("select", "select_option", "select.adlar_heatpump_modbus_adlar_mode", option="3")
    assert adlar.get(0x0304) == 3
    await call("select", "select_option", "select.adlar_heatpump_modbus_adlar_enum_work_mode_modbus", option="boost")
    assert adlar.get(0x0307) == 1
    await call("select", "select_option", "select.adlar_heatpump_modbus_adlar_enum_countdown_set", option="h3")
    await call("select", "select_option", "select.adlar_heatpump_modbus_adlar_enum_capacity_set_modbus", option="h2")
    from custom_components.adlar_heatpump.lib.modbus.protocol.adlar_enum_mappers import (
        enum_id_to_heating_curve,
        enum_id_to_hot_water_curve,
    )
    assert adlar.get(0x0314) == enum_id_to_heating_curve("H3")
    assert adlar.get(0x0315) == enum_id_to_hot_water_curve("H2")

    # Verbinding weg: de fout gaat naar de gebruiker en de waarde blijft staan (zoals Homey)
    await adlar.stop()
    await asyncio.sleep(0.05)
    with pytest.raises(HomeAssistantError):
        await call("number", "set_value", "number.adlar_heatpump_modbus_target_temperature", value=42)
    assert hass.states.get("number.adlar_heatpump_modbus_target_temperature").state in ("40.0", "unavailable")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_actions_from_the_expert_dashboard(hass: HomeAssistant, adlar: FakeAdlar):
    from homeassistant.exceptions import ServiceValidationError

    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "binary_sensor.adlar_heatpump_modbus_adlar_connection_active", "on")

    async def action(name: str, **data):
        return await hass.services.async_call(DOMAIN, name, data, blocking=True,
                                              return_response=name not in ("write_register", "set_diy_heating_curve"))

    catalog = await action("get_registers")
    assert [b["id"] for b in catalog["blocks"]][:3] == ["blok1_status", "blok2_sensors", "blok3_control"]

    read = await action("read_register", address="0x0301")
    assert (read["rawValue"], read["scaledValue"]) == (45, 45)
    l28 = await action("read_register", address=0x0811)
    assert l28["parameterRange"]["status"] == "available"
    assert (l28["parameterRange"]["min"], l28["parameterRange"]["max"]) == (-50, 0)
    assert (await action("get_parameter_ranges"))["ranges"][0]["address"] == 0x0811
    ranges = await action("read_parameter_ranges", addresses=[0x0811], refresh=True)
    assert ranges["ranges"][0]["max"] == 0
    words = await action("read_parameter_bank_block", start="0x0851", count=1)
    assert words["words"] == [0]

    await action("write_register", address="0x0301", raw_value=41)
    assert adlar.get(0x0301) == 41
    await action("set_diy_heating_curve", slope=-0.5, intercept=55)
    assert [adlar.get(a) for a in (0x0810, 0x0811, 0x0812)] == [0, 0xFFFB, 55]

    # Wijzigingslog, registercache en antwoordstatistiek: de DIY-stooklijn kwam via de dashboardroute
    changelog = {r["address"]: r for r in (await action("get_register_changelog"))["registers"]}
    assert changelog[0x0811]["lastWriter"] == "dashboard"
    assert changelog[0x0811]["lastOrigin"] == "dashboard"
    assert changelog[0x0811]["lastValueDecoded"] == -5
    cache = {r["address"]: r for r in (await action("get_register_cache"))["registers"]}
    assert (cache[0x0301]["rawValue"], cache[0x0301]["previousRawValue"]) == (41, 45)
    assert cache[0x0811]["rawValue"] == -5
    assert (await action("get_register_changelog", mode="cache"))["registers"][0]["mode"] == "cache"
    assert await action("get_modbus_stats") == {"mismatches": 0, "lastMismatch": None, "unconfirmed": 0,
                                                "lastUnconfirmed": None}

    # Teksten in de taal van Home Assistant (in de test: Engels), zoals het dashboard de browsertaal volgt
    for address, message in ((0x0309, "Heat pump clock"), (0x0308, "Read-only for investigation"),
                             (0x0851, "limit bank is read-only")):
        with pytest.raises(ServiceValidationError, match=message):
            await action("write_register", address=address, raw_value=1)
    with pytest.raises(ServiceValidationError, match="slope buiten bereik"):
        await action("set_diy_heating_curve", slope=-6, intercept=55)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_input_actions_feed_the_adaptive_control(hass: HomeAssistant, adlar: FakeAdlar):
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "number.adlar_heatpump_modbus_target_temperature", "45")
    device = entry.runtime_data.device
    adaptive = device.coordinator.get_adaptive_control()

    async def call(service: str, **data) -> None:
        await hass.services.async_call(DOMAIN, service, data, blocking=True)

    await call("receive_external_indoor_temperature", temperature_value="20.4")
    await call("set_desired_indoor_temperature", temperature=7)  # begrensd tot 15 °C, zoals de Homey-kaart
    assert device.get_capability_value("target_temperature.indoor") == 15
    await hass.async_block_till_done()
    assert float(hass.states.get("number.adlar_heatpump_modbus_target_temperature_indoor").state) == 15

    await hass.services.async_call("switch", "turn_on",
                                   {"entity_id": "switch.adlar_heatpump_modbus_adaptive_control_enabled"}, blocking=True)
    await hass.async_block_till_done()
    assert adaptive.is_adaptive_control_enabled()
    assert entry.options["adaptive_control_enabled"] is True

    await call("receive_external_wind_data", wind_speed=12)
    assert device.get_capability_value("adlar_external_wind_speed") == 12
    assert device.get_store_value("external_wind_speed") == 12
    assert isinstance(device.get_store_value("external_wind_speed_timestamp"), (int, float))
    assert device.get_capability_value("adlar_last_wind_received").endswith("| 12km/h")
    with pytest.raises(ServiceValidationError, match="Wind speed out of valid range"):
        await call("receive_external_wind_data", wind_speed=250)
    with pytest.raises(ServiceValidationError, match="valid number"):
        await call("receive_external_indoor_temperature", temperature_value="warm")

    await call("receive_external_ambient_data", temperature_value=4.5)
    assert device.get_outdoor_temperature_with_fallback() == 4.5
    assert device.get_capability_value("adlar_last_outdoor_temp_received").endswith("| 4.5°C")

    await call("receive_external_energy_prices", prices_json="[0.21, 0.18, 0.12, 0.25, 0.30, 0.22]")
    prices = json.loads(device.get_capability_value("energy_prices_data"))
    assert prices["hoursAvailable"] == 6
    assert prices["schedule"][0]["price"] == 0.21

    # All-in prijzen per kwartier (opties): per uur gemiddeld, en de getoonde prijs is de aangeleverde
    hass.config_entries.async_update_entry(entry, options={
        **entry.options, "price_input_interval": "quarter", "price_input_type": "all_in"})
    await hass.async_block_till_done()
    device = entry.runtime_data.device
    await call("receive_external_energy_prices", prices_json=json.dumps([0.20, 0.22, 0.24, 0.26] * 24))
    prices = json.loads(device.get_capability_value("energy_prices_data"))
    assert prices["hoursAvailable"] == 24
    assert prices["schedule"][0]["price"] == round((0.23 - 0.0182 - 0.11085) / 1.21, 4)
    assert device.get_capability_value("adlar_energy_price_current") == 0.23

    # 35 prijzen is geen heel aantal uren aan kwartieren: één melding, de prijzen worden gebruikt
    notices: list[str] = []
    persistent_notification.async_register_callback(hass, lambda _type, items: notices.extend(
        item["message"] for item in items.values()))
    for _ in range(2):
        await call("receive_external_energy_prices", prices_json=json.dumps([0.20] * 35))
    assert len(notices) == 1
    assert "35 energy prices received" in notices[0]
    assert json.loads(device.get_capability_value("energy_prices_data"))["hoursAvailable"] == 9

    await call("receive_external_flow_data", flow_value=18.5)
    assert device.coordinator.modbus_connection._service.external_flow_lpm == 18.5
    assert await hass.config_entries.async_unload(entry.entry_id)
