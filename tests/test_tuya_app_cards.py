"""De flowkaarten die app.ts van de hoofdrepo voor de Tuya-driver registreert (drivers/intelligent_heat_pump/app_cards.py).

Met de reparaties van 3.16.5 (test/unit/cop-flow-cards.test.js): een waarde of drempel van 0 is geldig,
`water_flow_rate_check` leest het veld `flow_rate` van de kaart en `cop_calculation_method_is` vergelijkt met de
methode van de laatste COP-berekening.
"""
from __future__ import annotations

import math

import pytest

from custom_components.adlar_heatpump.driver_registry import DRIVERS
from custom_components.adlar_heatpump.drivers.intelligent_heat_pump.app_cards import register_app_flow_cards
from custom_components.adlar_heatpump.homey.device import Flow, HomeyDevice


def make_device(**values) -> HomeyDevice:
    device = HomeyDevice(name="Warmtepomp", settings={}, store={}, save_store=lambda _s: None,
                         get_timezone=lambda: "Europe/Amsterdam", initial_capabilities=list(values))
    for capability, value in values.items():
        device.set_capability_value(capability, value)
    register_app_flow_cards(device)
    return device


async def fired(device: HomeyDevice, card_id: str, args: dict, state: dict) -> bool:
    """Start de kaart met één flow met deze velden; geeft of die flow startte."""
    runs: list[dict] = []
    remove = device.homey.flow.registry.add(card_id, Flow(args, runs.append))
    try:
        await device.homey.flow.get_device_trigger_card(card_id).trigger(device, {}, state)
    finally:
        remove()
    return bool(runs)


@pytest.mark.parametrize(("card_id", "field"), [
    ("water_flow_alert", "flow_rate"), ("ambient_temperature_changed", "temperature"),
    ("compressor_efficiency_alert", "frequency"), ("coiler_temperature_alert", "temperature"),
    ("eev_pulse_steps_alert", "pulse_steps"),
])
async def test_threshold_triggers_accept_zero(card_id: str, field: str):
    device = make_device()
    # Doorstroming, frequentie of temperatuur zakt naar 0: "onder 15" start (de hoofdrepo weigert hier state 0)
    assert await fired(device, card_id, {"condition": "below", field: 15}, {"condition": "below", field: 0})
    assert not await fired(device, card_id, {"condition": "above", field: 15}, {"condition": "below", field: 0})
    # Een drempel van 0 is ook geldig
    assert await fired(device, card_id, {"condition": "above", field: 0}, {"condition": "above", field: 3})
    # Geen getal: ongeldig, de flow start niet
    assert not await fired(device, card_id, {"condition": "above", field: 0}, {"condition": "above"})


async def test_cop_triggers_need_direction_and_threshold():
    device = make_device()
    card = "daily_cop_efficiency_changed"
    assert await fired(device, card, {"condition": "above", "threshold": 3}, {"condition": "above", "cop_value": 3.4})
    assert not await fired(device, card, {"condition": "above", "threshold": 3},
                           {"condition": "below", "cop_value": 3.4})
    assert await fired(device, card, {"condition": "below", "threshold": 3}, {"condition": "below", "cop_value": 2.1})
    assert await fired(device, "cop_trend_detected", {"trend_type": "any"}, {"trend": "stable"})
    assert not await fired(device, "cop_trend_detected", {"trend_type": "improving"}, {"trend": "degrading"})


def test_complex_conditions():
    device = make_device(**{"measure_water": 12, "measure_temperature.temp_top": 40,
                            "measure_temperature.temp_bottom": 35, "measure_current.cur_current": 10,
                            "measure_current.b_cur": 10.5, "measure_current.c_cur": 9.5,
                            "adlar_measure_pulse_steps_temp_current": 300,
                            "adlar_measure_pulse_steps_effluent_temp": None})

    def check(card_id: str, **args) -> bool:
        return device.homey.flow.get_condition_card(card_id).run({**args, "device": device})

    # Het veld van de kaart heet flow_rate (de hoofdrepo leest flowRate en geeft altijd false)
    assert check("water_flow_rate_check", flow_rate=10)
    assert not check("water_flow_rate_check", flow_rate=15)
    assert check("temperature_differential", differential=4)
    assert not check("temperature_differential", differential=5)
    assert check("electrical_balance_check", tolerance=5)
    assert not check("electrical_balance_check", tolerance=4)
    assert check("system_pulse_steps_differential", differential=299)  # leeg telt als 0
    assert not check("temperature_differential", differential="4")  # geen getal: false


@pytest.mark.parametrize("missing", [None, float("nan")])
def test_a_missing_temperature_is_not_zero_degrees(missing):
    """Zie test/unit/temperature-differential-condition.test.js in de hoofdrepo."""
    device = make_device()
    values = {}
    device.get_capability_value = values.get

    def check(inlet, outlet, differential: float = 5) -> bool:
        values.update({"measure_temperature.temp_top": inlet, "measure_temperature.temp_bottom": outlet})
        card = device.homey.flow.get_condition_card("temperature_differential")
        return card.run({"differential": differential, "device": device})

    assert check(0, 6)  # gemeten 0 °C telt gewoon mee
    assert not check(-3, 0)
    assert not check(missing, 35)
    assert not check(35, missing)
    assert not check(missing, missing)


