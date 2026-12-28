"""Opties die de gebruiker bewaart, moeten meteen werken; in Home Assistant, op elke driver.

`apply_settings` bewaart de instellingen net als Homey pas na `on_settings`, en geeft alles wat de gebruiker wijzigde in
één keer door. Na het bewaren hoort de koppeling dus in dezelfde toestand te zijn als na het opnieuw laden.
"""
from __future__ import annotations

import asyncio
import copy
import re
import traceback

import pytest
from homeassistant.core import HomeAssistant

from custom_components.adlar_heatpump.driver_registry import DRIVERS
from custom_components.adlar_heatpump.homey.device import SettingsError
from custom_components.adlar_heatpump.lib.modbus.services import modbus_connection_service

from . import test_tuya_integration as tuya_tests
from .fake_adlar3 import FakeAdlar3
from .test_aurora3_integration import setup_aurora3
from .test_integration import make_entry, wait_for

fake = tuya_tests.fake
_tuya = tuya_tests._tuya

# Deze maken opnieuw verbinding of zetten zichzelf terug; andere tests dekken ze
SKIP = re.compile(r"^(modbus_|poll_|device_id|local_key|ip_address|protocol_version|dashboard_|live_monitoring"
                  r"|force_reconnect|capability_diagnostics|info_)")
# Ruim na DEVICE_CONSTANTS["SETTINGS_DEFER_DELAY_MS"]
DEFERRED_S = 0.3
INDOOR_TARGET = "target_temperature.indoor"
# De entiteiten van de instellingen en de compressortellers lezen opnieuw zodra de instellingen bewaard zijn
# (`add_settings_listener`)
REFRESHED = {"setting_value", "_start_value"}
every_driver = pytest.mark.parametrize("driver", list(DRIVERS))


@pytest.fixture
async def start(hass: HomeAssistant, monkeypatch, adlar, fake):
    """Koppel een warmtepomp van de gekozen driver."""
    monkeypatch.setattr(modbus_connection_service, "INITIAL_CONNECT_DELAY_MS", 0)
    unit = FakeAdlar3()
    await unit.start()

    async def run(driver: str):
        if driver == "aurora3":
            return await setup_aurora3(hass, unit)
        entry = make_entry(adlar) if driver == "modbus" else tuya_tests.tuya_entry(fake, monkeypatch)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await ready(hass, entry)
        return entry

    yield run
    for entry in hass.config_entries.async_loaded_entries("adlar_heatpump"):
        assert await hass.config_entries.async_unload(entry.entry_id)
    await unit.stop()


async def ready(hass: HomeAssistant, entry) -> None:
    driver = entry.runtime_data.driver.key
    entity, value = ("number.adlar_heatpump_tuya_target_temperature", "45") if driver == "tuya" else \
        (f"sensor.adlar_heatpump_{driver}_measure_temperature_outlet", "35.0" if driver == "aurora3" else "35")
    await wait_for(hass, entity, value)
    await entry.runtime_data.init_task


async def save(hass: HomeAssistant, entry, changes: dict) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, **changes})
    await hass.async_block_till_done()
    await asyncio.sleep(DEFERRED_S)
    await hass.async_block_till_done()


def settings_of(driver: str) -> dict[str, dict]:
    return {item["id"]: item for group in DRIVERS[driver].settings_groups for item in group["settings"]}


def other_value(setting: dict):
    value = setting.get("default")
    if setting["type"] == "checkbox":
        return not value
    if setting["type"] == "dropdown":
        options = setting.get("values") or setting.get("options")
        ids = [option["id"] if isinstance(option, dict) else option for option in options]
        return next((option for option in ids if option != value), None)
    if setting["type"] == "number":
        choices = (setting.get("max"), setting.get("min"), value + 1)
        return next(choice for choice in choices if choice is not None and choice != value)
    return None


def state(entry) -> dict:
    """Wat de gebruiker van de instellingen merkt, en waar de regeling mee rekent."""
    device = entry.runtime_data.device
    adaptive = device.coordinator.get_adaptive_control()
    controller, optimizer = adaptive._heating_controller, adaptive._energy_optimizer
    insights = device.coordinator.building_insights._active_insights
    return copy.deepcopy({
        "capabilities": sorted(device.get_capabilities()),
        "indoor_target": (INDOOR_TARGET in device._capability_setters, device.get_capability_value(INDOOR_TARGET))
        if device.has_capability(INDOOR_TARGET) else None,
        "cop": getattr(device, "cop_settings", None),
        "priorities": adaptive._decision_maker.get_priorities(),
        "pi": {key: value for key, value in vars(controller).items() if key.lower().strip("_") in ("kp", "ki")},
        "prices": {key: value for key, value in vars(optimizer).items()
                   if re.search(r"mode|threshold|component|vat|fee|tax", key)},
        "insights": sorted(str(insight["insight"]) for insight in insights.values()),
        "reset": device.get_setting("reset_building_model"),
    })


