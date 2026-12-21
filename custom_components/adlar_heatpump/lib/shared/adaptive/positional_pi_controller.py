"""Port van lib/shared/adaptive/positional-pi-controller.ts: positionele PI met een echte integraal bovenop de
stooklijn, gedeeld door alle drie de drivers.

    advies = afronden( begrens( basis + correctie, setpointbereik ) )
    u = begrens( Kp·e + I, ±Umax )                     e = gewenste binnentemp − binnentemp (°C)
    I = begrens( I + Ki·e, ±Imax ) per cyclus          Ki = Kp / (Ti in cycli)

De integraal wordt niet bijgewerkt (anti-windup) bij |e| ≤ 0,1 °C, als het waargenomen setpoint meer dan 1 °C
van het vorige advies ligt (de flow van de gebruiker loopt achter of neemt het niet over), als het vorige advies
op een grens van het setpointbereik lag in de richting van de fout, of als de aanroeper hem pauzeert (coast,
ontdooien, warm water). Een andere dode zone is er niet.
"""
from __future__ import annotations

import math
from typing import Any, Literal

from ..js_compat import js_is_finite_number as _fin
from ..js_compat import js_round

IntegralHoldReason = Literal["small_error", "flow_behind", "at_limit", "coast", "defrost", "dhw"]
IntegralPauseReason = Literal["coast", "defrost", "dhw"]

_DEFAULTS = {"cycleMinutes": 5, "iMax": 6, "uMax": 8, "integrationThreshold": 0.1, "flowLagThreshold": 1}


def _clamp(value: float, limit: float) -> float:
    return max(-limit, min(limit, value))


class PositionalPIController:
    def __init__(self, params: dict, options: dict | None = None) -> None:
        self._params = dict(params)
        self._options = {**_DEFAULTS, **(options or {})}
        self._integral = 0.0

    def set_params(self, params: dict) -> None:
        self._params = dict(params)

    def get_params(self) -> dict:
        return dict(self._params)

    @property
    def ki(self) -> float:
        """Ki per cyclus: Kp gedeeld door Ti in cycli."""
        cycles = (self._params["tiHours"] * 60) / self._options["cycleMinutes"]
        return self._params["kp"] / cycles if cycles > 0 else 0

    def get_integral(self) -> float:
        return self._integral

    def restore_integral(self, value: Any) -> None:
        """Zet een opgeslagen integraal terug, begrensd op ±Imax."""
        self._integral = _clamp(value, self._options["iMax"]) if _fin(value) else 0

    def reset(self) -> None:
        self._integral = 0

    def output(self, error: float) -> float:
        """PI-uitgang voor een fout zonder de integraal bij te werken (bijv. de coast-referentie)."""
        return _clamp(self._params["kp"] * error + self._integral, self._options["uMax"])

    def step(self, inp: dict) -> dict:
        """Eén regelcyclus: voorwaardelijk integreren, dan de begrensde uitgang."""
        hold = self._hold_reason(inp)
        if hold is None:
            self._integral = _clamp(self._integral + self.ki * inp["error"], self._options["iMax"])
        p = self._params["kp"] * inp["error"]
        return {"error": inp["error"], "p": p, "i": self._integral,
                "u": _clamp(p + self._integral, self._options["uMax"]), "integrated": hold is None,
                "holdReason": hold}

    def _hold_reason(self, inp: dict) -> str | None:
        if inp.get("pause"):
            return inp["pause"]
        if abs(inp["error"]) <= self._options["integrationThreshold"]:
            return "small_error"
        current, last_rec = inp.get("currentSetpoint"), inp.get("lastRecommendation")
        if current is not None and last_rec is not None and abs(current - last_rec) > self._options["flowLagThreshold"]:
            return "flow_behind"
        last = inp.get("lastRawRecommendation")
        rng = inp.get("range")
        if last is not None and rng and ((last >= rng["max"] and inp["error"] > 0)
                                         or (last <= rng["min"] and inp["error"] < 0)):
            return "at_limit"
        return None


# ── Voorinstellingen per afgiftesysteem ───────────────────────────────────────

EMITTER_PRESETS = {
    "radiator": {"kp": 3, "tiHours": 3, "coastEnabled": False},
    "floor": {"kp": 3, "tiHours": 6, "coastEnabled": False},
}
"""Ti hangt sterk af van de afgifte, Kp nauwelijks. Coast staat in beide uit: met een stooklijn die niet past,
slingert hij met de compressor mee."""

