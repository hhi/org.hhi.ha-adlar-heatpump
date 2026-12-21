"""Port van lib/shared/adaptive/setpoint-range.ts.

Watertemperatuurbereik van de adaptieve regeling (instellingen adaptive_min_setpoint en adaptive_max_setpoint),
gedeeld door alle drie de drivers.
"""
from __future__ import annotations

from typing import Literal, TypedDict

from ..js_compat import js_to_fixed

# Kleinste toegestane afstand tussen minimum en maximum watertemperatuur (°C).
SETPOINT_RANGE_MIN_GAP = 2


def is_setpoint_range_valid(min_setpoint: float, max_setpoint: float) -> bool:
    """True als het maximum minstens SETPOINT_RANGE_MIN_GAP boven het minimum ligt."""
    return max_setpoint >= min_setpoint + SETPOINT_RANGE_MIN_GAP


def resolve_max_setpoint(configured: float | None, hard_max: float) -> float:
    """Effectieve bovengrens: het ingestelde maximum, nooit boven het harde maximum van de driver."""
    return min(hard_max, configured if configured is not None else hard_max)


class WaterTempLimits(TypedDict):
    min: float
    max: float


# Plausibele grenzen voor de verwarmingsgrenzen uit de pomp (Aurora II P111/P110 staan 15–80 °C toe).
HEATING_LIMIT_PLAUSIBLE_MIN_C = 10
HEATING_LIMIT_PLAUSIBLE_MAX_C = 85


def plausible_heating_limits(min_value: float | None, max_value: float | None) -> WaterTempLimits | None:
    """Verwarmingsgrenzen zoals gelezen uit de pomp, of None als ze ontbreken of niet plausibel zijn."""
    if min_value is None or max_value is None:
        return None
    if min_value != min_value or max_value != max_value or abs(min_value) == float("inf") or abs(max_value) == float("inf"):
        return None
    if min_value >= max_value or min_value < HEATING_LIMIT_PLAUSIBLE_MIN_C or max_value > HEATING_LIMIT_PLAUSIBLE_MAX_C:
        return None
    return {"min": js_to_fixed(min_value, 1), "max": js_to_fixed(max_value, 1)}


SetpointLimitSource = Literal["register", "heat_pump", "setting"]


class EffectiveSetpointRange(WaterTempLimits):
    minSource: SetpointLimitSource
    maxSource: SetpointLimitSource


def resolve_effective_range(
    register: WaterTempLimits, heat_pump: WaterTempLimits | None, setting: WaterTempLimits,
) -> EffectiveSetpointRange:
    """Doorsnede van registerbereik, de grenzen van de pomp en de instellingen van de gebruiker.
    Bij gelijke waarden geldt de binnenste laag (instelling, dan pomp) als bron."""
    layers: list[tuple[SetpointLimitSource, WaterTempLimits]] = [("setting", setting)]
    if heat_pump:
        layers.append(("heat_pump", heat_pump))
    layers.append(("register", register))
    min_source, min_value = layers[0][0], layers[0][1]["min"]
    max_source, max_value = layers[0][0], layers[0][1]["max"]
    for source, limits in layers[1:]:
        if limits["min"] > min_value:
            min_source, min_value = source, limits["min"]
        if limits["max"] < max_value:
            max_source, max_value = source, limits["max"]
    return {"min": min_value, "max": max_value, "minSource": min_source, "maxSource": max_source}
