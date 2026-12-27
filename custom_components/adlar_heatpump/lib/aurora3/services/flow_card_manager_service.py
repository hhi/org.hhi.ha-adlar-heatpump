"""Port van lib/aurora3/services/flow-card-manager-service.ts: de run listeners van de flowkaarten van Aurora III.

Kopie van de Modbus-port (lib/modbus/services/flow_card_manager_service.py), zoals de hoofdrepo een kopie van de
Modbus-versie heeft. Verschillen met Modbus, uit de hoofdrepo:
- Kaarten met `_aurora3`; 12 drempeltriggers (geen binnenspoel, economizer en druktemperaturen).
- Acties: geen setpoint/stooklijn per modus, aan/uit, werkmodus, capaciteit en lineaire stooklijn; wel stille modus,
  tapwaterfunctie en bijverwarming. De modi zijn die van Reg 4-2100 (off, cool, heat, auto) op `adlar_mode_aurora3`.
- Voorwaarden: geen werkmodus, capaciteit en stooklijn; wel `silent_mode_is` en `dhw_heating_active`, en
  `compressor_running` kijkt ook naar `adlar_compressor_on`.
- Een drempeltrigger vuurt bij een waarde strikt boven of onder de drempel (Modbus: ook gelijk aan).
- Geen schrijfherkomst (het transport van Aurora III kent er geen) en geen flow_*_alerts-categorieën.
Zoals bij Modbus (zie daar): de COP-triggerfilters en energiedrempels die in Homey app.ts app-breed registreert, staan
hier per apparaat; de invoerkaarten en de registerkaarten zijn elders geport.
"""
from __future__ import annotations

import math
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from ...shared import curve_calculator, node_compat, time_schedule_calculator
from ...shared.deprecated_card_notice import (
    SAVINGS_ABOVE_NOTICE_MESSAGE_KEY,
    SAVINGS_ABOVE_NOTICE_STORE_KEY,
    notify_once,
)
from ...shared.energy_flow_thresholds import register_energy_flow_thresholds
from ...shared.js_compat import (
    js_json_stringify,
    js_number,
    js_or,
    js_round,
    js_str,
    js_to_fixed,
    js_to_fixed_str,
)
from ...shared.seasonal_mode_calculator import get_current_season
from ...shared.services.oil_return_tracker import OIL_RETURN_STATE
from ...shared.utils.flow_number import parse_flow_number
from ...shared.utils.preheat_calculator import estimate_pre_heat_duration
from ...shared.utils.time_format import format_hour_minute, next_local_time, resolve_homey_timezone
from .performance_report_service import PerformanceReportService

HEATING_MODE_TO_MODBUS: dict[str, int] = {"off": 0, "cool": 1, "heat": 2, "auto": 4}
HEATING_SETPOINT_MIN_C = 15
HEATING_SETPOINT_MAX_C = 60
DHW_SETPOINT_MIN_C = 20
DHW_SETPOINT_MAX_C = 75

THRESHOLD_TRIGGER_CARDS: list[dict[str, str]] = [
    {"cardId": "ambient_temperature_changed_aurora3", "thresholdArg": "temperature", "stateField": "temperature"},
    {"cardId": "inlet_temperature_changed_aurora3", "thresholdArg": "temperature", "stateField": "temperature"},
    {"cardId": "outlet_temperature_changed_aurora3", "thresholdArg": "temperature", "stateField": "temperature"},
    {"cardId": "coiler_temperature_alert_aurora3", "thresholdArg": "temperature", "stateField": "temperature"},
    {"cardId": "tank_temperature_alert_aurora3", "thresholdArg": "temperature", "stateField": "temperature"},
    {"cardId": "suction_temperature_alert_aurora3", "thresholdArg": "temperature", "stateField": "temperature"},
    {"cardId": "discharge_temperature_alert_aurora3", "thresholdArg": "temperature", "stateField": "temperature"},
    {"cardId": "eev_pulse_steps_alert_aurora3", "thresholdArg": "pulse_steps", "stateField": "pulse_steps"},
    {"cardId": "evi_pulse_steps_alert_aurora3", "thresholdArg": "pulse_steps", "stateField": "pulse_steps"},
    {"cardId": "water_flow_alert_aurora3", "thresholdArg": "flow_rate", "stateField": "flow_rate"},
    {"cardId": "compressor_efficiency_alert_aurora3", "thresholdArg": "frequency", "stateField": "frequency"},
    {"cardId": "fan_motor_efficiency_alert_aurora3", "thresholdArg": "frequency", "stateField": "frequency"},
]

