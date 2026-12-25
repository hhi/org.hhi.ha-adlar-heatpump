"""Het advies (``adlar_simulated_target``) is leeg zolang er niets berekend is.

Voorheen stond er dan het setpoint van bij het starten, dat op een advies leek en niet meer veranderde: wie de
warmtepomp zelf aanstuurt, zag een "advies" dat graden te hoog kon zijn.
"""
from __future__ import annotations

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.template import Template
from homeassistant.setup import async_setup_component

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
ADVICE = "adlar_simulated_target"
SENSOR = "sensor.adlar_heatpump_modbus_adlar_simulated_target"
# Zoals een eerdere versie het achterliet: het setpoint van toen, bewaard als "advies"
OLD_STORE = {"adaptive_last_target": 45, "adaptive_last_dps4": 45}
_started: list = []


@pytest.fixture(autouse=True)
async def _destroy_services():
    yield
    while _started:
        await _started.pop().destroy()


async def start_service(service_class, enabled: bool = True, indoor: float | None = 20, desired: float | None = 20,
                        staleness: str = "fresh", **settings):
    device = TestDevice(settings, store={**OLD_STORE, "adaptive_control_enabled": enabled})
    device._values.update({"target_temperature": 45, "target_temperature.indoor": desired, ADVICE: 45,
                           "measure_temperature.ambient": 5})
    service = service_class({"device": device, "logger": lambda *_args: None})
    device.staleness = staleness
    external = service._external_temperature
    external.is_configured = lambda: True
    external.get_indoor_staleness = lambda: device.staleness
    device.indoor = indoor
    device.homey.set_timeout = lambda _fn, _ms: object()  # de eerste ronde van start(): hier met de hand
    device.homey.clear_timeout = lambda _handle: None
    external.get_indoor_temperature = lambda: device.indoor
    await service.initialize()
    service._is_enabled = enabled
    _started.append(service)
    return service, device


@SERVICES
async def test_no_advice_while_the_control_is_off(service_class):
    service, device = await start_service(service_class, enabled=False)
    assert device.get_capability_value(ADVICE) is None
    device._values["target_temperature"] = 35
    await service.execute_control_cycle()
    assert device.get_capability_value(ADVICE) is None


@SERVICES
async def test_no_advice_until_the_first_cycle_after_a_start(service_class):
    service, device = await start_service(service_class, enabled=False)
    await service.start()
    assert device.get_capability_value(ADVICE) is None
    await service.execute_control_cycle()
    assert device.get_capability_value(ADVICE) == 45


@SERVICES
@pytest.mark.parametrize("missing", ["indoor", "desired", "setpoint", "error"])
async def test_advice_disappears_without_a_calculation_and_returns_without_a_new_recommendation(service_class, missing):
    service, device = await start_service(service_class, adaptive_control_mode="positional_manual")
    await service.execute_control_cycle()
    advice = device.get_capability_value(ADVICE)
    assert advice == 35  # app-stooklijn 45/30 bij 5 °C buiten

    def recommendations() -> int:
        return len([t for t in device.triggers if t["id"].startswith("temperature_adjustment_recommended")])

    before = recommendations()
    resolve = service._get_control_params
    if missing == "indoor":
        device.indoor = None
    elif missing == "desired":
        device._values["target_temperature.indoor"] = None
    elif missing == "setpoint":
        device._values["target_temperature"] = None
    else:
        def fail(*_args, **_kwargs):
            raise RuntimeError("test")

        service._get_control_params = fail
    await service.execute_control_cycle()
    assert device.get_capability_value(ADVICE) is None

    device.indoor = 20
    device._values.update({"target_temperature": 45, "target_temperature.indoor": 20})
    service._get_control_params = resolve
    await service.execute_control_cycle()
    assert device.get_capability_value(ADVICE) == advice
    assert recommendations() == before


@SERVICES
async def test_an_unchanged_indoor_temperature_clears_only_the_classic_advice(service_class):
    service, device = await start_service(service_class)
    await service.execute_control_cycle()
    assert device.get_capability_value(ADVICE) == 45
    device.staleness = "stale"
    await service.execute_control_cycle()
    assert device.get_capability_value(ADVICE) is None

    service, device = await start_service(service_class, staleness="stale", adaptive_control_mode="positional_manual")
    await service.execute_control_cycle()
    await service.execute_control_cycle()
    assert device.get_capability_value(ADVICE) == 35
    # Geen tussenstand "onbekend" in elke ronde
    assert [v for c, v in device.writes if c == ADVICE] == [None, 35, 35]


@SERVICES
async def test_switching_off_clears_the_advice(service_class):
    service, device = await start_service(service_class)
    await service.execute_control_cycle()
    assert device.get_capability_value(ADVICE) == 45
    await service.stop()
    assert device.get_capability_value(ADVICE) is None


@pytest.fixture
def _home_assistant(enable_custom_integrations, monkeypatch):
    monkeypatch.setattr(modbus_connection_service, "INITIAL_CONNECT_DELAY_MS", 0)


async def test_unknown_in_home_assistant(hass: HomeAssistant, socket_enabled, _home_assistant):
    """Van onbekend naar een advies en terug: sjablonen, een automatisering en de actie."""
    adlar = FakeAdlar(aurora2_registers())
    await adlar.start()
    fired: list = []
    hass.bus.async_listen("advies_getal", lambda event: fired.append(event))
    assert await async_setup_component(hass, "automation", {"automation": {
        "alias": "Advies onder 40", "triggers": {"trigger": "numeric_state", "entity_id": SENSOR, "below": 40},
        "actions": {"event": "advies_getal"}}})
    entry = make_entry(adlar)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    try:
        await wait_for(hass, "number.adlar_heatpump_modbus_target_temperature", "45")
        await wait_for(hass, SENSOR, "unknown")
        assert Template(f"{{{{ has_value('{SENSOR}') }}}}", hass).async_render() is False
        assert fired == []

        # Een sjabloon met de lege waarde schrijft geen setpoint
        for template in (f"{{{{ states('{SENSOR}') }}}}", f"{{{{ states('{SENSOR}') | float(0) }}}}"):
            value = Template(template, hass).async_render()
            with pytest.raises((HomeAssistantError, vol.Invalid)):
                await hass.services.async_call(DOMAIN, "set_setpoint_for_mode", {
                    "temperature": value, "target": "auto", "decimal_handling": "round"}, blocking=True)
        assert float(hass.states.get("number.adlar_heatpump_modbus_target_temperature").state) == 45

        adaptive = entry.runtime_data.device.coordinator.get_adaptive_control()
        await hass.services.async_call(DOMAIN, "receive_external_indoor_temperature",
                                       {"temperature_value": 20}, blocking=True)
        await hass.services.async_call("switch", "turn_on", {
            "entity_id": "switch.adlar_heatpump_modbus_adaptive_control_enabled"}, blocking=True)
        await adaptive.execute_control_cycle()
        await wait_for(hass, SENSOR, "unknown")  # nog geen gewenste binnentemperatuur

        await hass.services.async_call(DOMAIN, "set_desired_indoor_temperature", {"temperature": 20}, blocking=True)
        await adaptive.execute_control_cycle()
        await hass.async_block_till_done()
        assert float(hass.states.get(SENSOR).state) == 45

        await hass.services.async_call("switch", "turn_off", {
            "entity_id": "switch.adlar_heatpump_modbus_adaptive_control_enabled"}, blocking=True)
        await wait_for(hass, SENSOR, "unknown")
        assert fired == []
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await adlar.stop()
