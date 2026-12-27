"""Temperatuurverschil en warmteafgifte aan de waterkant. Een eigen toevoeging van deze koppeling.

De Homey-app en de dashboardkaart berekenen beide alleen voor de weergave; als capability krijgen ze een geschiedenis.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from ..js_compat import js_round

WATER_DELTA_T = "adlar_water_delta_t"
THERMAL_POWER = "adlar_thermal_power"
CAPABILITIES = (WATER_DELTA_T, THERMAL_POWER)

WATER_KJ_PER_LITER_K = 4.186
# Zoveel warmte levert geen enkele ondersteunde warmtepomp: een hogere waarde is een leesfout (grens van de Homey-app)
MAX_PLAUSIBLE_THERMAL_KW = 40


def calculate_water_heat(data: Mapping[str, Any]) -> tuple[float | None, float | None]:
    """(aanvoer − retour in K, afgegeven vermogen in kW) uit de meetwaarden van de COP-berekening.

    Het vermogen is positief bij verwarmen en bij koelen, en 0 bij stilstand en ontdooien: water dat dan nog stroomt,
    krijgt geen warmte van de warmtepomp. Zonder de nodige meting, of boven MAX_PLAUSIBLE_THERMAL_KW, is het onbekend.
    """
    inlet, outlet = data.get("inletTemperature"), data.get("outletTemperature")
    delta = None if inlet is None or outlet is None else outlet - inlet
    frequency, flow = data.get("compressorFrequency"), data.get("waterFlowRate")
    if frequency == 0 or data.get("isDefrosting"):
        power: float | None = 0
    elif frequency is None or delta is None or flow is None:
        power = None
    else:
        power = flow / 60 * WATER_KJ_PER_LITER_K * abs(delta)
        if power > MAX_PLAUSIBLE_THERMAL_KW:
            power = None
    return tuple(value if value is not None and math.isfinite(value) else None for value in (delta, power))


async def add_water_heat_capabilities(device: Any) -> None:
    for capability in CAPABILITIES:
        if not device.has_capability(capability):
            await device.add_capability(capability)


def update_water_heat(device: Any, data: Mapping[str, Any]) -> None:
    delta, power = calculate_water_heat(data)
    for capability, value, factor in ((WATER_DELTA_T, delta, 10), (THERMAL_POWER, power, 100)):
        if device.has_capability(capability):
            device.set_capability_value(capability, None if value is None else js_round(value * factor) / factor)
