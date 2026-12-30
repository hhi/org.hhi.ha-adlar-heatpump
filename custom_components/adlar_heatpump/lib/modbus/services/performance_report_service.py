"""Port van lib/modbus/services/performance-report-service.ts: het prestatierapport (v3.14.0).

Alleen wat gemeten wordt, krijgt een score: efficiëntie (COP tegen de Carnot-grens van aanvoer- en buitentemperatuur),
het watercircuit tijdens verwarmen en de gezondheid. Gebouw, ontdooien, energie en prijzen zijn ter informatie.
Efficiëntie en watercircuit gebruiken momentopnames van de afgelopen 24 uur uit de opslag van het device.

Bij een storing noemt het rapport de storingen zelf (`adlar_fault_active`), of het aantal als er geen omschrijving is,
zoals de hoofdrepo sinds 3.16.2.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from ...shared import node_compat
from ...shared.js_compat import js_round, js_str, js_to_fixed, js_to_fixed_str
from .performance_report_texts import TRANSLATIONS

CAPS = {
    "inlet": "measure_temperature.inlet",
    "outlet": "measure_temperature.outlet",
    "ambient": "measure_temperature.ambient",
    "discharge": "measure_temperature.exhaust",
    "highPressureSat": "measure_temperature.hp_sat",
    "lowPressureSat": "measure_temperature.lp_sat",
    "condenser": "measure_temperature.inner_coil",
    "compressorFreq": "measure_frequency.compressor_freq",
    "waterTarget": "target_temperature",
}

SAMPLE_STORE_KEY = "performance_report_samples"
SAMPLE_WINDOW_MS = 24 * 60 * 60 * 1000
SAMPLE_MIN_INTERVAL_MS = 50 * 60 * 1000
SAMPLE_MAX_COUNT = 48
CARNOT_BANDS = [(0.45, 95), (0.40, 85), (0.35, 75), (0.30, 60), (0.25, 45)]
CARNOT_FLOOR_SCORE = 25
MIN_LIFT_K = 10
WATER_DELTA_MAX_K = 7
SIGNAL_SHARE = 0.5
DEFROST_USUAL_UP_TO_C = 7
DEFROST_ADVICE_MIN_COUNT = 4
DISCONNECT_ADVICE_ABOVE = 5
SCORABLE_DOMAINS = ("efficiency", "telemetry", "health")
DOMAIN_WEIGHTS = {"efficiency": 2.0, "telemetry": 1.5, "health": 1.5}
_DOMAINS = ("efficiency", "building", "defrost", "energy", "pricing", "telemetry", "health")


def fill(template: str, values: dict[str, Any]) -> str:
    """Vul {placeholders} in; getallen zoals JavaScript ze in een tekst zet."""
    def replace(match: re.Match) -> str:
        key = match.group(1)
        if key not in values:
            return match.group(0)
        value = values[key]
        return value if isinstance(value, str) else js_str(value)
    return re.sub(r"\{(\w+)\}", replace, template)


def mean(values: list[float]) -> float:
    return sum(values) / len(values)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class PerformanceReportService:
    # Capabilities van de driver: lib/aurora3/services/performance_report_service.py zet die zonder druk- en
    # condensortemperaturen
    caps: dict[str, str | None] = CAPS

    def __init__(self, options: dict[str, Any]) -> None:
        self._device = options["device"]
        self._logger: Callable[..., None] = options.get("logger") or (lambda *args: None)
        self._samples: list[dict] = []

    def generate_report(self) -> dict:
        self._logger("PerformanceReportService: Generating performance report...")
        t = TRANSLATIONS.get(self._get_language()) or TRANSLATIONS["en"]
        self._samples = self._update_samples(node_compat.now_ms())
        scores = {
            "efficiency": self._score_efficiency(t),
            "building": self._score_building(t),
            "defrost": self._score_defrost(t),
            "energy": self._score_energy(t),
            "pricing": self._score_pricing(t),
            "telemetry": self._score_telemetry(t),
            "health": self._score_health(t),
        }
        recommendations = self._collect_recommendations(scores, t)
        scored = [(k, scores[k]) for k in SCORABLE_DOMAINS
                  if scores[k]["status"] == "scored" and _is_number(scores[k].get("score"))]
        overall = 0
        if scored:
            total_weight = sum(DOMAIN_WEIGHTS.get(k, 1.0) for k, _ in scored)
            weighted = sum(v["score"] * DOMAIN_WEIGHTS.get(k, 1.0) for k, v in scored)
            overall = js_round(weighted / total_weight)
        rating = self._score_to_rating(overall, t)
        summary = self._generate_summary(overall, rating, len(scored), scores, t)
        report = {"timestamp": node_compat.iso_string(), "overallScore": overall, "scoredDomains": len(scored),
                  "totalDomains": len(SCORABLE_DOMAINS), "rating": rating.upper(), "scores": scores,
                  "recommendations": recommendations, "summary": summary}
        self._logger(f"PerformanceReportService: Report generated — score {overall}, "
                     f"{len(scored)}/{len(SCORABLE_DOMAINS)} domains scored")
        return report

    # ── Momentopnames ──────────────────────────────────────────────────────────

    def _is_heating_now(self) -> bool:
        freq = self._get_cap_num(self.caps["compressorFreq"])
        defrost = self._device.get_capability_value("adlar_state_defrost_state")
        return freq is not None and freq > 0 and defrost is False

    def _take_sample(self, now: int) -> dict | None:
        sample: dict[str, Any] = {"at": now}
        ambient = self._get_cap_num(self.caps["ambient"])
        if ambient is not None:
            sample["ambient"] = ambient
        if self._is_heating_now():
            outlet = self._get_cap_num(self.caps["outlet"])
            inlet = self._get_cap_num(self.caps["inlet"])
            cop = self._get_cap_num("adlar_cop")
            flow = self._get_cap_num("measure_water")
            if cop is not None and cop > 0 and outlet is not None and ambient is not None and outlet - ambient >= MIN_LIFT_K:
                carnot_cop = (outlet + 273.15) / (outlet - ambient)
                sample["carnot"] = js_to_fixed(cop / carnot_cop, 3)
            if outlet is not None and inlet is not None:
                sample["delta"] = js_to_fixed(abs(outlet - inlet), 1)
            if flow is not None:
                sample["flowOk"] = flow > 0
        return sample if len(sample) > 1 else None

    def _update_samples(self, now: int) -> list[dict]:
        get_store_value = getattr(self._device, "get_store_value", None)
        raw = get_store_value(SAMPLE_STORE_KEY) if callable(get_store_value) else None
        stored = [s for s in raw if isinstance(s, dict) and _is_number(s.get("at"))] if isinstance(raw, list) else []
        samples = [s for s in stored if now - s["at"] < SAMPLE_WINDOW_MS and s["at"] <= now]
        current = self._take_sample(now)
        last = samples[-1] if samples else None
        if current and (not last or now - last["at"] >= SAMPLE_MIN_INTERVAL_MS):
            samples.append(current)
        kept = samples[-SAMPLE_MAX_COUNT:]
        set_store_value = getattr(self._device, "set_store_value", None)
        if callable(set_store_value):
            # Meteen (eager), zoals het synchrone deel van setStoreValue in JavaScript
            node_compat.spawn(set_store_value(SAMPLE_STORE_KEY, kept),
                              lambda err: self._logger("PerformanceReportService: Could not store samples:", err),
                              eager=True)
        return kept

    # ── Onderdelen ─────────────────────────────────────────────────────────────

    def _score_efficiency(self, t: dict) -> dict:
        if self._device.get_setting("cop_calculation_enabled") is False:
            return {"status": "disabled", "reason": t["domainNames"]["efficiency"]}
        cop = self._get_cap_num("adlar_cop")
        cop_daily = self._get_cap_num("adlar_cop_daily")
        scop = self._get_cap_num("adlar_scop")
        parts = []
        # 0 betekent dat er niets gemeten is, bijvoorbeeld met de compressor uit
        compressor_off = self._get_cap_num(self.caps["compressorFreq"]) == 0
        if cop is not None and cop > 0 and not compressor_off:
            parts.append(fill(t["detail"]["cop"], {"value": js_to_fixed_str(cop, 1)}))
        if cop_daily is not None and cop_daily > 0:
            parts.append(fill(t["detail"]["cop_daily"], {"value": js_to_fixed_str(cop_daily, 1)}))
        if scop is not None and scop > 0:
            parts.append(fill(t["detail"]["scop"], {"value": js_to_fixed_str(scop, 1)}))
        ratios = [s["carnot"] for s in self._samples if _is_number(s.get("carnot"))]
        if not ratios:
            reason = t["detail"]["no_cop"] if cop is None and cop_daily is None else t["detail"]["not_heating"]
            result = {"status": "unavailable", "reason": reason}
            if parts:
                result["detail"] = ", ".join(parts)
            return result
        ratio = js_to_fixed(mean(ratios), 2)
        band = next((b for b in CARNOT_BANDS if ratio >= b[0]), None)
        score = band[1] if band else CARNOT_FLOOR_SCORE
        detail = ", ".join([fill(t["detail"]["carnot"], {"ratio": js_to_fixed_str(ratio, 2), "n": len(ratios)}),
                            *parts])
        return {"status": "scored", "score": score, "rating": self._score_to_rating(score, t), "detail": detail,
                "carnotRatio": ratio, "samples": len(ratios)}

    def _score_building(self, t: dict) -> dict:
        if self._device.get_setting("adaptive_control_enabled") is False:
            return {"status": "disabled", "reason": t["domainNames"]["building"]}
        ua = self._get_cap_num("adlar_building_ua")
        tau = self._get_cap_num("adlar_building_tau")
        confidence = None
        diag_json = self._device.get_capability_value("building_model_diagnostics")
        if diag_json:
            try:
                import json

                diag = json.loads(diag_json)
                learning = diag.get("learning") if isinstance(diag.get("learning"), dict) else {}
                value = learning.get("confidence")
                if value is None:
                    value = diag.get("confidence")
                if _is_number(value):
                    confidence = value
            except (ValueError, TypeError, AttributeError):
                pass
        if ua is None and tau is None:
            return {"status": "unavailable", "reason": t["detail"]["no_building"]}
        parts = []
        if ua is not None:
            parts.append(fill(t["detail"]["ua"], {"value": js_to_fixed_str(ua, 2)}))
        if tau is not None:
            parts.append(fill(t["detail"]["tau"], {"value": js_to_fixed_str(tau, 1)}))
        profile = self._device.get_setting("building_profile")
        if isinstance(profile, str) and profile:
            parts.append(fill(t["detail"]["profile"], {"value": profile}))
        if confidence is not None:
            parts.append(fill(t["detail"]["confidence"], {"value": js_to_fixed_str(confidence, 0)}))
        if confidence is not None and confidence < 30:
            return {"status": "learning", "reason": fill(t["detail"]["confidence"],
                                                         {"value": js_to_fixed_str(confidence, 0)}),
                    "detail": ", ".join(parts)}
        result: dict[str, Any] = {"status": "informational", "detail": ", ".join(parts)}
        for key, value in (("ua", ua), ("tau", tau), ("confidence", confidence)):
            if value is not None:
                result[key] = value
        return result

    def _score_defrost(self, t: dict) -> dict:
        count = self._get_cap_num("adlar_defrost_count_24h")
        minutes = self._get_cap_num("adlar_defrost_minutes_24h")
        if count is None and minutes is None:
            return {"status": "unavailable", "reason": t["detail"]["no_defrost"]}
        defrost_count = count if count is not None else 0
        defrost_minutes = minutes if minutes is not None else 0
        share = js_round(defrost_minutes / 1440 * 100)
        ambients = [s["ambient"] for s in self._samples if _is_number(s.get("ambient"))]
        ambient_now = self._get_cap_num(self.caps["ambient"])
        ambient24h = js_to_fixed(mean(ambients), 1) if ambients else ambient_now
        result: dict[str, Any] = {
            "status": "informational",
            "detail": fill(t["detail"]["defrost"], {"count": defrost_count, "minutes": js_round(defrost_minutes),
                                                    "share": share}),
            "count": defrost_count, "minutes": defrost_minutes}
        if ambient24h is not None:
            result["ambient24h"] = ambient24h
        return result

    def _score_energy(self, t: dict) -> dict:
        cost_daily = self._get_cap_num("adlar_energy_cost_daily")
        energy_daily = self._get_cap_num("adlar_external_energy_daily")
        power = self._get_cap_num("measure_power")
        if cost_daily is None and energy_daily is None and power is None:
            return {"status": "unavailable", "reason": t["detail"]["no_energy"]}
        parts = []
        if energy_daily is not None:
            parts.append(fill(t["detail"]["energy_today"], {"value": js_to_fixed_str(energy_daily, 1)}))
        if power is not None:
            parts.append(fill(t["detail"]["power_now"], {"value": js_round(power)}))
        if cost_daily is not None:
            parts.append(fill(t["detail"]["cost_today"], {"value": js_to_fixed_str(cost_daily, 2)}))
        return {"status": "informational", "detail": ", ".join(parts)}

    def _score_pricing(self, t: dict) -> dict:
        if self._device.get_setting("price_optimizer_enabled") is False:
            return {"status": "disabled", "reason": t["domainNames"]["pricing"]}
        if not self._check_has_dynamic_pricing():
            return {"status": "unavailable", "reason": t["detail"]["no_dynamic"]}
        current_price = self._get_cap_num("adlar_energy_price_current")
        cost_daily = self._get_cap_num("adlar_energy_cost_daily")
        parts = []
        if current_price is not None:
            parts.append(fill(t["detail"]["price_now"], {"value": js_to_fixed_str(current_price, 4)}))
        if cost_daily is not None:
            parts.append(fill(t["detail"]["cost_today"], {"value": js_to_fixed_str(cost_daily, 2)}))
        parts.append(t["detail"]["dynamic_tariff"])
        return {"status": "informational", "detail": ", ".join(parts)}

    def _score_telemetry(self, t: dict) -> dict:
        deltas = [s["delta"] for s in self._samples if _is_number(s.get("delta"))]
        flows = [s["flowOk"] for s in self._samples if isinstance(s.get("flowOk"), bool)]
        if deltas:
            ok = len([d for d in deltas if d > WATER_DELTA_MAX_K]) / len(deltas) < SIGNAL_SHARE
            water_delta = {"value": js_to_fixed(mean(deltas), 1), "optimal": f"≤ {WATER_DELTA_MAX_K}", "ok": ok,
                           "interpretation": t["telemetry"]["delta_ok"] if ok else t["telemetry"]["delta_high"],
                           "samples": len(deltas)}
        else:
            water_delta = {"informational": True}
        if flows:
            ok = len([f for f in flows if not f]) / len(flows) < SIGNAL_SHARE
            flow_indication = {"ok": ok,
                               "interpretation": t["telemetry"]["flow_ok"] if ok else t["telemetry"]["flow_none"],
                               "samples": len(flows)}
        else:
            flow_indication = {"informational": True}

        heating = self._is_heating_now()
        outlet = self._get_cap_num(self.caps["outlet"])
        ambient = self._get_cap_num(self.caps["ambient"])
        discharge = self._get_cap_num(self.caps["discharge"])
        hp_sat = self._get_cap_num(self.caps["highPressureSat"])
        lp_sat = self._get_cap_num(self.caps["lowPressureSat"])
        condenser = self._get_cap_num(self.caps["condenser"])
        water_target = self._get_cap_num(self.caps["waterTarget"])

        def info(value: float | None) -> dict:
            if heating and value is not None:
                return {"value": js_to_fixed(value, 1), "informational": True,
                        "interpretation": t["telemetry"]["informational"]}
            return {"informational": True}

        def diff(a: float | None, b: float | None) -> float | None:
            return a - b if a is not None and b is not None else None

        supply = info(outlet)
        if "value" in supply and water_target is not None:
            supply["target"] = water_target

        scored = [(water_delta, 1), (flow_indication, 2)]
        measured = [(check, w) for check, w in scored if isinstance(check.get("ok"), bool)]
        telemetry: dict[str, Any] = {
            "status": "unavailable",
            "waterCircuit": {"waterDelta": water_delta, "flowIndication": flow_indication},
            "refrigerantCircuit": {"dischargeSuperHeat": info(diff(discharge, hp_sat)),
                                   "condensationApproach": info(diff(condenser, outlet)),
                                   "pressureTempSpread": info(diff(hp_sat, lp_sat))},
            "operationalEfficiency": {"temperatureLift": info(diff(outlet, ambient)),
                                      "supplyTempOptimality": supply},
        }
        if not measured:
            telemetry["reason"] = t["detail"]["not_heating"]
            return telemetry
        total_weight = sum(w for _, w in measured)
        ok_weight = sum(w for check, w in measured if check["ok"])
        score = js_round(ok_weight / total_weight * 100)
        ok_count = len([1 for check, _ in measured if check["ok"]])
        telemetry.update({"status": "scored", "score": score, "rating": self._score_to_rating(score, t),
                          "detail": fill(t["detail"]["telemetry"], {"ok": ok_count, "n": len(measured),
                                                                     "samples": max(len(deltas), len(flows))})})
        return telemetry

    def _score_health(self, t: dict) -> dict:
        disconnects = self._get_cap_num("adlar_daily_disconnect_count")
        fault = self._device.get_capability_value("adlar_fault")
        connection_active = self._device.get_capability_value("adlar_connection_active")
        score = 100
        dc = disconnects if disconnects is not None else 0
        if dc > 10:
            score -= 30
        elif dc > 5:
            score -= 15
        elif dc > 2:
            score -= 5
        fault_active = self._is_fault_active(fault)
        if fault_active:
            score -= 25
        if connection_active is False:
            score -= 20
        score = max(0, min(100, score))
        # De storingen zelf; zonder omschrijving het aantal
        fault_text = self._fault_text(fault) if fault_active else None
        parts = [fill(t["detail"]["disconnects"], {"count": dc}),
                 fill(t["detail"]["fault"], {"value": fault_text}) if fault_active else t["detail"]["no_fault"]]
        if connection_active is False:
            parts.append(t["detail"]["connection_lost"])
        result: dict[str, Any] = {"status": "scored", "score": score, "rating": self._score_to_rating(score, t),
                                  "detail": ", ".join(parts), "disconnects": dc}
        if fault_active:
            result["fault"] = fault_text
        result["connectionLost"] = connection_active is False
        return result

    def _fault_text(self, fault: Any) -> str:
        active = self._device.get_capability_value("adlar_fault_active")
        if isinstance(active, str) and active.strip():
            return active.strip()
        return js_str(fault) if not isinstance(fault, str) else fault

    # ── Hulpfuncties ───────────────────────────────────────────────────────────

    @staticmethod
    def _is_fault_active(fault: Any) -> bool:
        if fault is None or fault is False or fault == 0 or fault in ("0", "", "none"):
            return False
        return not (isinstance(fault, float) and fault != fault)

    def _get_cap_num(self, capability: str | None) -> float | None:
        if not capability or not self._device.has_capability(capability):
            return None
        value = self._device.get_capability_value(capability)
        if _is_number(value) and value == value and value not in (float("inf"), float("-inf")):
            return value
        return None

    def _get_language(self) -> str:
        lang = self._device.homey.get_language() or "en"
        return lang if lang in TRANSLATIONS else "en"

    @staticmethod
    def _score_to_rating(score: float, t: dict) -> str:
        if score >= 90:
            return t["ratings"]["excellent"]
        if score >= 70:
            return t["ratings"]["good"]
        if score >= 50:
            return t["ratings"]["fair"]
        return t["ratings"]["poor"]

    def _check_has_dynamic_pricing(self) -> bool:
        coordinator = getattr(self._device, "coordinator", None)
        adaptive = coordinator.get_adaptive_control() if coordinator else None
        try:
            return bool(adaptive.has_dynamic_pricing()) if adaptive else False
        except Exception:  # noqa: BLE001 - zoals de try/catch in de hoofdrepo
            return False

    def _collect_recommendations(self, scores: dict, t: dict) -> list[str]:
        recs: list[str] = []
        rec = t["recommendations"]
        if scores["efficiency"]["status"] == "scored":
            s = scores["efficiency"].get("score") or 0
            recs.append(rec["cop_high"] if s >= 95 else (rec["cop_normal"] if s >= 60 else rec["cop_low"]))
        if scores["building"]["status"] == "learning":
            recs.append(rec["building_learning"])
        defrost = scores["defrost"]
        if (defrost["status"] == "informational" and _is_number(defrost.get("count"))
                and defrost["count"] >= DEFROST_ADVICE_MIN_COUNT and _is_number(defrost.get("ambient24h"))
                and defrost["ambient24h"] > DEFROST_USUAL_UP_TO_C):
            recs.append(fill(rec["defrost_frequent"], {"count": defrost["count"], "limit": DEFROST_USUAL_UP_TO_C}))
        water = scores["telemetry"].get("waterCircuit")
        if water and water["flowIndication"].get("ok") is False:
            recs.append(rec["no_flow"])
        if water and water["waterDelta"].get("ok") is False:
            value = water["waterDelta"].get("value")
            recs.append(fill(rec["delta_high"], {"value": "?" if value is None else value}))
        health = scores["health"]
        if health.get("connectionLost") is True:
            recs.append(rec["connection_lost"])
        if isinstance(health.get("fault"), str):
            recs.append(fill(rec["fault_active"], {"fault": health["fault"]}))
        if _is_number(health.get("disconnects")) and health["disconnects"] > DISCONNECT_ADVICE_ABOVE:
            recs.append(fill(rec["disconnect_high"], {"count": health["disconnects"]}))
        return recs

    @staticmethod
    def _generate_summary(overall: int, rating: str, scored: int, scores: dict, t: dict) -> str:
        summary = fill(t["summaryTemplate"], {"rating": rating, "score": overall, "scored": scored,
                                              "total": len(SCORABLE_DOMAINS)})
        not_scored = [t["domainNames"][k] for k in SCORABLE_DOMAINS if scores[k]["status"] == "unavailable"]
        if not_scored:
            summary += fill(t["summaryNotScored"], {"list": ", ".join(not_scored)})
        disabled = [t["domainNames"].get(k, k) for k in _DOMAINS if scores[k]["status"] == "disabled"]
        if disabled:
            summary += fill(t["summaryDisabled"], {"disabled": ", ".join(disabled)})
        return summary
