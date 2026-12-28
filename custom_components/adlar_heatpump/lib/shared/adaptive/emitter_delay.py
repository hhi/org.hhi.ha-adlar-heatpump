"""Port van lib/shared/adaptive/emitter-delay.ts: vertraging van het afgiftesysteem.

Warmte die bij de warmtepomp gemeten wordt, bereikt de kamer later: een buffervat, radiatoren en een dekvloer
slaan haar eerst op. De leerder van het gebouwmodel krijgt het gemeten vermogen via een eerste-ordefilter met deze
vertraging. Deze module bevat de startwaarde uit de instellingen en een schatter die de vertraging leert uit de
geaccepteerde monsters van het gebouwmodel.

De schatter houdt één filter per kandidaat-vertraging en één rij per volledig klokuur. Elke zes uur past hij per
kandidaat ``ΔT_binnen per uur = a·P_gefilterd + b·(T_buiten − T_binnen) + c·zon + e·m + d`` met kleinste
kwadraten. Kandidaten binnen TOLERANCE van het kleinste residu verklaren de data even goed. De actieve vertraging,
geleerd of startwaarde, verandert alleen als ze buiten die verzameling valt; dan wordt de kortste daaruit gekozen.
Geen vertraging (0) wordt voor de diagnose berekend, maar nooit gekozen: warmte heeft altijd tijd nodig.
"""
from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any, Literal

from ..js_compat import js_is_finite_number as _fin
from ..js_compat import js_round

EmitterType = Literal["radiator", "floor", "unknown"]

EMITTER_DELAY = {
    "BASE_MINUTES": {"radiator": 30, "floor": 180, "unknown": 60},
    "MINUTES_PER_LITRE": 1,
    "MAX_MINUTES": 360,
    "MAX_BUFFER_LITRES": 2000,
}

# Standen van de warmtepomp die op vloerverwarming of radiatoren wijzen (Tuya-enums en Aurora I/II 0x0304)
_FLOOR_MODES = ("floor_heating", "floor_heatign_and_hot_water", "3", "7")
_RADIATOR_MODES = ("heating", "heating_and_hot_water", "1", "5")

_MS_PER_HOUR = 3600 * 1000


def resolve_emitter_type(setting: Any, control_mode: Any, heat_pump_mode: Any) -> EmitterType:
    """Afgiftetype uit de instelling; "auto" gebruikt de regelmodus en daarna de stand van de warmtepomp."""
    if setting in ("radiator", "floor"):
        return setting
    if control_mode == "positional_radiator":
        return "radiator"
    if control_mode == "positional_floor":
        return "floor"
    if isinstance(heat_pump_mode, str):
        if heat_pump_mode in _FLOOR_MODES:
            return "floor"
        if heat_pump_mode in _RADIATOR_MODES:
            return "radiator"
    return "unknown"


def emitter_delay_start_minutes(emitter_type: EmitterType, buffer_litres: Any) -> int:
    """Startwaarde (minuten): basis per afgiftetype plus het buffervat."""
    litres = min(EMITTER_DELAY["MAX_BUFFER_LITRES"], max(0, buffer_litres)) if _fin(buffer_litres) else 0
    minutes = EMITTER_DELAY["BASE_MINUTES"][emitter_type] + litres * EMITTER_DELAY["MINUTES_PER_LITRE"]
    return min(EMITTER_DELAY["MAX_MINUTES"], js_round(minutes))


