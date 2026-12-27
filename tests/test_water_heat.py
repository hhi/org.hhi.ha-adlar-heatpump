"""Temperatuurverschil en warmteafgifte aan de waterkant."""
from __future__ import annotations

import pytest

from custom_components.adlar_heatpump.lib.shared.services.water_heat import calculate_water_heat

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
