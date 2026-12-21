"""Port van lib/shared/adaptive/heating-power-history.ts: gemiddeld thermisch vermogen per klokuur over een week.

Het hoogste uurgemiddelde is wat de warmtepomp met haar regeling werkelijk leverde; de voorverwarmschatting
gebruikt het als beschikbaar verwarmingsvermogen. Uren met de compressor uit tellen als 0 kW.
"""
from __future__ import annotations

import math
from typing import Any

from ..js_compat import js_is_finite_number as _fin

_MS_PER_HOUR = 3600 * 1000


class HeatingPowerHistory:
    MAX_HOURS = 168
    MIN_SAMPLES_PER_HOUR = 6
    MIN_HOURS = 24
    MAX_PLAUSIBLE_COP = 8
    MAX_PLAUSIBLE_POWER_KW = 20

    def __init__(self) -> None:
        self._hours: list[dict] = []
        self._current: dict | None = None

    @staticmethod
    def thermal_power_kw(electric_power_w: float, cop: float | None) -> float:
        """Thermisch vermogen van één geaccepteerd monster, begrensd. COP None: compressor uit."""
        if (cop is None or not _fin(cop) or cop <= 0 or not _fin(electric_power_w) or electric_power_w <= 0):
            return 0
        kw = (electric_power_w / 1000) * min(cop, HeatingPowerHistory.MAX_PLAUSIBLE_COP)
        return min(kw, HeatingPowerHistory.MAX_PLAUSIBLE_POWER_KW)

    def add_sample(self, timestamp_ms: float, thermal_power_kw: float) -> bool:
        if not _fin(timestamp_ms) or not _fin(thermal_power_kw):
            return False
        hour = math.floor(timestamp_ms / _MS_PER_HOUR)
        kw = max(0, thermal_power_kw)
        completed = False
        if self._current and self._current["hour"] != hour:
            completed = self._close_current_hour()
        if not self._current:
            self._current = {"hour": hour, "sumKw": 0, "count": 0}
        self._current["sumKw"] += kw
        self._current["count"] += 1
        self._prune(hour)
        return completed

    def get_max_hourly_mean_kw(self, now_ms: float) -> float | None:
        now_hour = math.floor(now_ms / _MS_PER_HOUR)
        recent = [h for h in self._hours if now_hour - HeatingPowerHistory.MAX_HOURS < h["hour"] <= now_hour]
        if len(recent) < HeatingPowerHistory.MIN_HOURS:
            return None
        highest = max(h["meanKw"] for h in recent)
        return highest if highest > 0 else None

    def get_hour_count(self) -> int:
        return len(self._hours)

    def get_state(self) -> dict:
        return {"hours": [dict(h) for h in self._hours], "current": dict(self._current) if self._current else None}

    def restore_state(self, raw: Any) -> bool:
        if not raw or not isinstance(raw, dict):
            return False
        hours = raw.get("hours")

        def valid(h: Any) -> bool:
            return isinstance(h, dict) and _fin(h.get("hour")) and _fin(h.get("meanKw")) and h["meanKw"] >= 0

        self._hours = [{"hour": h["hour"], "meanKw": min(h["meanKw"], HeatingPowerHistory.MAX_PLAUSIBLE_POWER_KW)}
                       for h in hours if valid(h)] if isinstance(hours, list) else []
        self._hours.sort(key=lambda h: h["hour"])
        c = raw.get("current")
        self._current = ({"hour": c["hour"], "sumKw": c["sumKw"], "count": c["count"]}
                         if isinstance(c, dict) and _fin(c.get("hour")) and _fin(c.get("sumKw"))
                         and _fin(c.get("count")) and c["count"] > 0 else None)
        return len(self._hours) > 0 or self._current is not None

    def _close_current_hour(self) -> bool:
        c = self._current
        self._current = None
        if not c or c["count"] < HeatingPowerHistory.MIN_SAMPLES_PER_HOUR:
            return False
        self._hours.append({"hour": c["hour"], "meanKw": c["sumKw"] / c["count"]})
        return True

    def _prune(self, now_hour: int) -> None:
        oldest = now_hour - HeatingPowerHistory.MAX_HOURS
        if self._hours and self._hours[0]["hour"] <= oldest:
            self._hours = [h for h in self._hours if h["hour"] > oldest]
