"""Wat de gebruiker te horen krijgt als de adaptieve regeling niet kan rekenen, en de weigering van een
binnentemperatuur van 0 °C: vrijwel altijd een ontbrekende meting, die het advies tot 8 °C te hoog maakte.
"""
from __future__ import annotations

import pytest
from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from custom_components.adlar_heatpump.const import DOMAIN
from custom_components.adlar_heatpump.lib.aurora3.services.adaptive_control_service import (
    AdaptiveControlService as Aurora3Service,
)
from custom_components.adlar_heatpump.lib.modbus.services import modbus_connection_service
from custom_components.adlar_heatpump.lib.modbus.services.adaptive_control_service import (
    AdaptiveControlService as ModbusService,
)
from custom_components.adlar_heatpump.lib.tuya.services.adaptive_control_service import (
    AdaptiveControlService as TuyaService,
)

from .adaptive_helpers import TestDevice
from .fake_adlar import FakeAdlar, aurora2_registers
from .test_integration import make_entry, wait_for

SERVICES = pytest.mark.parametrize("service_class", [TuyaService, ModbusService, Aurora3Service],
                                   ids=["tuya", "modbus", "aurora3"])
INDOOR, TARGET = "measure_temperature.indoor", "target_temperature.indoor"
NOT_STARTED_NO_INDOOR = "no indoor temperature has been received yet"
NOT_STARTED_NO_SETPOINT = "the setpoint of the heat pump has not been read yet"
NO_INDOOR = "no indoor temperature is coming in"
NO_TARGET = "'Desired Indoor Temperature' has not been set"


def make_device(values: dict | None = None, store: dict | None = None) -> TestDevice:
    device = TestDevice(store=store)
    device._values.update({"target_temperature": 40, INDOOR: 20, TARGET: 20, "measure_temperature.ambient": 5,
                           **(values or {})})
    device.timers = []
    device.homey.set_timeout = lambda fn, ms: device.timers.append((fn, ms))
    device.homey.clear_timeout = lambda _handle: None
    device.homey.set_interval = lambda _fn, _ms: object()
    device.homey.clear_interval = lambda _handle: None
    return device


async def make_service(service_class, device: TestDevice):
    service = service_class({"device": device, "logger": lambda *_args: None})
    service._weather_forecast.start_updates = lambda: None
    await service.initialize()
    return service


async def switch(service, on: bool) -> None:
    await service.on_settings({}, {"adaptive_control_enabled": on}, ["adaptive_control_enabled"])


def told(device: TestDevice, *expected: str) -> None:
    assert len(device.notifications) == len(expected), device.notifications
    for text, part in zip(device.notifications, expected, strict=True):
        assert part in text


@SERVICES
async def test_switching_on_without_a_measured_temperature_says_why_it_goes_off(service_class):
    device = make_device({INDOOR: None})
    service = await make_service(service_class, device)
    await switch(service, True)
    told(device, NOT_STARTED_NO_INDOOR)
    assert [ms for _fn, ms in device.timers] == [100]  # de schakelaar gaat weer uit

    await service.receive_external_temperature(20)
    await switch(service, True)
    assert service._control_loop_interval is not None
    told(device, NOT_STARTED_NO_INDOOR)


@SERVICES
async def test_without_a_setpoint_it_can_be_switched_on_again_later(service_class):
    device = make_device({"target_temperature": None})
    service = await make_service(service_class, device)
    if service_class is not TuyaService:  # zonder bekende modus is er geen actief setpoint
        service._resolve_active_setpoint = lambda: {"capability": "target_temperature", "label": "heating"}
    await switch(service, True)
    told(device, NOT_STARTED_NO_SETPOINT)
    assert device.get_store_value("adaptive_control_enabled") is not True
    device._values["target_temperature"] = 40
    await switch(service, True)
    assert service._control_loop_interval is not None


