"""Port van lib/shared/adaptive/model-history.ts: gemiddeld gebouwmodel (C, UA, P_int) per klokuur over de afgelopen dag.

De geleerde waarden volgen een dagpatroon. De voorverwarmschatting gebruikt het daggemiddelde, zodat de uitkomst
niet afhangt van het uur waarop ze gevraagd wordt. C, UA en P_int worden samen gemiddeld.
"""
from __future__ import annotations

import math
from typing import Any

from ..js_compat import js_is_finite_number as _fin

_MS_PER_HOUR = 3600 * 1000


def _is_valid_model(m: Any) -> bool:
    if not m or not isinstance(m, dict):
        return False
    c, ua, p_int = m.get("C"), m.get("UA"), m.get("pInt")
    return _fin(c) and c > 0 and _fin(ua) and ua > 0 and _fin(p_int)


class ModelHistory:
    MAX_HOURS = 24
    """Eén dag aan uren."""
    MIN_SAMPLES_PER_HOUR = 6
    """Een uur telt met minstens de helft van zijn twaalf monsters van 5 minuten."""
    MIN_HOURS = 18
    """Met minder uren leunt het gemiddelde op één deel van de dag; de aanroeper houdt het momentane model."""

    def __init__(self) -> None:
        self._hours: list[dict] = []
        self._current: dict | None = None

    def add_sample(self, timestamp_ms: float, model: dict) -> bool:
        """Voeg het model na één geaccepteerd monster toe. True als er een uur is afgesloten (dan opslaan)."""
        if not _fin(timestamp_ms) or not _is_valid_model(model):
            return False
        hour = math.floor(timestamp_ms / _MS_PER_HOUR)
        completed = False
        if self._current and self._current["hour"] != hour:
            completed = self._close_current_hour()
        if not self._current:
            self._current = {"hour": hour, "C": 0, "UA": 0, "pInt": 0, "count": 0}
        self._current["C"] += model["C"]
        self._current["UA"] += model["UA"]
        self._current["pInt"] += model["pInt"]
        self._current["count"] += 1
        self._prune(hour)
        return completed

    def get_mean(self, now_ms: float) -> dict | None:
        """Gemiddeld model over de afgesloten uren van de afgelopen dag, of None met minder dan MIN_HOURS uren."""
        now_hour = math.floor(now_ms / _MS_PER_HOUR)
        recent = [h for h in self._hours if now_hour - ModelHistory.MAX_HOURS <= h["hour"] <= now_hour]
        if len(recent) < ModelHistory.MIN_HOURS:
            return None

        def mean(key: str) -> float:
            total = 0
            for h in recent:
                total += h[key]
            return total / len(recent)

        return {"C": mean("C"), "UA": mean("UA"), "pInt": mean("pInt")}

    def get_hour_count(self) -> int:
        return len(self._hours)

    def clear(self) -> None:
        """Alles vergeten: na een reset van het model beschrijven de oude uren een ander model."""
        self._hours = []
        self._current = None

    def get_state(self) -> dict:
        return {"hours": [dict(h) for h in self._hours], "current": dict(self._current) if self._current else None}

    def restore_state(self, raw: Any) -> bool:
        if not raw or not isinstance(raw, dict):
            return False
        hours = raw.get("hours")
        self._hours = [
            {"hour": h["hour"], "C": h["C"], "UA": h["UA"], "pInt": h["pInt"]}
            for h in hours if _is_valid_model(h) and _fin(h.get("hour"))
        ] if isinstance(hours, list) else []
        self._hours.sort(key=lambda h: h["hour"])
        c = raw.get("current")
        # Het lopende uur bevat sommen; geldig als hun gemiddelde een geldig model is
        valid = (isinstance(c, dict) and _fin(c.get("hour")) and _fin(c.get("count")) and c["count"] > 0
                 and all(_fin(c.get(k)) for k in ("C", "UA", "pInt"))
                 and _is_valid_model({"C": c["C"] / c["count"], "UA": c["UA"] / c["count"],
                                      "pInt": c["pInt"] / c["count"]}))
        self._current = ({"hour": c["hour"], "C": c["C"], "UA": c["UA"], "pInt": c["pInt"], "count": c["count"]}
                         if valid else None)
        return len(self._hours) > 0 or self._current is not None

    def _close_current_hour(self) -> bool:
        c = self._current
        self._current = None
        if not c or c["count"] < ModelHistory.MIN_SAMPLES_PER_HOUR:
            return False
        self._hours.append({"hour": c["hour"], "C": c["C"] / c["count"], "UA": c["UA"] / c["count"],
                            "pInt": c["pInt"] / c["count"]})
        return True

    def _prune(self, now_hour: int) -> None:
        oldest = now_hour - ModelHistory.MAX_HOURS
        if self._hours and self._hours[0]["hour"] < oldest:
            self._hours = [h for h in self._hours if h["hour"] >= oldest]