class EmitterDelayEstimator:
    CANDIDATES = (0, 15, 30, 45, 60, 90, 120, 150, 180, 240, 300, 360)
    MAX_ROWS = 168
    MIN_ROWS = 72
    MIN_SAMPLES_PER_HOUR = 10
    MAX_GAP_MINUTES = 7.5
    """Een gat van meer dan één gemist monster van 5 minuten breekt het uur."""
    FILTER_RESET_GAP_MINUTES = 60
    EVALUATE_EVERY_HOURS = 6
    MIN_MEAN_POWER_KW = 0.3
    TOLERANCE = 0.002

    def __init__(self, start_minutes: float, logger: Callable[..., None] | None = None) -> None:
        self._start_minutes = self._clamp_minutes(start_minutes)
        self._learned_minutes: int | None = None
        self._filters: list[float] | None = None
        self._last: dict | None = None
        self._current: dict | None = None
        self._rows: list[dict] = []
        self._hours_since_evaluation = 0
        self._evaluation_pending = False
        self._last_evaluation: dict | None = None
        self._logger = logger or (lambda *args: None)

    @staticmethod
    def _clamp_minutes(minutes: Any) -> float:
        return min(EMITTER_DELAY["MAX_MINUTES"], max(0, minutes)) if _fin(minutes) else 0

    def get_delay_minutes(self) -> float:
        return self._learned_minutes if self._learned_minutes is not None else self._start_minutes

    def get_source(self) -> str:
        return "start" if self._learned_minutes is None else "learned"

    def set_start_minutes(self, minutes: float) -> bool:
        """Nieuwe startwaarde uit de instellingen: de geleerde keuze vervalt en de bewaarde uren beoordelen de
        startwaarde meteen, zodat de vertraging niet een uur later terugspringt. Bij te weinig uren geldt de
        startwaarde. True als de actieve vertraging veranderde."""
        before = self.get_delay_minutes()
        self._start_minutes = self._clamp_minutes(minutes)
        self._learned_minutes = None
        self._evaluation_pending = True
        self._evaluate_stored()
        return self.get_delay_minutes() != before

    def _evaluate_stored(self) -> None:
        """De bewaarde uren nu beoordelen; zonder uren valt er niets te beoordelen."""
        if self._rows:
            self._evaluate(self._last["timestamp"] if self._last else 0)

    @classmethod
    def _nearest_candidate(cls, minutes: float) -> int:
        """De kandidaat het dichtst bij een vertraging; bij gelijke afstand de kortste."""
        return min(cls.CANDIDATES, key=lambda candidate: abs(candidate - minutes))

    def interrupt(self) -> None:
        """Een monster dat de leerder niet bereikte, breekt het lopende uur."""
        if self._current:
            self._current["broken"] = True

    def add_sample(self, sample: dict) -> dict:
        result = {"rowAdded": False, "delayChanged": False}
        timestamp, t_indoor, t_outdoor = sample.get("timestamp"), sample.get("tIndoor"), sample.get("tOutdoor")
        if not all(_fin(v) for v in (timestamp, t_indoor, t_outdoor, sample.get("pHeating"))):
            return result
        p = max(0, sample["pHeating"])
        solar = sample.get("solarRadiation")
        solar_kw = max(0, solar) / 1000 if _fin(solar) else 0
        multiplier = sample["pIntMultiplier"] if _fin(sample.get("pIntMultiplier")) else 1

        gap_minutes = (timestamp - self._last["timestamp"]) / 60000 if self._last else math.inf
        if gap_minutes <= 0:
            return result

        # Eén eerste-ordefilter per kandidaat
        if not self._filters or gap_minutes > self.FILTER_RESET_GAP_MINUTES:
            self._filters = [p for _ in self.CANDIDATES]
        else:
            self._filters = [p if tau <= 0 else f + (1 - math.exp(-gap_minutes / tau)) * (p - f)
                             for f, tau in zip(self._filters, self.CANDIDATES, strict=True)]

        hour = math.floor(timestamp / _MS_PER_HOUR)
        contiguous = gap_minutes <= self.MAX_GAP_MINUTES
        if self._current and self._current["hour"] != hour:
            done = self._current
            self._current = None
            if (contiguous and hour == done["hour"] + 1 and not done["broken"]
                    and done["count"] >= self.MIN_SAMPLES_PER_HOUR):
                count = done["count"]
                sum_mult = done.get("sumMult")
                self._rows.append({
                    "hour": done["hour"],
                    "p": [s / count for s in done["sums"]],
                    "d": done["sumDiff"] / count,
                    "s": done["sumSolar"] / count,
                    "m": (count if sum_mult is None else sum_mult) / count,
                    "dT": t_indoor - done["tInStart"],
                })
                result["rowAdded"] = True
            self._hours_since_evaluation += 1
        elif self._current and not contiguous:
            self._current["broken"] = True

        if not self._current:
            self._current = {"hour": hour, "count": 0, "tInStart": t_indoor, "sums": [0 for _ in self.CANDIDATES],
                             "sumDiff": 0, "sumSolar": 0, "sumMult": 0, "broken": False}
        acc = self._current
        acc["count"] += 1
        for i, f in enumerate(self._filters):
            acc["sums"][i] += f
        acc["sumDiff"] += t_outdoor - t_indoor
        acc["sumSolar"] += solar_kw
        acc["sumMult"] = (acc.get("sumMult") or 0) + multiplier
        self._last = {"timestamp": timestamp, "tIndoor": t_indoor}

        # Eén week aan uren
        oldest = hour - self.MAX_ROWS
        self._rows = [row for row in self._rows if row["hour"] >= oldest][-self.MAX_ROWS:]

        if result["rowAdded"] and (self._evaluation_pending
                                   or self._hours_since_evaluation >= self.EVALUATE_EVERY_HOURS):
            before = self.get_delay_minutes()
            self._evaluate(timestamp)
            result["delayChanged"] = self.get_delay_minutes() != before
        return result

    def _evaluate(self, now: float) -> None:
        rows = self._rows
        mean_power_kw = 0
        if rows:
            total = 0
            for row in rows:
                total += row["p"][0]
            mean_power_kw = total / len(rows)
        evaluation = {"at": now, "rows": len(rows), "meanPowerKw": mean_power_kw, "bestMinutes": None,
                      "sseBest": None, "sseZero": None, "shortestGoodMinutes": None, "adopted": False,
                      "reason": "kept"}
        self._last_evaluation = evaluation
        if len(rows) < self.MIN_ROWS:
            evaluation["reason"] = "too_few_hours"
            return  # blijft openstaan: volgende volledige uur opnieuw
        self._hours_since_evaluation = 0
        self._evaluation_pending = False
        if mean_power_kw < self.MIN_MEAN_POWER_KW:
            evaluation["reason"] = "low_power"
            return

        sse = [self._fit_residual(rows, i) for i in range(len(self.CANDIDATES))]
        best = -1
        for i, value in enumerate(sse):
            if self.CANDIDATES[i] > 0 and math.isfinite(value) and (best < 0 or value < sse[best]):
                best = i
        evaluation["sseZero"] = sse[0] if math.isfinite(sse[0]) else None
        if best < 0:
            evaluation["reason"] = "no_fit"
            return
        evaluation["bestMinutes"] = self.CANDIDATES[best]
        evaluation["sseBest"] = sse[best]

        limit = sse[best] * (1 + self.TOLERANCE)
        good = [c for i, c in enumerate(self.CANDIDATES) if c > 0 and sse[i] <= limit]
        target = good[0]
        evaluation["shortestGoodMinutes"] = target
        if self._nearest_candidate(self.get_delay_minutes()) not in good:
            self._logger(f"EmitterDelayEstimator: delay {_num(self.get_delay_minutes())} → {target} min "
                         f"({len(rows)} hours)")
            self._learned_minutes = target
            evaluation["adopted"] = True
            evaluation["reason"] = "adopted"

    @staticmethod
    def _fit_residual(rows: list[dict], candidate: int) -> float:
        """Residuele kwadratensom van de fit voor één kandidaat; inf als de fit singulier of niet fysisch is
        (de verwarmingscoëfficiënt moet positief zijn)."""
        def varies(value: Callable[[dict], float]) -> bool:
            total = 0
            for row in rows:
                total += value(row)
            mean = total / len(rows)
            return any(abs(value(row) - mean) > 1e-4 for row in rows)

        def mult(row: dict) -> float:
            return 1 if row.get("m") is None else row["m"]

        use_solar = varies(lambda row: row["s"])
        use_rhythm = varies(mult)
        x_rows = [[row["p"][candidate], row["d"], *([row["s"]] if use_solar else []),
                   *([mult(row)] if use_rhythm else []), 1] for row in rows]
        y = [row["dT"] for row in rows]
        theta = EmitterDelayEstimator._least_squares(x_rows, y)
        if not theta or not theta[0] > 0:
            return math.inf
        total = 0
        for r, x in enumerate(x_rows):
            fit = 0
            for j, v in enumerate(x):
                fit += v * theta[j]
            e = y[r] - fit
            total += e * e
        return total

    @staticmethod
    def _least_squares(x_rows: list[list[float]], y: list[float]) -> list[float] | None:
        """Normaalvergelijkingen met gedeeltelijke pivotering; None als singulier."""
        n = len(x_rows[0])
        m = [[0.0] * (n + 1) for _ in range(n)]
        for r, x in enumerate(x_rows):
            for i in range(n):
                for j in range(n):
                    m[i][j] += x[i] * x[j]
                m[i][n] += x[i] * y[r]
        scale = max(*(abs(row[i]) for i, row in enumerate(m)), 1e-12)
        for i in range(n):
            pivot = i
            for k in range(i + 1, n):
                if abs(m[k][i]) > abs(m[pivot][i]):
                    pivot = k
            if abs(m[pivot][i]) < 1e-10 * scale:
                return None
            m[i], m[pivot] = m[pivot], m[i]
            for k in range(n):
                if k == i:
                    continue
                factor = m[k][i] / m[i][i]
                for j in range(i, n + 1):
                    m[k][j] -= factor * m[i][j]
        return [row[n] / row[i] for i, row in enumerate(m)]

    def get_diagnostics(self) -> dict:
        return {"delayMinutes": self.get_delay_minutes(), "source": self.get_source(),
                "startMinutes": self._start_minutes, "usableHours": len(self._rows),
                "lastEvaluation": self._last_evaluation}

    def get_state(self) -> dict:
        def rnd(v: float) -> float:
            return js_round(v * 10000) / 10000

        return {
            "version": 1,
            "learnedMinutes": self._learned_minutes,
            "filters": [rnd(f) for f in self._filters] if self._filters else None,
            "last": self._last,
            "current": self._current,
            "rows": [{"hour": row["hour"], "p": [rnd(v) for v in row["p"]], "d": rnd(row["d"]), "s": rnd(row["s"]),
                      "m": rnd(1 if row.get("m") is None else row["m"]), "dT": rnd(row["dT"])} for row in self._rows],
            "hoursSinceEvaluation": self._hours_since_evaluation,
            "evaluationPending": self._evaluation_pending,
            "lastEvaluation": self._last_evaluation,
        }

    def restore_state(self, state: Any) -> bool:
        """Zet een opgeslagen toestand terug; een onbruikbare wordt genegeerd (verse start)."""
        n = len(self.CANDIDATES)
        if not state or not isinstance(state, dict) or state.get("version") != 1 or not isinstance(
                state.get("rows"), list):
            return False

        def row_valid(row: Any) -> bool:
            return (isinstance(row, dict) and isinstance(row.get("p"), list) and len(row["p"]) == n
                    and all(_fin(v) for v in (row.get("hour"), row.get("d"), row.get("s"), row.get("dT"),
                                              *row["p"])))

        if not all(row_valid(row) for row in state["rows"]):
            return False
        filters = state.get("filters")
        if filters and (len(filters) != n or not all(_fin(f) for f in filters)):
            return False
        current = state.get("current")
        if current and (not isinstance(current.get("sums"), list) or len(current["sums"]) != n):
            return False
        learned = state.get("learnedMinutes")
        self._learned_minutes = learned if learned is not None and learned in self.CANDIDATES else None
        self._filters = filters or None
        self._last = state.get("last")
        self._current = current or None
        self._rows = state["rows"][-self.MAX_ROWS:]
        self._hours_since_evaluation = state.get("hoursSinceEvaluation") or 0
        self._evaluation_pending = state.get("evaluationPending") or False
        self._last_evaluation = state.get("lastEvaluation")
        if self._learned_minutes == 0:
            # Geleerd toen 0 nog gekozen kon worden: de bewaarde uren opnieuw beoordelen
            self._learned_minutes = None
            self._evaluation_pending = True
            self._evaluate_stored()
        return True


def _num(value: float) -> str:
    """Een getal zoals JavaScript het in een tekst zet (30, niet 30.0)."""
    return str(int(value)) if float(value).is_integer() else str(value)
