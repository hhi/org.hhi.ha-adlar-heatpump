"""Port van test/unit/indoor-target.test.js (R9, v3.7.1): de gewenste binnentemperatuur uit een actie wordt begrensd
tot 15–25 °C in plaats van te falen (bijv. een thermostaat in vorstbeveiliging stuurt 7 °C).

De hoofdrepo test de Tuya-kaart; hier de actie van de Modbus-driver (ExternalDataActions).
"""
from __future__ import annotations

import math

import pytest

from custom_components.adlar_heatpump.lib.modbus.services.external_data_actions import ExternalDataActions
from custom_components.adlar_heatpump.lib.shared.utils.indoor_target import clamp_indoor_target


def test_clamp_keeps_values_within_range():
    assert clamp_indoor_target(20.5) == {"value": 20.5, "clamped": False}
    assert clamp_indoor_target(15) == {"value": 15, "clamped": False}
    assert clamp_indoor_target(25) == {"value": 25, "clamped": False}


def test_clamp_limits_frost_protection_and_too_high_values():
    assert clamp_indoor_target(7) == {"value": 15, "clamped": True}
    assert clamp_indoor_target(28) == {"value": 25, "clamped": True}


def test_clamp_rejects_a_non_numeric_value():
    with pytest.raises(ValueError, match="Invalid desired indoor temperature"):
        clamp_indoor_target(math.nan)


class FakeDevice:
    def __init__(self) -> None:
        self.calls: list[tuple[str, float]] = []

    async def trigger_capability_listener(self, capability, value):
        self.calls.append((capability, value))


async def _run(temperature):
    device, logs = FakeDevice(), []
    actions = ExternalDataActions(device, lambda *args: logs.append(" ".join(map(str, args))),
                                  on_external_power_data=None, on_external_prices_data=None)
    await actions.set_desired_indoor_temperature(temperature)
    return device, logs


async def test_set_desired_indoor_temperature_limits_7_to_15():
    device, logs = await _run(7)
    assert device.calls == [("target_temperature.indoor", 15)]
    assert any("limited to 15" in line for line in logs)


async def test_set_desired_indoor_temperature_passes_a_value_within_range():
    device, logs = await _run(21)
    assert device.calls == [("target_temperature.indoor", 21)]
    assert logs == []
