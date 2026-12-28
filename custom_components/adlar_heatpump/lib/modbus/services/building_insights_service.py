"""Port van lib/modbus/services/building-insights-service.ts: aanbevelingen uit het gebouwmodel.

Vier categorieën, elk met een eigen capability: isolatie, voorverwarmen, warmteopslag en het gebouwprofiel. Elke
50 minuten (en op verzoek) opnieuw beoordeeld; een nieuw inzicht vuurt een flowkaart, met een rustperiode van
12 uur per categorie.

Zoals de hoofdrepo sinds 3.16.2: een verschil in betrouwbaarheid van 10 punten of meer
met de laatste melding van de categorie doorbreekt de rustperiode, en het aanzetten van de inzichten start meteen de
evaluatie elke 50 minuten.
"""
from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from typing import Any

from ..constants_data import DEVICE_CONSTANTS
from ...shared import node_compat
from ...shared.adaptive.building_model_blocking import should_show_blocked
from ...shared.adaptive.building_model_learner import BUILDING_PROFILES
from ...shared.js_compat import js_json_stringify, js_round, js_str, js_to_fixed_str
from ...shared.utils.preheat_calculator import estimate_pre_heat_duration, get_pre_heat_category

CATEGORY_CAPABILITIES = {
    "insulation_performance": "building_insight_insulation",
    "pre_heating": "building_insight_preheating",
    "thermal_storage": "building_insight_thermal_storage",
    "profile_mismatch": "building_insight_profile",
}

_PRE_HEAT_TEXTS = {
    "very_fast_response": {"nl": "Zeer snel (~2 uur voor 2°C)", "en": "Very fast (~2 hours for 2°C)"},
    "fast_response": {"nl": "Snel (~4 uur voor 2°C)", "en": "Fast (~4 hours for 2°C)"},
    "medium_response": {"nl": "Normaal (~8 uur voor 2°C)", "en": "Normal (~8 hours for 2°C)"},
    "slow_response": {"nl": "Langzaam (~16 uur voor 2°C)", "en": "Slow (~16 hours for 2°C)"},
    "very_slow_response": {"nl": "Zeer langzaam (~24 uur voor 2°C)", "en": "Very slow (~24 hours for 2°C)"},
    "extremely_slow_response": {"nl": "Extreem langzaam (~32 uur voor 2°C)",
                                "en": "Extremely slow (~32 hours for 2°C)"},
}
_BUFFER_TEXTS = {"small": {"nl": "Kleine buffer", "en": "Small buffer"},
                 "medium": {"nl": "Gem. buffer", "en": "Med. buffer"},
                 "large": {"nl": "Grote buffer", "en": "Large buffer"}}
_LOSS_TEXTS = {"high": {"nl": "Veel verlies", "en": "High loss"},
               "medium": {"nl": "Gem. verlies", "en": "Med. loss"},
               "low": {"nl": "Weinig verlies", "en": "Low loss"}}

