"""Port van lib/shared/defrost-24h-counter.ts — ontdooistatistiek over de afgelopen 24 uur (v3.7.1, R17).

Houdt de voltooide ontdooicycli van de afgelopen 24 uur bij voor adlar_defrost_count_24h en
adlar_defrost_minutes_24h. De gebeurtenissen zijn gewone data, zodat de store ze over een herstart bewaart.
"""
from __future__ import annotations

import math
from typing import TypedDict

from .js_compat import js_round
from .node_compat import now_ms

WINDOW_MS = 24 * 60 * 60 * 1000


class DefrostEvent(TypedDict):
    timestamp: int  # einde van de ontdooicyclus (ms sinds epoch)
    durationSec: float


class Defrost24hStats(TypedDict):
    count: int
    minutes: float  # totaal, afgerond op 0,1


def _finite(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class Defrost24hCounter:
    def __init__(self) -> None:
        self._events: list[DefrostEvent] = []

    @staticmethod
    def restore(raw: object, now: int | None = None) -> Defrost24hCounter:
        """Herstel uit een opgeslagen waarde; ongeldige items vallen weg."""
        counter = Defrost24hCounter()
        if isinstance(raw, list):
            counter._events = [
                e for e in raw
                if isinstance(e, dict) and _finite(e.get("timestamp")) and _finite(e.get("durationSec"))
                and e["durationSec"] >= 0
            ]
        counter.trim(now)
        return counter

    def record(self, duration_sec: float, now: int | None = None) -> None:
        now = now_ms() if now is None else now
        if not _finite(duration_sec) or duration_sec < 0:
            return
        self._events.append({"timestamp": now, "durationSec": duration_sec})
        self.trim(now)

    def trim(self, now: int | None = None) -> None:
        cutoff = (now_ms() if now is None else now) - WINDOW_MS
        self._events = [e for e in self._events if e["timestamp"] >= cutoff]

    def get_stats(self, now: int | None = None) -> Defrost24hStats:
        self.trim(now)
        total_minutes = sum(e["durationSec"] / 60 for e in self._events)
        return {"count": len(self._events), "minutes": js_round(total_minutes * 10) / 10}

    def get_events(self) -> list[DefrostEvent]:
        return [dict(e) for e in self._events]  # type: ignore[misc]
