"""Port van lib/shared/cop-diagnostics.ts: afgewezen berekeningen bewaren voor diagnose."""
from __future__ import annotations

import math

from . import node_compat
from .js_compat import js_round


def describe_cop(result: dict, inputs: dict | None = None) -> dict:
    inputs = inputs or {}
    cop = result["cop"]
    finite = isinstance(cop, (int, float)) and math.isfinite(cop)
    idle = result["method"] == "idle_mode" and cop == 0 and not result.get("isOutlier")
    quality = "insufficient_data"
    if idle:
        quality = "idle"
    elif result.get("isOutlier"):
        quality = "outlier"
    elif finite and cop > 0:
        quality = "valid"
    raw = js_round(cop * 100) / 100 if finite and quality != "insufficient_data" else None
    outlet, inlet = inputs.get("outletTemperature"), inputs.get("inletTemperature")
    return {
        "timestamp": node_compat.now_ms(),
        "quality": quality,
        "acceptedCOP": raw if quality == "valid" or idle else None,
        "rawCOP": raw,
        "reason": result.get("outlierReason"),
        "method": result["method"],
        "electricalPowerW": inputs.get("electricalPower"),
        "flowLpm": inputs.get("waterFlowRate"),
        "deltaTC": outlet - inlet if outlet is not None and inlet is not None else None,
    }
