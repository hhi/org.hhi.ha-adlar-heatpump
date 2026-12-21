"""Port van lib/shared/adaptive/building-model-learner.ts: leert de thermische eigenschappen van het gebouw met
recursieve kleinste kwadraten (RLS): massa C, warmteverlies UA, zonnewinst g en interne winst P_int.

Fysisch model: dT/dt = (1/C) × [P_verwarming − UA×(T_in − T_out) + g×Zon + P_int]

RLS: y = Xᵀ × θ met y = dT/dt, X = [P_verwarming, (T_out − T_in), Zon_kW, 1] en θ = [1/C, UA/C, g/C, P_int/C].
"""
from __future__ import annotations

import math
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

from ..js_compat import js_is_finite_number as _fin
from ..js_compat import js_to_fixed_str as _fixed
from ..utils.time_format import get_zoned_hour

BuildingProfileType = Literal["light", "average", "heavy", "passive"]

BUILDING_PROFILES: dict[str, dict[str, float]] = {
    "light": {"C": 7, "UA": 0.35, "g": 0.4, "pInt": 0.3},
    "average": {"C": 15, "UA": 0.3, "g": 0.5, "pInt": 0.3},
    "heavy": {"C": 20, "UA": 0.25, "g": 0.4, "pInt": 0.35},
    "passive": {"C": 30, "UA": 0.05, "g": 0.6, "pInt": 0.25},
}
"""Gebouwprofielen naar bouwwijze en isolatie: C (kWh/°C), UA (kW/°C), g, P_int (kW, daggemiddelde)."""


def get_p_int_multiplier(hour: int) -> float:
    """Factor op P_int naar het uur van de dag: 's nachts (23–6) 0,4, overdag (6–18) 1,0, 's avonds 1,8. Eén bron
    voor leren, advies en weergave."""
    if hour >= 23 or hour < 6:
        return 0.4
    if 6 <= hour < 18:
        return 1.0
    return 1.8


def get_dynamic_p_int(hour: int, base_p_int: float) -> float:
    return base_p_int * get_p_int_multiplier(hour)


def _num(value: float) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _sign(x: float) -> float:
    if x != x:
        return math.nan
    return 1.0 if x > 0 else (-1.0 if x < 0 else 0.0)


def _to_exponential(value: float, digits: int) -> str:
    """``value.toExponential(digits)``: exponent zonder voorloopnullen (1.23e-5)."""
    mantissa, exponent = f"{value:.{digits}e}".split("e")
    return f"{mantissa}e{'+' if int(exponent) >= 0 else '-'}{abs(int(exponent))}"


