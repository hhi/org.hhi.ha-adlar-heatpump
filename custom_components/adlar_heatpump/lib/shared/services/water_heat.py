"""Temperatuurverschil, warmteafgifte en geleverde warmte aan de waterkant. Een eigen toevoeging van deze koppeling.

De Homey-app en de dashboardkaart berekenen beide alleen voor de weergave; als capability krijgen ze een geschiedenis.
"""
from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from typing import Any

from .. import node_compat
from ..js_compat import js_round

WATER_DELTA_T = "adlar_water_delta_t"
THERMAL_POWER = "adlar_thermal_power"
CAPABILITIES = (WATER_DELTA_T, THERMAL_POWER)

WATER_KJ_PER_LITER_K = 4.186
# Zoveel warmte levert geen enkele ondersteunde warmtepomp: een hogere waarde is een leesfout (grens van de Homey-app)
MAX_PLAUSIBLE_THERMAL_KW = 40

MS_PER_HOUR = 60 * 60 * 1000
DEFAULT_MAX_GAP_MS = 60 * 1000

_CAN_COOL = re.compile("cool|cold|auto", re.IGNORECASE)


def may_be_cooling(system_mode: str | None) -> bool:
    """Of de warmtepomp volgens haar stand kan koelen; bij een onbekende stand kan dat."""
    return system_mode is None or _CAN_COOL.search(system_mode) is not None


def calculate_water_heat(data: Mapping[str, Any]) -> tuple[float | None, float | None]:
    """(aanvoer − retour in K, afgegeven vermogen in kW) uit de meetwaarden van de COP-berekening.

    Het vermogen is positief bij verwarmen en bij koelen, en 0 bij stilstand en ontdooien: water dat dan nog stroomt,
    krijgt geen warmte van de warmtepomp. Komt het water kouder terug in een stand die niet kan koelen, zoals vlak na een
    start, dan is het ook 0. Zonder de nodige meting, of boven MAX_PLAUSIBLE_THERMAL_KW, is het onbekend.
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
        elif delta < 0 and not may_be_cooling(data.get("systemMode")):
            power = 0
    return tuple(value if value is not None and math.isfinite(value) else None for value in (delta, power))


async def add_water_heat_capabilities(device: Any) -> None:
    for capability in CAPABILITIES:
        if not device.has_capability(capability):
            await device.add_capability(capability)


def heat_to_water_w(data: Mapping[str, Any], compressor_on: bool) -> float | None:
    """Warmte naar het water in W, voor de totaal geleverde warmte.

    Negatief bij ontdooien en vlak na een start, als het water warmte afgeeft. None als er niets mag tellen: stilstand,
    koelen, of een ontbrekende of onmogelijke waarde. Dit vraagt geen stroommeting en staat los van de COP en haar
    instellingen.
    """
    flow, inlet, outlet = data.get("waterFlowRate"), data.get("inletTemperature"), data.get("outletTemperature")
    if not compressor_on or flow is None or inlet is None or outlet is None:
        return None
    power = flow / 60 * WATER_KJ_PER_LITER_K * (outlet - inlet)
    if not abs(power) <= MAX_PLAUSIBLE_THERMAL_KW:
        return None
    if power < 0 and not data.get("isDefrosting") and may_be_cooling(data.get("systemMode")):
        return None
    return power * 1000


class HeatMeter:
    """Telt de warmte op over de tijd en geeft haar in Wh door; negatief tijdens het ontdooien."""

    def __init__(self, on_heat: Callable[[float], Any]) -> None:
        self._on_heat = on_heat
        self._previous: tuple[int, float] | None = None

    def measure(self, heat_w: float | None, max_gap_ms: float = DEFAULT_MAX_GAP_MS) -> None:
        """De vorige meting telt voor de tijd sindsdien, hooguit `max_gap_ms`. None: vanaf nu telt er niets."""
        now = node_compat.now_ms()
        previous = self._previous
        self._previous = None if heat_w is None else (now, heat_w)
        if previous is None:
            return
        elapsed = min(now - previous[0], max_gap_ms)
        if elapsed > 0:
            self._on_heat(previous[1] * elapsed / MS_PER_HOUR)


def update_water_heat(device: Any, data: Mapping[str, Any], compressor_on: bool,
                      max_gap_ms: float = DEFAULT_MAX_GAP_MS) -> None:
    device.heat_meter.measure(heat_to_water_w(data, compressor_on), max_gap_ms)
    delta, power = calculate_water_heat(data)
    for capability, value, factor in ((WATER_DELTA_T, delta, 10), (THERMAL_POWER, power, 100)):
        if device.has_capability(capability):
            device.set_capability_value(capability, None if value is None else js_round(value * factor) / factor)
