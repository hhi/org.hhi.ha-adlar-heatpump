"""Port van lib/modbus/adaptive/cop-optimizer.ts: leert per buitentemperatuur (emmers van 2 °C) bij welke ingestelde
watertemperatuur de COP het hoogst was en adviseert een lagere instelling als die zuiniger was, nooit een hogere.

Sinds 3.19.2 leert hij van hele compressorruns (warmte gedeeld door stroom) in plaats van losse metingen. In de eerste
minuten van een run is het water nog koel en is de COP anders dan verderop, waardoor een hoge temperatuur zuinig leek. De
runs zijn gegroepeerd naar de ingestelde temperatuur, want die verandert het advies; de gemeten aanvoer loopt er enkele
graden bovenuit.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ...shared import node_compat
from ...shared.js_compat import (
    js_is_finite_number, js_json_stringify, js_round, js_str, js_to_fixed_str,
)


def _bucket(value: float) -> int:
    return js_round(value / 2) * 2


def _sign(x: float) -> float:
    return 1.0 if x > 0 else (-1.0 if x < 0 else 0.0)


def _average_cop(runs: list[dict]) -> float:
    total = 0
    for run in runs:
        total += run["cop"]
    return total / len(runs)


class COPOptimizer:
    MIN_RUN_MINUTES = 20
    """Kortere runs zeggen weinig: het begin weegt dan te zwaar."""
    MAX_RUN_MINUTES = 4 * 60
    """Een langere run telt als meerdere, zodat ook van een doorlopende warmtepomp geleerd wordt."""
    MAX_GAP_MINUTES = 16
    """Bij een langer gat tussen twee metingen is de run onvolledig en telt hij niet."""
    HOT_WATER_MARGIN = 10
    """Water dat zo ver boven de ingestelde temperatuur ligt, is tapwater en geen verwarming."""
    MIN_RUNS = 5
    """Zoveel runs zijn nodig per buitentemperatuur, en per ingestelde temperatuur, voordat ze tellen."""
    MEDIUM_CONFIDENCE_RUNS = 10
    HIGH_CONFIDENCE_RUNS = 20

    def __init__(self, config: dict[str, Any]) -> None:
        self._config = dict(config)
        self._history: list[dict] = []  # één regel per run
        self._open_run: dict | None = None
        self._last_seen: float | None = None  # laatste keer dat de compressor gezien is, draaiend of stil
        self._logger: Callable[..., None] = config.get("logger") or (lambda *args: None)
        self._optimal_settings: dict[int, int] = {}  # buitentemperatuur → beste ingestelde temperatuur

    def add_measurement(self, data_point: dict) -> bool:
        """Meting van een draaiende compressor. True als hiermee een (deel van een lange) run klaar is: dan opslaan."""
        timestamp, outdoor = data_point["timestamp"], data_point["outdoorTemp"]
        setpoint, cop = data_point["setpoint"], data_point["cop"]
        if not all(js_is_finite_number(v) for v in (timestamp, outdoor, setpoint, cop)) or cop <= 0:
            return False
        max_gap = self.MAX_GAP_MINUTES * 60000
        run = self._open_run
        if run and (timestamp <= run["last"] or timestamp - run["last"] > max_gap):
            self._logger("COPOptimizer: Gap in the measurements — run not used")
            run = None
        complete = self._last_seen is not None and 0 < timestamp - self._last_seen <= max_gap
        self._last_seen = timestamp
        if not run:
            # complete: het begin is gezien, met stilstand of het einde van het vorige deel vlak ervoor
            run = {"start": timestamp, "last": timestamp, "count": 0, "outdoorSum": 0, "setpointSum": 0,
                   "supplySum": 0, "supplyCount": 0, "heat": 0, "electricity": 0, "weighed": True, "copSum": 0,
                   "complete": complete}
            self._open_run = run

        power = data_point.get("electricPower")
        if js_is_finite_number(power) and power > 0:
            run["heat"] += cop * power
            run["electricity"] += power
        else:
            run["weighed"] = False
        run["copSum"] += cop
        run["outdoorSum"] += outdoor
        run["setpointSum"] += setpoint
        supply = data_point.get("supplyTemp")
        if js_is_finite_number(supply):
            run["supplySum"] += supply
            run["supplyCount"] += 1
        run["count"] += 1
        run["last"] = timestamp
        return self._close_run() if timestamp - run["start"] >= self.MAX_RUN_MINUTES * 60000 else False

    def compressor_stopped(self, timestamp: float) -> bool:
        """De compressor staat stil: de lopende run is klaar. True als hij telt: dan opslaan."""
        self._last_seen = timestamp
        run = self._open_run
        if not run:
            return False
        if timestamp - run["last"] > self.MAX_GAP_MINUTES * 60000:
            self._logger("COPOptimizer: Gap in the measurements — run not used")
            self._open_run = None
            return False
        return self._close_run()

    def _close_run(self) -> bool:
        run = self._open_run
        self._open_run = None
        if not run or not run["complete"]:
            return False
        minutes = (run["last"] - run["start"]) / 60000
        if minutes < self.MIN_RUN_MINUTES:
            return False
        if (run["supplyCount"] > 0 and run["supplySum"] / run["supplyCount"] - run["setpointSum"] / run["count"]
                > self.HOT_WATER_MARGIN):
            self._logger("COPOptimizer: Hot water run — not used")
            return False
        cop = run["heat"] / run["electricity"] if run["weighed"] else run["copSum"] / run["count"]
        self._history.append({
            "timestamp": run["last"], "outdoorTemp": js_round(run["outdoorSum"] / run["count"] * 10) / 10,
            "setpoint": js_round(run["setpointSum"] / run["count"] * 10) / 10,
            "cop": js_round(cop * 1000) / 1000, "minutes": js_round(minutes)})
        del self._history[:-self._config["historySize"]]
        self._update_optimal_settings()
        self._logger(f"COPOptimizer: Run {len(self._history)} added", self._history[-1])
        if self._config.get("onDiagnosticsUpdate"):
            node_compat.spawn(self._update_diagnostics_capability(), lambda error: self._logger(
                f"COPOptimizer: Failed to update diagnostics capability: {error}"))
        return True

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
        """Per buitenemmer de ingestelde temperatuur met de hoogste gemiddelde COP; beide pas vanaf MIN_RUNS runs."""
        self._optimal_settings.clear()
        for outdoor, runs in self._group_runs("outdoorTemp", self._history).items():
            best_setpoint, best_cop = None, 0
            for setpoint, same in self._group_runs("setpoint", runs).items():
                average = _average_cop(same)
                if average > best_cop:
                    best_cop, best_setpoint = average, setpoint
            if best_setpoint is not None:
                self._optimal_settings[outdoor] = best_setpoint

    def _group_runs(self, key: str, runs: list[dict]) -> dict[int, list[dict]]:
        grouped: dict[int, list[dict]] = {}
        for run in runs:
            grouped.setdefault(_bucket(run[key]), []).append(run)
        return {bucket: group for bucket, group in grouped.items() if len(group) >= self.MIN_RUNS}

    def calculate_action(self, current_cop: float, daily_cop: float, outdoor_temp: float,
                         current_supply_temp: float) -> dict:
        cfg = self._config
        if current_cop < cfg["minAcceptableCOP"]:
            optimal = self._get_optimal_supply_temp(outdoor_temp)
            if optimal and current_supply_temp - optimal > 2:
                adjustment = self._calculate_adjustment(current_supply_temp, optimal, cfg["strategy"])
                return {
                    "action": "decrease", "magnitude": abs(adjustment),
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
            # Alleen omlaag: een hogere temperatuur kost rendement en is aan de kamerregeling
            if optimal and current_supply_temp - optimal > threshold:
                adjustment = self._calculate_adjustment(current_supply_temp, optimal, cfg["strategy"])
                return {
                    "action": "decrease", "magnitude": abs(adjustment),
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
        return {bucket: _average_cop(runs)
                for bucket, runs in self._group_runs("outdoorTemp", self._history).items()}

    def get_state(self) -> dict:
        return {"history": self._history, "optimalSettings": [[k, v] for k, v in self._optimal_settings.items()]}

    def restore_state(self, state: dict) -> None:
        """Losse metingen van vóór 3.19.2 vervallen: daar zijn geen runs van te maken en wat eruit geleerd is klopt niet."""
        raw = state.get("history")
        stored = raw if isinstance(raw, list) else []
        runs = [run for run in stored if isinstance(run, dict) and all(js_is_finite_number(run.get(key)) for key in (
            "timestamp", "outdoorTemp", "setpoint", "cop", "minutes")) and run["cop"] > 0]
        self._history = runs[-self._config["historySize"]:]
        self._open_run = None
        self._last_seen = None
        self._update_optimal_settings()
        self._logger(f"COPOptimizer: Restored {len(self._history)} runs "
                     f"({len(stored) - len(self._history)} old entries dropped)")

    def get_diagnostics(self) -> dict:
        bucket_samples: dict[int, int] = {}
        for point in self._history:
            b = _bucket(point["outdoorTemp"])
            bucket_samples[b] = bucket_samples.get(b, 0) + 1
        details = []
        for outdoor, optimal in self._optimal_settings.items():
            count = bucket_samples.get(outdoor) or 0
            confidence = ("low" if count < self.MEDIUM_CONFIDENCE_RUNS
                          else "medium" if count < self.HIGH_CONFIDENCE_RUNS else "high")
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
        log(f"  • Total runs: {d['samplesCollected']}")
        log(f"  • History capacity: {d['historyCapacity']} runs")
        log(f"  • Fill level: {d['fillPercentage']}%")
        log("")
        log("📈 Learning Status:")
        log(f"  • Outdoor temp buckets learned: {d['bucketsLearned']}")
        details = d["bucketDetails"]
        if not details:
            log("  • ⚠️ No optimal settings learned yet (need at least 5 runs per outdoor temperature)")
        else:
            counts = {level: sum(1 for b in details if b["confidence"] == level) for level in ("low", "medium", "high")}
            log(f"  • Low confidence buckets: {counts['low']} (5-9 runs)")
            log(f"  • Medium confidence buckets: {counts['medium']} (10-19 runs)")
            log(f"  • High confidence buckets: {counts['high']} (20+ runs)")
        log("")
        log("🎯 Optimal Settings Learned:")
        if not details:
            log("  • None yet - keep collecting data")
        else:
            for b in details:
                symbol = {"high": "✅", "medium": "⚠️"}.get(b["confidence"], "❌")
                log(f"  • {b['outdoorTemp']}°C outdoor → {b['optimalSupplyTemp']}°C supply "
                    f"({b['sampleCount']} runs) {symbol} {b['confidence']}")
        cfg = d["configuration"]
        log("")
        log("⚙️ Configuration:")
        log(f"  • Min acceptable COP: {js_str(cfg['minAcceptableCOP'])}")
        log(f"  • Target COP: {js_str(cfg['targetCOP'])}")
        log(f"  • Strategy: {cfg['strategy']}")
        log(f"  • Temperature range: {cfg['tempRange']}")
        log("")
        log("💾 Persistence: State is saved after each run")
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
        self._open_run = None
        self._optimal_settings.clear()
        self._logger(f"COPOptimizer: Destroyed - released {history_size} runs, {settings_size} optimal settings")