@SERVICES
async def test_a_missing_target_is_told_once_until_it_was_there(service_class):
    device = make_device({TARGET: None})
    service = await make_service(service_class, device)
    await switch(service, True)
    await service.execute_control_cycle()
    await service.execute_control_cycle()
    told(device, NO_TARGET)
    service = await make_service(service_class, device)  # herstart
    await service.execute_control_cycle()
    told(device, NO_TARGET)

    device._values[TARGET] = 20
    await service.execute_control_cycle()
    device._values[TARGET] = None
    await service.execute_control_cycle()
    told(device, NO_TARGET, NO_TARGET)
    await switch(service, False)
    await switch(service, True)
    await service.execute_control_cycle()
    told(device, NO_TARGET, NO_TARGET, NO_TARGET)


@SERVICES
async def test_after_a_restart_it_waits_tells_and_continues_by_itself(service_class):
    device = make_device({INDOOR: None}, {"adaptive_control_enabled": True})
    service = await make_service(service_class, device)
    assert service._control_loop_interval is not None
    await service.execute_control_cycle()
    told(device)  # de sensor krijgt één cyclus de tijd
    await service.execute_control_cycle()
    await service.execute_control_cycle()
    told(device, NO_INDOOR)
    await service.receive_external_temperature(20)
    await service.execute_control_cycle()
    assert service._simulated_target_temp is not None


@SERVICES
async def test_zero_degrees_indoors_is_refused_and_not_used(service_class):
    device = make_device()
    service = await make_service(service_class, device)
    with pytest.raises(ValueError, match="0 °C refused"):
        await service.receive_external_temperature(0)
    assert device.get_capability_value(INDOOR) == 20
    await service.receive_external_temperature(0.5)
    assert device.get_capability_value(INDOOR) == 0.5

    device = make_device({INDOOR: 0}, {"adaptive_control_enabled": True, "external_indoor_temp": 0})
    service = await make_service(service_class, device)
    await service.execute_control_cycle()
    assert service._simulated_target_temp is None


@pytest.fixture
def _home_assistant(enable_custom_integrations, monkeypatch):
    monkeypatch.setattr(modbus_connection_service, "INITIAL_CONNECT_DELAY_MS", 0)


async def test_in_home_assistant_over_a_restart(hass: HomeAssistant, socket_enabled, _home_assistant):
    """De meldingen, de geweigerde actie en een regeling die na een herstart doorgaat."""
    adlar = FakeAdlar(aurora2_registers())
    await adlar.start()
    messages: list[str] = []

    @callback
    def record_messages(_type, items):
        messages.extend(item["message"] for item in items.values())

    persistent_notification.async_register_callback(hass, record_messages)
    switch_id = "switch.adlar_heatpump_modbus_adaptive_control_enabled"
    setpoint = "number.adlar_heatpump_modbus_target_temperature"
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    try:
        await wait_for(hass, setpoint, "45")
        await hass.services.async_call("switch", "turn_on", {"entity_id": switch_id}, blocking=True)
        await wait_for(hass, switch_id, "off")
        assert len(messages) == 1 and NOT_STARTED_NO_INDOOR in messages[0]

        for value in (0, "0.0"):
            with pytest.raises(HomeAssistantError, match="0 °C refused"):
                await hass.services.async_call(DOMAIN, "receive_external_indoor_temperature",
                                               {"temperature_value": value}, blocking=True)
        await hass.services.async_call(DOMAIN, "receive_external_indoor_temperature",
                                       {"temperature_value": 20}, blocking=True)
        await hass.services.async_call("switch", "turn_on", {"entity_id": switch_id}, blocking=True)
        await entry.runtime_data.device.coordinator.get_adaptive_control().execute_control_cycle()
        assert len(messages) == 2 and NO_TARGET in messages[1]
        await hass.services.async_call(DOMAIN, "set_desired_indoor_temperature", {"temperature": 20}, blocking=True)

        assert await hass.config_entries.async_reload(entry.entry_id)
        await wait_for(hass, setpoint, "45")
        assert hass.states.get(switch_id).state == "on"
        adaptive = entry.runtime_data.device.coordinator.get_adaptive_control()
        assert adaptive._control_loop_interval is not None
        await adaptive.execute_control_cycle()
        assert float(hass.states.get("sensor.adlar_heatpump_modbus_adlar_simulated_target").state) == 45
        assert len(messages) == 2
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await adlar.stop()