POSITIONAL_DEFAULTS = {"kp": 3, "tiHours": 3}


def _as_number(value: Any, fallback: float) -> float:
    return value if _fin(value) and value > 0 else fallback


def resolve_control_params(settings: dict) -> dict:
    """De werkelijke regelparameters uit de ene regelinstelling: positional_radiator en positional_floor gebruiken
    hun voorinstelling, positional_manual de velden; klassiek (ook bij een ontbrekende of onbekende waarde) houdt
    eigen Kp en Ki, alleen de coast-schakelaar telt."""
    value = settings.get("adaptive_control_mode")
    if value in ("positional_radiator", "positional_floor"):
        emitter = "radiator" if value == "positional_radiator" else "floor"
        preset = EMITTER_PRESETS[emitter]
        return {"mode": "positional", "emitter": emitter, "source": "preset", "kp": preset["kp"],
                "tiHours": preset["tiHours"], "coastEnabled": preset["coastEnabled"]}
    return {
        "mode": "positional" if value == "positional_manual" else "classic",
        "emitter": "manual",
        "source": "manual",
        "kp": _as_number(settings.get("adaptive_pos_kp"), POSITIONAL_DEFAULTS["kp"]),
        "tiHours": _as_number(settings.get("adaptive_pos_ti"), POSITIONAL_DEFAULTS["tiHours"]),
        "coastEnabled": settings.get("adaptive_coast_enabled") is not False,
    }


# ── Basis: stooklijn ──────────────────────────────────────────────────────────

APP_CURVE_DEFAULTS = {"atMinus15": 45, "atPlus15": 30}

CURVE_PRESETS = {
    "radiator": {"atMinus15": 50, "atPlus15": 35},
    "floor": {"atMinus15": 35, "atPlus15": 27},
}
"""Start-stooklijn per voorinstelling; ligt midden in de eigen stooklijnen van Adlar (ongeveer HH7 en HL4–HL6)."""


def curve_preset_for(control_mode: Any) -> dict | None:
    if control_mode == "positional_radiator":
        return CURVE_PRESETS["radiator"]
    if control_mode == "positional_floor":
        return CURVE_PRESETS["floor"]
    return None


FIXED_CURVES = {
    "hh1": {"atMinus15": 54, "atPlus15": 51},
    "hh2": {"atMinus15": 54, "atPlus15": 46},
    "hh3": {"atMinus15": 53, "atPlus15": 42},
    "hh4": {"atMinus15": 49, "atPlus15": 46},
    "hh5": {"atMinus15": 49, "atPlus15": 41},
    "hh6": {"atMinus15": 44, "atPlus15": 41},
    "hh7": {"atMinus15": 44, "atPlus15": 36},
    "hh8": {"atMinus15": 39, "atPlus15": 36},
    "hl1": {"atMinus15": 37, "atPlus15": 33},
    "hl2": {"atMinus15": 34, "atPlus15": 31},
    "hl3": {"atMinus15": 32, "atPlus15": 30},
    "hl4": {"atMinus15": 34, "atPlus15": 29},
    "hl5": {"atMinus15": 32, "atPlus15": 29},
    "hl6": {"atMinus15": 30, "atPlus15": 27},
    "hl7": {"atMinus15": 28, "atPlus15": 27},
    "hl8": {"atMinus15": 28, "atPlus15": 25},
}
"""De vaste stooklijnen van Adlar als app-stooklijn (°C bij −15 °C en +15 °C buiten): de middellijn van de trap van
1 °C-stappen, afgerond op hele graden. Tuya H1–H8/L1–L8 = HH1–HH8/HL1–HL8."""


def fixed_curve_for(curve_id: Any) -> dict | None:
    return FIXED_CURVES.get(curve_id) if isinstance(curve_id, str) else None


_APP_CURVE_LIMITS = {"atMinus15": {"min": 20, "max": 65}, "atPlus15": {"min": 15, "max": 50}}


def diy_curve_to_app_curve(slope_k: float, intercept_b: float) -> dict | None:
    """App-stooklijn uit de DIY-stooklijn van Aurora I/II k·(T + 15) + b (L28 = k, L29 = b). None als k niet
    negatief is of een waarde buiten de instellingen valt."""
    if not _fin(slope_k) or not _fin(intercept_b) or not slope_k < 0:
        return None
    at_minus15 = js_round(intercept_b)
    at_plus15 = js_round(intercept_b + 30 * slope_k)

    def fits(value: float, rng: dict) -> bool:
        return rng["min"] <= value <= rng["max"]

    if not fits(at_minus15, _APP_CURVE_LIMITS["atMinus15"]) or not fits(at_plus15, _APP_CURVE_LIMITS["atPlus15"]):
        return None
    return {"atMinus15": at_minus15, "atPlus15": at_plus15}


