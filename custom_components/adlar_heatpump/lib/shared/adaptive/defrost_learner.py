"""Port van lib/shared/adaptive/defrost-learner.ts: leert het effect van ontdooicycli op de COP.

Leert uit waargenomen ontdooiingen het verband tussen buitentemperatuur en de frequentie en duur van ontdooien, en
voorspelt daarmee een COP-correctie voor de weerprognose. Een FIFO-geschiedenis, bakken van 2 °C, opzoeken in drie
lagen (exacte bak → interpoleren → extrapoleren) en een statisch vochtmodel zolang er te weinig geleerd is.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ...modbus.constants_data import DEVICE_CONSTANTS
from ..js_compat import js_round
from ..js_compat import js_to_fixed_str as _fixed
from ..node_compat import now_ms

_C = DEVICE_CONSTANTS["FORECAST_DEFROST"]


def _bucket_of(temp: float) -> float:
    return js_round(temp / _C["BUCKET_SIZE"]) * _C["BUCKET_SIZE"]


class DefrostLearner:
    def __init__(self, config: dict | None = None) -> None:
        self._history: list[dict] = []
        self._bucket_map: dict[float, dict] = {}
        self._logger: Callable[..., None] = (config or {}).get("logger") or (lambda *args: None)

    def get_defrost_penalty(self, outdoor_temp: float, humidity: float | None = None) -> float:
        """Vermenigvuldigingsfactor voor de COP: 0,85–1,0 (1,0 = geen correctie)."""
        query_bucket = _bucket_of(outdoor_temp)
        if outdoor_temp < _C["TEMP_LOW"] or outdoor_temp > _C["TEMP_HIGH"]:
            return 1.0  # buiten de ijsband geen ontdooiverlies
        learned = self._lookup_learned_penalty(query_bucket, outdoor_temp)
        if learned is not None:
            return learned
        return self._static_humidity_model(outdoor_temp, humidity)

    def _qualified_buckets(self) -> list[tuple[float, dict]]:
        return sorted(((t, b) for t, b in self._bucket_map.items() if b["eventCount"] >= _C["MIN_EVENTS_PER_BUCKET"]),
                      key=lambda e: e[0])

    def _lookup_learned_penalty(self, query_bucket: float, outdoor_temp: float) -> float | None:
        qualified = self._qualified_buckets()
        if not qualified:
            return None
        exact = next((e for e in qualified if e[0] == query_bucket), None)
        if exact:
            return exact[1]["copPenaltyFactor"]
        if len(qualified) < 2:
            return qualified[0][1]["copPenaltyFactor"]
        lower = upper = None
        for entry in qualified:
            if entry[0] <= query_bucket:
                lower = entry
            if entry[0] >= query_bucket and not upper:
                upper = entry
        if lower and upper and lower[0] != upper[0]:
            fraction = (outdoor_temp - lower[0]) / (upper[0] - lower[0])
            return lower[1]["copPenaltyFactor"] + fraction * (upper[1]["copPenaltyFactor"] - lower[1]["copPenaltyFactor"])
        if outdoor_temp < qualified[0][0]:
            (t1, b1), (t2, b2) = qualified[0], qualified[1]
            slope = (b2["copPenaltyFactor"] - b1["copPenaltyFactor"]) / (t2 - t1)
            return max(0.80, min(1.0, b1["copPenaltyFactor"] + slope * (outdoor_temp - t1)))
        (ta, ba), (tb, bb) = qualified[-2], qualified[-1]
        slope = (bb["copPenaltyFactor"] - ba["copPenaltyFactor"]) / (tb - ta)
        return max(0.80, min(1.0, bb["copPenaltyFactor"] + slope * (outdoor_temp - tb)))

    def _static_humidity_model(self, temperature: float, humidity: float | None) -> float:
        """Terugval zonder geleerde data: tentfunctie rond 0 °C, vocht lineair vanaf de drempel (80 %)."""
        temp_range = _C["TEMP_HIGH"]
        temp_factor = max(0, 1.0 - abs(temperature) / temp_range)
        if humidity is None:
            return 1.0 - (_C["FALLBACK_MAX_PENALTY"] * 0.5 * temp_factor)
        if humidity <= _C["HUMIDITY_THRESHOLD"]:
            return 1.0
        humidity_factor = (humidity - _C["HUMIDITY_THRESHOLD"]) / (100.0 - _C["HUMIDITY_THRESHOLD"])
        return 1.0 - _C["FALLBACK_MAX_PENALTY"] * temp_factor * humidity_factor

    def _rebuild_buckets(self) -> None:
        grouped: dict[float, list[dict]] = {}
        for event in self._history:
            grouped.setdefault(_bucket_of(event["outdoorTemp"]), []).append(event)
        self._bucket_map = {}
        for bucket, events in grouped.items():
            total = 0
            for e in events:
                total += e["durationSec"]
            avg_duration = total / len(events)
            avg_interval_min = 60  # standaard: één ontdooiing per uur
            if len(events) >= 2:
                by_time = sorted(events, key=lambda e: e["timestamp"])
                total_interval = 0
                interval_count = 0
                for i in range(1, len(by_time)):
                    interval_ms = by_time[i]["timestamp"] - by_time[i - 1]["timestamp"]
                    if interval_ms < 4 * 60 * 60 * 1000:  # alleen binnen dezelfde bedrijfsperiode
                        total_interval += interval_ms
                        interval_count += 1
                if interval_count > 0:
                    avg_interval_min = (total_interval / interval_count) / (60 * 1000)
            defrost_min_per_hour = min(15, avg_duration / avg_interval_min)
            self._bucket_map[bucket] = {
                "tempBucket": bucket, "eventCount": len(events), "avgDurationSec": avg_duration,
                "avgIntervalMin": avg_interval_min, "defrostMinPerHour": defrost_min_per_hour,
                "copPenaltyFactor": max(0.80, 1.0 - (defrost_min_per_hour / 60)),
            }

    def record_event(self, outdoor_temp: float, duration_sec: float, humidity: float | None = None) -> None:
        if duration_sec < 10 or duration_sec > 1200:
            self._logger(f"DefrostLearner: Event duration {_fixed(duration_sec, 0)}s outside valid range "
                         "(10-1200s) — skipped")
            return
        self._history.append({"timestamp": now_ms(), "outdoorTemp": outdoor_temp, "humidity": humidity,
                              "durationSec": duration_sec})
        if len(self._history) > _C["MAX_HISTORY_SIZE"]:
            self._history.pop(0)
        self._rebuild_buckets()
        self._logger(f"DefrostLearner: Event recorded — {_fixed(duration_sec, 0)}s at {_fixed(outdoor_temp, 1)}°C "
                     f"({len(self._history)} total)")

    def get_event_count(self) -> int:
        return len(self._history)

    def get_qualified_bucket_count(self) -> int:
        return len(self._qualified_buckets())

    def get_state(self) -> dict:
        return {"history": self._history, "bucketMap": [[t, b] for t, b in self._bucket_map.items()]}

    def restore_state(self, state: Any) -> None:
        if not state or not isinstance(state, dict) or not isinstance(state.get("history"), list):
            self._logger("DefrostLearner: Invalid state — starting fresh")
            return
        self._history = state["history"]
        self._bucket_map = {t: b for t, b in (state.get("bucketMap") or [])}
        if self._history:
            self._rebuild_buckets()
        self._logger(f"DefrostLearner: Restored state with {len(self._history)} events, "
                     f"{len(self._bucket_map)} buckets")

    def destroy(self) -> None:
        events, buckets = len(self._history), len(self._bucket_map)
        self._history = []
        self._bucket_map = {}
        self._logger(f"DefrostLearner: Destroyed — released {events} events, {buckets} buckets")
