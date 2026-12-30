"""Port van lib/tuya/services/flow-card-manager-service.ts: de run listeners van de Tuya-flowkaarten.

Zoals bij Modbus (besluit D, docs/plan.md) worden triggers apparaattriggers, voorwaarden apparaatvoorwaarden en
acties acties van de koppeling; deze service registreert de run listeners op de kaarten van ``homey.flow``.

In Homey zijn flowkaarten één per app: één device (de "registrar") registreert de listeners en elke listener zoekt
zijn device op via ``args.device``. In de vertaallaag heeft elk device een eigen ``homey.flow``; de registrar geldt
daarom per ``homey.flow``. Homey kent één device per driver, dus de registrar is altijd het eigen device.

De eenvoudige acties en voorwaarden (``set_*``, ``fault_active`` enz.) staan in ``lib/tuya/flow_helpers.py`` (in
Homey ``app.ts``). De invoeracties ``receive_external_*`` gebruiken de handlers van de Modbus-port met de verschillen
van Tuya (``TuyaExternalDataActions``).

Anders dan in de hoofdrepo, zoals bij de Modbus-port: voorwaarden zijn synchroon (Home Assistant controleert een
voorwaarde synchroon; de eenmalige melding van ``savings_above`` wordt gestart, niet afgewacht), en
``calculate_preheat_time`` weigert een tijd zonder minuten of buiten 00:00–23:59.
"""
from __future__ import annotations

import math
import weakref
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from ...modbus.services.external_data_actions import ExternalDataActions
from ...modbus.services.flow_card_manager_service import FlowCardManagerService as _ModbusFlowCardManager
from ...shared import node_compat
from ...shared.deprecated_card_notice import (
    SAVINGS_ABOVE_NOTICE_MESSAGE_KEY,
    SAVINGS_ABOVE_NOTICE_STORE_KEY,
    notify_once,
)
from ...shared.error_types import TuyaErrorCategorizer
from ...shared.js_compat import js_json_stringify, js_number, js_or, js_str, js_to_fixed, js_to_fixed_str
from ...shared.utils.preheat_calculator import estimate_pre_heat_duration
from ...shared.utils.time_format import format_hour_minute, next_local_time, resolve_homey_timezone
from .performance_report_service import PerformanceReportService

INSIGHT_CATEGORIES = ("insulation_performance", "pre_heating", "thermal_storage", "profile_mismatch")

Args = dict[str, Any]


class TuyaExternalDataActions(ExternalDataActions):
    """De invoerhandlers van Tuya: ontdooien is DPS 33, en alleen het debiet houdt hier een tijdstip van ontvangst bij."""

    DEFROST_CAPABILITY = "adlar_state_defrost_state"

    def _register_received(self, capability: str) -> None:
        """Vermogen en buitentemperatuur hebben hun eigen tijdstip van ontvangst."""
        if capability == "adlar_external_flow":
            self._device.register_external_flow_received()


def _js_default(value: Any, default: Any) -> Any:
    return default if value is None else value


