"""Port van lib/shared/adaptive/pi-controller-settings.ts: de instellingen van de klassieke regelaar.

Een ontbrekende waarde, of een buiten het bereik dat de regelaar accepteert, valt terug op de standaard.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..js_compat import js_is_finite_number

DEFAULT_PI_KP = 5.0
DEFAULT_PI_KI = 1.5
DEFAULT_PI_DEADBAND = 0.3


def _in_range_or(value: Any, low: float, high: float, fallback: float) -> float:
    return value if js_is_finite_number(value) and low <= value <= high else fallback


def resolve_pi_kp(value: Any) -> float:
    return _in_range_or(value, 0.1, 10, DEFAULT_PI_KP)


def resolve_pi_ki(value: Any) -> float:
    return _in_range_or(value, 0.1, 10, DEFAULT_PI_KI)


def resolve_pi_deadband(value: Any) -> float:
    """Telt alleen zolang het gebouwmodel uit staat; anders leidt de regelaar de dode zone af uit UA."""
    return _in_range_or(value, 0.1, 2, DEFAULT_PI_DEADBAND)


def resolve_pi_controller_settings(get_setting: Callable[[str], Any]) -> dict[str, float]:
    return {
        "Kp": resolve_pi_kp(get_setting("adaptive_pi_kp")),
        "Ki": resolve_pi_ki(get_setting("adaptive_pi_ki")),
        "deadband": resolve_pi_deadband(get_setting("adaptive_pi_deadband")),
    }