_FATIGUE_PERIOD_MS = 12 * 60 * 60 * 1000
_PRE_HEAT_FATIGUE_MS = 4 * 60 * 60 * 1000
_DELTA_THRESHOLD = 1.5  # °C


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class BuildingInsightsService:
    EVALUATION_INTERVAL_MS = 50 * 60 * 1000  # 10 metingen van 5 minuten

    def __init__(self, config: dict[str, Any]) -> None:
        self._device = config["device"]
        self._building_model = config["buildingModelService"]
        self._adaptive_control = config["adaptiveControlService"]
        self._logger: Callable[..., None] = config.get("logger") or (lambda *args: None)
        self._active_insights: dict[str, dict] = {}
        self._insight_history: list[dict] = []
        self._last_evaluation_time = 0
        self._evaluation_timer: Any = None
        self._settings_saved_timer: Any = None
        self._lock = asyncio.Lock()
        enabled = self._device.get_setting("building_insights_enabled")
        self._enabled = True if enabled is None else enabled
        min_confidence = self._device.get_setting("insights_min_confidence")
        self._min_confidence = 70 if min_confidence is None else min_confidence

    def _get_language(self) -> str:
        return self._device.homey.get_language()

    def _text(self, nl: str, en: str) -> str:
        return nl if self._get_language() == "nl" else en

    # ── Levenscyclus ───────────────────────────────────────────────────────────

    async def initialize(self) -> None:
        async with self._lock:
            await self._initialize()

    async def _initialize(self) -> None:
        self._logger("BuildingInsightsService: Initializing...")
        if not self._enabled:
            self._logger("BuildingInsightsService: Disabled in settings, skipping initialization")
            return
        await self._restore_state()
        await self._evaluate_insights()
        homey = self._device.homey
        self._stop_evaluation_timer()
        self._evaluation_timer = homey.set_interval(lambda: homey.spawn(self._evaluate_logged()),
                                                    self.EVALUATION_INTERVAL_MS)
        self._logger(f"BuildingInsightsService: Initialized successfully "
                     f"(interval: {js_str(self.EVALUATION_INTERVAL_MS / 1000)}s)")

    async def _evaluate_logged(self) -> None:
        try:
            await self.evaluate_insights()
        except Exception as err:  # noqa: BLE001 - zoals de .catch in de hoofdrepo
            self._logger("BuildingInsightsService: Evaluation error:", err)

    def _stop_evaluation_timer(self) -> None:
        if self._evaluation_timer is not None:
            self._device.homey.clear_interval(self._evaluation_timer)
            self._evaluation_timer = None

    async def destroy(self) -> None:
        async with self._lock:
            self._enabled = False
            self._stop_evaluation_timer()
            if self._settings_saved_timer is not None:
                self._device.homey.clear_timeout(self._settings_saved_timer)
                self._settings_saved_timer = None
        self._logger("BuildingInsightsService: Destroyed successfully")

    async def on_settings_changed(self, settings: dict) -> None:
        async with self._lock:
            self._logger("BuildingInsightsService: Settings changed, updating configuration...")
            enabled = settings.get("building_insights_enabled")
            min_confidence = settings.get("insights_min_confidence")
            if isinstance(enabled, bool):
                self._enabled = enabled
            if _finite(min_confidence):
                self._min_confidence = min_confidence
            if not self._enabled:
                self._stop_evaluation_timer()
            elif self._evaluation_timer is None:
                await self._initialize()
            self._evaluate_after_settings_saved()

    def _evaluate_after_settings_saved(self) -> None:
        """Beoordelen met de nieuwe instellingen: Homey bewaart ze pas na on_settings, tot dan geeft get_setting de oude."""
        if not self._enabled or self._settings_saved_timer is not None:
            return
        homey = self._device.homey

        def evaluate() -> None:
            self._settings_saved_timer = None
            homey.spawn(self._evaluate_logged())

        self._settings_saved_timer = homey.set_timeout(evaluate, DEVICE_CONSTANTS["SETTINGS_DEFER_DELAY_MS"])

    # ── Beoordeling ────────────────────────────────────────────────────────────

    async def evaluate_insights(self) -> None:
        async with self._lock:
            await self._evaluate_insights()

    async def _evaluate_insights(self) -> None:
        self._logger("BuildingInsightsService: Evaluating insights...")
        if not self._enabled:
            self._logger("BuildingInsightsService: Disabled, skipping evaluation")
            return
        try:
            diagnostics = await self._building_model.get_diagnostic_status()
            self._logger(f"BuildingInsightsService: Model confidence: {js_str(diagnostics['confidence'])}%")
            if not diagnostics or not _finite(diagnostics.get("confidence")):
                self._logger("BuildingInsightsService: Invalid diagnostics object, skipping evaluation")
                return
        except Exception as err:  # noqa: BLE001
            self._logger("BuildingInsightsService: Building model not ready yet, skipping evaluation:", err)
            return

        diagnostics = await self._building_model.get_diagnostic_status()
        detected = [insight for insight in (
            self._detect_insulation_insights(diagnostics),
            self._detect_pre_heating_insights(diagnostics),
            self._detect_thermal_storage_insights(diagnostics),
            self._detect_profile_mismatch(diagnostics),
        ) if insight]
        self._logger(f"BuildingInsightsService: Detected {len(detected)} insights")

        for insight in self._prioritize_insights(detected):
            previous = self._active_insights.get(insight["category"])
            if previous:
                insight["status"] = previous["status"]
                if "dismissedUntil" in previous:
                    insight["dismissedUntil"] = previous["dismissedUntil"]
            self._active_insights[insight["category"]] = insight
            if self._should_trigger_insight(insight):
                self._update_insight_status(insight)
                await self._trigger_insight_flow_card(insight)
                self._insight_history.append(insight)

        if len(self._insight_history) > 50:
            self._insight_history = self._insight_history[-50:]

        self._last_evaluation_time = node_compat.now_ms()
        await self._update_insight_capabilities()
        await self._persist_state()
        await self._check_pre_heat_threshold(diagnostics)
        self._logger("BuildingInsightsService: Evaluation complete")

    def _get_short_blocked_reason(self, blocking_reason_key: str | None) -> str:
        return self._device.homey.__(blocking_reason_key or "building_model.blocked_prefix")

    def _insight(self, kind: str, category: str, priority: float, confidence: float, text: str,
                 recommendation: str) -> dict:
        now = node_compat.now_ms()
        return {"id": f"{kind}_{now}", "category": category, "priority": priority, "confidence": confidence,
                "detectedAt": now, "insight": text, "recommendation": recommendation, "status": "new"}

    def _blocked_or_learning(self, prefix: str, category: str, diagnostics: dict) -> dict | None:
        """De gemeenschappelijke eerste twee stappen van isolatie, voorverwarmen en warmteopslag."""
        confidence = diagnostics["confidence"]
        if should_show_blocked(diagnostics):
            reason = self._get_short_blocked_reason(diagnostics.get("blockingReasonKey"))
            return self._insight(f"{prefix}_blocked", category, 10, confidence, f"🚫 {reason}", "")
        if confidence < self._min_confidence:
            fixed = js_to_fixed_str(confidence, 1)
            return self._insight(f"{prefix}_learning", category, 10, confidence,
                                 self._text(f"⏳ Aan het leren ({fixed}%)", f"⏳ Learning ({fixed}%)"), "")
        return None

    def _detect_insulation_insights(self, diagnostics: dict) -> dict | None:
        model = self._building_model.get_learner().get_model()
        early = self._blocked_or_learning("insulation", "insulation_performance", diagnostics)
        if early:
            return early
        ua = model["UA"]
        if not _finite(ua) or ua <= 0 or ua > 2.0:
            self._logger("BuildingInsightsService: Invalid UA value for insulation detection:", ua)
            return None
        profile = self._device.get_setting("building_profile") or "average"
        if profile not in BUILDING_PROFILES:
            self._logger("BuildingInsightsService: Invalid building profile:", profile)
            return None
        expected_ua = BUILDING_PROFILES[profile]["UA"]
        confidence = diagnostics["confidence"]
        if ua > expected_ua * 1.5 or ua > 0.5:
            text = self._text("🔴 Hoog verlies • Dak/muren/ramen", "🔴 High loss • Roof/walls/windows")
            return self._insight("insulation_poor", "insulation_performance", 85, confidence, text, text)
        if ua < expected_ua * 0.7:
            text = self._text("✅ Goed geïsoleerd", "✅ Well insulated")
            return self._insight("insulation_good", "insulation_performance", 30, confidence, text, text)
        text = self._text("✅ Binnen verwachting", "✅ Within expectations")
        return self._insight("insulation_average", "insulation_performance", 30, confidence, text, text)

    def _detect_pre_heating_insights(self, diagnostics: dict) -> dict | None:
        model = self._building_model.get_pre_heat_model()  # G19: gemiddelde over de afgelopen dag
        early = self._blocked_or_learning("pre_heating", "pre_heating", diagnostics)
        if early:
            return early
        c, ua = model["C"], model["UA"]
        if not _finite(c) or c <= 0 or c > 100:
            self._logger("BuildingInsightsService: Invalid C value for pre-heating detection:", c)
            return None
        if not _finite(ua) or ua <= 0:
            self._logger("BuildingInsightsService: Invalid UA value (division by zero risk):", ua)
            return None
        tau = c / ua
        if not math.isfinite(tau) or tau < 0.5 or tau > 250:
            self._logger("BuildingInsightsService: Invalid tau calculated for pre-heating:", tau)
            return None
        category = get_pre_heat_category(tau)
        texts = _PRE_HEAT_TEXTS.get(category["category"])
        hours_2 = js_str(category["hoursFor2DegC"])
        recommendation = (texts["nl"] if self._get_language() == "nl" else texts["en"]) if texts else self._text(
            f"~{hours_2} uur voor 2°C", f"~{hours_2} hours for 2°C")

        # G14: de tijd voor 2 °C bij het huidige weer en het gemeten verwarmingsvermogen
        conditions = self._pre_heat_conditions()
        target = self._device.get_capability_value("target_temperature.indoor")
        if conditions and _finite(target):
            hours_now = estimate_pre_heat_duration(tau, target - 2, target, conditions)
            if hours_now < 48:
                hours = max(1, js_round(hours_now))
                outdoor = js_round(conditions["outdoorTemp"])
                recommendation += self._text(f" · bij {outdoor}°C buiten nu ~{hours} uur",
                                             f" · at {outdoor}°C outside now ~{hours} hours")
        return self._insight(f"pre_heating_{category['category']}", "pre_heating", category["priority"],
                             diagnostics["confidence"], recommendation, recommendation)

    def _pre_heat_conditions(self) -> dict | None:
        """``getPreHeatConditions?.() ?? null``."""
        getter = getattr(self._building_model, "get_pre_heat_conditions", None)
        return getter() if getter else None

    def _detect_thermal_storage_insights(self, diagnostics: dict) -> dict | None:
        model = self._building_model.get_learner().get_model()
        early = self._blocked_or_learning("thermal_storage", "thermal_storage", diagnostics)
        if early:
            return early
        c, ua = model["C"], model["UA"]
        if not _finite(c) or c <= 0 or c > 100:
            self._logger("BuildingInsightsService: Invalid C value for thermal storage detection:", c)
            return None
        if not _finite(ua) or ua <= 0:
            self._logger("BuildingInsightsService: Invalid UA value for thermal storage detection:", ua)
            return None
        tau = c / ua
        if not math.isfinite(tau) or tau < 0:
            self._logger("BuildingInsightsService: Invalid tau for thermal storage:", tau)
            return None
        has_dynamic_pricing = self._adaptive_control.has_dynamic_pricing()

        # Matrix van C (buffer) × τ (verlies)
        buffer = "small" if c < 10 else ("medium" if c <= 18 else "large")
        loss = "high" if tau < 12 else ("medium" if tau <= 40 else "low")
        suitable = False
        if buffer == "small" and loss == "high":
            emoji, priority = "🔴", 20
        elif buffer == "small":
            emoji, priority = "🟡", 40
        elif loss == "high":
            emoji, priority = "🟠", 50
        else:
            emoji, priority = "🟢", 75
            suitable = True
        lang = "nl" if self._get_language() == "nl" else "en"
        recommendation = f"{emoji} {_BUFFER_TEXTS[buffer][lang]} • {_LOSS_TEXTS[loss][lang]}"
        if suitable and has_dynamic_pricing:
            priority = 90
        elif suitable:
            recommendation += self._text(" • Voeg dynamische prijzen toe", " • Add dynamic pricing")
        return self._insight(f"thermal_storage_{buffer}_{loss}", "thermal_storage", priority,
                             diagnostics["confidence"], recommendation, recommendation)

    def _detect_profile_mismatch(self, diagnostics: dict) -> dict | None:
        model = self._building_model.get_learner().get_model()
        confidence = diagnostics["confidence"]
        if should_show_blocked(diagnostics):
            reason = self._get_short_blocked_reason(diagnostics.get("blockingReasonKey"))
            return self._insight("profile_blocked", "profile_mismatch", 10, confidence, f"🚫 {reason}", "")
        if confidence < 50:
            active = self._device.get_setting("building_profile") or "average"
            fixed = js_to_fixed_str(confidence, 1)
            return self._insight("profile_learning", "profile_mismatch", 10, confidence, self._text(
                f"🔄 Profiel '{active}' actief — wordt geverifieerd ({fixed}%)",
                f"🔄 Profile '{active}' active — verifying ({fixed}%)"), "")
        c, ua = model["C"], model["UA"]
        if not _finite(c) or c <= 0 or not _finite(ua) or ua <= 0:
            self._logger("BuildingInsightsService: Invalid C or UA for profile mismatch detection")
            return None
        current = self._device.get_setting("building_profile") or "average"
        if current not in BUILDING_PROFILES:
            self._logger("BuildingInsightsService: Invalid current profile for mismatch detection:", current)
            return None
        params = BUILDING_PROFILES[current]
        learned_tau = c / ua
        profile_tau = params["C"] / params["UA"]
        if not math.isfinite(learned_tau) or not math.isfinite(profile_tau) or profile_tau <= 0:
            self._logger("BuildingInsightsService: Invalid tau values for profile mismatch")
            return None
        deviation = abs(learned_tau - profile_tau) / profile_tau
        if deviation > 0.3:
            suggested = self._find_closest_profile(model)
            if suggested == current:
                percent = js_round(deviation * 100)
                text = self._text(f"✅ Profiel '{current}' is passend (τ wijkt {percent}% af)",
                                  f"✅ Profile '{current}' is appropriate (τ deviates {percent}%)")
                return self._insight("profile_matches", "profile_mismatch", 30, confidence, text, text)
            text = self._text(f"🔄 Wijzig naar '{suggested}' profiel", f"🔄 Change to '{suggested}' profile")
            return self._insight("profile_mismatch", "profile_mismatch", 40, confidence, text, text)
        text = self._text(f"✅ Profiel '{current}' past goed", f"✅ Profile '{current}' matches well")
        return self._insight("profile_matches", "profile_mismatch", 30, confidence, text, text)

    @staticmethod
    def _prioritize_insights(insights: list[dict]) -> list[dict]:
        return sorted(insights, key=lambda i: -i["priority"])

    def _should_trigger_insight(self, insight: dict) -> bool:
        now = node_compat.now_ms()
        if insight.get("dismissedUntil") and now < insight["dismissedUntil"]:
            return False
        for notified in reversed(self._insight_history):
            if notified["category"] == insight["category"] and now - notified["detectedAt"] < _FATIGUE_PERIOD_MS:
                return abs(insight["confidence"] - notified["confidence"]) >= 10
        return True

    @staticmethod
    def _update_insight_status(insight: dict) -> None:
        insight["status"] = "active"
        insight.pop("dismissedUntil", None)

    async def _trigger_insight_flow_card(self, insight: dict) -> None:
        flow = self._device.homey.flow
        try:
            if insight["category"] == "profile_mismatch":
                model = self._building_model.get_learner().get_model()
                current = self._device.get_setting("building_profile") or "average"
                params = BUILDING_PROFILES[current]
                learned_tau = model["C"] / model["UA"]
                profile_tau = params["C"] / params["UA"]
                deviation = abs(learned_tau - profile_tau) / profile_tau
                await flow.get_device_trigger_card("building_profile_mismatch").trigger(self._device, {
                    "current_profile": current, "suggested_profile": self._find_closest_profile(model),
                    "tau_learned": learned_tau, "tau_profile": profile_tau,
                    "deviation_percent": js_round(deviation * 100), "confidence": insight["confidence"]})
                self._logger("BuildingInsightsService: Triggered profile_mismatch flow card")
            else:
                await flow.get_device_trigger_card("building_insight_detected").trigger(self._device, {
                    "category": insight["category"], "insight": insight["insight"],
                    "recommendation": insight["recommendation"], "priority": insight["priority"],
                    "confidence": insight["confidence"],
                    "estimated_savings_eur_month": 0,  # v3.4.2: niet meer berekend; blijft voor bestaande flows
                })
                self._logger(f"BuildingInsightsService: Triggered insight_detected flow card for {insight['category']}")
        except Exception as err:  # noqa: BLE001
            self._logger("BuildingInsightsService: Error triggering flow card:", err)

    async def _update_insight_capabilities(self) -> None:
        device = self._device
        try:
            for category, capability in CATEGORY_CAPABILITIES.items():
                if device.has_capability(capability):
                    insight = self._active_insights.get(category)
                    device.set_capability_value(capability, insight["insight"] if insight else "")
                else:
                    self._logger(f"BuildingInsightsService: Capability {capability} not found (migration pending)")
            await self._update_diagnostics_capability()
            total = len(self._active_insights)
            active = sum(1 for i in self._active_insights.values() if i["status"] == "active")
            self._logger(f"BuildingInsightsService: Updated {len(CATEGORY_CAPABILITIES)} category capabilities "
                         f"({total} displayed, {active} triggered flow cards)")
        except Exception as err:  # noqa: BLE001
            self._logger("BuildingInsightsService: Error updating capabilities:", err)

    async def _update_diagnostics_capability(self) -> None:
        if not self._device.has_capability("building_insights_diagnostics"):
            return
        diagnostics = {
            "active_insights": [i for i in self._active_insights.values() if i["status"] == "active"],
            "insight_history": self._insight_history[-10:],
            "settings": {"enabled": self._enabled, "min_confidence": self._min_confidence},
            "last_evaluation": (node_compat.iso_string(self._last_evaluation_time)
                                if self._last_evaluation_time else None),
        }
        self._device.set_capability_value("building_insights_diagnostics", js_json_stringify(diagnostics, 2))

    # ── Voorverwarmadvies ──────────────────────────────────────────────────────

    def _indoor_temperature(self) -> float | None:
        """``adaptiveControl.externalTemperature?.getIndoorTemperature()``."""
        external = self._adaptive_control.get_external_temperature_service()
        return external.get_indoor_temperature() if external else None

    async def _check_pre_heat_threshold(self, diagnostics: dict) -> None:
        """Voorverwarmadvies als het doel meer dan 1,5 °C boven de kamer ligt, hooguit eens per 4 uur."""
        if not self._enabled or diagnostics["confidence"] < self._min_confidence:
            return
        indoor = self._indoor_temperature()
        target = self._device.get_capability_value("target_temperature.indoor")
        if indoor is None or target is None:
            return
        delta = target - indoor
        if delta <= _DELTA_THRESHOLD:
            return
        now = node_compat.now_ms()
        if any(h["category"] == "pre_heating" and now - h["detectedAt"] < _PRE_HEAT_FATIGUE_MS
               for h in self._insight_history):
            return
        self._logger(f"BuildingInsightsService: ΔT={js_to_fixed_str(delta, 1)}°C > {js_str(_DELTA_THRESHOLD)}°C "
                     "threshold, triggering pre-heat recommendation")
        await self._trigger_pre_heat_recommendation()

    async def _trigger_pre_heat_recommendation(self) -> None:
        if not self._enabled:
            return
        model = self._building_model.get_pre_heat_model()
        diagnostics = await self._building_model.get_diagnostic_status()
        if diagnostics["confidence"] < self._min_confidence:
            self._logger("BuildingInsightsService: Insufficient confidence for pre-heat recommendation")
            return
        c, ua = model["C"], model["UA"]
        if not _finite(c) or c <= 0 or not _finite(ua) or ua <= 0:
            self._logger("BuildingInsightsService: Invalid model parameters for pre-heat recommendation")
            return
        tau = c / ua
        if not math.isfinite(tau) or tau < 0.5 or tau > 100:
            self._logger("BuildingInsightsService: Invalid tau for pre-heat recommendation:", tau)
            return
        indoor = self._indoor_temperature()
        target = self._device.get_capability_value("target_temperature.indoor")
        if indoor is None or target is None:
            self._logger("BuildingInsightsService: Missing indoor or target temperature")
            return
        delta = target - indoor
        if delta <= 0.5:
            self._logger("BuildingInsightsService: Already near target, no pre-heat needed")
            return
        hours = estimate_pre_heat_duration(tau, indoor, target, self._pre_heat_conditions())
        if not math.isfinite(hours) or hours < 0.25:
            self._logger("BuildingInsightsService: Pre-heat duration invalid:", hours)
            return
        if hours > 24:
            self._logger(f"BuildingInsightsService: ⚠️ Pre-heat requires {js_to_fixed_str(hours, 0)} hours - "
                         f"very slow building (τ={js_to_fixed_str(tau, 1)}h)")
        try:
            await self._device.homey.flow.get_device_trigger_card("pre_heat_recommendation").trigger(self._device, {
                "duration_hours": js_round(hours * 10) / 10, "temp_rise": js_round(delta * 10) / 10,
                "current_temp": js_round(indoor * 10) / 10, "target_temp": js_round(target * 10) / 10,
                "confidence": diagnostics["confidence"]})
            self._logger(f"BuildingInsightsService: Triggered pre_heat_recommendation: ΔT={js_to_fixed_str(delta, 1)}"
                         f"°C, duration={js_to_fixed_str(hours, 1)}h")
        except Exception as err:  # noqa: BLE001
            self._logger("BuildingInsightsService: Error triggering pre-heat recommendation:", err)

    def _find_closest_profile(self, model: dict) -> str:
        c, ua = model["C"], model["UA"]
        if not _finite(c) or c <= 0 or not _finite(ua) or ua <= 0:
            self._logger("BuildingInsightsService: Invalid model for profile matching, defaulting to average")
            return "average"
        learned_tau = c / ua
        if not math.isfinite(learned_tau) or learned_tau <= 0:
            self._logger("BuildingInsightsService: Invalid learnedTau for profile matching, defaulting to average")
            return "average"
        closest, min_deviation = "average", math.inf
        for name, params in BUILDING_PROFILES.items():
            if not params or not _finite(params.get("C")) or not _finite(params.get("UA")) or params["UA"] <= 0:
                continue
            profile_tau = params["C"] / params["UA"]
            if not math.isfinite(profile_tau) or profile_tau <= 0:
                continue
            deviation = abs(learned_tau - profile_tau)
            if deviation < min_deviation:
                min_deviation, closest = deviation, name
        return closest

    # ── Opslag ─────────────────────────────────────────────────────────────────

    async def _persist_state(self) -> None:
        await self._device.set_store_value("building_insights_state", {
            "activeInsights": list(self._active_insights.values()), "history": self._insight_history[-50:],
            "lastEvaluation": self._last_evaluation_time})
        self._logger("BuildingInsightsService: State persisted")

    async def _restore_state(self) -> None:
        state = self._device.get_store_value("building_insights_state")
        if state:
            self._active_insights = {i["category"]: i for i in state["activeInsights"]}
            self._insight_history = state.get("history") or []
            self._last_evaluation_time = state.get("lastEvaluation") or 0
            self._logger(f"BuildingInsightsService: Restored {len(self._active_insights)} active insights from storage")

    # ── Voor acties en condities (fase 6) ──────────────────────────────────────

    async def force_insight_analysis(self) -> dict:
        self._logger("BuildingInsightsService: Force insight analysis triggered")
        await self.evaluate_insights()
        diagnostics = await self._building_model.get_diagnostic_status()
        count = sum(1 for i in self._active_insights.values() if i["status"] == "active")
        return {"insights_detected": count, "confidence": diagnostics["confidence"]}

    def is_insight_active(self, category: str) -> bool:
        insight = self._active_insights.get(category)
        if not insight or insight["status"] != "active":
            return False
        return not (insight.get("dismissedUntil") and node_compat.now_ms() < insight["dismissedUntil"])

    async def is_confidence_above(self, threshold: Any) -> bool:
        return self.confidence_above(threshold)

    def confidence_above(self, threshold: Any) -> bool:
        """``isConfidenceAbove`` zonder wachten; voor de voorwaarde, die HA synchroon controleert."""
        if not isinstance(threshold, (int, float)) or isinstance(threshold, bool) or threshold < 0 or threshold > 100:
            self._logger("BuildingInsightsService: Invalid confidence threshold for condition:", threshold)
            return False
        try:
            return self._building_model.diagnostic_status()["confidence"] > threshold
        except Exception as err:  # noqa: BLE001
            self._logger("BuildingInsightsService: Error checking confidence:", err)
            return False

    def are_savings_above(self, category: str, threshold: Any) -> bool:
        """v3.4.2: geen schatting in euro's meer; de conditie is vervallen en geeft False."""
        self._logger("BuildingInsightsService: 'savings above' condition is deprecated - no estimate available "
                     f"({category}, threshold {js_str(threshold)})")
        return False

    def get_building_model(self) -> Any:
        return self._building_model