_CURVE_PLAUSIBLE_MIN_C = 15
_CURVE_PLAUSIBLE_MAX_C = 70


def plausible_curve_value(value: float | None) -> float | None:
    """Een setpoint van de stooklijn, of None als het ontbreekt of onwaarschijnlijk is."""
    if value is None or not _fin(value):
        return None
    return value if _CURVE_PLAUSIBLE_MIN_C <= value <= _CURVE_PLAUSIBLE_MAX_C else None


def app_curve_value(at_minus15: float, at_plus15: float, outdoor_temp: float) -> float:
    """App-stooklijn door twee punten; dezelfde vorm als de DIY-stooklijn k·(T + 15) + b."""
    k = (at_plus15 - at_minus15) / 30
    return k * (outdoor_temp + 15) + at_minus15


def resolve_basis(inputs: dict) -> dict | None:
    """Basis van het advies: 'app' de app-stooklijn bij de huidige buitentemperatuur; 'auto' de eigen stooklijn van
    de warmtepomp als die plausibel is, anders de app-stooklijn. Een vlakke lijn op het setpoint bij activering
    alleen zonder buitentemperatuur. None als er nog niets is."""
    if inputs["curveSource"] == "auto":
        value = plausible_curve_value(inputs.get("heatPumpCurve"))
        if value is not None:
            return {"value": value, "source": "heat_pump_curve"}
    if inputs.get("outdoorTemp") is not None:
        curve = inputs["appCurve"]
        value = plausible_curve_value(app_curve_value(curve["atMinus15"], curve["atPlus15"], inputs["outdoorTemp"]))
        if value is not None:
            return {"value": value, "source": "app_curve"}
    return {"value": inputs["flatBasis"], "source": "flat"} if inputs.get("flatBasis") is not None else None


# ── Afronden van het advies ───────────────────────────────────────────────────

RECOMMENDATION_HYSTERESIS_C = 0.75
"""Het advies verandert pas als de onafgeronde waarde minstens zo ver van het vorige advies ligt."""


def round_recommendation(raw: float, previous: float | None,
                         hysteresis: float = RECOMMENDATION_HYSTERESIS_C) -> float:
    """Advies in hele graden met hysterese; zonder vorig advies wordt gewoon afgerond."""
    if previous is None or not _fin(previous):
        return js_round(raw)
    return previous if abs(raw - previous) < hysteresis else js_round(raw)


# ── Optimalisatie via het kamerdoel ───────────────────────────────────────────

ROOM_TARGET_SHIFT_LIMIT_C = 1.5
_CURVE_SLOPE_MAX = 3


def room_target_shift(contributions: dict) -> float:
    """Verschuiving van het kamerdoel uit de gewogen bijdragen van prijs en COP."""
    shift = contributions["efficiency"] + contributions["cost"]
    return _clamp(shift, ROOM_TARGET_SHIFT_LIMIT_C) if math.isfinite(shift) else 0


ROOM_TARGET_SHIFT_RATE_C_PER_HOUR = 0.24
"""Snelste wijziging van de verschuiving: 0,02 °C per cyclus van vijf minuten."""


def limit_target_shift(shift: float, previous: float, interval_ms: float) -> float:
    if not _fin(shift):
        return 0
    if not _fin(previous) or not _fin(interval_ms) or interval_ms <= 0:
        return shift
    max_step = ROOM_TARGET_SHIFT_RATE_C_PER_HOUR * (interval_ms / 3_600_000)
    return max(previous - max_step, min(previous + max_step, shift))


def app_curve_slope(app_curve: dict) -> float:
    """Helling van de app-stooklijn binnen 0–3."""
    slope = (app_curve["atMinus15"] - app_curve["atPlus15"]) / 30
    return max(0, min(_CURVE_SLOPE_MAX, slope)) if math.isfinite(slope) else 0


def basis_feedforward(shift: float, basis: dict, app_curve: dict) -> float:
    """Voorwaartskoppeling op de basis: op een stooklijn stijgt de aanvoer (1 + helling) per °C kamerdoel."""
    slope = 0 if basis["source"] == "flat" else app_curve_slope(app_curve)
    return (1 + slope) * shift