Args = dict[str, Any]


def _finite_or_none(value: float) -> float | None:
    return value if isinstance(value, (int, float)) and math.isfinite(value) else None


class FlowCardManagerService:
    def __init__(self, options: dict[str, Any]) -> None:
        self._device = options["device"]
        self._logger: Callable[..., None] = options.get("logger") or (lambda *args: None)
        self._building_insights = options.get("buildingInsightsService")
        self._flow_card_listeners: dict[str, Any] = {}
        self._is_initialized = False
        self._daily_report_timer: Any = None
        self._hourly_score_interval: Any = None
        self._init_report_scheduled = False
        self._init_report_timeout: Any = None
        self._report_ready_trigger_card: Any = None

    @property
    def _homey(self) -> Any:
        return self._device.homey

    async def initialize(self) -> None:
        self._logger("FlowCardManagerService: Initializing flow cards")
        # In de hoofdrepo een nieuwe poging na 5 s bij een tijdelijke fout; update_flow_cards vangt elke fout zelf
        # af, dus die poging komt er nooit
        await self.update_flow_cards()
        self._is_initialized = True
        self._logger("FlowCardManagerService: Flow cards initialized successfully")

    async def update_flow_cards(self, _capabilities_with_data: list[str] | None = None) -> None:
        try:
            self._unregister_all_flow_cards()
            self._register_modbus_trigger_run_listeners()
            self._register_modbus_simple_action_cards()
            self._register_action_based_condition_cards()
            if self._building_insights:
                self._register_building_insights_cards()
            self._register_performance_report_card()
            self._register_utility_action_cards()
            self._logger("FlowCardManagerService: Flow cards updated successfully")
        except Exception as err:  # noqa: BLE001 - zoals de try/catch in de hoofdrepo
            self._logger("FlowCardManagerService: Error updating flow cards:", err)

    # ── Triggers ───────────────────────────────────────────────────────────────

    def _register_modbus_trigger_run_listeners(self) -> None:
        try:
            for entry in THRESHOLD_TRIGGER_CARDS:
                card_id, threshold_arg, state_field = entry["cardId"], entry["thresholdArg"], entry["stateField"]

                async def listener(args: Args, state: dict | None, card_id: str = card_id,
                                   threshold_arg: str = threshold_arg, state_field: str = state_field) -> bool:
                    current = self._get_state_number(state, state_field)
                    threshold = self._get_arg_number(args, threshold_arg)
                    condition = js_str(args.get("condition")) if args.get("condition") is not None else ""
                    result = self._evaluate_threshold(condition, current, threshold)
                    self._logger("FlowCardManagerService: Threshold trigger evaluated", {
                        "cardId": card_id, "condition": condition, "stateField": state_field,
                        "currentValue": current, "threshold": threshold, "result": result})
                    return result

                self._flow_card_listeners[card_id] = \
                    self._homey.flow.get_device_trigger_card(card_id).register_run_listener(listener)

            async def fault_listener(args: Args, state: dict | None) -> bool:
                requested = self._text(args.get("fault_code")).strip().lower()
                actual = self._text((state or {}).get("faultCode")).strip().lower()
                if not requested or not actual:
                    return False
                return requested == actual

            self._flow_card_listeners["fault_detected_aurora3"] = \
                self._homey.flow.get_device_trigger_card("fault_detected_aurora3").register_run_listener(fault_listener)
            self._register_cop_trigger_run_listeners()
            register_energy_flow_thresholds(self._homey.flow)
            self._logger("FlowCardManagerService: Modbus trigger run listeners registered")
        except Exception as err:  # noqa: BLE001
            self._logger("FlowCardManagerService: Error registering Modbus trigger run listeners:", err)

    def _register_cop_trigger_run_listeners(self) -> None:
        """Filter op de gekozen COP-trend of op richting en COP-drempel."""
        async def trend_listener(args: Args, state: dict | None) -> bool:
            wanted = self._text(args.get("trend_type")) or "any"
            return wanted == "any" or wanted == (state or {}).get("trend")

        async def cop_listener(args: Args, state: dict | None) -> bool:
            # Zoals de 17 drempelkaarten: de richting van de wijziging en de COP tegenover de drempel
            condition = self._text(args.get("condition"))
            if condition != (state or {}).get("condition"):
                return False
            return self._evaluate_threshold(condition, self._get_state_number(state, "cop_value"),
                                            self._get_arg_number(args, "threshold"))

        for card_id, listener in (("cop_trend_detected", trend_listener),
                                  ("daily_cop_efficiency_changed", cop_listener),
                                  ("monthly_cop_efficiency_changed", cop_listener)):
            self._flow_card_listeners[card_id] = \
                self._homey.flow.get_device_trigger_card(card_id).register_run_listener(listener)

    @staticmethod
    def _text(value: Any) -> str:
        """``String(value ?? '')``"""
        return "" if value is None else (value if isinstance(value, str) else js_str(value))

    # ── Eenvoudige acties ──────────────────────────────────────────────────────

    def _register_modbus_simple_action_cards(self) -> None:
        try:
            async def set_target_temperature(args: Args) -> bool:
                temperature = self._normalize_temperature_arg(args, "temperature",
                                                              self._text(js_default(args.get("decimal_handling"),
                                                                                    "round")))
                self._assert_setpoint_range("Heating setpoint", temperature, HEATING_SETPOINT_MIN_C,
                                            HEATING_SETPOINT_MAX_C)
                await self._trigger_selected_device_capability(args, "target_temperature", temperature)
                return True

            async def set_hotwater_temperature(args: Args) -> bool:
                temperature = self._normalize_temperature_arg(args, "temperature", "round")
                self._assert_setpoint_range("DHW setpoint", temperature, DHW_SETPOINT_MIN_C, DHW_SETPOINT_MAX_C)
                await self._trigger_selected_device_capability(args, "target_temperature.dhw", temperature)
                return True

            async def set_heating_mode(args: Args) -> bool:
                mode_id = self._text(args.get("mode"))
                modbus_mode = HEATING_MODE_TO_MODBUS.get(mode_id)
                if modbus_mode is None:
                    raise ValueError(f"Unsupported heating mode: {mode_id}")
                await self._trigger_selected_device_capability(args, "adlar_mode_aurora3", str(modbus_mode))
                return True

            async def set_silent_mode(args: Args) -> bool:
                level = self._text(args.get("level"))
                if level not in ("0", "1", "2"):
                    raise ValueError(f"Unsupported silent mode level: {level}")
                await self._trigger_selected_device_capability(args, "adlar_silent_mode", level)
                return True

            async def set_dhw_function(args: Args) -> bool:
                await self._trigger_selected_device_capability(args, "adlar_dhw_enabled", args.get("state") == "on")
                return True

            async def set_backup_heater(args: Args) -> bool:
                await self._trigger_selected_device_capability(args, "adlar_backup_heater_forced",
                                                               args.get("state") == "on")
                return True

            for card_id, handler in (
                ("set_target_temperature_aurora3", set_target_temperature),
                ("set_hotwater_temperature_aurora3", set_hotwater_temperature),
                ("set_heating_mode_aurora3", set_heating_mode),
                ("set_silent_mode", set_silent_mode),
                ("set_dhw_function", set_dhw_function),
                ("set_backup_heater", set_backup_heater),
            ):
                self._register_capability_action(card_id, handler)
            self._logger("FlowCardManagerService: Modbus simple action cards registered")
        except Exception as err:  # noqa: BLE001
            self._logger("FlowCardManagerService: Error registering Modbus simple action cards:", err)

    def _register_capability_action(self, card_id: str, handler: Callable[[Args], Awaitable[bool]]) -> None:
        async def listener(args: Args) -> bool:
            self._logger("FlowCardManagerService: Modbus action triggered", {"cardId": card_id, "args": args})
            return await handler(args)

        self._flow_card_listeners[card_id] = self._homey.flow.get_action_card(card_id).register_run_listener(listener)

    async def _trigger_selected_device_capability(self, args: Args, capability: str, value: Any) -> None:
        selected = args.get("device")
        if not selected:
            raise ValueError("No device selected for flow action")
        if not selected.has_capability(capability):
            raise ValueError(f"Device {selected.get_name()} does not support {capability}")
        trigger = getattr(selected, "trigger_capability_listener", None)
        if callable(trigger):
            await trigger(capability, value)
            return
        selected.set_capability_value(capability, value)
        self._logger(f"FlowCardManagerService: Used setCapabilityValue fallback for {capability}")

    def _normalize_temperature_arg(self, args: Args, key: str, decimal_handling: str) -> float:
        value = self._get_required_number_arg(args, key)
        if float(value).is_integer():
            return int(value)
        if decimal_handling == "error":
            raise ValueError(f"Temperature {js_str(value)} must be a whole number for this device")
        return js_round(value)

    @staticmethod
    def _assert_setpoint_range(label: str, value: float, low: float, high: float) -> None:
        if value < low or value > high:
            raise ValueError(f"{label} {js_str(value)}°C outside supported range {low}-{high}°C")

    @staticmethod
    def _get_required_number_arg(args: Args, key: str) -> float:
        value = js_number(args.get(key)) if key in args else math.nan
        if not math.isfinite(value):
            raise ValueError(f"Missing or invalid numeric argument: {key}")
        return value

    @staticmethod
    def _get_arg_number(args: Args, key: str) -> float | None:
        return _finite_or_none(js_number(args[key])) if key in args else None

    @staticmethod
    def _get_state_number(state: dict | None, key: str) -> float | None:
        if not state or key not in state:
            return None
        return _finite_or_none(js_number(state[key]))

    @staticmethod
    def _evaluate_threshold(condition: str, current: float | None, threshold: float | None) -> bool:
        if current is None or threshold is None:
            return False
        if condition == "above":
            return current > threshold
        if condition == "below":
            return current < threshold
        return False

    # ── Voorwaarden ────────────────────────────────────────────────────────────

    def _register_condition(self, card_id: str, listener: Callable[[Args], bool]) -> None:
        self._flow_card_listeners[card_id] = \
            self._homey.flow.get_condition_card(card_id).register_run_listener(listener)

    def _cap(self, capability: str) -> Any:
        return self._device.get_capability_value(capability)

    def _register_action_based_condition_cards(self) -> None:
        try:
            log = self._logger

            def device_power_is(args: Args) -> bool:
                log("FlowCardManagerService: Device power condition triggered", {"args": args})
                return self._cap("onoff") == (args.get("state") == "on")

            def comparison(current: Any, target: Any, kind: Any, equal_margin: float) -> bool:
                current, target = js_or(current, 0), js_or(target, 0)
                if kind == "equal":
                    return abs(current - target) < equal_margin
                if kind == "greater":
                    return current > target
                if kind == "less":
                    return current < target
                return False

            def target_temperature_is(args: Args) -> bool:
                log("FlowCardManagerService: Target temperature condition triggered", {"args": args})
                return comparison(self._cap("target_temperature"), args.get("temperature"), args.get("comparison"),
                                  0.5)

            def hotwater_temperature_is(args: Args) -> bool:
                log("FlowCardManagerService: Hot water temperature condition triggered", {"args": args})
                return comparison(self._cap("target_temperature.dhw"), args.get("temperature"),
                                  args.get("comparison"), 1)

            def heating_mode_is(args: Args) -> bool:
                log("FlowCardManagerService: Heating mode condition triggered", {"args": args})
                current = self._text(self._cap("adlar_mode_aurora3"))
                expected = HEATING_MODE_TO_MODBUS.get(self._text(args.get("mode")))
                return expected is not None and current == str(expected)

            def silent_mode_is(args: Args) -> bool:
                return self._text(self._cap("adlar_silent_mode")) == self._text(args.get("level"))

            def dhw_heating_active(_args: Args) -> bool:
                return self._cap("adlar_dhw_active") is True

            def fault_active(_args: Args) -> bool:
                count = js_number(js_default(self._cap("adlar_fault"), 0))
                text = self._text(self._cap("adlar_fault_active")).strip()
                return count > 0 or len(text) > 0

            def oil_return_active(_args: Args) -> bool:
                return self._cap(OIL_RETURN_STATE) is True

            def compressor_running(_args: Args) -> bool:
                frequency = js_number(js_default(self._cap("measure_frequency.compressor_freq"), 0))
                return self._cap("adlar_compressor_on") is True or self._cap("adlar_state_compressor_state") is True \
                    or frequency > 0

            def above(capability: str, arg: str) -> Callable[[Args], bool]:
                def check(args: Args) -> bool:
                    current = js_number(self._cap(capability))
                    threshold = js_number(args.get(arg)) if arg in args else math.nan
                    return math.isfinite(current) and math.isfinite(threshold) and current > threshold
                return check

            def cop_efficiency_check(args: Args) -> bool:
                log("FlowCardManagerService: COP efficiency check triggered", {"args": args})
                cop = js_or(self._cap("adlar_cop"), 0)
                threshold = js_or(args.get("threshold"), 2.0)
                if js_or(self._cap("measure_frequency.compressor_freq"), 0) == 0:
                    log("FlowCardManagerService: COP check skipped - compressor idle")
                    return False
                return cop > threshold

            def cop_above(capability: str, default: float, what: str) -> Callable[[Args], bool]:
                def check(args: Args) -> bool:
                    log(f"FlowCardManagerService: {what} COP check triggered", {"args": args})
                    cop = js_or(self._cap(capability), 0)
                    threshold = js_or(args.get("threshold"), default)
                    if cop == 0:
                        log(f"FlowCardManagerService: {what} COP check skipped - insufficient data")
                        return False
                    return cop > threshold
                return check

            def cop_trend_analysis(args: Args) -> bool:
                log("FlowCardManagerService: COP trend analysis triggered", {"args": args})
                coordinator = getattr(self._device, "coordinator", None)
                if not coordinator:
                    log("FlowCardManagerService: Service coordinator not available")
                    return False
                rolling = coordinator.get_rolling_cop_calculator()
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
                return analysis["trend"] == js_default(args.get("trend"), "improving")

            def energy_optimizer() -> Any:
                coordinator = getattr(self._device, "coordinator", None)
                if not coordinator:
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

            def price_in_cheapest_hours(args: Args) -> bool:
                log("FlowCardManagerService: Price in cheapest hours condition triggered", {"args": args})
                optimizer = energy_optimizer()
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
                optimizer = energy_optimizer()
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
                optimizer = energy_optimizer()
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

            def temperature_differential(args: Args) -> bool:
                log("FlowCardManagerService: Temperature differential condition triggered", {"args": args})
                inlet = self._cap("measure_temperature.inlet")
                outlet = self._cap("measure_temperature.outlet")
                if inlet is None or outlet is None:
                    log("FlowCardManagerService: Temperature differential skipped — inlet or outlet unavailable")
                    return False
                differential = abs(inlet - outlet)
                threshold = js_or(args.get("differential"), 5)
                log(f"FlowCardManagerService: ΔT={js_to_fixed_str(differential, 1)}°C (inlet={js_str(inlet)}°C, "
                    f"outlet={js_str(outlet)}°C, threshold={js_str(threshold)}°C)")
                return differential > threshold

            def water_flow_rate_check(args: Args) -> bool:
                log("FlowCardManagerService: Water flow rate check triggered", {"args": args})
                flow = self._cap("measure_water")
                if flow is None:
                    log("FlowCardManagerService: Water flow rate check skipped — capability unavailable")
                    return False
                threshold = js_or(args.get("flow_rate"), 10)
                log(f"FlowCardManagerService: Water flow={js_str(flow)} L/min, threshold={js_str(threshold)} L/min")
                return flow > threshold

            for card_id, listener in (
                ("device_power_is_aurora3", device_power_is),
                ("target_temperature_is_aurora3", target_temperature_is),
                ("hotwater_temperature_is_aurora3", hotwater_temperature_is),
                ("heating_mode_is_aurora3", heating_mode_is),
                ("silent_mode_is", silent_mode_is),
                ("dhw_heating_active", dhw_heating_active),
                ("fault_active_aurora3", fault_active),
                ("compressor_running_aurora3", compressor_running),
                ("oil_return_active_aurora3", oil_return_active),
                ("temperature_above_aurora3", above("measure_temperature.ambient", "temperature")),
                ("power_above_threshold_aurora3", above("measure_power", "threshold")),
                ("total_consumption_above_aurora3", above("meter_power", "threshold")),
                ("cop_efficiency_check_aurora3", cop_efficiency_check),
                ("daily_cop_above_threshold_aurora3", cop_above("adlar_cop_daily", 2.5, "Daily")),
                ("monthly_cop_above_threshold_aurora3", cop_above("adlar_cop_monthly", 3.0, "Monthly")),
                ("cop_trend_analysis_aurora3", cop_trend_analysis),
                ("price_in_cheapest_hours_aurora3", price_in_cheapest_hours),
                ("price_trend_is_aurora3", price_trend_is),
                ("price_vs_daily_average_aurora3", price_vs_daily_average),
                ("temperature_differential_aurora3", temperature_differential),
                ("water_flow_rate_check_aurora3", water_flow_rate_check),
            ):
                self._register_condition(card_id, listener)
            self._logger("FlowCardManagerService: Action-based condition cards registered")
        except Exception as err:  # noqa: BLE001
            self._logger("FlowCardManagerService: Error registering action-based condition cards:", err)

    # ── Gebouwinzichten ────────────────────────────────────────────────────────

    def _register_building_insights_cards(self) -> None:
        try:
            insights = self._building_insights

            async def force_insight_analysis(_args: Args) -> dict:
                self._logger("FlowCardManagerService: Force insight analysis action triggered")
                result = await insights.force_insight_analysis()
                self._logger(f"FlowCardManagerService: Force analysis complete - {js_str(result['insights_detected'])}"
                             f" insights at {js_str(result['confidence'])}% confidence")
                return result

            self._flow_card_listeners["force_insight_analysis_aurora3"] = self._homey.flow.get_action_card(
                "force_insight_analysis_aurora3").register_run_listener(force_insight_analysis)
            self._flow_card_listeners["calculate_preheat_time_aurora3"] = self._homey.flow.get_action_card(
                "calculate_preheat_time_aurora3").register_run_listener(self._calculate_preheat_time)

            def insight_is_active(args: Args) -> bool:
                category = args.get("category")
                self._logger("FlowCardManagerService: Insight is active condition triggered", {"category": category})
                active = insights.is_insight_active(category)
                self._logger(f"FlowCardManagerService: Insight {js_str(category)} is "
                             f"{'active' if active else 'not active'}")
                return active

            def confidence_above(args: Args) -> bool:
                threshold = args.get("threshold")
                self._logger("FlowCardManagerService: Confidence above condition triggered", {"threshold": threshold})
                is_above = insights.confidence_above(threshold)
                self._logger(f"FlowCardManagerService: Confidence is {'above' if is_above else 'below'} "
                             f"{js_str(threshold)}%")
                return is_above

            def savings_above(args: Args) -> bool:
                category, threshold = args.get("category"), args.get("threshold")
                self._logger("FlowCardManagerService: Savings above condition triggered",
                             {"category": category, "threshold": threshold})
                # Gestart, niet afgewacht: HA controleert een voorwaarde synchroon
                node_compat.spawn(
                    notify_once(self._device, SAVINGS_ABOVE_NOTICE_STORE_KEY, SAVINGS_ABOVE_NOTICE_MESSAGE_KEY),
                    lambda err: self._logger("FlowCardManagerService: Failed to send the savings_above notice",
                                             {"error": str(err)}))
                is_above = insights.are_savings_above(category, threshold)
                self._logger(f"FlowCardManagerService: Savings for {js_str(category)} are "
                             f"{'above' if is_above else 'below'} €{js_str(threshold)}/month")
                return is_above

            self._register_condition("insight_is_active_aurora3", insight_is_active)
            self._register_condition("confidence_above_aurora3", confidence_above)
            self._register_condition("savings_above_aurora3", savings_above)
            self._logger("FlowCardManagerService: Building Insights flow cards registered (4 actions + 3 conditions)")
        except Exception as err:  # noqa: BLE001
            self._logger("FlowCardManagerService: Error registering Building Insights flow cards:", err)

    async def _calculate_preheat_time(self, args: Args) -> dict:
        self._logger("FlowCardManagerService: Calculate pre-heat time action triggered", args)
        coordinator = getattr(self._device, "coordinator", None)
        adaptive = coordinator.get_adaptive_control() if coordinator else None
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
        hour, minute = self._parse_clock_time(self._text(args.get("target_clock_time")))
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

    @staticmethod
    def _parse_clock_time(text: str) -> tuple[int, int]:
        parts = [js_number(part) for part in text.split(":")]
        if len(parts) < 2 or any(not math.isfinite(p) or not float(p).is_integer() for p in parts[:2]) \
                or not 0 <= parts[0] <= 23 or not 0 <= parts[1] <= 59:
            raise ValueError("Invalid time format. Use HH:MM")
        return int(parts[0]), int(parts[1])

    # ── Prestatierapport ───────────────────────────────────────────────────────

    def _register_performance_report_card(self) -> None:
        try:
            async def generate(_args: Args) -> dict:
                self._logger("FlowCardManagerService: Generate performance report action triggered")
                return await self._generate_and_store_report()

            self._flow_card_listeners["generate_performance_report_aurora3"] = self._homey.flow.get_action_card(
                "generate_performance_report_aurora3").register_run_listener(generate)
            self._report_ready_trigger_card = self._homey.flow.get_device_trigger_card(
                "performance_report_ready_aurora3")
            if self._daily_report_timer is None:
                self._schedule_daily_report_timer()
            if self._hourly_score_interval is None:
                self._hourly_score_interval = self._homey.set_interval(
                    lambda: self._homey.spawn(self.refresh_performance_report_silently()), 60 * 60 * 1000)
                self._logger("FlowCardManagerService: Hourly performance score update scheduled")
            if not self._init_report_scheduled:
                self._init_report_scheduled = True

                def init_report() -> None:
                    self._homey.spawn(self.refresh_performance_report_silently())
                    self._init_report_timeout = None

                self._init_report_timeout = self._homey.set_timeout(init_report, 2 * 60 * 1000)
                self._logger("FlowCardManagerService: Init performance report scheduled in 2 minutes")
            self._logger("FlowCardManagerService: Performance Report cards registered (1 action + 1 trigger)")
        except Exception as err:  # noqa: BLE001
            self._logger("FlowCardManagerService: Error registering Performance Report cards:", err)

    async def refresh_performance_report_silently(self) -> None:
        try:
            await self._generate_and_store_report()
            self._logger("FlowCardManagerService: Performance report refreshed silently")
        except Exception as err:  # noqa: BLE001
            self._logger("FlowCardManagerService: Silent report refresh failed:", err)

    async def _generate_and_store_report(self) -> dict:
        report = PerformanceReportService({"device": self._device, "logger": self._logger}).generate_report()
        report_json = js_json_stringify(report)
        if self._device.has_capability("adlar_performance_score"):
            self._device.set_capability_value("adlar_performance_score", report["overallScore"])
        if self._device.has_capability("adlar_performance_report"):
            self._device.set_capability_value("adlar_performance_report", report_json)
        self._logger(f"FlowCardManagerService: Performance report generated — score {report['overallScore']}, "
                     f"{report['scoredDomains']}/{report['totalDomains']} domains")
        return {"overall_score": report["overallScore"], "rating": report["rating"], "summary": report["summary"],
                "recommendations": "\n".join(report["recommendations"]), "report_json": report_json}

    def _schedule_daily_report_timer(self) -> None:
        """Elke dag om 23:00 lokale tijd, elke dag opnieuw ingepland (zoals de hoofdrepo sinds 3.16.2)."""
        if self._daily_report_timer is not None:
            self._homey.clear_timeout(self._daily_report_timer)
            self._daily_report_timer = None
        zone = resolve_homey_timezone(self._homey)
        now = node_compat.now_ms()
        next_report = next_local_time(23, 0, zone, datetime.fromtimestamp(now / 1000, UTC))
        delay = next_report.timestamp() * 1000 - now
        self._logger(f"FlowCardManagerService: Daily report scheduled in {js_to_fixed_str(delay / 3600000, 1)}h "
                     f"({node_compat.iso_string(next_report.timestamp() * 1000)})")

        async def fire() -> None:
            try:
                tokens = await self._generate_and_store_report()
                if self._report_ready_trigger_card is not None:
                    await self._report_ready_trigger_card.trigger(self._device, tokens)
                    self._logger("FlowCardManagerService: Daily performance report trigger fired")
            except Exception as err:  # noqa: BLE001
                self._logger("FlowCardManagerService: Error firing daily report trigger:", err)

        def on_timer() -> None:
            self._daily_report_timer = None
            self._homey.spawn(fire())
            self._schedule_daily_report_timer()

        self._daily_report_timer = self._homey.set_timeout(on_timer, delay)

    # ── Rekenacties ────────────────────────────────────────────────────────────

    def _register_utility_action_cards(self) -> None:
        try:
            async def get_seasonal_mode(_args: Args) -> dict:
                self._logger("FlowCardManagerService: Get seasonal mode action triggered")
                result = get_current_season(datetime.fromtimestamp(node_compat.now_ms() / 1000, UTC),
                                            resolve_homey_timezone(self._homey))
                self._logger(f"FlowCardManagerService: Seasonal mode={result['mode']}, "
                             f"heating={js_str(result['isHeatingSeason'])}, "
                             f"days_until_change={result['daysUntilSeasonChange']}")
                return {"mode": result["mode"], "is_heating_season": result["isHeatingSeason"],
                        "is_cooling_season": result["isCoolingSeason"],
                        "days_until_season_change": js_default(result["daysUntilSeasonChange"], 0)}

            async def calculate_curve_value(args: Args) -> dict:
                self._logger("FlowCardManagerService: Calculate curve value action triggered", {"args": args})
                value = parse_flow_number(self._text(args.get("input_value")) if "input_value" in args
                                          else "undefined")
                if not math.isfinite(value):
                    raise ValueError(f"Invalid input value: '{self._text(args.get('input_value'))}'. "
                                     "Must be a number.")
                result = curve_calculator.evaluate(value, args.get("curve"))
                self._logger(f"FlowCardManagerService: Curve result: input={js_str(value)} → "
                             f"output={js_str(result)}")
                return {"result_value": result}

            async def calculate_time_based_value(args: Args) -> dict:
                self._logger("FlowCardManagerService: Calculate time-based value action triggered", {"args": args})
                result = time_schedule_calculator.evaluate(
                    args.get("schedule"), datetime.fromtimestamp(node_compat.now_ms() / 1000, UTC),
                    resolve_homey_timezone(self._homey))
                self._logger(f"FlowCardManagerService: Time schedule result: {js_str(result)}")
                return {"result_value": result}

            for card_id, listener in (
                ("get_seasonal_mode_aurora3", get_seasonal_mode),
                ("calculate_curve_value_aurora3", calculate_curve_value),
                ("calculate_time_based_value_aurora3", calculate_time_based_value),
            ):
                self._flow_card_listeners[card_id] = \
                    self._homey.flow.get_action_card(card_id).register_run_listener(listener)
            self._logger("FlowCardManagerService: Utility action cards registered (3 cards)")
        except Exception as err:  # noqa: BLE001
            self._logger("FlowCardManagerService: Error registering utility action cards:", err)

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
        self._is_initialized = False
        self._logger("FlowCardManagerService: Service destroyed")


def js_default(value: Any, default: Any) -> Any:
    """``value ?? default``"""
    return default if value is None else value
