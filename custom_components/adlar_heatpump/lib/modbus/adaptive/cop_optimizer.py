"""Port van lib/modbus/adaptive/cop-optimizer.ts: leert per buitentemperatuur (emmers van 2 °C) bij welke
aanvoertemperatuur de COP het hoogst was en adviseert de aanvoer daarheen te bewegen.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from ...shared import node_compat
from ...shared.js_compat import js_json_stringify, js_round, js_str, js_to_fixed_str


def _bucket(value: float) -> int:
    return js_round(value / 2) * 2


def _sign(x: float) -> float:
    return 1.0 if x > 0 else (-1.0 if x < 0 else 0.0)


class COPOptimizer:
    def __init__(self, config: dict[str, Any]) -> None:
        self._config = dict(config)
        self._history: list[dict] = []
        self._logger: Callable[..., None] = config.get("logger") or (lambda *args: None)
        self._optimal_settings: dict[int, int] = {}  # buitentemperatuur → beste aanvoertemperatuur

    def add_measurement(self, data_point: dict) -> None:
        self._history.append(data_point)
        if len(self._history) > self._config["historySize"]:
            self._history.pop(0)
        self._update_optimal_settings()
        if len(self._history) % 100 == 0:
            self._logger(f"COPOptimizer: Collected {len(self._history)} data points")
        on_update: Callable[[str], Awaitable[None]] | None = self._config.get("onDiagnosticsUpdate")
        if len(self._history) % 10 == 0 and on_update:
            node_compat.spawn(self._update_diagnostics_capability(), lambda error: self._logger(
                f"COPOptimizer: Failed to update diagnostics capability: {error}"))

    async def _update_diagnostics_capability(self) -> None:
        on_update = self._config.get("onDiagnosticsUpdate")
        if not on_update:
            return
        d = self.get_diagnostics()
        payload = js_json_stringify({
            "samples": d["samplesCollected"], "capacity": d["historyCapacity"], "fillPercent": d["fillPercentage"],
            "bucketsLearned": d["bucketsLearned"],
            "buckets": [{"temp": b["outdoorTemp"], "optimal": b["optimalSupplyTemp"], "count": b["sampleCount"],
                         "conf": b["confidence"]} for b in d["bucketDetails"]],
            "config": d["configuration"], "timestamp": node_compat.iso_string(),
        })
        await on_update(payload)
        self._logger("COPOptimizer: 📊 Diagnostics capability updated")

    def _update_optimal_settings(self) -> None:
        """Per buitenemmer (minstens 5 punten) de aanvoeremmer met de hoogste gemiddelde COP."""
        grouped: dict[int, list[dict]] = {}
        for point in self._history:
            grouped.setdefault(_bucket(point["outdoorTemp"]), []).append(point)
        for outdoor, points in grouped.items():
            if len(points) < 5:
                continue
            by_supply: dict[int, list[float]] = {}
            for p in points:
                by_supply.setdefault(_bucket(p["supplyTemp"]), []).append(p["cop"])
            best_supply, best_cop = 40, 0
            for supply, cops in by_supply.items():
                total = 0
                for c in cops:
                    total += c
                avg = total / len(cops)
                if avg > best_cop:
                    best_cop, best_supply = avg, supply
            self._optimal_settings[outdoor] = best_supply

    def calculate_action(self, current_cop: float, daily_cop: float, outdoor_temp: float,
                         current_supply_temp: float) -> dict:
        cfg = self._config
        if current_cop < cfg["minAcceptableCOP"]:
            optimal = self._get_optimal_supply_temp(outdoor_temp)
            if optimal and abs(current_supply_temp - optimal) > 2:
                adjustment = self._calculate_adjustment(current_supply_temp, optimal, cfg["strategy"])
                return {
                    "action": "increase" if adjustment > 0 else "decrease", "magnitude": abs(adjustment),
                    "priority": "high",
                    "reason": (f"COP {js_to_fixed_str(current_cop, 1)} below minimum {js_str(cfg['minAcceptableCOP'])}. "
                               f"Historical optimal at {js_str(outdoor_temp)}°C is {js_str(optimal)}°C supply"),
                    "currentCOP": current_cop, "targetCOP": cfg["targetCOP"],
                }
            adjustment = -3 if cfg["strategy"] == "aggressive" else -2
            return {
                "action": "decrease", "magnitude": abs(adjustment), "priority": "high",
                "reason": (f"COP {js_to_fixed_str(current_cop, 1)} below minimum. "
                           "Reducing supply temp to improve efficiency"),
                "currentCOP": current_cop, "targetCOP": cfg["targetCOP"],
            }

        if current_cop < cfg["targetCOP"] and daily_cop < cfg["targetCOP"]:
            position = (current_cop - cfg["minAcceptableCOP"]) / (cfg["targetCOP"] - cfg["minAcceptableCOP"])
            if position < 0.33:
                sub_priority = "medium-high"
            elif position < 0.67:
                sub_priority = "medium"
            else:
                sub_priority = "medium-low"
            optimal = self._get_optimal_supply_temp(outdoor_temp)
            threshold = {"medium-high": 2, "medium": 2.5, "medium-low": 3}[sub_priority]
            if optimal and abs(current_supply_temp - optimal) > threshold:
                adjustment = self._calculate_adjustment(current_supply_temp, optimal, cfg["strategy"])
                return {
                    "action": "increase" if adjustment > 0 else "decrease", "magnitude": abs(adjustment),
                    "priority": sub_priority,
                    "reason": (f"COP {js_to_fixed_str(current_cop, 1)} below target {js_str(cfg['targetCOP'])} "
                               f"(priority: {sub_priority}). Optimizing toward historical best"),
                    "currentCOP": current_cop, "targetCOP": cfg["targetCOP"],
                }

        return {
            "action": "maintain", "magnitude": 0, "priority": "low",
            "reason": f"COP {js_to_fixed_str(current_cop, 1)} is acceptable (target: {js_str(cfg['targetCOP'])})",
            "currentCOP": current_cop, "targetCOP": cfg["targetCOP"],
        }

    def _get_optimal_supply_temp(self, outdoor_temp: float) -> int | None:
        return self._optimal_settings.get(_bucket(outdoor_temp)) or None

    @staticmethod
    def _calculate_adjustment(current: float, optimal: float, strategy: str) -> float:
        diff = optimal - current
        limit = {"conservative": 1, "balanced": 2, "aggressive": 3}.get(strategy, 2)
        return _sign(diff) * min(abs(diff), limit)

    def get_history(self) -> list[dict]:
        return self._history

    def get_optimal_settings(self) -> dict[int, int]:
        return self._optimal_settings

    def get_estimated_cop_at_temp(self, outdoor_temp: float) -> float | None:
        """COP bij een buitentemperatuur: eigen emmer, anders interpolatie, anders extrapolatie; None zonder data."""
        bucket_cop = self._get_average_cop_per_bucket()
        if not bucket_cop:
            return None
        query = _bucket(outdoor_temp)
        if query in bucket_cop:
            return bucket_cop[query]
        ordered = sorted(bucket_cop.items(), key=lambda e: e[0])
        if len(ordered) < 2:
            return ordered[0][1]
        lower = upper = None
        for entry in ordered:
            if entry[0] <= query:
                lower = entry
            if entry[0] >= query and not upper:
                upper = entry
        if lower and upper and lower[0] != upper[0]:
            fraction = (outdoor_temp - lower[0]) / (upper[0] - lower[0])
            return lower[1] + fraction * (upper[1] - lower[1])
        if outdoor_temp < ordered[0][0]:
            (t1, cop1), (t2, cop2) = ordered[0], ordered[1]
            return cop1 + (cop2 - cop1) / (t2 - t1) * (outdoor_temp - t1)
        (ta, cop_a), (tb, cop_b) = ordered[-2], ordered[-1]
        return cop_b + (cop_b - cop_a) / (tb - ta) * (outdoor_temp - tb)

    def _get_average_cop_per_bucket(self) -> dict[int, float]:
        grouped: dict[int, list[float]] = {}
        for point in self._history:
            grouped.setdefault(_bucket(point["outdoorTemp"]), []).append(point["cop"])
        result: dict[int, float] = {}
        for bucket, cops in grouped.items():
            if len(cops) >= 5:
                total = 0
                for c in cops:
                    total += c
                result[bucket] = total / len(cops)
        return result

    def get_state(self) -> dict:
        return {"history": self._history, "optimalSettings": [[k, v] for k, v in self._optimal_settings.items()]}

    def restore_state(self, state: dict) -> None:
        self._history = state.get("history") or []
        self._optimal_settings = {k: v for k, v in (state.get("optimalSettings") or [])}
        self._logger(f"COPOptimizer: Restored state with {len(self._history)} data points")

    def get_diagnostics(self) -> dict:
        bucket_samples: dict[int, int] = {}
        for point in self._history:
            b = _bucket(point["outdoorTemp"])
            bucket_samples[b] = bucket_samples.get(b, 0) + 1
        details = []
        for outdoor, optimal in self._optimal_settings.items():
            count = bucket_samples.get(outdoor) or 0
            confidence = "low" if count < 10 else ("medium" if count < 30 else "high")
            details.append({"outdoorTemp": outdoor, "optimalSupplyTemp": optimal, "sampleCount": count,
                            "confidence": confidence})
        details.sort(key=lambda b: b["outdoorTemp"])
        cfg = self._config
        return {
            "samplesCollected": len(self._history), "historyCapacity": cfg["historySize"],
            "fillPercentage": js_round((len(self._history) / cfg["historySize"]) * 100),
            "bucketsLearned": len(self._optimal_settings), "bucketDetails": details,
            "configuration": {"minAcceptableCOP": cfg["minAcceptableCOP"], "targetCOP": cfg["targetCOP"],
                              "strategy": cfg["strategy"],
                              "tempRange": f"{js_str(cfg['minSupplyTemp'])}-{js_str(cfg['maxSupplyTemp'])}°C"},
        }

    def log_diagnostic_status(self) -> None:
        """Uitgebreid diagnoserapport naar het logboek (voor de actie)."""
        d = self.get_diagnostics()
        log = self._logger
        line = "━" * 53
        log(line)
        log("🔍 COP Optimizer Diagnostic Report")
        log(line)
        log("")
        log("📊 Data Collection Status:")
        log(f"  • Total samples: {d['samplesCollected']}")
        log(f"  • History capacity: {d['historyCapacity']} samples")
        log(f"  • Fill level: {d['fillPercentage']}%")
        log("")
        log("📈 Learning Status:")
        log(f"  • Outdoor temp buckets learned: {d['bucketsLearned']}")
        details = d["bucketDetails"]
        if not details:
            log("  • ⚠️ No optimal settings learned yet (need minimum 5 samples per bucket)")
        else:
            counts = {level: sum(1 for b in details if b["confidence"] == level) for level in ("low", "medium", "high")}
            log(f"  • Low confidence buckets: {counts['low']} (5-9 samples)")
            log(f"  • Medium confidence buckets: {counts['medium']} (10-29 samples)")
            log(f"  • High confidence buckets: {counts['high']} (30+ samples)")
        log("")
        log("🎯 Optimal Settings Learned:")
        if not details:
            log("  • None yet - keep collecting data")
        else:
            for b in details:
                symbol = {"high": "✅", "medium": "⚠️"}.get(b["confidence"], "❌")
                log(f"  • {b['outdoorTemp']}°C outdoor → {b['optimalSupplyTemp']}°C supply "
                    f"({b['sampleCount']} samples) {symbol} {b['confidence']}")
        cfg = d["configuration"]
        log("")
        log("⚙️ Configuration:")
        log(f"  • Min acceptable COP: {js_str(cfg['minAcceptableCOP'])}")
        log(f"  • Target COP: {js_str(cfg['targetCOP'])}")
        log(f"  • Strategy: {cfg['strategy']}")
        log(f"  • Temperature range: {cfg['tempRange']}")
        log("")
        log("💾 Persistence: State is saved after each temperature adjustment")
        log(line)

    def update_min_supply_temp(self, value: float) -> None:
        self._config["minSupplyTemp"] = value
        self._logger(f"COPOptimizer: minSupplyTemp updated to {js_str(value)}°C")

    def update_max_supply_temp(self, value: float) -> None:
        self._config["maxSupplyTemp"] = value
        self._logger(f"COPOptimizer: maxSupplyTemp updated to {js_str(value)}°C")

    def update_min_acceptable_cop(self, value: float) -> None:
        self._config["minAcceptableCOP"] = value
        self._logger(f"COPOptimizer: minAcceptableCOP updated to {js_str(value)}")

    def update_target_cop(self, value: float) -> None:
        self._config["targetCOP"] = value
        self._logger(f"COPOptimizer: targetCOP updated to {js_str(value)}")

    def update_strategy(self, strategy: str) -> None:
        self._config["strategy"] = strategy
        self._logger(f"COPOptimizer: strategy updated to {strategy}")

    def destroy(self) -> None:
        history_size, settings_size = len(self._history), len(self._optimal_settings)
        self._history = []
        self._optimal_settings.clear()
        self._logger(f"COPOptimizer: Destroyed - released {history_size} data points, {settings_size} optimal settings")


