"""Temperatuurverschil en warmteafgifte aan de waterkant."""
from __future__ import annotations

import math
from datetime import UTC, datetime

import pytest

from custom_components.adlar_heatpump.drivers.intelligent_heat_pump.device import DRIVER_CAPABILITIES, AdlarTuyaDevice
from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.shared.services.water_heat import (
    THERMAL_POWER,
    HeatMeter,
    calculate_water_heat,
    heat_to_water_w,
)
from custom_components.adlar_heatpump.lib.tuya.services.flow_card_manager_service import TuyaExternalDataActions

RUNNING = {"inletTemperature": 30, "outletTemperature": 35, "waterFlowRate": 20, "compressorFrequency": 45,
           "isDefrosting": False}


def test_heating():
    delta, power = calculate_water_heat(RUNNING)
    assert delta == 5
    assert power == pytest.approx(6.977, abs=0.001)


def test_cooling_is_positive_power():
    delta, power = calculate_water_heat({**RUNNING, "inletTemperature": 12, "outletTemperature": 7})
    assert delta == -5
    assert power == pytest.approx(6.977, abs=0.001)


@pytest.mark.parametrize("change", [{"compressorFrequency": 0}, {"isDefrosting": True},
                                    {"compressorFrequency": 0, "waterFlowRate": None}])
def test_no_heat_when_standing_still_or_defrosting(change):
    assert calculate_water_heat({**RUNNING, **change}) == (5, 0)


@pytest.mark.parametrize("missing", ["waterFlowRate", "compressorFrequency"])
def test_unknown_without_measurement(missing):
    assert calculate_water_heat({**RUNNING, missing: None}) == (5, None)


def test_without_temperature_both_are_unknown():
    assert calculate_water_heat({**RUNNING, "inletTemperature": None}) == (None, None)


def test_an_impossible_peak_is_unknown():
    """Eén fout gelezen register gaf een piek in de geschiedenis; 40 kW haalt geen enkele ondersteunde warmtepomp."""
    assert calculate_water_heat({**RUNNING, "outletTemperature": 95, "waterFlowRate": 40}) == (65, None)
    delta, power = calculate_water_heat({**RUNNING, "outletTemperature": 40, "waterFlowRate": 57})
    assert (delta, power) == (10, pytest.approx(39.77, abs=0.01))


def test_cold_water_is_not_heat_except_in_a_mode_that_can_cool():
    cold = {**RUNNING, "outletTemperature": 29}
    for mode in ("Heating", "Hot Water", "Hot Water + Floor Heating", "Heat", "Off", "heating", "hot_water"):
        assert calculate_water_heat({**cold, "systemMode": mode}) == (-1, 0), mode
    for mode in ("Cooling", "Hot Water + Cooling", "Cool", "Auto", "cold", "cold_and_hotwater", None):
        assert calculate_water_heat({**cold, "systemMode": mode})[1] == pytest.approx(1.395, abs=0.001), mode
    assert calculate_water_heat({**cold, "outletTemperature": -50, "systemMode": "Heating"}) == (-80, None)


def test_delivered_heat_while_heating_defrosting_cooling_and_with_impossible_values():
    heating = {"waterFlowRate": 10, "inletTemperature": 30, "outletTemperature": 35, "systemMode": "Heating"}
    cold = {**heating, "outletTemperature": 28}
    assert round(heat_to_water_w(heating, True)) == 3488
    assert round(heat_to_water_w({**cold, "isDefrosting": True}, True)) == -1395
    assert round(heat_to_water_w({**cold, "isDefrosting": True, "systemMode": "cold"}, True)) == -1395
    assert round(heat_to_water_w(cold, True)) == -1395  # koud water vlak na een start
    for mode in ("Cooling", "Hot Water + Cooling", "cold", "Cool", "Auto", None):
        assert heat_to_water_w({**cold, "systemMode": mode}, True) is None, mode
        assert round(heat_to_water_w({**heating, "systemMode": mode}, True)) == 3488, mode
    assert heat_to_water_w(heating, False) is None
    assert heat_to_water_w({**heating, "outletTemperature": 300}, True) is None
    for key in ("waterFlowRate", "inletTemperature", "outletTemperature"):
        assert heat_to_water_w({**heating, key: None}, True) is None, key
        assert heat_to_water_w({**heating, key: math.nan}, True) is None, key


def test_the_heat_meter_counts_a_value_until_the_next_one(monkeypatch):
    now, total = [int(datetime(2026, 12, 20, tzinfo=UTC).timestamp() * 1000)], [0.0]
    monkeypatch.setattr(node_compat, "now_ms", lambda: now[0])

    def add(heat_wh):
        total[0] += heat_wh

    meter = HeatMeter(add)

    def after(seconds, heat_w, *max_gap_ms):
        now[0] += seconds * 1000
        meter.measure(heat_w, *max_gap_ms)
        return round(total[0], 3)

    assert after(0, 3600) == 0
    assert after(30, 7200) == 30
    assert after(30, -3600) == 90
    assert after(30, None) == 60
    assert after(600, 3600) == 60  # na None telt er niets
    assert after(600, 3600) == 120  # één minuut van een gat
    assert after(240, 3600, 240000) == 360  # een langer uitleesinterval
    assert after(-60, None) == 360  # de klok is teruggezet


