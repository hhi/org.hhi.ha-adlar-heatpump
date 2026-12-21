"""Port van lib/shared/utils/indoor-target.ts: bereik van de gewenste binnentemperatuur (`target_temperature.indoor`).

Een waarde van buiten het bereik (bijv. een thermostaat in vorstbeveiliging, 7 °C) wordt begrensd in plaats van
geweigerd, zodat het doel nooit stil op de vorige waarde blijft staan.
"""
from __future__ import annotations

import math

INDOOR_TARGET_MIN_C = 15
INDOOR_TARGET_MAX_C = 25


def clamp_indoor_target(requested: float) -> dict:
    """Begrens tot 15–25 °C; ``clamped`` is True als de waarde erbuiten lag. Fout bij een niet-eindig getal."""
    if not math.isfinite(requested):
        raise ValueError(f"Invalid desired indoor temperature: {requested}")
    value = min(INDOOR_TARGET_MAX_C, max(INDOOR_TARGET_MIN_C, requested))
    return {"value": value, "clamped": value != requested}