async def assert_same_as_after_reload(hass: HomeAssistant, entry, changes: dict) -> None:
    known = settings_of(entry.runtime_data.driver.key)
    await save(hass, entry, {key: value for key, value in changes.items() if key in known})
    await ready(hass, entry)
    direct = state(entry)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await ready(hass, entry)
    await asyncio.sleep(DEFERRED_S)
    after = state(entry)
    assert after["pi"] and after["prices"]
    assert direct == after


@every_driver
async def test_no_setting_is_read_with_its_old_value_while_it_is_being_saved(hass: HomeAssistant, start, driver):
    device = (await start(driver)).runtime_data.device
    saving, stale = {}, set()
    get_setting, get_settings, on_settings = device.get_setting, device.get_settings, device.on_settings

    def check(key: str, value) -> None:
        if key in saving and value != saving[key]:
            caller = next((f for f in reversed(traceback.extract_stack()[:-2]) if "/custom_components/" in f.filename),
                          None)
            name = caller.name if caller else "?"
            if name not in REFRESHED:
                stale.add(f"{key}: {name}")

    class Watched(dict):
        def get(self, key, default=None):
            check(key, super().get(key))
            return super().get(key, default)

        def __getitem__(self, key):
            check(key, super().get(key))
            return super().__getitem__(key)

    def watched_setting(key: str):
        value = get_setting(key)
        check(key, value)
        return value

    async def watched_save(old, new, changed):
        saving.update({key: new[key] for key in changed})
        try:
            await on_settings(old, new, changed)
        finally:
            saving.clear()

    device.get_setting, device.get_settings = watched_setting, lambda: Watched(get_settings())
    device.on_settings = watched_save
    changes = {key: other_value(item) for key, item in settings_of(driver).items() if not SKIP.match(key)}
    changes = {key: value for key, value in changes.items() if value is not None}
    assert len(changes) > 30
    for key, value in changes.items():
        try:
            await device.apply_settings({**get_settings(), key: value})
        except SettingsError:  # een geweigerde combinatie, zoals een maximum onder het minimum
            continue
    await asyncio.sleep(DEFERRED_S)
    assert stale == set()


@every_driver
async def test_several_changes_in_one_save_all_work_at_once(hass: HomeAssistant, start, driver):
    entry = await start(driver)
    await assert_same_as_after_reload(hass, entry, {
        "flow_power_alerts": "disabled",
        "show_disconnect_diagnostic": True,
        "enable_power_measurements": not settings_of(driver)["enable_power_measurements"]["default"],
        "price_optimizer_enabled": True,
        "enable_slider_controls": True,
        "enable_curve_controls": True,
        "cop_calculation_method": "temperature_difference",
        "cop_min_threshold": 1,
        "priority_comfort": 10,
        "priority_cost": 90,
        "poll_fast_s": 20,
        "adaptive_pi_kp": 6,
        "vat_percentage": 9,
    })


@every_driver
@pytest.mark.parametrize("changes", [
    {"building_model_enabled": False, "building_profile": "heavy"},
    {"cop_calculation_enabled": False, "cop_optimizer_enabled": False},
], ids=["building model", "cop"])
async def test_a_feature_can_be_switched_without_a_reload(hass: HomeAssistant, start, driver, changes):
    await assert_same_as_after_reload(hass, await start(driver), changes)


@every_driver
@pytest.mark.parametrize("feature", ["adaptive_control_enabled", "building_insights_enabled"])
async def test_the_desired_indoor_temperature_works_at_once(hass: HomeAssistant, start, driver, feature):
    entry = await start(driver)
    device = entry.runtime_data.device
    await device.coordinator.get_adaptive_control().receive_external_temperature(20)
    for enabled in (False, True, False, True):
        await save(hass, entry, {feature: enabled})
    entity = f"number.adlar_heatpump_{driver}_target_temperature_indoor"
    if driver == "tuya":
        assert float(hass.states.get(entity).state) == 20
    await hass.services.async_call("number", "set_value", {"entity_id": entity, "value": 21.5}, blocking=True)
    await hass.async_block_till_done()
    assert float(hass.states.get(entity).state) == 21.5
    assert device.get_capability_value(INDOOR_TARGET) == 21.5


@every_driver
async def test_a_new_forecast_location_is_used_at_once(hass: HomeAssistant, start, driver, monkeypatch):
    entry = await start(driver)
    requests: list[str] = []

    async def http_get(url: str):
        requests.append(url)
        raise ConnectionError("no internet in the tests")

    forecast = entry.runtime_data.device.coordinator.get_adaptive_control()._weather_forecast
    monkeypatch.setattr(forecast, "_http_get", http_get)
    await save(hass, entry, {"forecast_location_lat": 51.1})
    assert "latitude=51.1&" in requests[-1]


@every_driver
async def test_the_building_model_reset_switches_itself_off_again(hass: HomeAssistant, start, driver):
    entry = await start(driver)
    await save(hass, entry, {"reset_building_model": True})
    assert entry.runtime_data.device.get_setting("reset_building_model") is False
    assert entry.options["reset_building_model"] is False