async def test_linear_heating_curve_like_app_ts():
    device = make_device()
    card = device.homey.flow.get_action_card("calculate_linear_heating_curve")
    # L29 = 55 °C bij −15 °C, L28 = −5 per 10 °C: y = −0,5x + 47,5, zonder begrenzing (anders dan Modbus)
    assert await card.run({"outdoor_temp": "0", "reference_temp": 55, "slope_grade": -5}) == {
        "supply_temperature": 47.5, "formula": "y = -0.5x + 47.5"}
    assert (await card.run({"outdoor_temp": -30, "reference_temp": 55, "slope_grade": -5}))[
        "supply_temperature"] == 62.5
    with pytest.raises(ValueError, match=r'Custom heating curve failed: Outdoor temperature must be valid '
                                         r'\(received: "warm"\)'):
        await card.run({"outdoor_temp": "warm", "reference_temp": 55, "slope_grade": -5})


async def test_curve_schedule_and_season_cards():
    device = make_device()
    flow = device.homey.flow
    assert await flow.get_action_card("calculate_curve_value").run(
        {"input_value": "5", "curve": "< 0 : 50\n< 10 : 45\ndefault : 40"}) == {"result_value": 45}
    with pytest.raises(ValueError, match="Curve calculation failed: Curve definition cannot be empty"):
        await flow.get_action_card("calculate_curve_value").run({"input_value": "5", "curve": " "})
    with pytest.raises(ValueError, match="Time schedule calculation failed: Schedule definition cannot be empty"):
        await flow.get_action_card("calculate_time_based_value").run({"schedule": ""})
    season = await flow.get_action_card("get_seasonal_mode").run({})
    assert season["mode"] in ("heating", "cooling")
    assert set(season) == {"mode", "is_heating_season", "is_cooling_season", "days_until_season_change"}


@pytest.mark.parametrize(("card_id", "field"), [
    ("ambient_temperature_changed", "temperature"), ("inlet_temperature_changed", "temperature"),
    ("outlet_temperature_changed", "temperature"), ("compressor_efficiency_alert", "frequency"),
    ("fan_motor_efficiency_alert", "frequency"), ("water_flow_alert", "flow_rate"),
])
async def test_six_triggers_accept_zero_and_reject_invalid_numbers(card_id: str, field: str):
    """'Tuya temperature, frequency and water-flow triggers accept zero and reject invalid numbers' (3.16.5)."""
    device = make_device()

    def below(value):
        return {"condition": "below", field: value}

    def above(value):
        return {"condition": "above", field: value}

    assert await fired(device, card_id, below(10), below(0))
    assert await fired(device, card_id, above(0), above(5))
    assert not await fired(device, card_id, above(10), below(0))
    for invalid in (None, "0", math.nan, math.inf):
        assert not await fired(device, card_id, below(10), below(invalid))
        assert not await fired(device, card_id, below(invalid), below(0))


def test_water_flow_condition_compares_flow_rate_argument():
    """'Tuya water-flow condition compares the flow_rate argument with the current measurement' (3.16.5)."""
    device = make_device(measure_water=10)
    card = device.homey.flow.get_condition_card("water_flow_rate_check")
    assert card.run({"device": device, "flow_rate": 5})
    assert not card.run({"device": device, "flow_rate": 10})
    assert not card.run({"device": device, "flow_rate": 15})
    assert not card.run({"device": device})
    assert not card.run({"device": device, "flow_rate": math.inf})
    device.set_capability_value("measure_water", 0)
    assert not card.run({"device": device, "flow_rate": 5})


METHODS = ["direct_thermal", "carnot_estimation", "temperature_difference", "insufficient_data", "power_module",
           "power_estimation", "refrigerant_circuit", "valve_correlation", "idle_mode"]


def test_cop_method_condition_matches_last_calculated_method():
    """'Tuya COP method condition matches the last calculated method ID' (3.16.5)."""
    from custom_components.adlar_heatpump.drivers.intelligent_heat_pump.cop import TuyaCOPMixin

    class Device(TuyaCOPMixin, HomeyDevice):
        pass

    device = Device(name="Warmtepomp", settings={}, store={}, save_store=lambda _s: None,
                    get_timezone=lambda: "Europe/Amsterdam", initial_capabilities=[])
    device._init_cop_state()
    register_app_flow_cards(device)
    card = device.homey.flow.get_condition_card("cop_calculation_method_is")

    values = next(arg for arg in DRIVERS["tuya"].conditions["cop_calculation_method_is"]["args"]
                  if arg["name"] == "method")["values"]
    assert [value["id"] for value in values] == METHODS
    for method in METHODS:
        device.cop_diagnostic = {"method": method}
        assert card.run({"device": device, "method": method}), method
        assert not card.run({"device": device, "method": "unknown"}), method
    assert not card.run({"device": device, "method": "direct_thermal"})
    device.cop_settings = {"enableCOP": False}
    assert not card.run({"device": device, "method": "idle_mode"})
    device.cop_settings = None
    device.cop_diagnostic = None
    assert not card.run({"device": device, "method": "idle_mode"})
