"""Startwaarden van de compressortellers (own_settings.py): wel bij de getoonde totalen, niet in de eigen telling."""
from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.adlar_heatpump.driver_registry import DRIVERS
from custom_components.adlar_heatpump.homey.own_capabilities import OWN_CAPABILITIES
from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.shared.services.compressor_tracker import (
    HOURS_BEFORE,
    HOURS_TOTAL,
    STARTS_24H,
    STARTS_BEFORE,
    STARTS_TOTAL,
    STORE_KEY,
    CompressorTracker,
)
from custom_components.adlar_heatpump.own_settings import OWN_SETTING_DEFAULTS
from custom_components.adlar_heatpump.lib.modbus.services import modbus_connection_service

from .fake_adlar import FakeAdlar
from .test_compressor_counters import T0, make_device
from .test_integration import make_entry, wait_for

STARTS = "sensor.adlar_heatpump_modbus_adlar_compressor_starts_total"
STARTS_DAY = "sensor.adlar_heatpump_modbus_adlar_compressor_starts_24h"
HOURS = "sensor.adlar_heatpump_modbus_adlar_compressor_hours_total"


def counted(starts: int, hours: float) -> dict:
    return {STORE_KEY: {"version": 1, "starts": starts, "runtime_ms": hours * 3_600_000}}


async def test_start_values_only_change_the_shown_totals(monkeypatch):
    monkeypatch.setattr(node_compat, "now_ms", lambda: T0)
    store = counted(12, 34.26)
    device = make_device(store)
    tracker = CompressorTracker(device)
    await tracker.start()
    assert (device.get_capability_value(STARTS_TOTAL), device.get_capability_value(HOURS_TOTAL)) == (12, 34.3)

    await device.apply_settings({STARTS_BEFORE: 1500, HOURS_BEFORE: 4200.5})
    assert (device.get_capability_value(STARTS_TOTAL), device.get_capability_value(HOURS_TOTAL)) == (1512, 4234.8)
    assert device.get_capability_value(STARTS_24H) == 0

    await device.apply_settings({STARTS_BEFORE: 1000, HOURS_BEFORE: 0})  # corrigeren kan altijd
    assert (device.get_capability_value(STARTS_TOTAL), device.get_capability_value(HOURS_TOTAL)) == (1012, 34.3)

    await tracker.stop()
    assert store[STORE_KEY]["starts"] == 12
    assert store[STORE_KEY]["runtime_ms"] == 34.26 * 3_600_000
    await device.apply_settings({STARTS_BEFORE: 5})  # gestopt: niet meer bijwerken
    assert device.get_capability_value(STARTS_TOTAL) == 1012


@pytest.mark.parametrize("driver", DRIVERS)
def test_every_driver_has_the_start_values(driver):
    assert {STARTS_BEFORE, HOURS_BEFORE} == set(OWN_SETTING_DEFAULTS)
    assert OWN_SETTING_DEFAULTS.items() <= DRIVERS[driver].setting_defaults.items()
    assert DRIVERS[driver].settings_groups[-1]["id"] == "compressor_counters"


@pytest.mark.parametrize("capability", [STARTS_TOTAL, HOURS_TOTAL])
def test_a_lower_start_value_is_no_new_meter(capability):
    # Bij `total_increasing` telt Home Assistant na een verlaging het hele totaal nog eens mee in de statistiek
    assert OWN_CAPABILITIES[capability]["stateClass"] == "total"


async def test_start_values_in_the_options(hass: HomeAssistant, adlar: FakeAdlar, enable_custom_integrations,
                                           monkeypatch):
    monkeypatch.setattr(modbus_connection_service, "INITIAL_CONNECT_DELAY_MS", 0)
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "number.adlar_heatpump_modbus_target_temperature", "45")
    coordinator = entry.runtime_data.device.coordinator

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "compressor_counters"})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {STARTS_BEFORE: 1500, HOURS_BEFORE: 4200.5})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await wait_for(hass, STARTS, "1500")
    assert float(hass.states.get(HOURS).state) == pytest.approx(4200.5, abs=0.11)
    assert hass.states.get(STARTS_DAY).state == "0"
    assert entry.runtime_data.device.coordinator is coordinator  # de verbinding start er niet opnieuw van

    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(hass, STARTS, "1500")
