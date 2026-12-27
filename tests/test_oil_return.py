"""Olieretour (Homey 3.19.0): de rekenregel, de statusbits en in Home Assistant de sensor, triggers en voorwaarde."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from homeassistant.components import automation
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.adlar_heatpump.const import DOMAIN
from custom_components.adlar_heatpump.driver_registry import DRIVERS
from custom_components.adlar_heatpump.drivers.intelligent_heatpump_aurora3.device import AdlarAurora3Device
from custom_components.adlar_heatpump.drivers.intelligent_heatpump_modbus.device import AdlarModbusDevice
from custom_components.adlar_heatpump.lib.aurora3.protocol.adlar3_modbus_service import (
    Adlar3ModbusConfig,
    Adlar3ModbusService,
    poll_groups_for_address,
)
from custom_components.adlar_heatpump.lib.modbus.protocol.adlar2_modbus_service import Adlar2ModbusConfig, Adlar2ModbusService
from custom_components.adlar_heatpump.lib.modbus.protocol.adlar_modbus_registers import POLL_GROUP_FAST, POLL_GROUP_SUPERFAST
from custom_components.adlar_heatpump.lib.modbus.protocol.modbus_tcp_service import ModbusTcpConfig
from custom_components.adlar_heatpump.lib.modbus.services import modbus_connection_service
from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.shared.services.oil_return_tracker import (
    OIL_RETURN_STARTED,
    OIL_RETURN_STATE,
    OIL_RETURN_STOPPED,
    OilReturnTracker,
)

from . import test_aurora3_integration
from .test_integration import make_entry, wait_for

adlar3 = test_aurora3_integration.adlar3

TRANSLATIONS = Path(__file__).resolve().parent.parent / "custom_components" / "adlar_heatpump" / "translations"
MINUTE = 60 * 1000


class Measurements:
    def __init__(self) -> None:
        self.events: list = []
        self.now = 0
        self.tracker = OilReturnTracker(show=self.events.append, trigger=self.events.append)

    def __call__(self, *values: bool, step: int = 5000) -> None:
        for value in values:
            self.now += step
            self.tracker.observe(value, MINUTE, self.now)


def test_a_start_and_a_stop_need_two_equal_measurements_in_a_row():
    measure = Measurements()
    measure(False, False, True, False, True, False)
    assert measure.events == [False]
    measure(True, True, True)
    assert measure.events == [False, True, OIL_RETURN_STARTED]
    measure(False, True, True)
    assert len(measure.events) == 3
    measure(False, False, False)
    assert measure.events == [False, True, OIL_RETURN_STARTED, False, OIL_RETURN_STOPPED]


def test_the_first_state_only_sets_the_sensor_also_when_the_first_measurement_is_wrong():
    running = Measurements()
    running(True, True)
    assert running.events == [True]
    wrong = Measurements()
    wrong(True, False, False)
    assert wrong.events == [False]


def test_a_gap_in_the_measurements_starts_no_automation_a_short_one_keeps_the_state():
    measure = Measurements()
    measure(False, False, True, True)
    measure.events.clear()
    measure(False, step=10 * MINUTE)
    measure(False)
    assert measure.events == [False]
    measure(True, step=50 * 1000)
    measure(True)
    assert measure.events == [False, True, OIL_RETURN_STARTED]
    measure(False, step=-MINUTE)  # klok teruggezet
    measure(False)
    assert measure.events == [False, True, OIL_RETURN_STARTED, False]


@pytest.mark.parametrize(("service_class", "config_class", "address", "active", "inactive"), [
    (Adlar2ModbusService, Adlar2ModbusConfig, 0x0000, 0x4010, 0x410F),
    (Adlar3ModbusService, Adlar3ModbusConfig, 38, 0x0001, 0xFFFE)])
async def test_the_status_bits_of_both_protocols(service_class, config_class, address, active, inactive):
    service = service_class(config_class(transport=ModbusTcpConfig(host="127.0.0.1")))
    for value, expected in ((active, True), (inactive, False)):
        service.tcp.cache[address] = value
        assert service.get_snapshot().status.oilReturn is expected


def test_only_poll_groups_that_read_the_status_register_count_as_a_new_measurement():
    for group in (POLL_GROUP_SUPERFAST, POLL_GROUP_FAST):
        assert any(read["start"] == 0 for read in group["reads"])
    assert poll_groups_for_address(38, "input") == ["superfast"]


class _Status:
    def __init__(self, oil_return: bool) -> None:
        self.oilReturn = oil_return


class _Snapshot:
    def __init__(self, group: str | None, oil_return: bool) -> None:
        self.sourcePollGroup, self.status = group, _Status(oil_return)


@pytest.mark.parametrize(("device_class", "fast_counts"), [(AdlarModbusDevice, True), (AdlarAurora3Device, False)])
def test_a_repeated_old_value_is_not_a_second_measurement(device_class, fast_counts, monkeypatch):
    now = [0]
    monkeypatch.setattr(node_compat, "now_ms", lambda: now[0])
    device = device_class.__new__(device_class)
    settings: dict = {}
    device.get_setting = settings.get
    events: list = []

    def measure(group, *states) -> None:
        for state in states:
            now[0] += 1000 * settings.get("poll_superfast_s", 5)
            device._observe_oil_return(_Snapshot(group, state))

    device.oil_return_tracker = OilReturnTracker(show=events.append, trigger=events.append)
    measure("superfast", False, False, True)
    for group in ("medium", "manual", None):
        measure(group, True)
    assert events == [False]
    measure("fast", True)
    assert events == ([False, True, OIL_RETURN_STARTED] if fast_counts else [False])

    # Een traag interval is geen gat
    settings.update(poll_superfast_s=60, poll_fast_s=60 if fast_counts else 10)
    device.oil_return_tracker = OilReturnTracker(show=events.append, trigger=events.append)
    events.clear()
    measure("superfast", False, False, True, True, False, False)
    assert events == [False, True, OIL_RETURN_STARTED, False, OIL_RETURN_STOPPED]


def test_sensor_triggers_and_condition_belong_to_the_two_modbus_drivers_only():
    for key, driver in DRIVERS.items():
        modbus = key != "tuya"
        assert (OIL_RETURN_STATE in driver.capabilities) is modbus
        assert ({OIL_RETURN_STARTED, OIL_RETURN_STOPPED} <= set(driver.triggers)) is modbus
        assert [c for c in driver.conditions if "oil_return" in c] == ([f"oil_return_active_{key}"] if modbus else [])


def test_every_language_has_the_names():
    names = set()
    for language in ("en", "nl", "de", "fr"):
        data = json.loads((TRANSLATIONS / f"{language}.json").read_text())
        automations = data["device_automation"]
        names.add((data["entity"]["binary_sensor"][OIL_RETURN_STATE]["name"],
                   automations["trigger_type"][OIL_RETURN_STARTED], automations["trigger_type"][OIL_RETURN_STOPPED],
                   automations["condition_type"]["oil_return_active_modbus"]))
        assert automations["condition_type"]["oil_return_active_aurora3"] == \
            automations["condition_type"]["oil_return_active_modbus"]
    assert len(names) == 4 and all(all(texts) for texts in names)


# ── In Home Assistant ─────────────────────────────────────────────────────────


@pytest.fixture
def no_connect_delay(enable_custom_integrations, monkeypatch):
    monkeypatch.setattr(modbus_connection_service, "INITIAL_CONNECT_DELAY_MS", 0)


async def automations(hass, entry, driver: str) -> list:
    """Bij starten en stoppen een automatisering, elk met de voorwaarde dat de olieretour wel of niet bezig is."""
    device_id = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)[0].id
    calls = async_mock_service(hass, "test", "automation")
    device = {"domain": DOMAIN, "device_id": device_id}
    assert await async_setup_component(hass, automation.DOMAIN, {automation.DOMAIN: [
        {"alias": f"{trigger} {outcome}",
         "triggers": [{"trigger": "device", **device, "type": trigger}],
         "conditions": [{"condition": "device", **device, "type": f"oil_return_active_{driver}",
                         "outcome": outcome}],
         "actions": [{"action": "test.automation", "data": {"w": f"{trigger} {outcome}"}}]}
        for trigger in (OIL_RETURN_STARTED, OIL_RETURN_STOPPED) for outcome in ("is", "is_not")]})
    return calls


async def follow(hass, entry, driver: str, set_active) -> None:
    sensor = f"binary_sensor.adlar_heatpump_{driver}_{OIL_RETURN_STATE}"
    calls = await automations(hass, entry, driver)

    async def until_calls(count: int) -> None:
        await test_aurora3_integration.wait_until(hass, lambda: len(calls) >= count, timeout=5)

    await wait_for(hass, sensor, "off", timeout=25)
    assert calls == []
    set_active(True)
    await wait_for(hass, sensor, "on", timeout=25)
    await until_calls(1)
    set_active(False)
    await wait_for(hass, sensor, "off", timeout=25)
    await until_calls(2)
    assert [call.data["w"] for call in calls] == ["oil_return_started is", "oil_return_stopped is_not"]

    # Loopt de olieretour al bij een herstart, dan toont de sensor dat zonder automatisering
    set_active(True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(hass, sensor, "on", timeout=25)
    await hass.async_block_till_done()
    assert len(calls) == 2
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_modbus_in_home_assistant(hass, adlar, no_connect_delay):
    status = adlar.get(0x0000) & ~0x0010
    adlar.set(0x0000, status)
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await follow(hass, entry, "modbus", lambda on: adlar.set(0x0000, status | (0x0010 if on else 0)))


async def test_aurora3_in_home_assistant(hass, adlar3, no_connect_delay):
    status = adlar3.input(38) & ~0x0001
    adlar3.set_input(38, status)
    entry = await test_aurora3_integration.setup_aurora3(hass, adlar3)
    await follow(hass, entry, "aurora3", lambda on: adlar3.set_input(38, status | (0x0001 if on else 0)))


async def test_an_existing_installation_gets_the_sensor(hass, adlar, no_connect_delay):
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(hass, "number.adlar_heatpump_modbus_target_temperature", "45")
    sensor = f"binary_sensor.adlar_heatpump_modbus_{OIL_RETURN_STATE}"
    await entry.runtime_data.device.remove_capability(OIL_RETURN_STATE)
    await hass.async_block_till_done()
    assert hass.states.get(sensor) is None
    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(hass, "number.adlar_heatpump_modbus_target_temperature", "45")
    assert hass.states.get(sensor) is not None
    assert await hass.config_entries.async_unload(entry.entry_id)