def _js_type(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    return "null" if value is None else "object"


def _strict_equal(a: Any, b: Any) -> bool:
    return _js_type(a) == _js_type(b) and a == b


def _js_less(a: Any, b: Any) -> bool:
    """`a < b`: twee teksten op tekstvolgorde, anders als getallen (met NaN is het altijd false)."""
    if isinstance(a, str) and isinstance(b, str):
        return a < b
    x, y = js_number(a), js_number(b)
    return not (math.isnan(x) or math.isnan(y)) and x < y


def _compare(current: Any, target: Any, kind: Any, equal: Callable[[Any, Any], bool]) -> bool:
    if kind == "equal":
        return equal(current, target)
    if kind == "greater":
        return _js_less(target, current)
    if kind == "less":
        return _js_less(current, target)
    return False


class FlowCardManagerService:
    # De registrar per homey.flow (in Homey één voor de hele app)
    _registrars: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

    def __init__(self, options: dict[str, Any]) -> None:
        self._device = options["device"]
        self._logger: Callable[..., None] = options.get("logger") or (lambda *args: None)
        self._on_external_power_data = options.get("onExternalPowerData") or _noop
        self._on_external_prices_data = options.get("onExternalPricesData") or _noop
        self._building_insights = options.get("buildingInsightsService")
        self._flow_card_listeners: dict[str, Any] = {}
        self._is_initialized = False
        self._initialization_retry_timer: Any = None
        self._daily_report_timer: Any = None
        self._hourly_score_interval: Any = None
        self._init_report_scheduled = False
        self._init_report_timeout: Any = None
        self._report_ready_trigger_card: Any = None

    @property
    def _homey(self) -> Any:
        return self._device.homey

    def _resolve_device(self, args: Any) -> Any:
        """Het device van de kaart (`args.device`); zonder dat argument het eigen device."""
        candidate = args.get("device") if isinstance(args, dict) else None
        return candidate if candidate is not None else self._device

    @staticmethod
    def _coordinator_of(device: Any) -> Any:
        return getattr(device, "coordinator", None)

    def _building_insights_of(self, device: Any) -> Any:
        coordinator = self._coordinator_of(device)
        insights = coordinator.get_building_insights() if coordinator is not None else None
        return insights if insights is not None else self._building_insights

    # ── Starten en bijwerken ───────────────────────────────────────────────────

    async def initialize(self) -> None:
        self._logger("FlowCardManagerService: Initializing flow cards")
        try:
            await self.update_flow_cards()
            self._is_initialized = True
            self._logger("FlowCardManagerService: Flow cards initialized successfully")
        except Exception as err:  # noqa: BLE001 - zoals de hoofdrepo (update_flow_cards vangt zelf alles af)
            categorized = TuyaErrorCategorizer.categorize(err, "Initializing flow cards")
            self._logger("FlowCardManagerService: Error initializing flow cards:", categorized.user_message)
            if categorized.retryable:
                self._logger("FlowCardManagerService: Will retry flow card initialization in 5 seconds")
                self._initialization_retry_timer = self._homey.set_timeout(
                    lambda: self._homey.spawn(self.initialize()), 5000)

    async def update_flow_cards(self, capabilities_with_data: list[str] | None = None) -> None:  # noqa: ARG002
        # De hoofdrepo slaat dit over zolang Homey nog geen drivers heeft; in de vertaallaag is dat er altijd
        try:
            flow = self._homey.flow
            registrar = self._registrars.get(flow)
            if registrar is None or registrar is self:
                self._registrars[flow] = self
                self._unregister_all_flow_cards()
                self._register_action_based_condition_cards()
                if self._building_insights:
                    self._register_building_insights_cards()
                self._register_external_data_action_cards()
                self._register_performance_report_card()
            else:
                self._logger("FlowCardManagerService: Flow card listeners already registered app-wide by another "
                             "device — skipping registration")
            # Per device, ook als een ander device de kaarten registreerde
            self._schedule_performance_report_timers()
            self._logger("FlowCardManagerService: Flow cards updated successfully")
        except Exception as err:  # noqa: BLE001
            self._logger("FlowCardManagerService: Error updating flow cards:", err)

    # ── Voorwaarden ────────────────────────────────────────────────────────────

    def _register_condition(self, card_id: str, listener: Callable[[Args], bool]) -> None:
        self._flow_card_listeners[card_id] = \
            self._homey.flow.get_condition_card(card_id).register_run_listener(listener)

    def _energy_optimizer(self, args: Args) -> Any:
        log = self._logger
        coordinator = self._coordinator_of(self._resolve_device(args))
        if coordinator is None:
            log("FlowCardManagerService: Adaptive control not available")
            return None
        adaptive = coordinator.get_adaptive_control()
        if not adaptive:
            log("FlowCardManagerService: Adaptive control service not available")
            return None
        optimizer = adaptive.get_energy_price_optimizer()
        if not optimizer:
            log("FlowCardManagerService: Energy price optimizer not available")
            return None
        return optimizer

    def _register_action_based_condition_cards(self) -> None:  # noqa: C901, PLR0915 - één lijst kaarten, zoals de hoofdrepo
        try:
            log = self._logger

            def cap(args: Args, capability: str) -> Any:
                return self._resolve_device(args).get_capability_value(capability)

            def device_power_is(args: Args) -> bool:
                log("FlowCardManagerService: Device power condition triggered", {"args": args})
                return cap(args, "onoff") == (args.get("state") == "on")

            def near(margin: float) -> Callable[[Any, Any], bool]:
                return lambda a, b: abs(js_number(a) - js_number(b)) < margin

            def target_temperature_is(args: Args) -> bool:
                log("FlowCardManagerService: Target temperature condition triggered", {"args": args})
                return _compare(js_or(cap(args, "target_temperature"), 0), js_or(args.get("temperature"), 0),
                                args.get("comparison"), near(0.5))

            def hotwater_temperature_is(args: Args) -> bool:
                log("FlowCardManagerService: Hot water temperature condition triggered", {"args": args})
                return _compare(js_or(cap(args, "adlar_hotwater"), 0), js_or(args.get("temperature"), 0),
                                args.get("comparison"), near(1))

            def equals(capability: str, arg: str, what: str) -> Callable[[Args], bool]:
                def check(args: Args) -> bool:
                    log(f"FlowCardManagerService: {what} condition triggered", {"args": args})
                    return _strict_equal(cap(args, capability), args.get(arg))
                return check

            def compared(capability: str, arg: str, what: str) -> Callable[[Args], bool]:
                def check(args: Args) -> bool:
                    log(f"FlowCardManagerService: {what} condition triggered", {"args": args})
                    return _compare(js_or(cap(args, capability), 0), js_or(args.get(arg), 0),
                                    args.get("comparison"), _strict_equal)
                return check

            def cop_efficiency_check(args: Args) -> bool:
                log("FlowCardManagerService: COP efficiency check triggered", {"args": args})
                cop = js_or(cap(args, "adlar_cop"), 0)
                threshold = js_or(args.get("threshold"), 2.0)
                if js_or(cap(args, "measure_frequency.compressor_strength"), 0) == 0:
                    log("FlowCardManagerService: COP check skipped - compressor idle")
                    return False
                return cop > threshold

            def cop_above(capability: str, default: float, what: str) -> Callable[[Args], bool]:
                def check(args: Args) -> bool:
                    log(f"FlowCardManagerService: {what} COP check triggered", {"args": args})
                    cop = js_or(cap(args, capability), 0)
                    threshold = js_or(args.get("threshold"), default)
                    if cop == 0:
                        log(f"FlowCardManagerService: {what} COP check skipped - insufficient data")
                        return False
                    return cop > threshold
                return check

            def cop_trend_analysis(args: Args) -> bool:
                log("FlowCardManagerService: COP trend analysis triggered", {"args": args})
                rolling = self._resolve_device(args).get_rolling_cop_calculator()
                if not rolling:
                    log("FlowCardManagerService: RollingCOPCalculator not available")
                    return False
                hours = js_or(args.get("hours"), 24)
                analysis = rolling.get_trend_analysis(hours)
                if not analysis:
                    log("FlowCardManagerService: COP trend analysis skipped - insufficient data")
                    return False
                log("FlowCardManagerService: COP trend analysis result", {
                    "hours": hours, "trend": analysis["trend"], "strength": analysis["strength"],
                    "trendKey": analysis["trendKey"]})
                return analysis["trend"] == _js_default(args.get("trend"), "improving")

            def price_in_cheapest_hours(args: Args) -> bool:
                log("FlowCardManagerService: Price in cheapest hours condition triggered", {"args": args})
                optimizer = self._energy_optimizer(args)
                if not optimizer:
                    return False
                hours = js_or(args.get("hours"), 4)
                block = optimizer.find_cheapest_block(hours)
                if not block:
                    log("FlowCardManagerService: No cheapest block found - insufficient price data")
                    return False
                now = node_compat.now_ms()
                start = block["startTime"].timestamp() * 1000
                end = block["endTime"].timestamp() * 1000
                in_block = start <= now < end
                log("FlowCardManagerService: Price in cheapest hours result", {
                    "hours": hours, "blockStart": node_compat.iso_string(start),
                    "blockEnd": node_compat.iso_string(end), "avgPrice": block.get("avgPrice"),
                    "isInBlock": in_block})
                return in_block

            def price_trend_is(args: Args) -> bool:
                log("FlowCardManagerService: Price trend is condition triggered", {"args": args})
                optimizer = self._energy_optimizer(args)
                if not optimizer:
                    return False
                hours = js_or(args.get("hours"), 6)
                expected = js_or(args.get("trend"), "stable")
                analysis = optimizer.calculate_price_trend(hours)
                if not analysis:
                    log("FlowCardManagerService: No trend analysis available - insufficient price data")
                    return False
                if analysis["confidence"] <= 0.5:
                    log("FlowCardManagerService: Trend confidence too low",
                        {"confidence": analysis["confidence"], "threshold": 0.5})
                    return False
                match = analysis["trend"] == expected
                log("FlowCardManagerService: Price trend is result", {
                    "hours": hours, "expectedTrend": expected, "actualTrend": analysis["trend"],
                    "slope": analysis["slope"], "confidence": analysis["confidence"], "trendsMatch": match})
                return match

            def price_vs_daily_average(args: Args) -> bool:
                log("FlowCardManagerService: Price vs daily average condition triggered", {"args": args})
                optimizer = self._energy_optimizer(args)
                if not optimizer:
                    return False
                margin = js_or(args.get("margin"), 10)
                now = node_compat.now_ms()
                if not optimizer.get_current_price(now):
                    log("FlowCardManagerService: No current price available")
                    return False
                deviation = optimizer.get_deviation_from_average(now, 6)
                if not deviation:
                    log("FlowCardManagerService: Insufficient price data for daily average", {"required": 6})
                    return False
                percent = deviation["deviationPercent"]
                meets_margin = abs(percent) >= margin
                is_below = percent < 0
                result = is_below and meets_margin
                log("FlowCardManagerService: Price vs daily average result", {
                    "currentPrice": deviation["current"], "dailyAverage": deviation["average"],
                    "deviationPercent": js_to_fixed_str(percent, 2), "margin": margin, "meetsMargin": meets_margin,
                    "isBelow": is_below, "result": result})
                return result

            for card_id, listener in (
                ("device_power_is", device_power_is),
                ("target_temperature_is", target_temperature_is),
                ("hotwater_temperature_is", hotwater_temperature_is),
                ("heating_mode_is", equals("adlar_enum_mode", "mode", "Heating mode")),
                ("work_mode_is", equals("adlar_enum_work_mode", "mode", "Work mode")),
                ("water_mode_is", compared("adlar_enum_water_mode", "mode", "Water mode")),
                ("capacity_setting_is", equals("adlar_enum_capacity_set", "capacity", "Capacity setting")),
                ("heating_curve_is", equals("adlar_enum_countdown_set", "curve", "Heating curve")),
                ("volume_setting_is", compared("adlar_enum_volume_set", "level", "Volume setting")),
                ("cop_efficiency_check", cop_efficiency_check),
                ("daily_cop_above_threshold", cop_above("adlar_cop_daily", 2.5, "Daily")),
                ("monthly_cop_above_threshold", cop_above("adlar_cop_monthly", 3.0, "Monthly")),
                ("cop_trend_analysis", cop_trend_analysis),
                ("price_in_cheapest_hours", price_in_cheapest_hours),
                ("price_trend_is", price_trend_is),
                ("price_vs_daily_average", price_vs_daily_average),
            ):
                self._register_condition(card_id, listener)
            log("FlowCardManagerService: Action-based condition cards registered")
        except Exception as err:  # noqa: BLE001
            self._logger("FlowCardManagerService: Error registering action-based condition cards:", err)

    # ── Gebouwinzichten ────────────────────────────────────────────────────────

    def _register_building_insights_cards(self) -> None:
        if not self._building_insights:
            self._logger("FlowCardManagerService: Building Insights service not available, skipping cards")
            return
        try:
            async def force_insight_analysis(args: Args) -> dict:
                self._logger("FlowCardManagerService: Force insight analysis action triggered")
                insights = self._building_insights_of(self._resolve_device(args))
                if not insights:
                    raise RuntimeError("Building Insights service not available")
                result = await insights.force_insight_analysis()
                self._logger(f"FlowCardManagerService: Force analysis complete - {js_str(result['insights_detected'])}"
                             f" insights at {js_str(result['confidence'])}% confidence")
                return result

            self._flow_card_listeners["force_insight_analysis"] = self._homey.flow.get_action_card(
                "force_insight_analysis").register_run_listener(force_insight_analysis)
            self._flow_card_listeners["calculate_preheat_time"] = self._homey.flow.get_action_card(
                "calculate_preheat_time").register_run_listener(self._calculate_preheat_time)

            def unavailable() -> bool:
                self._logger("FlowCardManagerService: Building Insights service not available, returning false")
                return False

            def insight_is_active(args: Args) -> bool:
                category = args.get("category")
                self._logger("FlowCardManagerService: Insight is active condition triggered", {"category": category})
                if not self._building_insights:
                    return unavailable()
                if category not in INSIGHT_CATEGORIES:
                    self._logger(f'FlowCardManagerService: Unknown insight category "{js_str(category)}"')
                    return False
                active = self._building_insights.is_insight_active(category)
                self._logger(f"FlowCardManagerService: Insight {category} is {'active' if active else 'not active'}")
                return active

            def confidence_above(args: Args) -> bool:
                threshold = args.get("threshold")
                self._logger("FlowCardManagerService: Confidence above condition triggered", {"threshold": threshold})
                if not self._building_insights:
                    return unavailable()
                is_above = self._building_insights.confidence_above(threshold)
                self._logger(f"FlowCardManagerService: Confidence is {'above' if is_above else 'below'} "
                             f"{js_str(threshold)}%")
                return is_above

            def savings_above(args: Args) -> bool:
                category, threshold = args.get("category"), args.get("threshold")
                self._logger("FlowCardManagerService: Savings above condition triggered",
                             {"category": category, "threshold": threshold})
                # v3.13.1: altijd false; één melding per device (gestart, niet afgewacht)
                node_compat.spawn(
                    notify_once(self._device, SAVINGS_ABOVE_NOTICE_STORE_KEY, SAVINGS_ABOVE_NOTICE_MESSAGE_KEY),
                    lambda err: self._logger("FlowCardManagerService: Failed to send the savings_above notice",
                                             {"error": str(err)}))
                if not self._building_insights:
                    return unavailable()
                if category not in INSIGHT_CATEGORIES:
                    self._logger(f'FlowCardManagerService: Unknown savings category "{js_str(category)}"')
                    return False
                is_above = self._building_insights.are_savings_above(category, threshold)
                self._logger(f"FlowCardManagerService: Savings for {category} are "
                             f"{'above' if is_above else 'below'} €{js_str(threshold)}/month")
                return is_above

            self._register_condition("insight_is_active", insight_is_active)
            self._register_condition("confidence_above", confidence_above)
            self._register_condition("savings_above", savings_above)
            self._logger("FlowCardManagerService: Building Insights flow cards registered (4 actions + 3 conditions)")
        except Exception as err:  # noqa: BLE001
            self._logger("FlowCardManagerService: Error registering Building Insights flow cards:", err)

    async def _calculate_preheat_time(self, args: Args) -> dict:
        self._logger("FlowCardManagerService: Calculate pre-heat time action triggered", {
            "target_indoor_temp": args.get("target_indoor_temp"), "target_clock_time": args.get("target_clock_time")})
        device = self._resolve_device(args)
        if not self._building_insights_of(device):
            raise RuntimeError("Building Insights service not available")
        coordinator = self._coordinator_of(device)
        adaptive = coordinator.get_adaptive_control() if coordinator is not None else None
        building_model = adaptive.get_building_model_service() if adaptive else None
        if not building_model:
            raise RuntimeError("Building model service not available")
        confidence = building_model.get_learner().get_model()["confidence"]
        model = building_model.get_pre_heat_model()
        tau = model["C"] / model["UA"]
        external = adaptive.get_external_temperature_service() if adaptive else None
        indoor = js_or(external.get_indoor_temperature() if external else None, None)
        if indoor is None:
            raise ValueError("No indoor temperature available")
        hour, minute = _ModbusFlowCardManager._parse_clock_time(js_str(args.get("target_clock_time")))  # noqa: SLF001
        target = js_number(args.get("target_indoor_temp"))
        delta = target - indoor
        if delta <= 0:
            return {"start_time": "Now", "duration_hours": 0, "suggested_setpoint_boost": 0, "confidence": confidence}
        get_conditions = getattr(building_model, "get_pre_heat_conditions", None)
        duration = estimate_pre_heat_duration(tau, indoor, target, get_conditions() if callable(get_conditions) else None)
        if not math.isfinite(duration) or duration < 0:
            raise ValueError("Unable to calculate pre-heat time")
        zone = resolve_homey_timezone(self._homey)
        now = datetime.fromtimestamp(node_compat.now_ms() / 1000, UTC)
        target_time = next_local_time(hour, minute, zone, now)
        start = datetime.fromtimestamp(target_time.timestamp() - duration * 3600, UTC)
        start_now = start.timestamp() * 1000 <= node_compat.now_ms()
        start_text = "Now" if start_now else format_hour_minute(start, zone)
        if start_now:
            self._logger(f"FlowCardManagerService: Pre-heat start time {format_hour_minute(start, zone)} has passed, "
                         "start now")
        boost = min(3.0, max(1.0, delta * 0.5))
        self._logger(f"FlowCardManagerService: Pre-heat calculation - start: {start_text}, duration: "
                     f"{js_to_fixed_str(duration, 1)}h, boost: {js_to_fixed_str(boost, 1)}°C")
        return {"start_time": start_text, "duration_hours": js_to_fixed(duration, 1),
                "suggested_setpoint_boost": js_to_fixed(boost, 1), "confidence": confidence}

    # ── Prestatierapport ───────────────────────────────────────────────────────

    def _register_performance_report_card(self) -> None:
        try:
            async def generate(args: Args) -> dict:
                self._logger("FlowCardManagerService: Generate performance report action triggered")
                return await self._generate_and_store_report(self._resolve_device(args))

            self._flow_card_listeners["generate_performance_report"] = self._homey.flow.get_action_card(
                "generate_performance_report").register_run_listener(generate)
            self._logger("FlowCardManagerService: Performance Report action card registered")
        except Exception as err:  # noqa: BLE001
            self._logger("FlowCardManagerService: Error registering Performance Report cards:", err)

    def _schedule_performance_report_timers(self) -> None:
        try:
            self._report_ready_trigger_card = self._homey.flow.get_device_trigger_card("performance_report_ready")
            if self._daily_report_timer is None:
                self._schedule_daily_report_timer(self._report_ready_trigger_card)
            if self._hourly_score_interval is None:
                def hourly() -> None:
                    node_compat.spawn(self.refresh_performance_report_silently(), lambda err: self._logger(
                        "FlowCardManagerService: Hourly silent refresh failed:", err))

                self._hourly_score_interval = self._homey.set_interval(hourly, 60 * 60 * 1000)
                self._logger("FlowCardManagerService: Hourly performance score update scheduled")
            if not self._init_report_scheduled:
                self._init_report_scheduled = True

                def init_report() -> None:
                    node_compat.spawn(self.refresh_performance_report_silently(), lambda err: self._logger(
                        "FlowCardManagerService: Init silent refresh failed:", err))
                    self._init_report_timeout = None

                self._init_report_timeout = self._homey.set_timeout(init_report, 2 * 60 * 1000)
                self._logger("FlowCardManagerService: Init performance report scheduled in 2 minutes")
        except Exception as err:  # noqa: BLE001
            self._logger("FlowCardManagerService: Error scheduling performance report timers:", err)

    async def refresh_performance_report_silently(self) -> None:
        try:
            await self._generate_and_store_report()
            self._logger("FlowCardManagerService: Performance report refreshed silently")
        except Exception as err:  # noqa: BLE001
            self._logger("FlowCardManagerService: Silent report refresh failed:", err)

    async def _generate_and_store_report(self, device: Any = None) -> dict:
        device = self._device if device is None else device
        report = PerformanceReportService({"device": device, "logger": self._logger}).generate_report()
        report_json = js_json_stringify(report)
        if device.has_capability("adlar_performance_score"):
            device.set_capability_value("adlar_performance_score", report["overallScore"])
        if device.has_capability("adlar_performance_report"):
            device.set_capability_value("adlar_performance_report", report_json)
        self._logger(f"FlowCardManagerService: Performance report generated — score {report['overallScore']}, "
                     f"{report['scoredDomains']}/{report['totalDomains']} domains")
        return {"overall_score": report["overallScore"], "rating": report["rating"], "summary": report["summary"],
                "recommendations": "\n".join(report["recommendations"]), "report_json": report_json}

    def _schedule_daily_report_timer(self, trigger_card: Any, start: datetime | None = None) -> None:
        """Elke dag om 23:00 lokale tijd; de volgende keer wordt elke dag opnieuw berekend (zomertijd)."""
        if self._daily_report_timer is not None:
            self._homey.clear_timeout(self._daily_report_timer)
            self._daily_report_timer = None
        now = node_compat.now_ms()
        start = datetime.fromtimestamp(now / 1000, UTC) if start is None else start
        next_report = next_local_time(23, 0, resolve_homey_timezone(self._homey), start)
        next_ms = next_report.timestamp() * 1000
        delay = max(0, next_ms - now)
        self._logger(f"FlowCardManagerService: Daily report scheduled in {js_to_fixed_str(delay / 3600000, 1)}h "
                     f"({node_compat.iso_string(next_ms)})")

        async def fire() -> None:
            try:
                tokens = await self._generate_and_store_report()
                if trigger_card is not None and callable(getattr(trigger_card, "trigger", None)):
                    await trigger_card.trigger(self._device, tokens)
                    self._logger("FlowCardManagerService: Daily performance report trigger fired")
            except Exception as err:  # noqa: BLE001
                self._logger("FlowCardManagerService: Error firing daily report trigger:", err)

        def on_timer() -> None:
            self._schedule_daily_report_timer(
                trigger_card, datetime.fromtimestamp(max(next_ms, node_compat.now_ms()) / 1000, UTC))
            self._homey.spawn(fire())

        self._daily_report_timer = self._homey.set_timeout(on_timer, delay)

    # ── Invoeracties ───────────────────────────────────────────────────────────

    def _actions_for(self, args: Args) -> TuyaExternalDataActions:
        """De handlers voor het gekozen device, met de callbacks van deze service (zoals de hoofdrepo)."""
        return TuyaExternalDataActions(self._resolve_device(args), self._logger,
                                       on_external_power_data=self._on_external_power_data,
                                       on_external_prices_data=self._on_external_prices_data)

    def _register_external_data_action_cards(self) -> None:
        try:
            def card(card_id: str, arg: str, method: str) -> None:
                async def run(args: Args) -> bool:
                    await getattr(self._actions_for(args), method)(args.get(arg))
                    return True

                self._flow_card_listeners[card_id] = \
                    self._homey.flow.get_action_card(card_id).register_run_listener(run)

            card("receive_external_power_data", "power_value", "receive_external_power_data")
            card("receive_external_flow_data", "flow_value", "receive_external_flow_data")
            card("receive_external_ambient_data", "temperature_value", "receive_external_ambient_data")
            card("receive_external_indoor_temperature", "temperature_value", "receive_external_indoor_temperature")
            card("receive_external_energy_prices", "prices_json", "receive_external_energy_prices")
            card("receive_external_wind_data", "wind_speed", "receive_external_wind_data")
            card("receive_external_solar_power", "power_value", "receive_external_solar_power")
            card("receive_external_solar_radiation", "radiation_value", "receive_external_solar_radiation")
            self._logger("FlowCardManagerService: External data action cards registered (8 cards)")
        except Exception as err:  # noqa: BLE001
            self._logger("FlowCardManagerService: Error registering external data action cards:", err)

    # ── Levensloop ─────────────────────────────────────────────────────────────

    def _unregister_all_flow_cards(self) -> None:
        for card_id, card in self._flow_card_listeners.items():
            unregister = getattr(card, "unregister", None)
            if callable(unregister):
                unregister()
                self._logger(f"Unregistered flow card: {card_id}")
        self._flow_card_listeners.clear()
        self._logger("All flow card listeners unregistered")

    def get_registered_flow_cards(self) -> list[str]:
        return list(self._flow_card_listeners)

    def get_initialization_status(self) -> bool:
        return self._is_initialized

    def destroy(self) -> None:
        self._logger("FlowCardManagerService: Destroying service")
        if self._initialization_retry_timer is not None:
            self._homey.clear_timeout(self._initialization_retry_timer)
            self._initialization_retry_timer = None
        if self._hourly_score_interval is not None:
            self._homey.clear_interval(self._hourly_score_interval)
            self._hourly_score_interval = None
        if self._daily_report_timer is not None:
            self._homey.clear_timeout(self._daily_report_timer)
            self._daily_report_timer = None
        if self._init_report_timeout:
            self._homey.clear_timeout(self._init_report_timeout)
            self._init_report_timeout = None
        self._unregister_all_flow_cards()
        flow = self._homey.flow
        if self._registrars.get(flow) is self:
            del self._registrars[flow]
            self._logger("FlowCardManagerService: Released app-wide flow card registrar role")
        self._is_initialized = False
        self._logger("FlowCardManagerService: Service destroyed")


async def _noop(*_args: Any) -> None:
    return None
