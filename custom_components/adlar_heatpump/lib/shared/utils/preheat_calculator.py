"""Port van lib/shared/utils/preheat-calculator.ts: schatting van de voorverwarmtijd uit de tijdconstante τ.

Gebruikt door flowkaarten, gebouwinzichten en voorverwarmtriggers, zodat ze dezelfde uitkomst geven.
"""
from __future__ import annotations

import math
from typing import Any

from ..js_compat import js_is_finite_number as _fin

PREHEAT_GOAL_MARGIN = 0.3
"""De kamer telt als warm 0,3 °C onder het doel."""
PREHEAT_BLEND_START = 0.5
"""Tot deze stijging gelden alleen de klassen; de trage staart van de regeling bepaalt daar de tijd."""
PREHEAT_BLEND_WIDTH = 1.0
"""Over dit bereik schuift het gewicht van de klassen naar de fysische schatting."""
_PREHEAT_MONOTONE_STEP = 0.05


def get_pre_heat_category(tau: float) -> dict:
    """Empirische klassen naar de tijdconstante τ (uren)."""
    if tau < 5:
        return {"category": "very_fast_response", "hoursFor2DegC": 2, "priority": 80}
    if tau < 10:
        return {"category": "fast_response", "hoursFor2DegC": 4, "priority": 75}
    if tau < 20:
        return {"category": "medium_response", "hoursFor2DegC": 8, "priority": 60}
    if tau < 40:
        return {"category": "slow_response", "hoursFor2DegC": 16, "priority": 50}
    if tau < 80:
        return {"category": "very_slow_response", "hoursFor2DegC": 24, "priority": 40}
    return {"category": "extremely_slow_response", "hoursFor2DegC": 32, "priority": 30}


def calculate_pre_heat_duration(tau: float, temp_delta: float, max_hours: float = 48) -> float:
    """Empirische voorverwarmtijd (uren) voor ``temp_delta`` graden, begrensd op ``max_hours``."""
    if not _fin(temp_delta) or temp_delta <= 0:
        return 0
    if not _fin(tau) or tau <= 0:
        tau = 20  # gemiddeld gebouw
    hours_for_2 = get_pre_heat_category(tau)["hoursFor2DegC"]
    return min(max_hours, (hours_for_2 * temp_delta) / 2.0)


def _physical_pre_heat_hours(tau: float, indoor: float, target: float, c: dict) -> float:
    """Uren tot het doel op vol vermogen: t = τ·ln((T_eq − T_in) / (T_eq − doel)), T_eq = T_buiten + (P + P_int)/UA."""
    goal = target - PREHEAT_GOAL_MARGIN
    if indoor >= goal:
        return 0
    t_eq = c["outdoorTemp"] + (c["maxHeatingPowerKw"] + c["pInt"]) / c["UA"]
    if t_eq <= goal:
        return math.inf
    return tau * math.log((t_eq - indoor) / (t_eq - goal))


def _blended_pre_heat_hours(tau: float, indoor: float, target: float, c: dict, max_hours: float) -> float:
    delta = target - indoor
    classes = calculate_pre_heat_duration(tau, delta, max_hours)
    w = max(0, min(1, (delta - PREHEAT_BLEND_START) / PREHEAT_BLEND_WIDTH))
    if w == 0:
        return classes
    physical = _physical_pre_heat_hours(tau, indoor, target, c)
    if not math.isfinite(physical):
        return math.inf
    return (1 - w) * classes + w * physical


def _is_valid_conditions(c: Any) -> bool:
    return (bool(c) and _fin(c.get("UA")) and c["UA"] > 0 and _fin(c.get("pInt")) and _fin(c.get("outdoorTemp"))
            and _fin(c.get("maxHeatingPowerKw")) and c["maxHeatingPowerKw"] > 0)


def estimate_pre_heat_duration(tau: float, indoor_temp: float, target_temp: float, conditions: dict | None,
                               max_hours: float = 48) -> float:
    """Voorverwarmtijd uit het gebouwmodel, de buitentemperatuur en het gemeten vermogen; zonder condities de klassen.

    Stijgingen tot 0,5 °C gebruiken de klassen, vanaf 1,5 °C de fysische schatting, daartussen een vloeiende
    overgang. De uitkomst is nooit korter dan voor een kleinere stijging; onbereikbaar geeft ``max_hours``.
    """
    delta = target_temp - indoor_temp
    if not _is_valid_conditions(conditions):
        return calculate_pre_heat_duration(tau, delta, max_hours)
    if not math.isfinite(delta) or delta <= 0:
        return 0
    effective_tau = tau if _fin(tau) and tau > 0 else 20
    hours = _blended_pre_heat_hours(effective_tau, indoor_temp, target_temp, conditions, max_hours)
    d = PREHEAT_BLEND_START
    while d < delta and hours < max_hours:
        hours = max(hours, _blended_pre_heat_hours(effective_tau, target_temp - d, target_temp, conditions, max_hours))
        d += _PREHEAT_MONOTONE_STEP
    return min(max_hours, hours)
