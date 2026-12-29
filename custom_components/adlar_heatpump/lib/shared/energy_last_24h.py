"""Port van lib/shared/energy-last-24h.ts: verbruikte stroom in de afgelopen 24 uur, uit de standen van een doorlopende meter.

De teller van vandaag begint elke nacht op nul; een bedrag "per dag" dat daarop rust, groeit in de loop van de dag. De
afgelopen 24 uur beslaan altijd een hele dag.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .js_compat import js_is_finite_number

_MS_PER_HOUR = 3600 * 1000


class EnergyLast24h:
    WINDOW_HOURS = 24
    MIN_HOURS = 6
    """Met minder uren zegt het bekende deel van de dag te weinig over de hele dag."""

    def __init__(self) -> None:
        self._readings: list[dict] = []

    def add(self, at: float, kwh: float) -> bool:
        """Voeg een meterstand toe; er blijft er één per uur bewaard. True als hij bewaard is (dan opslaan)."""
        if not js_is_finite_number(at) or not js_is_finite_number(kwh):
            return False
        last = self._readings[-1] if self._readings else None
        # Een lagere stand (meter teruggezet) of een klok die terugging: de oude standen passen niet meer
        if last and (kwh < last["kwh"] or at < last["at"]):
            self._readings = []
        elif last and at - last["at"] < _MS_PER_HOUR:
            return False
        self._readings.append({"at": at, "kwh": kwh})
        # Eén stand van vóór het venster blijft, zodat de meter aan het begin ervan bekend is
        window_start = at - self.WINDOW_HOURS * _MS_PER_HOUR
        while len(self._readings) > 1 and self._readings[1]["at"] <= window_start:
            self._readings.pop(0)
        return True

    def get_kwh(self, now: float, kwh_now: float) -> float | None:
        """Verbruik in de 24 uur tot nu; bij 6 tot 24 uur aan standen omgerekend naar een hele dag, daaronder None."""
        earlier = [r for r in self._readings if r["at"] < now]
        if not earlier or any(r["kwh"] > kwh_now for r in earlier):
            return None
        window_start = now - self.WINDOW_HOURS * _MS_PER_HOUR
        first = earlier[0]
        if first["at"] > window_start:
            hours = (now - first["at"]) / _MS_PER_HOUR
            if hours < self.MIN_HOURS:
                return None
            return ((kwh_now - first["kwh"]) * self.WINDOW_HOURS) / hours
        before, after = first, {"at": now, "kwh": kwh_now}
        for reading in earlier:
            if reading["at"] <= window_start:
                before = reading
            else:
                after = reading
                break
        at_start = before["kwh"] + (after["kwh"] - before["kwh"]) * (
            (window_start - before["at"]) / (after["at"] - before["at"]))
        return kwh_now - at_start

    def get_state(self) -> list[dict]:
        return [dict(r) for r in self._readings]

    def restore_state(self, raw: Any) -> None:
        self._readings = []
        if not isinstance(raw, (list, tuple)):
            return
        self._readings = sorted(
            ({"at": r["at"], "kwh": r["kwh"]} for r in raw
             if isinstance(r, Mapping) and js_is_finite_number(r.get("at")) and js_is_finite_number(r.get("kwh"))),
            key=lambda r: r["at"])
