"""De COP uit het temperatuurverschil volgt alleen de metingen: gelijke metingen geven een gelijke COP, zonder toeval.
Zie test/unit/cop-temperature-difference.test.js in de hoofdrepo."""
from __future__ import annotations

import pytest

from custom_components.adlar_heatpump.lib.shared.services.cop_calculator import COPCalculator


def cop(**changed: float) -> float:
    measured = {"inletTemperature": 30, "outletTemperature": 35, "compressorFrequency": 50, "ambientTemperature": 5}
    result = COPCalculator.calculate_cop({**measured, **changed}, {"forceMethod": "temperature_difference"})
    assert result["method"] == "temperature_difference"
    return result["cop"]


@pytest.mark.parametrize("outdoor", [-10, 5, 30])
@pytest.mark.parametrize("difference", [0.5, 2, 5, 8, 12, 18])
def test_equal_measurements_give_an_equal_cop(difference, outdoor):
    assert len({cop(outletTemperature=30 + difference, ambientTemperature=outdoor) for _ in range(50)}) == 1


def test_the_cop_still_follows_the_measurements():
    assert cop(ambientTemperature=-10) < cop(ambientTemperature=0) < cop(ambientTemperature=12)
    assert cop(outletTemperature=32) < cop(outletTemperature=35)
    assert cop(isDefrosting=True) < cop()
    assert cop() == 3.08  # zoals de hoofdrepo
