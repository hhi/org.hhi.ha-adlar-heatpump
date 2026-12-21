"""Port van lib/shared/measured-power.ts: alleen echte, niet-negatieve metingen; geen geschatte stand-by."""
from __future__ import annotations

import math


def _finite(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def select_measured_power(external_value: object, external_received_at: float, external_ttl_ms: float,
                          internal: dict | None, internal_ttl_ms: float, now: float) -> dict | None:
    if (_finite(external_value) and external_value >= 0 and external_received_at > 0
            and external_received_at <= now <= external_received_at + external_ttl_ms):
        return {"value": external_value, "source": "external", "confidence": "high", "timestamp": now,
                "validUntil": external_received_at + external_ttl_ms}
    if (internal and _finite(internal.get("value")) and internal["value"] >= 0
            and _finite(internal.get("timestamp")) and internal["timestamp"] > 0
            and internal["timestamp"] <= now <= internal["timestamp"] + internal_ttl_ms):
        return {"value": internal["value"], "source": "internal", "confidence": "medium", "timestamp": now,
                "validUntil": internal["timestamp"] + internal_ttl_ms}
    return None
