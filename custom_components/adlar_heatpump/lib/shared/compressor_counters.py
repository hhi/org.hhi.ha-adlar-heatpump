"""Compressorstarts, draaitijd en geleverde warmte. Een eigen toevoeging van deze koppeling: de Homey-app kent ze niet.

De warmtepomp geeft zelf geen tellers door, dus ze volgen uit de compressorstand bij elke meting. De telregels:
- een start telt pas als de compressor minstens MIN_STOP_MS stilstond, zodat één foute meting niet meetelt;
- een korte stop tijdens het ontdooien (het omschakelen van de vierwegklep) is geen einde van de looptijd;
- een gat in de metingen (geen verbinding, herstart) telt niet als draaitijd. Draait de compressor ervoor en erna, dan
  is het geen nieuwe start. Een looptijd met een gat erin telt niet mee in het gemiddelde.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .js_compat import js_is_finite_number

WINDOW_MS = 24 * 60 * 60 * 1000
MIN_STOP_MS = 60 * 1000
# Langer dan dit staat de compressor niet stil om te ontdooien
MAX_DEFROST_STOP_MS = 10 * 60 * 1000
DEFAULT_MAX_GAP_MS = 60 * 1000

_TOTALS = ("starts", "runtime_ms", "heat_wh")
_RUN_FIELDS = ("run_ms", "stopped_at", "defrost_at", "seen_at")


class CompressorCounters:
    def __init__(self) -> None:
        self.starts = 0
        self.runtime_ms: float = 0
        self.heat_wh: float = 0
        self._start_times: list[int] = []  # laatste 24 uur
        self._runs: list[tuple[int, float]] = []  # (einde, duur in ms) van de volledig gemeten looptijden, 24 uur
        self._running: bool | None = None  # None: nog geen meting
        self._run_ms: float = 0
        self._run_complete = False  # het begin is gezien en er zat geen gat in
        self._stopped_at: int | None = None  # stilstand die nog geen einde van de looptijd hoeft te zijn
        self._defrost_at: int | None = None
        self._seen_at: int | None = None

    def observe(self, compressor_on: bool, defrosting: bool, now: int, max_gap_ms: float = DEFAULT_MAX_GAP_MS) -> None:
        """Verwerk een meting. De vorige stand gold tot nu, tenzij er een gat van meer dan `max_gap_ms` tussen zit."""
        elapsed = now - self._seen_at if self._seen_at is not None else 0
        gap = self._seen_at is None or not 0 <= elapsed <= max_gap_ms
        self._seen_at = now
        if self._running and self._stopped_at is None:
            if gap:
                self._run_complete = False
            else:
                self.runtime_ms += elapsed
                self._run_ms += elapsed
        if defrosting:
            self._defrost_at = now
        if self._stop_is_final(now):
            self._end_run()

        if not compressor_on:
            if self._running and self._stopped_at is None:
                self._stopped_at = now
            elif self._running is None:
                self._running = False
        elif self._running:
            self._stopped_at = None
        else:
            if self._running is False:  # bij de eerste meting is niet te zien wanneer de compressor startte
                self.starts += 1
                self._start_times.append(now)
            self._running = True
            self._run_ms = 0
            self._run_complete = not gap
        self._trim(now)

    def add_heat(self, heat_wh: float) -> None:
        """Warmte aan het water; negatief bij ontdooien."""
        self.heat_wh += heat_wh

    def get_stats(self, now: int) -> dict[str, float | None]:
        self._trim(now)
        average = sum(duration for _end, duration in self._runs) / len(self._runs) if self._runs else None
        return {
            "starts": self.starts,
            "starts24h": len(self._start_times),
            "runtimeHours": self.runtime_ms / 3_600_000,
            "averageRunMinutes": None if average is None else average / 60_000,
            # Zonder een meting van debiet en vermogen is de warmte onbekend, geen 0
            "heatKwh": self.heat_wh / 1000 if self.heat_wh else None,
        }

    # ── Opslag ─────────────────────────────────────────────────────────────────

    def export_data(self) -> dict[str, Any]:
        return {
            "version": 1,
            **{key: getattr(self, key) for key in _TOTALS},
            "start_times": list(self._start_times),
            "runs": [list(run) for run in self._runs],
            "running": self._running,
            "run_complete": self._run_complete,
            **{key: getattr(self, f"_{key}") for key in _RUN_FIELDS},
        }

    @staticmethod
    def restore(data: Any, now: int) -> CompressorCounters:
        """Herstel uit de store; ongeldige delen vallen weg, de rest blijft."""
        counters = CompressorCounters()
        if not isinstance(data, Mapping) or data.get("version") != 1:
            return counters
        for key in _TOTALS:
            if js_is_finite_number(data.get(key)):
                setattr(counters, key, data[key])
        counters._start_times = [t for t in _list(data.get("start_times")) if js_is_finite_number(t)]
        counters._runs = [(run[0], run[1]) for run in _list(data.get("runs"))
                          if isinstance(run, (list, tuple)) and len(run) == 2 and all(map(js_is_finite_number, run))]
        if isinstance(data.get("running"), bool) and js_is_finite_number(data.get("seen_at")):
            counters._running = data["running"]
            counters._run_complete = data.get("run_complete") is True
            for key in _RUN_FIELDS:
                if js_is_finite_number(data.get(key)):
                    setattr(counters, f"_{key}", data[key])
        counters._trim(now)
        return counters

    # ── Intern ─────────────────────────────────────────────────────────────────

    def _stop_is_final(self, now: int) -> bool:
        if not self._running or self._stopped_at is None:
            return False
        if now - self._stopped_at >= MAX_DEFROST_STOP_MS:
            return True
        return now - max(self._stopped_at, self._defrost_at or 0) >= MIN_STOP_MS

    def _end_run(self) -> None:
        if self._run_complete and self._stopped_at is not None:
            self._runs.append((self._stopped_at, self._run_ms))
        self._running = False
        self._stopped_at = None

    def _trim(self, now: int) -> None:
        cutoff = now - WINDOW_MS
        self._start_times = [t for t in self._start_times if t > cutoff]
        self._runs = [run for run in self._runs if run[0] > cutoff]


def _list(value: Any) -> list:
    return list(value) if isinstance(value, (list, tuple)) else []
