"""Port van test/unit/price-threshold-mode-migration.test.js (v3.11.0).

Bestaande Homey-apparaten houden de vaste prijsdrempels, nieuw gekoppelde krijgen 'auto'. De port roept alleen
``use_auto_thresholds_for_new_device`` aan (zie de docstring van het Modbus-device); de module is volledig geport.
"""
from __future__ import annotations

import pytest

from custom_components.adlar_heatpump.lib.shared.adaptive.price_threshold_mode_migration import (
    PRICE_THRESHOLD_MIGRATION_FLAG,
    migrate_price_threshold_mode,
    use_auto_thresholds_for_new_device,
)


class FakeDevice:
    def __init__(self, fail_settings: bool = False) -> None:
        self.settings = {"price_threshold_mode": "auto"}  # Homey vult de standaardwaarde van een nieuwe instelling in
        self.store: dict = {}
        self._fail = fail_settings

    def get_store_value(self, key):
        return self.store.get(key)

    async def set_store_value(self, key, value):
        self.store[key] = value

    async def set_settings(self, values):
        if self._fail:
            raise RuntimeError("settings save failed")
        self.settings.update(values)


async def test_an_existing_device_is_set_to_fixed_once():
    device = FakeDevice()
    assert await migrate_price_threshold_mode(device) is True
    assert device.settings["price_threshold_mode"] == "fixed"
    assert device.store[PRICE_THRESHOLD_MIGRATION_FLAG] is True


async def test_a_later_choice_of_the_user_survives_a_restart():
    device = FakeDevice()
    await migrate_price_threshold_mode(device)
    device.settings["price_threshold_mode"] = "auto"
    assert await migrate_price_threshold_mode(device) is False
    assert device.settings["price_threshold_mode"] == "auto"


async def test_a_new_device_ends_with_auto():
    device = FakeDevice()
    await migrate_price_threshold_mode(device)  # onInit
    await use_auto_thresholds_for_new_device(device)  # onAdded
    assert device.settings["price_threshold_mode"] == "auto"
    assert await migrate_price_threshold_mode(device) is False  # volgende start
    assert device.settings["price_threshold_mode"] == "auto"


async def test_a_failed_settings_save_leaves_the_flag_unset():
    device = FakeDevice(fail_settings=True)
    with pytest.raises(RuntimeError):
        await migrate_price_threshold_mode(device)
    assert PRICE_THRESHOLD_MIGRATION_FLAG not in device.store