class BuildingModelLearner:
    _MEASUREMENT_BOUNDS = {
        "dT_dt_max": 10.0, "pHeating_min": 0.0, "pHeating_max": 20.0, "tIndoor_min": 5.0, "tIndoor_max": 35.0,
        "tOutdoor_min": -25.0, "tOutdoor_max": 50.0, "solarRadiation_max": 1200.0,
    }
    WINDOW = {"WINDOW_MINUTES": 60, "MAX_GAP_MINUTES": 7.5}
    """dT/dt over de laatste 60 minuten geaccepteerde metingen, invoer tijdgewogen over hetzelfde venster. Een gat
    van meer dan één gemist monster of interrupt_window() begint een nieuw venster."""
    LAMBDA = {"MIN": 0.9985, "MAX": 0.9995, "DEFAULT": 0.999}
    EMITTER_FILTER = {"MAX_MINUTES": 360, "RESET_GAP_MINUTES": 60}
    EMITTER_RESTART = {"MIN_JUMP_MINUTES": 60, "SUSPECT_C": 39.5, "SUSPECT_TAU_HOURS": 500, "SUSPECT_PINT_KW": 1.0}
    BOUNDED_STEP = {"AFTER_CONSECUTIVE_REVERTS": 12, "BISECTION_STEPS": 40}
    PREDICTION_ERROR = {"WINDOW_HOURS": 24, "MIN_RESIDUALS": 12}
    RLS_COVARIANCE = {"INITIAL": 100, "P_FLOOR": 0.0001, "P_CEILING": 1.0, "TRACE_MAX": 4.0,
                      "TRACE_HEALTHY_MIN": 4 * 0.0001}
    _THETA_BOUNDS = {
        "theta0_min": 1 / 40, "theta0_max": 1 / 5, "tau_min": 1.25, "tau_max": 800, "ua_min": 0.03, "ua_max": 1.5,
        "g_c_min": 0.2 / 40, "g_c_max": 0.8 / 5, "pint_c_min": 0.1 / 40, "pint_c_max": 0.6 / 5,
    }

    @staticmethod
    def forgetting_factor_migration(value: Any) -> float | None:
        """Vervanging voor een opgeslagen vergeetfactor buiten het bereik van de instelling, of None als geldig."""
        if not _fin(value):
            return None
        lam = BuildingModelLearner.LAMBDA
        return lam["DEFAULT"] if value < lam["MIN"] or value > lam["MAX"] else None

    @staticmethod
    def _theta_violations(theta: list[float]) -> list[str]:
        """Eén controle op de grenzen voor bijwerken en terugzetten; één melding per overschreden grens."""
        b = BuildingModelLearner._THETA_BOUNDS
        violations: list[str] = []

        def outside(value: float, low: float, high: float) -> bool:
            return not (low <= value <= high)

        if outside(theta[0], b["theta0_min"], b["theta0_max"]):
            violations.append(f"C {_fixed(1 / theta[0], 2)} kWh/°C outside [{_num(1 / b['theta0_max'])}, "
                              f"{_num(1 / b['theta0_min'])}]")
        if not theta[1] > 0:
            violations.append(f"θ[1] (UA/C) {_num(theta[1])} not positive")
        else:
            tau = 1 / theta[1]
            if outside(tau, b["tau_min"], b["tau_max"]):
                violations.append(f"τ {_fixed(tau, 1)}h outside [{b['tau_min']}, {b['tau_max']}]")
            if theta[0] > 0:
                ua = theta[1] / theta[0]
                if outside(ua, b["ua_min"], b["ua_max"]):
                    violations.append(f"UA {_fixed(ua, 3)} kW/°C outside [{b['ua_min']}, {b['ua_max']}]")
        if outside(theta[2], b["g_c_min"], b["g_c_max"]):
            violations.append(f"θ[2] (g/C) {_fixed(theta[2], 6)} outside [{_fixed(b['g_c_min'], 6)}, "
                              f"{_fixed(b['g_c_max'], 6)}]")
        if outside(theta[3], b["pint_c_min"], b["pint_c_max"]):
            violations.append(f"θ[3] (P_int/C) {_fixed(theta[3], 6)} outside [{_fixed(b['pint_c_min'], 6)}, "
                              f"{_fixed(b['pint_c_max'], 6)}]")
        return violations

    @staticmethod
    def _largest_valid_fraction(start: list[float], step: list[float]) -> float:
        """Grootste deel α ∈ [0, 1] van de stap waarbij θ binnen de grenzen blijft (bisectie; het geldige gebied is
        convex)."""
        lo, hi = 0.0, 1.0
        for _ in range(BuildingModelLearner.BOUNDED_STEP["BISECTION_STEPS"]):
            mid = (lo + hi) / 2
            if not BuildingModelLearner._theta_violations([v + mid * step[i] for i, v in enumerate(start)]):
                lo = mid
            else:
                hi = mid
        return lo

    def __init__(self, config: dict[str, Any]) -> None:
        profile_name = config.get("buildingProfile")
        profile = BUILDING_PROFILES[profile_name] if profile_name else BUILDING_PROFILES["average"]
        self._theta = [1 / profile["C"], profile["UA"] / profile["C"], profile["g"] / profile["C"],
                       profile["pInt"] / profile["C"]]
        self._base_p_int = profile["pInt"]
        self._enable_dynamic_p_int = bool(config.get("enableDynamicPInt") or False)
        self._time_zone = config.get("timeZone") or "UTC"
        delay = config.get("emitterDelayMinutes")
        self._emitter_delay_minutes = self._clamp_emitter_delay(0 if delay is None else delay)
        self._legacy_state = False
        cov = config["initialCovariance"]
        self._p = [[cov if i == j else 0 for j in range(4)] for i in range(4)]
        self._sample_count = 0
        self._last_measurement: dict | None = None
        self._min_samples_for_confidence = config["minSamplesForConfidence"]
        self._logger: Callable[..., None] = config.get("logger") or (lambda *args: None)
        self._consecutive_reverts = 0
        self._total_reverts = 0
        self._rate_limit_activations = 0
        self._bounded_steps = 0
        self._window: list[dict] = []
        self._window_interrupted = False
        self._residuals: list[dict] = []
        self._current_timestamp = 0

        lam = self.LAMBDA
        configured = config.get("forgettingFactor") if _fin(config.get("forgettingFactor")) else lam["DEFAULT"]
        self._lambda = min(lam["MAX"], max(lam["MIN"], configured))
        if self._lambda != configured:
            self._logger(f"BuildingModelLearner: forgetting factor {config.get('forgettingFactor')} clamped to "
                         f"{self._lambda} (valid: {lam['MIN']} - {lam['MAX']})")
        self._logger(f"BuildingModelLearner: Initialized with profile {profile_name or 'average'} "
                     f"(C={_num(profile['C'])}, UA={profile['UA']}, g={profile['g']}, P_int={profile['pInt']})")

    def add_measurement(self, measured: dict) -> None:
        """Nieuwe meting toevoegen en het model met RLS bijwerken; dT/dt over de laatste 60 minuten."""
        failure = self._validate_measurement(measured)
        if failure:
            self._logger("BuildingModelLearner: ⚠️ INVALID MEASUREMENT - skipping, window restarts")
            self._logger(f"  Reason: {failure}")
            self.interrupt_window()
            return

        # Vanaf hier is het vermogen de warmte die de kamer bereikt (gefilterd)
        data = {**measured, "pHeating": self._filter_emitter_power(measured)}

        if self._sample_count == 0 or self._last_measurement is None:
            self._last_measurement = data
            self._window = [data]
            self._window_interrupted = False
            self._sample_count += 1
            self._logger(f"BuildingModelLearner: First measurement stored (count was {self._sample_count - 1})")
            return

        dt = (data["timestamp"] - self._last_measurement["timestamp"]) / 3600000
        if dt <= 0:
            self._logger("BuildingModelLearner: Invalid time delta, skipping measurement")
            return

        window_minutes, max_gap = self.WINDOW["WINDOW_MINUTES"], self.WINDOW["MAX_GAP_MINUTES"]
        if self._window_interrupted or dt * 60 > max_gap:
            reason = ("Window interrupted" if self._window_interrupted
                      else f"Time gap {_fixed(dt * 60, 1)}min > {max_gap}min")
            self._logger(f"BuildingModelLearner: {reason} — measurement stored as new reference point")
            self._last_measurement = data
            self._window = [data]
            self._window_interrupted = False
            return

        # Sprong in het laatste deelinterval boven de dT/dt-grens is een sensorfout, geen gebouwfysica
        step_rate = (data["tIndoor"] - self._last_measurement["tIndoor"]) / dt
        if abs(step_rate) > self._MEASUREMENT_BOUNDS["dT_dt_max"]:
            self._logger("BuildingModelLearner: ⚠️ INVALID MEASUREMENT - skipping, window restarts")
            self._logger(f"  Reason: Temperature change rate too high: {_fixed(step_rate, 2)}°C/h "
                         f"(max: ±{self._MEASUREMENT_BOUNDS['dT_dt_max']})")
            self.interrupt_window()
            return

        if not self._window:  # na terugzetten: verder vanaf het teruggezette referentiepunt
            self._window = [self._last_measurement]
        self._window.append(data)
        window_ms = window_minutes * 60000
        while len(self._window) > 2 and data["timestamp"] - self._window[1]["timestamp"] >= window_ms:
            self._window.pop(0)

        self._last_measurement = data
        self._sample_count += 1

        span_ms = data["timestamp"] - self._window[0]["timestamp"]
        if span_ms >= window_ms:
            # Tijdgewogen invoer over het venster, waarde aan het begin van elk deelinterval
            x = [0.0, 0.0, 0.0, 0.0]
            for j in range(len(self._window) - 1):
                sample = self._window[j]
                weight = (self._window[j + 1]["timestamp"] - sample["timestamp"]) / span_ms
                x[0] += sample["pHeating"] * weight
                x[1] += (sample["tOutdoor"] - sample["tIndoor"]) * weight
                x[2] += ((sample.get("solarRadiation") or 0) / 1000) * weight
                x[3] += self.p_int_multiplier_at(sample["timestamp"]) * weight
            dt_dt = (data["tIndoor"] - self._window[0]["tIndoor"]) / (span_ms / 3600000)
            if abs(dt_dt) <= self._MEASUREMENT_BOUNDS["dT_dt_max"]:
                self._current_timestamp = data["timestamp"]
                self._update_rls(x, dt_dt)
        elif len(self._window) == 2:
            self._logger(f"BuildingModelLearner: Window filling ({window_minutes} min needed before the next update)")

        if self._sample_count % 100 == 0:
            model = self.get_model()
            self._logger(f"BuildingModelLearner: {self._sample_count} samples - C={_fixed(model['C'], 1)} kWh/°C, "
                         f"UA={_fixed(model['UA'], 2)} kW/°C, confidence={_fixed(model['confidence'], 0)}%")

    def _record_residual(self, error: float) -> None:
        cutoff = self._current_timestamp - self.PREDICTION_ERROR["WINDOW_HOURS"] * 3600000
        self._residuals.append({"timestamp": self._current_timestamp, "error": error})
        while self._residuals and self._residuals[0]["timestamp"] < cutoff:
            self._residuals.pop(0)

    def get_prediction_rmse_24h(self) -> float | None:
        """RMSE (°C/h) van de a-priorivoorspelfouten over de laatste 24 uur; alleen diagnose."""
        if len(self._residuals) < self.PREDICTION_ERROR["MIN_RESIDUALS"]:
            return None
        total = 0
        for r in self._residuals:
            total += r["error"] * r["error"]
        return math.sqrt(total / len(self._residuals))

    def _filter_emitter_power(self, data: dict) -> float:
        """Eerste-ordefilter van het gemeten vermogen met de afgiftevertraging."""
        previous = self._last_measurement
        if self._emitter_delay_minutes <= 0 or not previous or not _fin(previous.get("pHeating")):
            return data["pHeating"]
        gap_minutes = (data["timestamp"] - previous["timestamp"]) / 60000
        if not gap_minutes > 0 or gap_minutes > self.EMITTER_FILTER["RESET_GAP_MINUTES"]:
            return data["pHeating"]
        alpha = 1 - math.exp(-gap_minutes / self._emitter_delay_minutes)
        return previous["pHeating"] + alpha * (data["pHeating"] - previous["pHeating"])

    @classmethod
    def _clamp_emitter_delay(cls, minutes: Any) -> float:
        if not _fin(minutes):
            return 0
        return min(cls.EMITTER_FILTER["MAX_MINUTES"], max(0, minutes))

    def set_emitter_delay(self, minutes: float) -> None:
        """Een nieuwe vertraging geldt vanaf de volgende meting, zonder reset."""
        nxt = self._clamp_emitter_delay(minutes)
        if nxt == self._emitter_delay_minutes:
            return
        self._logger(f"BuildingModelLearner: emitter delay {_num(self._emitter_delay_minutes)} → {_num(nxt)} min")
        self._emitter_delay_minutes = nxt

    def apply_emitter_delay(self, minutes: float, profile_type: str) -> str | None:
        """Nieuwe vertraging toepassen; zachte reset naar het profiel bij een sprong van minstens een uur, of als een
        toestand van vóór 3.7.0 tegen de grenzen zit. Geeft de reden van een herstart, of None."""
        nxt = self._clamp_emitter_delay(minutes)
        jump = abs(nxt - self._emitter_delay_minutes) >= self.EMITTER_RESTART["MIN_JUMP_MINUTES"]
        suspect = self._legacy_state and self._is_pinned()
        self._legacy_state = False
        self.set_emitter_delay(nxt)
        if not jump and not suspect:
            return None
        self.soft_reset(profile_type)
        return "jump" if jump else "legacy_suspect"

    def _is_pinned(self) -> bool:
        r = self.EMITTER_RESTART
        c = 1 / self._theta[0]
        tau = 1 / self._theta[1] if self._theta[1] > 0 else math.inf
        p_int = self._theta[3] * c
        return c >= r["SUSPECT_C"] or tau > r["SUSPECT_TAU_HOURS"] or p_int > r["SUSPECT_PINT_KW"]

    def get_emitter_delay(self) -> float:
        return self._emitter_delay_minutes

    def interrupt_window(self) -> None:
        """De volgende geaccepteerde meting begint een nieuw venster (bij elk monster dat een poort tegenhoudt)."""
        self._window = []
        self._window_interrupted = True

    def _validate_measurement(self, data: dict) -> str | None:
        b = self._MEASUREMENT_BOUNDS
        if data["pHeating"] < b["pHeating_min"] or data["pHeating"] > b["pHeating_max"]:
            return (f"Heating power out of bounds: {_fixed(data['pHeating'], 2)}kW "
                    f"(valid: {_num(b['pHeating_min'])}-{_num(b['pHeating_max'])})")
        if data["tIndoor"] < b["tIndoor_min"] or data["tIndoor"] > b["tIndoor_max"]:
            return (f"Indoor temperature out of bounds: {_fixed(data['tIndoor'], 1)}°C "
                    f"(valid: {_num(b['tIndoor_min'])}-{_num(b['tIndoor_max'])})")
        if data["tOutdoor"] < b["tOutdoor_min"] or data["tOutdoor"] > b["tOutdoor_max"]:
            return (f"Outdoor temperature out of bounds: {_fixed(data['tOutdoor'], 1)}°C "
                    f"(valid: {_num(b['tOutdoor_min'])}-{_num(b['tOutdoor_max'])})")
        solar = data.get("solarRadiation")
        if solar is not None and (solar < 0 or solar > b["solarRadiation_max"]):
            return (f"Solar radiation out of bounds: {_fixed(solar, 0)}W/m² "
                    f"(valid: 0-{_num(b['solarRadiation_max'])})")
        return None

    def p_int_multiplier_at(self, timestamp: float) -> float:
        """Factor op P_int voor de RLS-invoer (1,0 als dynamische P_int uit staat); uren in de tijdzone van HA."""
        if not self._enable_dynamic_p_int:
            return 1.0
        hour = math.floor(get_zoned_hour(datetime.fromtimestamp(timestamp / 1000, tz=UTC), self._time_zone))
        return get_dynamic_p_int(hour, self._base_p_int) / self._base_p_int

    def _update_rls(self, x: list[float], y: float) -> None:
        """RLS met constante vergeetfactor: K = P·X/(λ + Xᵀ·P·X), θ += K·(y − Xᵀ·θ), P bijgewerkt (Joseph-vorm)."""
        lam = self._lambda
        prediction = self._dot(x, self._theta)
        self._record_residual(y - prediction)
        if self._sample_count % 100 == 0:
            self._logger(f"BuildingModelLearner: λ={_fixed(lam, 4)} (error={_fixed(abs(y - prediction), 3)}°C/h)")

        px = [self._dot(row, x) for row in self._p]
        denominator = lam + self._dot(x, px)
        k = [v / denominator for v in px]
        error = y - prediction
        theta_previous = list(self._theta)
        step = [kv * error for kv in k]
        self._theta = [v + step[i] for i, v in enumerate(self._theta)]

        violations = self._theta_violations(self._theta)
        stuck = (bool(violations)
                 and self._consecutive_reverts >= self.BOUNDED_STEP["AFTER_CONSECUTIVE_REVERTS"]
                 and not self._theta_violations(theta_previous))
        if stuck:
            alpha = self._largest_valid_fraction(theta_previous, step)
            self._theta = [v + alpha * step[i] for i, v in enumerate(theta_previous)]
            self._bounded_steps += 1
            self._logger(f"BuildingModelLearner: Bounded step (α={_fixed(alpha, 3)}) after "
                         f"{self._consecutive_reverts} reverts in a row — {'; '.join(violations)}")
        elif violations:
            b = self._THETA_BOUNDS
            tau_estimate = 1 / self._theta[1] if self._theta[1] != 0 else math.inf
            self._logger("BuildingModelLearner: ⚠️ RLS DIVERGENCE DETECTED - reverting theta")
            for violation in violations:
                self._logger(f"  ❌ {violation}")
            self._logger(f"  Candidate: C {_fixed(1 / self._theta[0], 2) if self._theta[0] else 'Infinity'} kWh/°C, "
                         f"UA {_fixed(self._theta[1] / self._theta[0], 3) if self._theta[0] else 'Infinity'} kW/°C, "
                         f"θ[2] {_fixed(self._theta[2], 6)}, θ[3] {_fixed(self._theta[3], 6)}")
            self._logger(f"  τ estimate: {_fixed(tau_estimate, 1)}h [valid: {b['tau_min']} - {b['tau_max']}]")
            self._logger("  Action: Reverted to previous theta, kept P matrix for uncertainty tracking")
            self._theta = theta_previous
            self._consecutive_reverts += 1
            self._total_reverts += 1
            return

        self._consecutive_reverts = 0

        # Elke θ-component hoogstens 5 % per monster
        max_ratio = 0.05
        rate_limited = False
        for i in range(4):
            max_change = abs(theta_previous[i]) * max_ratio
            actual = self._theta[i] - theta_previous[i]
            if abs(actual) > max_change and max_change > 0:
                self._theta[i] = theta_previous[i] + _sign(actual) * max_change
                rate_limited = True
        if rate_limited:
            self._rate_limit_activations += 1
        if rate_limited and self._sample_count % 10 == 0:
            self._logger(f"BuildingModelLearner: Rate-limited θ changes (max 5%/sample), "
                         f"C={_fixed(1 / self._theta[0], 1)} kWh/°C")

        # P volgt de stap die θ werkelijk zette: K_eff = s ⊙ K en de Joseph-vorm
        # P⁺ = [(I − K_eff·Xᵀ)·P·(I − K_eff·Xᵀ)ᵀ + λ·K_eff·K_effᵀ] / λ
        k_eff = []
        for i, kv in enumerate(k):
            if step[i] == 0:
                k_eff.append(kv)
            else:
                taken = (self._theta[i] - theta_previous[i]) / step[i]
                k_eff.append(kv * max(0, min(1, taken)))
        a = [[(1 if i == j else 0) - val for j, val in enumerate(row)] for i, row in enumerate(self._outer(k_eff, x))]
        ap = self._matmul(a, self._p)
        apat = [[self._dot(row, a_row) for a_row in a] for row in ap]
        kkt = self._outer(k_eff, k_eff)
        updated = [[(val + lam * kkt[i][j]) / lam for j, val in enumerate(row)] for i, row in enumerate(apat)]
        self._p = self._project_covariance(updated)

    @classmethod
    def _project_covariance(cls, p: list[list[float]]) -> list[list[float]]:
        """P symmetrisch maken en de eigenwaarden begrenzen tot [P_FLOOR, P_CEILING]."""
        floor, ceiling = cls.RLS_COVARIANCE["P_FLOOR"], cls.RLS_COVARIANCE["P_CEILING"]
        n = len(p)
        values, vectors = cls._symmetric_eigen(p)
        clamped = [max(floor, min(ceiling, v)) for v in values]
        out = [[0.0] * n for _ in range(n)]
        for i in range(n):
            for j in range(n):
                total = 0
                for k in range(n):
                    total += vectors[i][k] * clamped[k] * vectors[j][k]
                out[i][j] = total
        return out

    @staticmethod
    def _symmetric_eigen(p: list[list[float]]) -> tuple[list[float], list[list[float]]]:
        """Eigenwaarden en -vectoren (kolommen) van het symmetrische deel (cyclische Jacobi)."""
        n = len(p)
        a = [[(x + p[j][i]) / 2 for j, x in enumerate(row)] for i, row in enumerate(p)]
        v = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
        for _ in range(60):
            off = 0
            for i in range(n):
                for j in range(i + 1, n):
                    off += a[i][j] * a[i][j]
            if off < 1e-24:
                break
            for pi in range(n):
                for q in range(pi + 1, n):
                    if abs(a[pi][q]) < 1e-300:
                        continue
                    theta = (a[q][q] - a[pi][pi]) / (2 * a[pi][q])
                    t = _sign(theta if theta == theta and theta != 0 else 1) / (abs(theta) + math.sqrt(theta * theta + 1))
                    c = 1 / math.sqrt(t * t + 1)
                    s = t * c
                    for k in range(n):
                        akp, akq = a[k][pi], a[k][q]
                        a[k][pi] = c * akp - s * akq
                        a[k][q] = s * akp + c * akq
                    for k in range(n):
                        apk, aqk = a[pi][k], a[q][k]
                        a[pi][k] = c * apk - s * aqk
                        a[q][k] = s * apk + c * aqk
                    for k in range(n):
                        vkp, vkq = v[k][pi], v[k][q]
                        v[k][pi] = c * vkp - s * vkq
                        v[k][q] = s * vkp + c * vkq
        return [a[i][i] for i in range(n)], v

    def get_model(self) -> dict:
        c = 1 / self._theta[0]
        ua = self._theta[1] * c
        return {"C": c, "UA": ua, "g": self._theta[2] * c, "pInt": self._theta[3] * c,
                "tau": c / ua if ua != 0 else math.inf, "confidence": self._calculate_confidence()}

    def predict_temperature(self, current_indoor: float, future_outdoor: float, future_solar: float,
                            heating_power: float, hours_ahead: float) -> float:
        """Binnentemperatuur over N uur: T(t) = T_eq + (T_0 − T_eq) × exp(−t/τ)."""
        model = self.get_model()
        heat_balance = heating_power + (model["g"] * (future_solar / 1000)) + model["pInt"]
        equilibrium = future_outdoor + heat_balance / model["UA"]
        return current_indoor + (equilibrium - current_indoor) * (1 - math.exp(-hours_ahead / model["tau"]))

    def _calculate_confidence(self) -> float:
        """Zekerheid uit het aantal monsters (met logaritmische bonus, hoogstens 15 %) en de spoor van P."""
        base = min(self._sample_count / self._min_samples_for_confidence, 1.0)
        bonus = (0.05 * math.log(self._sample_count / self._min_samples_for_confidence)
                 if self._sample_count > self._min_samples_for_confidence else 0)
        coverage = min(base + bonus, 1.15)
        trace = 0
        for i, row in enumerate(self._p):
            trace += row[i]
        covariance_confidence = max(0, min(1, 1 - trace / (2 * self.RLS_COVARIANCE["TRACE_MAX"])))
        return min(max(coverage * covariance_confidence * 100, 0), 100)

    def soft_reset(self, profile_type: str) -> None:
        """Zachte overgang naar een gebouwprofiel: θ naar het profiel, P naar 50, aantal monsters gehalveerd, laatste
        meting bewaard."""
        profile = BUILDING_PROFILES[profile_type]
        old_c = 1 / self._theta[0]
        old_count = self._sample_count
        self._theta = [1 / profile["C"], profile["UA"] / profile["C"], profile["g"] / profile["C"],
                       profile["pInt"] / profile["C"]]
        self._p = [[50 if i == j else 0 for j in range(4)] for i in range(4)]
        self._sample_count = self._sample_count // 2
        self._base_p_int = profile["pInt"]
        self._consecutive_reverts = 0
        self._residuals = []
        self._logger(f"BuildingModelLearner: Soft reset to profile '{profile_type}' (C: {_fixed(old_c, 1)} → "
                     f"{_num(profile['C'])}, samples: {old_count} → {self._sample_count})")

    def set_forgetting_factor(self, value: Any) -> None:
        lam = self.LAMBDA
        configured = value if _fin(value) else lam["DEFAULT"]
        self._lambda = min(lam["MAX"], max(lam["MIN"], configured))
        self._logger(f"BuildingModelLearner: forgetting factor set to {self._lambda}")

    def set_dynamic_p_int(self, enabled: bool, profile_type: str, soft_reset: bool = True) -> bool:
        """Dynamische P_int aan/uit; θ[3] verandert van betekenis, dus een zachte reset. True als gewijzigd."""
        if self._enable_dynamic_p_int == enabled:
            return False
        self._enable_dynamic_p_int = enabled
        if soft_reset:
            self.soft_reset(profile_type)
        return True

    def get_state(self) -> dict:
        return {
            "theta": self._theta, "P": self._p, "sampleCount": self._sample_count,
            "lastMeasurement": self._last_measurement, "basePInt": self._base_p_int,
            "enableDynamicPInt": self._enable_dynamic_p_int, "consecutiveReverts": self._consecutive_reverts,
            "totalReverts": self._total_reverts, "rateLimitActivations": self._rate_limit_activations,
            "boundedSteps": self._bounded_steps, "emitterDelayMinutes": self._emitter_delay_minutes,
        }

    def get_excitation_diagnostics(self) -> dict:
        return {"consecutiveReverts": self._consecutive_reverts, "totalReverts": self._total_reverts,
                "rateLimitActivations": self._rate_limit_activations, "boundedSteps": self._bounded_steps}

    def restore_state(self, state: dict) -> dict:
        """Toestand terugzetten met dezelfde grenscontrole als tijdens het leren; geeft de uitkomst expliciet."""
        valid = True
        errors: list[str] = []
        theta = state.get("theta")
        if isinstance(theta, list) and len(theta) == 4:
            violations = self._theta_violations(theta)
            if violations:
                errors.extend(violations)
                valid = False
        else:
            errors.append("theta array missing or wrong size")
            valid = False

        initial = self.RLS_COVARIANCE["INITIAL"]
        p = state.get("P")
        if isinstance(p, list) and len(p) == 4 and isinstance(p[0], list) and len(p[0]) == 4:
            trace = 0
            for i, row in enumerate(p):
                trace += row[i]
            if trace > 4 * initial or trace <= 0:
                errors.append(f"P matrix trace={_fixed(trace, 1)} (valid: 0 < trace ≤ {4 * initial})")
                valid = False
        else:
            errors.append("P matrix missing or wrong dimensions")
            valid = False

        if not valid:
            self._logger("⚠️ BuildingModelLearner: CORRUPT STATE DETECTED - rejecting restore")
            self._logger("   Validation errors:")
            for err in errors:
                self._logger(f"   - {err}")
            self._logger("   Using DEFAULT state instead (resetting to fresh start)")
            self._sample_count = 0
            self._last_measurement = None
            self._window = []
            self._window_interrupted = False
            self._residuals = []
            self._logger("   ✅ State restore prevented corruption - learning will restart from sample 0")
            return {"restored": False, "reasons": errors, "covarianceProjected": False}

        self._theta = theta
        min_eigen = min(self._symmetric_eigen(p)[0])
        projected = min_eigen < self.RLS_COVARIANCE["P_FLOOR"] * (1 - 1e-6)
        if projected:
            self._p = self._project_covariance(p)
            self._logger("BuildingModelLearner: Restored P was not positive semi-definite (min eigenvalue "
                         f"{_to_exponential(min_eigen, 2)}) — projected")
        else:
            self._p = p
        self._sample_count = state["sampleCount"]
        self._last_measurement = state.get("lastMeasurement")
        self._window = []
        self._window_interrupted = False
        self._residuals = []
        self._base_p_int = 0.3 if state.get("basePInt") is None else state["basePInt"]
        # De instelling is leidend: enableDynamicPInt uit de toestand wordt niet teruggezet
        self._consecutive_reverts = state.get("consecutiveReverts") or 0
        self._total_reverts = state.get("totalReverts") or 0
        self._rate_limit_activations = state.get("rateLimitActivations") or 0
        self._bounded_steps = state.get("boundedSteps") or 0
        # Een toestand van vóór 3.7.0 is zonder filter geleerd (vertraging 0)
        self._legacy_state = "emitterDelayMinutes" not in state or state["emitterDelayMinutes"] is None
        delay = state.get("emitterDelayMinutes")
        self._emitter_delay_minutes = self._clamp_emitter_delay(0 if delay is None else delay)
        self._logger(f"BuildingModelLearner: Restored VALID state with {self._sample_count} samples")
        return {"restored": True, "reasons": [], "covarianceProjected": projected}

    @staticmethod
    def _dot(a: list[float], b: list[float]) -> float:
        total = 0
        for i, val in enumerate(a):
            total += val * b[i]
        return total

    @staticmethod
    def _outer(a: list[float], b: list[float]) -> list[list[float]]:
        return [[ai * bi for bi in b] for ai in a]

    @staticmethod
    def _matmul(a: list[list[float]], b: list[list[float]]) -> list[list[float]]:
        result = []
        for row in a:
            out_row = []
            for j in range(len(b[0])):
                total = 0
                for k, val in enumerate(row):
                    total += val * b[k][j]
                out_row.append(total)
            result.append(out_row)
        return result