class Pump:
    """Het Tuya-device met vaste metingen, een klok en een gewone teller."""

    def __init__(self, monkeypatch, **values) -> None:
        self.now, self.heat = int(datetime(2026, 12, 20, 11, tzinfo=UTC).timestamp() * 1000), 0.0
        monkeypatch.setattr(node_compat, "now_ms", lambda: self.now)
        self.values = {"measure_temperature.temp_top": 30, "measure_temperature.temp_bottom": 35,
                       "measure_temperature.around_temp": 5, "measure_frequency.compressor_strength": 45,
                       "measure_water": 10, "measure_power": 900, "adlar_enum_mode": "heating",
                       "adlar_state_compressor_state": True, "adlar_state_defrost_state": False,
                       "adlar_external_flow": None, "adlar_cop": None, "adlar_cop_method": None, THERMAL_POWER: None,
                       **values}
        self.device = device = AdlarTuyaDevice(name="Warmtepomp", settings={}, store={}, save_store=lambda _s: None,
                                               get_timezone=lambda: "UTC", initial_capabilities=DRIVER_CAPABILITIES)
        device.has_capability = self.values.__contains__
        device.get_capability_value = self.values.get
        device.set_capability_value = self.values.__setitem__
        self.connected = device._compressor_reported = True
        device._is_device_connected = lambda: self.connected
        # Een vaste methode zonder haar sensoren meldt een fout in de COP; de warmte telt door
        device.error = lambda *_args: None
        device.heat_meter = HeatMeter(self._add)

    def _add(self, heat_wh: float) -> None:
        self.heat += heat_wh

    def power_after(self, minutes: float) -> float | None:
        self.now += int(minutes * 60 * 1000)
        self.device.observe_compressor()
        return self.values[THERMAL_POWER]


METHODS = ("direct_thermal", "power_module", "refrigerant_circuit", "carnot_estimation", "valve_correlation",
           "temperature_difference")


@pytest.mark.parametrize(("cop_settings", "power"), [
    ({"enableCOP": True, "calculationMethod": "auto"}, 900), ({"enableCOP": False}, 900),
    *(({"enableCOP": True, "calculationMethod": method}, 900) for method in METHODS),
    ({"enableCOP": True, "calculationMethod": "auto"}, None), ({"enableCOP": True, "calculationMethod": "auto"}, 300),
], ids=["standaard", "COP uit", *METHODS, "geen stroommeting", "COP boven het maximum"])
async def test_tuya_an_hour_of_heat_is_counted_whatever_the_cop_does(monkeypatch, cop_settings, power):
    pump = Pump(monkeypatch, measure_power=power)
    pump.device.cop_settings = cop_settings
    await pump.device._initialize_rolling_cop()
    pump.power_after(0)
    for _ in range(120):
        await pump.device._calculate_and_update_cop()
        assert pump.power_after(0.5) == 3.49
    assert pump.heat == pytest.approx(3488, abs=5)


def test_tuya_defrosting_is_subtracted_and_a_lost_connection_counts_for_at_most_a_minute(monkeypatch):
    pump = Pump(monkeypatch)
    pump.power_after(0)
    pump.values.update({"measure_temperature.temp_bottom": 28, "adlar_state_defrost_state": True})
    assert pump.power_after(1) == 0
    heating = pump.heat
    pump.connected = False
    pump.power_after(1)
    pump.power_after(1)
    assert pump.heat == heating
    pump.connected = True
    pump.values.update({"measure_temperature.temp_bottom": 35, "adlar_state_defrost_state": False})
    pump.power_after(5)
    assert pump.heat == pytest.approx(heating - 1395 / 60, abs=0.1)


def test_tuya_a_short_loss_of_the_connection_costs_no_heat(monkeypatch):
    pump = Pump(monkeypatch)
    pump.power_after(0)
    for step in range(1, 121):
        pump.connected = step % 5 != 3
        pump.power_after(0.5)
    assert pump.heat == pytest.approx(3488, abs=5)


async def test_tuya_a_flow_from_an_action_counts_for_one_hour(monkeypatch):
    async def nothing(*_args):
        pass

    pump = Pump(monkeypatch)
    actions = TuyaExternalDataActions(pump.device, lambda *_args: None, nothing, nothing)
    assert pump.power_after(0) == 3.49
    await actions.receive_external_flow_data(20)
    assert pump.power_after(0) == 6.98
    assert pump.power_after(50) == 6.98
    await actions.receive_external_flow_data(20)  # dezelfde waarde opnieuw
    assert pump.power_after(50) == 6.98
    assert pump.power_after(11) == 3.49
    assert pump.values["adlar_external_flow"] is None
    await actions.receive_external_flow_data(0)  # een echte nul is een meting
    assert pump.power_after(0) == 0
