"""De Aurora III-driver in Home Assistant tegen een Aurora III op localhost (de waarden van de simulator van de
hoofdrepo): koppelen, entiteiten, bediening, acties en de waarschuwing bij registers 74/75."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.adlar_heatpump.const import DOMAIN
from custom_components.adlar_heatpump.drivers.intelligent_heatpump_aurora3 import device as aurora3_device
from custom_components.adlar_heatpump.drivers.intelligent_heatpump_aurora3.capabilities_data import CAPABILITIES
from custom_components.adlar_heatpump.drivers.intelligent_heatpump_aurora3.device import AdlarAurora3Device
from custom_components.adlar_heatpump.drivers.intelligent_heatpump_aurora3.settings_data import CONFIG_ENTITIES
from custom_components.adlar_heatpump.homey.own_capabilities import OWN_CAPABILITIES, OWN_MODBUS_CAPABILITIES
from custom_components.adlar_heatpump.lib.aurora3.protocol.adlar3_modbus_registers import SENSOR_REGISTERS
from custom_components.adlar_heatpump.lib.aurora3.services import service_coordinator as aurora3_coordinator
from custom_components.adlar_heatpump.lib.modbus.services import modbus_connection_service
from custom_components.adlar_heatpump.lib.modbus.services import service_coordinator as modbus_coordinator
from custom_components.adlar_heatpump.lib.shared import defrost_24h_counter, node_compat

from .fake_adlar3 import FakeAdlar3, sim3_input_registers
from .test_integration import make_entry, start_pairing, wait_for

OUTLET_TA = SENSOR_REGISTERS["outletWaterTemp"]["address"]


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations, monkeypatch):
    monkeypatch.setattr(modbus_connection_service, "INITIAL_CONNECT_DELAY_MS", 0)


@pytest.fixture
async def adlar3(socket_enabled):
    unit = FakeAdlar3()
    await unit.start()
    yield unit
    await unit.stop()


async def setup_aurora3(hass: HomeAssistant, unit: FakeAdlar3, **options) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, title="Aurora III Modbus (127.0.0.1)", unique_id="modbus-127.0.0.1-1",
        data={"driver": "aurora3", "modbus_host": "127.0.0.1", "modbus_port": unit.port, "modbus_unit_id": 1},
        options={"poll_fast_s": 5, "poll_medium_s": 15, **options})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    # Bediening komt met de medium-poll
    await wait_for(hass, "select.adlar_heatpump_aurora3_adlar_mode_aurora3", "2")
    return entry


async def wait_until(hass: HomeAssistant, check, timeout: float = 5) -> None:
    for _ in range(int(timeout / 0.05)):
        await hass.async_block_till_done()
        if check():
            return
        await asyncio.sleep(0.05)
    assert check()


async def test_pairing_offers_aurora3_with_the_modbus_pairing_screen(hass: HomeAssistant):
    result = await start_pairing(hass, "aurora3")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"modbus_host": "  ", "modbus_port": 502, "modbus_unit_id": 1})
    assert result["errors"] == {"modbus_host": "host_required"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"modbus_host": " 192.0.2.10 ", "modbus_port": 502, "modbus_unit_id": 1})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Aurora III Modbus (192.0.2.10)"
    assert result["data"] == {"driver": "aurora3", "modbus_host": "192.0.2.10", "modbus_port": 502,
                              "modbus_unit_id": 1}
    # Zelfde id als de Modbus-driver in Homey (list_devices): één warmtepomp per adres
    assert result["result"].unique_id == "modbus-192.0.2.10-1"
    again = await start_pairing(hass, "modbus")
    again = await hass.config_entries.flow.async_configure(
        again["flow_id"], {"modbus_host": "192.0.2.10", "modbus_port": 502, "modbus_unit_id": 1})
    assert again["reason"] == "already_configured"

    # De opties tonen de groepen van Aurora III, met de time-out en de experimentele functies
    options = await hass.config_entries.options.async_init(result["result"].entry_id)
    assert options["type"] is FlowResultType.MENU
    assert options["menu_options"][0] == "aurora3_modbus_connection"
    assert "aurora3_experimental" in options["menu_options"]
    await hass.config_entries.async_unload(result["result"].entry_id)


async def test_entities_follow_the_aurora3(hass: HomeAssistant, adlar3: FakeAdlar3):
    entry = await setup_aurora3(hass, adlar3)

    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert len(entities) == len({*CAPABILITIES, *OWN_CAPABILITIES, *OWN_MODBUS_CAPABILITIES, *CONFIG_ENTITIES})

    await wait_for(hass, "sensor.adlar_heatpump_aurora3_measure_temperature_outlet", "35.0")
    outlet = hass.states.get("sensor.adlar_heatpump_aurora3_measure_temperature_outlet")
    assert outlet.attributes["friendly_name"].endswith("Supply temperature (TA)")
    # Debiet 1,2 m³/h = 20 L/min
    await wait_for(hass, "sensor.adlar_heatpump_aurora3_measure_water", "20.0")
    await wait_for(hass, "number.adlar_heatpump_aurora3_target_temperature", "35.0")
    await wait_for(hass, "number.adlar_heatpump_aurora3_target_temperature_dhw", "50.0")
    await wait_for(hass, "switch.adlar_heatpump_aurora3_onoff", "off")  # Reg 2101 = 0
    await wait_for(hass, "switch.adlar_heatpump_aurora3_adlar_dhw_enabled", "on")
    await wait_for(hass, "binary_sensor.adlar_heatpump_aurora3_adlar_dhw_active", "on")
    await wait_for(hass, "binary_sensor.adlar_heatpump_aurora3_adlar_compressor_on", "on")
    await wait_for(hass, "sensor.adlar_heatpump_aurora3_adlar_fault", "0")
    mode = hass.states.get("select.adlar_heatpump_aurora3_adlar_mode_aurora3")
    assert mode.attributes["options"] == ["0", "1", "2", "4"]
    # De druk wordt medium gelezen en bij de volgende snelle poll gezet, zoals in Homey
    await wait_for(hass, "sensor.adlar_heatpump_aurora3_adlar_high_pressure", "2600", timeout=12)

    adlar3.set_input(OUTLET_TA, 372)
    await wait_for(hass, "sensor.adlar_heatpump_aurora3_measure_temperature_outlet", "37.2", timeout=12)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_defrost_is_counted_and_kept_over_a_reload(hass: HomeAssistant, adlar3: FakeAdlar3, monkeypatch):
    """Melding 39: de ontdooitellers bleven op de Aurora III onbekend."""
    shift = {"ms": 0}
    for module in (aurora3_coordinator, modbus_coordinator, defrost_24h_counter):
        monkeypatch.setattr(module, "now_ms", lambda: node_compat.now_ms() + shift["ms"])
    active, count, minutes = ("binary_sensor.adlar_heatpump_aurora3_adlar_defrosting",
                              "sensor.adlar_heatpump_aurora3_adlar_defrost_count_24h",
                              "sensor.adlar_heatpump_aurora3_adlar_defrost_minutes_24h")

    async def defrosting(on: bool) -> None:
        adlar3.set_input(38, adlar3.input(38) | 2 if on else adlar3.input(38) & ~2)
        await wait_for(hass, active, "on" if on else "off", timeout=12)

    async def shows(cycles: int, total: float) -> None:
        await wait_for(hass, count, str(cycles))
        assert float(hass.states.get(minutes).state) == pytest.approx(total, abs=0.2)

    adlar3.set_input(38, adlar3.input(38) & ~2)
    entry = await setup_aurora3(hass, adlar3)
    await shows(0, 0)  # niet onbekend, ook vóór de eerste ontdooiing
    await defrosting(True)
    shift["ms"] += 6 * 60_000
    await defrosting(False)
    await shows(1, 6)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await shows(1, 6)
    shift["ms"] += 24 * 3_600_000
    assert await hass.config_entries.async_reload(entry.entry_id)
    await shows(0, 0)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_controls_write_the_aurora3_registers(hass: HomeAssistant, adlar3: FakeAdlar3):
    entry = await setup_aurora3(hass, adlar3)

    # Aan/uit is experimenteel: zonder de instelling een fout en geen schrijfactie
    with pytest.raises(HomeAssistantError, match="2101"):
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.adlar_heatpump_aurora3_onoff"},
                                       blocking=True)
    assert adlar3.get(2101) == 0

    await hass.services.async_call("number", "set_value", {
        "entity_id": "number.adlar_heatpump_aurora3_target_temperature", "value": 33}, blocking=True)
    assert adlar3.get(2107) == 330
    await hass.services.async_call("select", "select_option", {
        "entity_id": "select.adlar_heatpump_aurora3_adlar_mode_aurora3", "option": "4"}, blocking=True)
    assert adlar3.get(2100) == 4
    await hass.services.async_call("switch", "turn_off", {
        "entity_id": "switch.adlar_heatpump_aurora3_adlar_dhw_enabled"}, blocking=True)
    assert adlar3.get(2102) == 0
    # Reg 7 = 1: een R290-warmtepomp, dus stille modus niveau 2 mag
    await hass.services.async_call("select", "select_option", {
        "entity_id": "select.adlar_heatpump_aurora3_adlar_silent_mode", "option": "2"}, blocking=True)
    assert adlar3.get(2103) != 0

    # De actiekaarten van Aurora III
    await hass.services.async_call(DOMAIN, "set_heating_mode_aurora3", {"mode": "cool"}, blocking=True)
    assert adlar3.get(2100) == 1
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_register_actions_read_fc04_and_fc03_and_write(hass: HomeAssistant, adlar3: FakeAdlar3, adlar):
    """De routes van het dashboard van Aurora III als acties, tegen de nep-Aurora III."""
    entry = await setup_aurora3(hass, adlar3)

    async def call(service: str, **data):
        return await hass.services.async_call(DOMAIN, service, {"config_entry_id": entry.entry_id, **data},
                                              blocking=True, return_response=True)

    # Reg 3-42 (retour TE1) via FC04 en Reg 4-2105 (tapwatersetpoint) via FC03
    read = await call("read_register", address=42, is_input=True)
    assert (read["ok"], read["wireRawValue"]) == (True, adlar3.input(42))
    assert read["scaledValue"] == pytest.approx(adlar3.input(42) / 10)
    assert (await call("read_register", address="0x0839"))["wireRawValue"] == 500
    assert await call("write_register", address=2105, raw_value=460) == {"ok": True}
    assert adlar3.get(2105) == 460

    blocks = (await call("get_registers"))["blocks"]
    assert [block["id"] for block in blocks] == ["blok1_input", "blok2_control"]
    cache = {row["address"]: row for row in (await call("get_register_cache"))["registers"]}
    assert cache[2105]["fc"] == "holding" and cache[42]["fc"] == "input"
    changes = (await call("get_register_changelog", mode="cache"))["registers"]
    assert all(row["mode"] == "cache" for row in changes)
    assert "mismatches" in await call("get_modbus_stats")

    # Geen parameterbanken en DIY-stooklijn bij Aurora III
    with pytest.raises(ServiceValidationError, match="Aurora III"):
        await call("read_parameter_ranges", addresses=[0x0811])
    with pytest.raises(ServiceValidationError, match="Aurora III"):
        await call("set_diy_heating_curve", slope=-0.5, intercept=55)
    assert await hass.config_entries.async_unload(entry.entry_id)

    # Aurora I/II kent geen input registers
    modbus = make_entry(adlar)
    modbus.add_to_hass(hass)
    assert await hass.config_entries.async_setup(modbus.entry_id)
    with pytest.raises(ServiceValidationError, match="Aurora III"):
        await hass.services.async_call(DOMAIN, "read_register", {
            "config_entry_id": modbus.entry_id, "address": 42, "is_input": True}, blocking=True, return_response=True)
    assert await hass.config_entries.async_unload(modbus.entry_id)


async def test_zone_onoff_with_the_experimental_setting(hass: HomeAssistant, adlar3: FakeAdlar3):
    entry = await setup_aurora3(hass, adlar3, experimental_zone_onoff=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.adlar_heatpump_aurora3_onoff"},
                                   blocking=True)
    assert adlar3.get(2101) != 0
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.adlar_heatpump_aurora3_onoff"},
                                   blocking=True)
    assert adlar3.get(2101) == 0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_silent_level_2_only_on_r290(hass: HomeAssistant, socket_enabled):
    unit = FakeAdlar3(inputs={**sim3_input_registers(), 7: 0})
    await unit.start()
    try:
        entry = await setup_aurora3(hass, unit)
        with pytest.raises(HomeAssistantError, match="R290"):
            await hass.services.async_call("select", "select_option", {
                "entity_id": "select.adlar_heatpump_aurora3_adlar_silent_mode", "option": "2"}, blocking=True)
        assert unit.get(2103) == 0
        assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await unit.stop()


def test_zero_input_power_is_reported_once():
    """Registers 74/75 op 0 terwijl de compressor draait: na 30 snelle polls één waarschuwing per start."""
    device = AdlarAurora3Device.__new__(AdlarAurora3Device)
    device.internal_power_zero_samples = 0
    device.internal_power_zero_logged = False
    warnings: list = []
    device.warn = lambda *args: warnings.append(args)

    def snap(on: bool, volts: float, amps: float) -> SimpleNamespace:
        return SimpleNamespace(status=SimpleNamespace(compressorOn=on),
                               power=SimpleNamespace(inputVoltageV=volts, inputCurrentA=amps))

    for _ in range(aurora3_device.INTERNAL_POWER_ZERO_SAMPLES - 1):
        device._check_internal_power_registers(snap(True, 0, 4.5))
    device._check_internal_power_registers(snap(True, 230, 4.5))  # een geldige meting begint opnieuw
    device._check_internal_power_registers(snap(False, 0, 0))  # compressor uit telt niet
    assert warnings == []
    for _ in range(aurora3_device.INTERNAL_POWER_ZERO_SAMPLES * 2):
        device._check_internal_power_registers(snap(True, 0, 4.5))
    assert len(warnings) == 1
    assert warnings[0][0].startswith("Registers 74/75 report 0 V / 4.5 A while the compressor runs.")
