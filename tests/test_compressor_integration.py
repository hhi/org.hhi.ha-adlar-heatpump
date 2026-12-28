"""Compressorstarts, draaitijd en geleverde warmte in Home Assistant, per driver tegen de nep-warmtepomp."""
from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant

from custom_components.adlar_heatpump.homey.own_capabilities import OWN_CAPABILITIES
from custom_components.adlar_heatpump.lib.aurora3.protocol import adlar3_modbus_registers as aurora3_registers
from custom_components.adlar_heatpump.lib.modbus.protocol import adlar_modbus_registers as modbus_registers
from custom_components.adlar_heatpump.lib.modbus.services import modbus_connection_service

from . import test_aurora3_integration, test_tuya_integration
from .fake_adlar import FakeAdlar
from .fake_adlar3 import FakeAdlar3
from .fake_tuya import FakeTuyaDevice
from .test_integration import make_entry, wait_for
from .test_tuya_integration import tuya_entry

# Fixtures van andere testmodules: pytest vindt ze als naam in deze module
adlar3 = test_aurora3_integration.adlar3
fake = test_tuya_integration.fake
_tuya = test_tuya_integration._tuya

MODBUS_FREQUENCY = modbus_registers.SENSOR_REGISTERS["compressorRunningFreq"]["address"]
MODBUS_POWER = [modbus_registers.SENSOR_REGISTERS[key]["address"] for key in (
    "acInputVoltage", "acInputCurrent", "deviceInputVoltage", "deviceInputCurrent", "deviceInputPower")]
AURORA3_FREQUENCY = aurora3_registers.SENSOR_REGISTERS["compressorRunningFreq"]["address"]


@pytest.fixture(autouse=True)
def _no_connect_delay(enable_custom_integrations, monkeypatch):
    monkeypatch.setattr(modbus_connection_service, "INITIAL_CONNECT_DELAY_MS", 0)


async def start_after_standstill(hass: HomeAssistant, driver: str, set_frequency) -> None:
    prefix = f"adlar_heatpump_{driver}"
    await wait_for(hass, f"binary_sensor.{prefix}_adlar_state_compressor_state", "off", timeout=12)
    assert hass.states.get(f"sensor.{prefix}_adlar_compressor_starts_total").state == "0"
    # Er kan nog water stromen, maar zonder compressor geeft de warmtepomp geen warmte
    await wait_for(hass, f"sensor.{prefix}_adlar_thermal_power", "0.0", timeout=12)
    set_frequency(45)
    await wait_for(hass, f"binary_sensor.{prefix}_adlar_state_compressor_state", "on", timeout=12)
    await wait_for(hass, f"sensor.{prefix}_adlar_compressor_starts_total", "1", timeout=12)
    await wait_for(hass, f"sensor.{prefix}_adlar_compressor_starts_24h", "1")
    await check_water_heat(hass, prefix)
    # Nog geen afgeronde looptijd: onbekend, geen 0
    assert hass.states.get(f"sensor.{prefix}_adlar_compressor_average_run_24h").state == "unknown"


async def check_water_heat(hass: HomeAssistant, prefix: str) -> None:
    """ΔT en warmteafgifte horen bij de aanvoer, de retour en het debiet die de driver toont."""
    supply, ret = (("temp_bottom", "temp_top") if prefix.endswith("tuya") else ("outlet", "inlet"))

    def matches() -> bool:
        try:
            outlet, inlet, flow, shown_delta, shown_power = (
                float(hass.states.get(f"sensor.{prefix}_{entity}").state)
                for entity in (f"measure_temperature_{supply}", f"measure_temperature_{ret}", "measure_water",
                               "adlar_water_delta_t", "adlar_thermal_power"))
        except ValueError:  # nog niet alle waarden gelezen
            return False
        power = flow / 60 * 4.186 * abs(outlet - inlet)
        return (power > 0 and shown_power == pytest.approx(power, abs=0.02)
                and shown_delta == pytest.approx(outlet - inlet, abs=0.06))

    await test_aurora3_integration.wait_until(hass, matches, timeout=12)
    assert hass.states.get(f"sensor.{prefix}_adlar_water_delta_t").attributes["unit_of_measurement"] == "K"


