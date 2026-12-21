"""Port van lib/shared/utils/cop-method-display.ts: tekst voor de capability adlar_cop_method."""
from __future__ import annotations

from collections.abc import Callable

Translate = Callable[[str], "str | None"]

CONFIDENCE_INDICATOR = {"high": "🟢", "medium": "🟡", "low": "🔴"}


def _tr(translate: Translate, key: str, fallback: str) -> str:
    translated = translate(key)
    return translated if translated and translated != key else fallback


def format_cop_method_display(result: dict, translate: Translate) -> str:
    """Bijvoorbeeld 'Direct Thermisch 🟢'."""
    if result["method"] == "idle_mode":
        return _tr(translate, "cop_method.idle_mode", "Compressor off")
    method = _tr(translate, f"cop_method.{result['method']}", result["method"])
    if result.get("isOutlier"):
        return f"{method} ⚠ {_tr(translate, 'cop_method.outlier', 'Outlier')}"
    issue = (result.get("diagnosticInfo") or {}).get("primaryIssue")
    if issue:
        return f"{method} {_tr(translate, f'cop_diagnostics.{issue}', issue)} {CONFIDENCE_INDICATOR['low']}"
    confidence = result.get("confidence") if result["cop"] > 0 else "low"
    return f"{method} {CONFIDENCE_INDICATOR.get(confidence, CONFIDENCE_INDICATOR['low'])}"


def format_cop_method_disabled(translate: Translate) -> str:
    return _tr(translate, "cop_method.disabled", "Disabled")
