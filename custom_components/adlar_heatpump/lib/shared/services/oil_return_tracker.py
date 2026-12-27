"""Bepaalt uit de metingen wanneer een olieretour begint en stopt. Port van lib/shared/oil-return-tracker.ts (3.19.0).

- De stand wisselt pas na twee gelijke metingen op rij: de warmtepomp beantwoordt soms een ander verzoek, en één fout
  antwoord mag geen automatisering starten. Geef alleen nieuwe metingen door, geen waarden uit de cache.
- De eerste stand na een start of een gat in de metingen zet alleen de sensor: het is onbekend wanneer die begon, dus
  er start geen automatisering.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .. import node_compat

OIL_RETURN_STATE = "adlar_state_oil_return"
OIL_RETURN_STARTED = "oil_return_started"
OIL_RETURN_STOPPED = "oil_return_stopped"


class OilReturnTracker:
    def __init__(self, show: Callable[[bool], None], trigger: Callable[[str], None]) -> None:
        """`show` zet de sensor, `trigger` start de triggerkaart met dat id."""
        self._show = show
        self._trigger = trigger
        self._active: bool | None = None  # None: (nog) niet bekend
        self._previous: bool | None = None
        self._seen_at: int | None = None

    def observe(self, measured: bool, max_gap_ms: float, now: int | None = None) -> None:
        now = node_compat.now_ms() if now is None else now
        if self._seen_at is None or not 0 <= now - self._seen_at <= max_gap_ms:
            self._active = None
            self._previous = None
        confirmed = measured is self._previous
        self._previous = measured
        self._seen_at = now
        if not confirmed or measured is self._active:
            return
        is_first = self._active is None
        self._active = measured
        self._show(measured)
        if not is_first:
            self._trigger(OIL_RETURN_STARTED if measured else OIL_RETURN_STOPPED)


async def add_oil_return_capability(device: Any) -> None:
    if not device.has_capability(OIL_RETURN_STATE):
        await device.add_capability(OIL_RETURN_STATE)