async def restart(hass: HomeAssistant, entry, driver: str) -> None:
    """Na een herstart blijft de stand staan en is de draaiende compressor geen nieuwe start."""
    prefix = f"adlar_heatpump_{driver}"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(hass, f"binary_sensor.{prefix}_adlar_connection_active", "on", timeout=12)
    await wait_for(hass, f"binary_sensor.{prefix}_adlar_state_compressor_state", "on", timeout=12)
    tracker = entry.runtime_data.device.compressor_tracker
    seen = tracker.counters._seen_at
    await test_aurora3_integration.wait_until(hass, lambda: tracker.counters._seen_at != seen, timeout=35)
    assert hass.states.get(f"sensor.{prefix}_adlar_compressor_starts_total").state == "1"


async def test_modbus_counts_starts_and_heat(hass: HomeAssistant, adlar: FakeAdlar):
    frequency = adlar.get(MODBUS_FREQUENCY)
    adlar.set(MODBUS_FREQUENCY, 0)
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await start_after_standstill(hass, "modbus", lambda _hz: adlar.set(MODBUS_FREQUENCY, frequency))

    counters = entry.runtime_data.device.compressor_tracker.counters
    await test_aurora3_integration.wait_until(hass, lambda: counters.heat_wh > 0, timeout=12)
    heat = hass.states.get("sensor.adlar_heatpump_modbus_adlar_heat_total")
    assert heat.attributes["device_class"] == "energy"
    assert heat.attributes["state_class"] == "total"  # ontdooien kan de stand verlagen
    assert hass.states.get("sensor.adlar_heatpump_modbus_adlar_compressor_starts_total").attributes[
        "state_class"] == "total"
    await restart(hass, entry, "modbus")
    assert entry.runtime_data.device.compressor_tracker.counters.heat_wh >= counters.heat_wh


async def test_aurora3_counts_starts(hass: HomeAssistant, adlar3: FakeAdlar3):
    adlar3.set_input(AURORA3_FREQUENCY, 0)
    entry = await test_aurora3_integration.setup_aurora3(hass, adlar3)
    await start_after_standstill(hass, "aurora3", lambda hz: adlar3.set_input(AURORA3_FREQUENCY, hz))
    await restart(hass, entry, "aurora3")


async def test_tuya_counts_starts(hass: HomeAssistant, fake: FakeTuyaDevice, monkeypatch):
    # DPS 27 staat op een echte warmtepomp ook bij stilstand op `true`; de frequentie (DPS 20) telt
    fake.dps.update({"20": 0, "21": 30, "22": 35, "27": True, "39": 20})
    entry = tuya_entry(fake, monkeypatch)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await start_after_standstill(hass, "tuya", lambda hz: fake.push({"20": hz, "27": True}))
    await restart(hass, entry, "tuya")


async def test_modbus_counts_heat_without_a_power_measurement(hass: HomeAssistant, adlar: FakeAdlar):
    for address in MODBUS_POWER:
        adlar.set(address, 0)
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "binary_sensor.adlar_heatpump_modbus_adlar_state_compressor_state", "on", timeout=12)
    counters = entry.runtime_data.device.compressor_tracker.counters
    await test_aurora3_integration.wait_until(hass, lambda: counters.heat_wh > 0, timeout=20)


async def test_aurora3_counts_heat_without_the_cop_calculation(hass: HomeAssistant, adlar3: FakeAdlar3):
    entry = await test_aurora3_integration.setup_aurora3(hass, adlar3, cop_calculation_enabled=False)
    counters = entry.runtime_data.device.compressor_tracker.counters
    await test_aurora3_integration.wait_until(hass, lambda: counters.heat_wh > 0, timeout=20)
    assert hass.states.get("sensor.adlar_heatpump_aurora3_adlar_cop").state in ("0", "0.0")


async def test_existing_installation_gets_the_entities(hass: HomeAssistant, adlar: FakeAdlar):
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "number.adlar_heatpump_modbus_target_temperature", "45")
    for capability in OWN_CAPABILITIES:
        await entry.runtime_data.device.remove_capability(capability)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.adlar_heatpump_modbus_adlar_heat_total") is None

    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(hass, "number.adlar_heatpump_modbus_target_temperature", "45")
    for capability in OWN_CAPABILITIES:
        assert hass.states.get(f"sensor.adlar_heatpump_modbus_{capability}") is not None, capability
