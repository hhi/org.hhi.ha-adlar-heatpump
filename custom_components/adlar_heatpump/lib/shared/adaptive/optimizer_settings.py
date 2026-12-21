"""Port van lib/shared/adaptive/optimizer-settings.ts: de instellingen van de COP- en prijsoptimalisatie.

Elke functie zet een opgeslagen instelling om naar de waarde waarmee de optimalisatie werkt; een ontbrekende of
onbruikbare waarde valt terug op de standaard van de instelling.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from ..js_compat import js_is_finite_number

CopStrategy = Literal["conservative", "balanced", "aggressive"]

DEFAULT_COP_MIN_ACCEPTABLE = 2.5
DEFAULT_COP_TARGET = 3.5
DEFAULT_COP_STRATEGY: CopStrategy = "balanced"
DEFAULT_MAX_PREHEAT_OFFSET = 1.5

_COP_STRATEGIES = ("conservative", "balanced", "aggressive")


def _number_or(value: Any, fallback: float) -> float:
    return value if js_is_finite_number(value) else fallback


def resolve_cop_min_acceptable(value: Any) -> float:
    return _number_or(value, DEFAULT_COP_MIN_ACCEPTABLE)


def resolve_cop_target(value: Any) -> float:
    return _number_or(value, DEFAULT_COP_TARGET)


def resolve_cop_strategy(value: Any) -> CopStrategy:
    return value if value in _COP_STRATEGIES and isinstance(value, str) else DEFAULT_COP_STRATEGY


def resolve_max_pre_heat_offset(value: Any) -> float:
    """Instelling price_max_preheat_offset: hoogste voorverwarming in °C; nooit negatief."""
    return max(0, _number_or(value, DEFAULT_MAX_PREHEAT_OFFSET))


def resolve_cop_optimizer_settings(get_setting: Callable[[str], Any]) -> dict[str, Any]:
    return {
        "minAcceptableCOP": resolve_cop_min_acceptable(get_setting("cop_min_acceptable")),
        "targetCOP": resolve_cop_target(get_setting("cop_target")),
        "strategy": resolve_cop_strategy(get_setting("cop_strategy")),
    }
