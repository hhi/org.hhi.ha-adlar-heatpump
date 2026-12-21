"""Elke groep van het optiescherm opent en bewaart, zoals de frontend van Home Assistant hem indient.

In de echte test crashten de groepen gebouwmodel en prijsoptimalisatie al bij het openen: Homey gebruikt
stappen van 0,0005 en 0,0001, Home Assistant weigert in een getalveld een stap kleiner dan 0,001.
"""
from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.adlar_heatpump.config_flow import MIN_SELECTOR_STEP, _selector
from custom_components.adlar_heatpump.driver_registry import DRIVERS

from .test_integration import wait_for
from . import test_tuya_integration as tuya_tests

# De nep-Tuya en de snelle verbindingsinstellingen van de Tuya-tests
fake = tuya_tests.fake
_tuya = tuya_tests._tuya

SETTINGS = [(key, group["id"], item) for key, driver in DRIVERS.items()
            for group in driver.settings_groups for item in group["settings"]]


@pytest.mark.parametrize(("driver", "group", "item"), SETTINGS,
                         ids=[f"{d}-{i['id']}" for d, _g, i in SETTINGS])
def test_every_setting_has_a_valid_selector(driver, group, item):
    selector = _selector(item)  # gooit bij een ongeldige configuratie
    if item["type"] == "number":
        step = item.get("step", 1)
        assert selector.config["step"] == (step if step >= MIN_SELECTOR_STEP else "any")


def test_small_steps_exist():
    """Zonder instellingen met een kleine stap test het bovenstaande niets."""
    assert any(i["type"] == "number" and i.get("step", 1) < MIN_SELECTOR_STEP for _d, _g, i in SETTINGS)


@pytest.mark.parametrize("group", [g["id"] for g in DRIVERS["tuya"].settings_groups])
async def test_every_tuya_group_opens_and_saves(hass: HomeAssistant, fake, monkeypatch, group):
    entry = tuya_tests.tuya_entry(fake, monkeypatch)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "number.adlar_heatpump_tuya_target_temperature", "45")

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": group})
    assert result["type"] == FlowResultType.FORM
    # Zoals de frontend: elk veld met de getoonde waarde; lege velden laat hij weg
    data = {}
    for key in result["data_schema"].schema:
        default = key.default() if callable(key.default) else None
        if default not in (None, ""):
            data[str(key)] = default
    result = await hass.config_entries.options.async_configure(result["flow_id"], data)
    assert result["type"] == FlowResultType.CREATE_ENTRY, result.get("errors")
