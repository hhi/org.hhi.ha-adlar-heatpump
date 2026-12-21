"""Port van lib/shared/services/rolling-cop-calculator.ts: voortschrijdende COP (uur, dag, week, maand) en trend.

Datapunten en uitkomsten zijn dicts met de camelCase-sleutels van de hoofdrepo. Zoals in de hoofdrepo bewaart
de calculator hooguit 72 punten en twee keer het tijdvenster (48 uur): week- en maandwaarden rekenen dus over
wat er nog is.
"""
from __future__ import annotations

import math
import os
from collections.abc import Callable
from typing import Any

from .. import node_compat
from ..js_compat import js_or, js_round, js_to_fixed, js_to_fixed_str

DEFAULT_CONFIG: dict[str, Any] = {
    "timeWindow": 24 * 60,
    "minDataPoints": 12,
    "outlierThreshold": 2.5,
    "weightingMethod": "runtime_weighted",
    "trendSensitivity": 0.15,
    "confidenceThresholds": {"high": 0.6, "medium": 0.8},
}


def _now() -> int:
    return node_compat.now_ms()


def _is_idle(point: dict) -> bool:
    return point.get("isIdlePeriod") is True or (point.get("cop") == 0 and point.get("method") == "idle_period")


class RollingCOPCalculator:
    def __init__(self, config: dict | None = None) -> None:
        config = dict(config or {})
        self._logger: Callable[..., None] = config.pop("logger", None) or (lambda *args: None)
        self._device = config.pop("device", None)
        self.config: dict[str, Any] = {**DEFAULT_CONFIG, **config}
        self.data_points: list[dict] = []
        self.max_data_points = math.ceil((self.config["timeWindow"] * 1.5) / 30)
        self._last_trend: str | None = None
        self._last_daily_cop = 0.0
        self._last_monthly_cop = 0.0

    def _category_log(self, category: str, message: str, *args: Any) -> None:
        if os.environ.get("DEBUG") == "1" and not os.environ.get("DEBUG_LEVEL"):
            level = "core"
        else:
            level = os.environ.get("DEBUG_LEVEL") or "none"
        if level == "all" or (level == "cop" and category in ("cop", "scop")) or level == category:
            self._logger(message, *args)

    def add_data_point(self, data_point: dict) -> None:
        if not data_point.get("timestamp"):
            data_point["timestamp"] = _now()
        self.data_points.append(data_point)
        self.data_points.sort(key=lambda p: -p["timestamp"])
        if len(self.data_points) > self.max_data_points:
            self.data_points = self.data_points[:self.max_data_points]
        self._clean_old_data_points()

    def calculate_rolling_cop(self, time_window: float | None = None) -> dict | None:
        window = js_or(time_window, self.config["timeWindow"])
        cutoff = _now() - (window * 60 * 1000)
        window_data = [p for p in self.data_points if p["timestamp"] >= cutoff]
        if len(window_data) < self.config["minDataPoints"]:
            return None
        valid_data, excluded = self._remove_outliers(window_data)
        if len(valid_data) < self.config["minDataPoints"]:
            return None
        simple = self._simple_average(valid_data)
        weighted = self._weighted_average(valid_data)
        runtime = self._runtime_weighted_average(valid_data)
        thermal = self._thermal_weighted_average(valid_data)
        method = self.config["weightingMethod"]
        if method == "time_weighted":
            primary = weighted
        elif method == "runtime_weighted":
            primary = js_or(runtime, weighted)
        elif method == "thermal_weighted":
            primary = js_or(thermal, weighted)
        else:
            primary = simple
        trend, strength = self._calculate_trend(valid_data)
        result = {
            "averageCOP": js_to_fixed(primary, 2),
            "dataPoints": len(valid_data),
            "timeSpan": js_round(window),
            "confidenceLevel": self._confidence_level(valid_data),
            "trend": trend,
            "trendStrength": js_to_fixed(strength, 3),
            "lastUpdated": _now(),
            "calculationDetails": {
                "weightedAverage": js_to_fixed(weighted, 2),
                "simpleAverage": js_to_fixed(simple, 2),
                "runtimeWeighted": js_to_fixed(js_or(runtime, 0), 2),
                "thermalWeighted": js_to_fixed(js_or(thermal, 0), 2),
                "excludedOutliers": excluded,
            },
        }
        if window == 24 * 60:
            try:
                self._check_and_trigger_trend_change(result)
            except Exception as err:  # noqa: BLE001
                self._logger("Error checking trend change:", err)
        return result

    def get_daily_cop(self) -> dict | None:
        return self.calculate_rolling_cop(24 * 60)

    def get_daily_cop_with_idle_awareness(self) -> dict | None:
        result = self.calculate_rolling_cop(24 * 60)
        if not result:
            return None
        window_data = self.get_data_points_in_window(24 * 60)
        idle_points = len([p for p in window_data if _is_idle(p)])
        idle_ratio = idle_points / len(window_data) if window_data else 0
        newest = max(p["timestamp"] for p in window_data) if window_data else 0
        data_age = (_now() - newest) / (1000 * 60 * 60)
        if idle_ratio > 0.7 or data_age > 4 or len(window_data) < 6:
            return None
        if idle_ratio > 0.3:
            factor = 1 - (idle_ratio * 0.5)
            result["averageCOP"] = js_to_fixed(result["averageCOP"] * factor, 2)
            result["confidenceLevel"] = "medium"
            details = result["calculationDetails"]
            details["weightedAverage"] = js_to_fixed(details["weightedAverage"] * factor, 2)
            details["excludedOutliers"] += idle_points
        return result

    def get_hourly_cop(self) -> dict | None:
        return self.calculate_rolling_cop(60)

    def get_weekly_cop(self) -> dict | None:
        return self.calculate_rolling_cop(7 * 24 * 60)

    def get_monthly_cop(self) -> dict | None:
        return self.calculate_rolling_cop(30 * 24 * 60)

    def get_trend_analysis(self, hours: float = 24) -> dict | None:
        result = self.calculate_rolling_cop(hours * 60)
        if not result:
            return None
        strength = result["trendStrength"]
        if result["trend"] == "improving":
            key = "strong_improvement" if strength > 0.3 else "moderate_improvement" if strength > 0.15 \
                else "slight_improvement"
        elif result["trend"] == "degrading":
            key = "significant_decline" if strength > 0.3 else "moderate_decline" if strength > 0.15 \
                else "slight_decline"
        else:
            key = "stable"
        return {"trend": result["trend"], "strength": strength, "trendKey": key}

    def get_data_points_in_window(self, time_window: float) -> list[dict]:
        cutoff = _now() - (time_window * 60 * 1000)
        return [p for p in self.data_points if p["timestamp"] >= cutoff]

    def export_data(self) -> dict:
        """Voor de store: alleen de meetpunten. De config (met device en logger) komt altijd uit de constructor."""
        return {"dataPoints": [dict(p) for p in self.data_points]}

    def import_data(self, data: dict) -> None:
        """Een opgeslagen ``config`` (oudere versies) wordt genegeerd."""
        self.data_points = list(data.get("dataPoints") or [])
        self._clean_old_data_points()

    def get_diagnostic_info(self) -> dict:
        now = _now()
        window_data = self.get_data_points_in_window(self.config["timeWindow"])
        total_interval = 0
        if len(window_data) > 1:
            ordered = sorted(window_data, key=lambda p: p["timestamp"])
            for i in range(1, len(ordered)):
                total_interval = total_interval + ordered[i]["timestamp"] - ordered[i - 1]["timestamp"]
        average_interval = total_interval / (len(window_data) - 1) / (1000 * 60) if len(window_data) > 1 else 0
        distribution: dict[str, int] = {"high": 0, "medium": 0, "low": 0}
        for point in window_data:
            distribution[point["confidence"]] = distribution.get(point["confidence"], 0) + 1
        idle_points = len([p for p in window_data if _is_idle(p)])
        idle_ratio = idle_points / len(window_data) if window_data else 0
        newest = max(p["timestamp"] for p in window_data) if window_data else 0
        freshness = (now - newest) / (1000 * 60 * 60) if newest > 0 else 999
        return {
            "totalDataPoints": len(self.data_points),
            "dataPointsInWindow": len(window_data),
            "oldestDataPoint": min(p["timestamp"] for p in window_data) if window_data else 0,
            "newestDataPoint": newest,
            "averageInterval": js_to_fixed(average_interval, 1),
            "confidenceDistribution": distribution,
            "idleRatio": js_to_fixed(idle_ratio, 3),
            "dataFreshness": js_to_fixed(freshness, 1),
        }

    def _clean_old_data_points(self) -> None:
        cutoff = _now() - (self.config["timeWindow"] * 2 * 60 * 1000)
        self.data_points = [p for p in self.data_points if p["timestamp"] >= cutoff]

    def _remove_outliers(self, data: list[dict]) -> tuple[list[dict], int]:
        if len(data) < 3:
            return data, 0
        values = [p["cop"] for p in data]
        mean = sum(values) / len(values)
        std_dev = math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))
        threshold = self.config["outlierThreshold"] * std_dev
        valid = [p for p in data if abs(p["cop"] - mean) <= threshold]
        return valid, len(data) - len(valid)

    @staticmethod
    def _simple_average(data: list[dict]) -> float:
        return sum(p["cop"] for p in data) / len(data)

    @staticmethod
    def _weighted_average(data: list[dict]) -> float:
        now = _now()
        weighted_sum = total_weight = 0.0
        for point in data:
            weight = math.exp(-((now - point["timestamp"]) / (1000 * 60 * 60)) / 12)
            weighted_sum += point["cop"] * weight
            total_weight += weight
        return weighted_sum / total_weight if total_weight else math.nan

    @staticmethod
    def _runtime_weighted_average(data: list[dict]) -> float | None:
        with_runtime = [p for p in data if p.get("compressorRuntime") is not None]
        if not with_runtime:
            return None
        weighted_sum = total_weight = 0.0
        for point in with_runtime:
            weight = js_or(point.get("compressorRuntime"), 1)
            weighted_sum += point["cop"] * weight
            total_weight += weight
        return weighted_sum / total_weight

    @staticmethod
    def _thermal_weighted_average(data: list[dict]) -> float | None:
        with_thermal = [p for p in data if p.get("thermalOutput") is not None and p["thermalOutput"] > 0]
        if not with_thermal:
            return None
        weighted_sum = total_weight = 0.0
        for point in with_thermal:
            weight = js_or(point.get("thermalOutput"), 1)
            weighted_sum += point["cop"] * weight
            total_weight += weight
        return weighted_sum / total_weight

    def _calculate_trend(self, data: list[dict]) -> tuple[str, float]:
        if len(data) < 6:
            return "stable", 0
        ordered = sorted(data, key=lambda p: p["timestamp"])
        third = len(ordered) // 3
        first_avg = sum(p["cop"] for p in ordered[:third]) / third
        last_avg = sum(p["cop"] for p in ordered[-third:]) / third
        change = (last_avg - first_avg) / first_avg if first_avg else (math.inf if last_avg > 0 else math.nan)
        sensitivity = self.config["trendSensitivity"]
        trend = "improving" if change > sensitivity else "degrading" if change < -sensitivity else "stable"
        return trend, abs(change)

    def _confidence_level(self, data: list[dict]) -> str:
        high = len([p for p in data if p["confidence"] == "high"])
        medium_plus = len([p for p in data if p["confidence"] in ("high", "medium")])
        thresholds = self.config["confidenceThresholds"]
        if high / len(data) >= thresholds["high"]:
            return "high"
        if medium_plus / len(data) >= thresholds["medium"]:
            return "medium"
        return "low"

    def _trigger(self, card_id: str, tokens: dict, state: dict | None = None) -> None:
        """triggerFlowCard(...).catch(...): op de achtergrond, een fout wordt gelogd."""
        async def run() -> None:
            await self._device.trigger_flow_card(card_id, tokens, state)

        # Zoals in JavaScript loopt de aanroep meteen tot de eerste wachtstap.
        node_compat.spawn(run(), lambda err: self._logger(f"Failed to trigger {card_id}:", err), eager=True)

    def _check_and_trigger_trend_change(self, result: dict) -> None:
        if not self._device:
            return
        current = result["trend"]
        if self._last_trend is not None and current != self._last_trend:
            strength = result["trendStrength"]
            if current == "improving":
                description = ("Strong improvement in efficiency" if strength > 0.3
                               else "Moderate improvement in efficiency" if strength > 0.15
                               else "Slight improvement in efficiency")
            elif current == "degrading":
                description = ("Significant decline in efficiency" if strength > 0.3
                               else "Moderate decline in efficiency" if strength > 0.15
                               else "Slight decline in efficiency")
            else:
                description = "Efficiency stable"
            daily = js_or(self._device.get_capability_value("adlar_cop_daily"), 0)
            self._trigger("cop_trend_detected", {
                "trend_direction": current,
                "trend_strength": js_round(strength * 100) / 100,
                "trend_description": description,
                "current_daily_cop": js_round(daily * 100) / 100,
            }, {"trend": current})
            self._category_log("cop", f"COP Trend Changed: {self._last_trend} → {current} "
                                      f"(strength: {js_to_fixed_str(strength * 100, 1)}%)")
        self._last_trend = current

    def check_and_trigger_cop_changes(self, daily_cop: float | None = None,
                                      monthly_cop: float | None = None) -> None:
        """Beoordeel een wijziging van de dag- of maand-COP op twee decimalen."""
        if daily_cop is not None and daily_cop > 0:
            self._trigger_cop_change("daily", self._last_daily_cop, daily_cop)
            self._last_daily_cop = daily_cop
        if monthly_cop is not None and monthly_cop > 0:
            self._trigger_cop_change("monthly", self._last_monthly_cop, monthly_cop)
            self._last_monthly_cop = monthly_cop

    def _trigger_cop_change(self, period: str, previous: float, current: float) -> None:
        change = js_round((current - previous) * 100) / 100
        if not self._device or previous <= 0 or abs(change) < 0.2:
            return
        self._trigger(f"{period}_cop_efficiency_changed", {
            f"current_{period}_cop": current,
            f"previous_{period}_cop": previous,
            "change": change,
        }, {"condition": "above" if change > 0 else "below", "cop_value": current})

    def destroy(self) -> None:
        size = len(self.data_points)
        self.data_points = []
        self._category_log("cop", f"RollingCOPCalculator: Destroyed - cleared {size} data points "
                                  f"(~{js_to_fixed_str((size * 200) / (1024 * 1024), 1)} MB)")
