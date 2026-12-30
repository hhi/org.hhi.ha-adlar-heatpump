"""Port van lib/modbus/services/flow-card-manager-service.ts: de run listeners van de flowkaarten.

In Home Assistant (besluit D, docs/plan.md) worden de triggerkaarten apparaattriggers, de voorwaardekaarten
apparaatvoorwaarden en de actiekaarten acties van de koppeling. Deze service registreert, zoals in de hoofdrepo, de
run listeners op de kaarten van ``homey.flow``; device_trigger.py, device_condition.py en services.py roepen ze aan.

Niet hier, maar elders geport: de invoerkaarten (``receive_external_*``, ``set_desired_indoor_temperature``) in
external_data_actions.py, en ``modbus_read_register``, ``modbus_write_register`` en ``set_diy_heating_curve`` in
register_actions.py (acties sinds fase 2 en 4).

Anders dan in de hoofdrepo:
- Voorwaarden zijn synchroon, omdat Home Assistant een voorwaarde synchroon controleert. Alleen ``savings_above``
  wachtte in Homey ergens op (de eenmalige melding); die melding wordt hier gestart en niet afgewacht.
- ``calculate_preheat_time``: een tijd zonder minuten of buiten 00:00–23:59 is een ongeldige tijd; de hoofdrepo
  rekent daar ongemerkt met NaN of met de volgende dag.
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
from ..protocol.adlar_enum_mappers import (
    enum_id_to_heating_curve,
    enum_id_to_hot_water_curve,
    mode_to_space_setpoint_target,
    work_mode_id_to_user_mode,
)
from ..protocol.write_origin import with_write_origin
from .performance_report_service import PerformanceReportService

HEATING_MODE_TO_MODBUS: dict[str, int] = {
    "cold": 0,
    "heating": 1,
    "hot_water": 2,
    "floor_heating": 3,
    "cold_and_hotwater": 4,
    "heating_and_hot_water": 5,
    "floor_heatign_and_hot_water": 7,  # zo gespeld in de kaart-id's van de hoofdrepo
}
HEATING_SETPOINT_MIN_C = 15
HEATING_SETPOINT_MAX_C = 60
DHW_SETPOINT_MIN_C = 20
DHW_SETPOINT_MAX_C = 75

THRESHOLD_TRIGGER_CARDS: list[dict[str, str]] = [
    {"cardId": "ambient_temperature_changed_modbus", "thresholdArg": "temperature", "stateField": "temperature"},
    {"cardId": "inlet_temperature_changed_modbus", "thresholdArg": "temperature", "stateField": "temperature"},
    {"cardId": "outlet_temperature_changed_modbus", "thresholdArg": "temperature", "stateField": "temperature"},
    {"cardId": "coiler_temperature_alert_modbus", "thresholdArg": "temperature", "stateField": "temperature"},
    {"cardId": "incoiler_temperature_alert_modbus", "thresholdArg": "temperature", "stateField": "temperature"},
    {"cardId": "tank_temperature_alert_modbus", "thresholdArg": "temperature", "stateField": "temperature"},
    {"cardId": "suction_temperature_alert_modbus", "thresholdArg": "temperature", "stateField": "temperature"},
    {"cardId": "discharge_temperature_alert_modbus", "thresholdArg": "temperature", "stateField": "temperature"},
    {"cardId": "economizer_inlet_temperature_alert_modbus", "thresholdArg": "temperature",
     "stateField": "temperature"},
    {"cardId": "economizer_outlet_temperature_alert_modbus", "thresholdArg": "temperature",
     "stateField": "temperature"},
    {"cardId": "high_pressure_temperature_alert_modbus", "thresholdArg": "temperature", "stateField": "temperature"},
    {"cardId": "low_pressure_temperature_alert_modbus", "thresholdArg": "temperature", "stateField": "temperature"},
    {"cardId": "eev_pulse_steps_alert_modbus", "thresholdArg": "pulse_steps", "stateField": "pulse_steps"},
    {"cardId": "evi_pulse_steps_alert_modbus", "thresholdArg": "pulse_steps", "stateField": "pulse_steps"},
    {"cardId": "water_flow_alert_modbus", "thresholdArg": "flow_rate", "stateField": "flow_rate"},
    {"cardId": "compressor_efficiency_alert_modbus", "thresholdArg": "frequency", "stateField": "frequency"},
    {"cardId": "fan_motor_efficiency_alert_modbus", "thresholdArg": "frequency", "stateField": "frequency"},
]

FLOW_SETTING_KEYS = ("flow_voltage_alerts", "flow_current_alerts", "flow_power_alerts", "flow_pulse_steps_alerts")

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

    async def update_flow_cards(self, capabilities_with_data: list[str] | None = None) -> None:
        try:
            self._unregister_all_flow_cards()
            user_prefs = self._get_user_flow_preferences()
            available = self._get_available_capabilities()
            healthy = capabilities_with_data if capabilities_with_data is not None \
                else self._detect_capabilities_with_data()
            for category, setting in (("voltage", "flow_voltage_alerts"), ("current", "flow_current_alerts"),
                                      ("power", "flow_power_alerts"), ("pulseSteps", "flow_pulse_steps_alerts")):
                self._register_flow_cards_by_category(category, available[category], user_prefs[setting], healthy)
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

    # ── Categorieën (in de hoofdrepo alleen nog logregels) ────────────────────

    def _get_user_flow_preferences(self) -> dict[str, str]:
        return {key: js_or(self._device.get_setting(key), "auto") for key in FLOW_SETTING_KEYS}

    def _get_available_capabilities(self) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {key: [] for key in (
            "temperature", "voltage", "current", "power", "pulseSteps", "states", "efficiency", "calculated",
            "external", "monitoring", "building_model", "energy_pricing")}
        for capability in self._device.get_capabilities():
            result[self._get_capability_category(capability)].append(capability)
        return result

    @staticmethod
    def _get_capability_category(capability: str) -> str:
        if capability.startswith("measure_temperature"):
            return "temperature"
        if capability.startswith("measure_voltage"):
            return "voltage"
        if capability.startswith("measure_current"):
            return "current"
        if "power" in capability or "energy" in capability:
            return "power"
        if "pulse_steps" in capability:
            return "pulseSteps"
        if capability.startswith("adlar_state"):
            return "states"
        if "cop" in capability or "scop" in capability:
            return "efficiency"
        return "temperature"

    def _detect_capabilities_with_data(self) -> list[str]:
        return [cap for cap in self._device.get_capabilities() if self._device.get_capability_value(cap) is not None]

    def _register_flow_cards_by_category(self, category: str, available: list[str], user_setting: str,
                                         with_data: list[str]) -> None:
        if not self._should_register_category(available, user_setting, with_data):
            count = len([cap for cap in available if cap in with_data])
            self._logger(f"FlowCardManagerService: Skipping {category} flow cards - setting: {user_setting}")
            self._logger(f"FlowCardManagerService: Available: {len(available)}, with data: {count}")
            return
        self._logger(f"FlowCardManagerService: Registering {category} flow cards - available capabilities:",
                     [cap for cap in available if cap in with_data])
        self._logger(f"FlowCardManagerService: Category {category} flow cards managed by pattern-based system")

    @staticmethod
    def _should_register_category(available: list[str], user_setting: str, with_data: list[str]) -> bool:
        if user_setting == "disabled":
            return False
        if user_setting == "enabled":
            return len(available) > 0
        return len(available) > 0 and any(cap in with_data for cap in available)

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

            self._flow_card_listeners["fault_detected_modbus"] = \
                self._homey.flow.get_device_trigger_card("fault_detected_modbus").register_run_listener(fault_listener)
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

            async def set_setpoint_for_mode(args: Args) -> bool:
                temperature = self._normalize_temperature_arg(args, "temperature",
                                                              self._text(js_default(args.get("decimal_handling"),
                                                                                    "round")))
                target = self._text(js_default(args.get("target"), "auto"))
                capability = self._resolve_setpoint_capability(target, args.get("device"))
                await self._trigger_selected_device_capability(args, capability, temperature)
                return True

            async def set_hotwater_temperature(args: Args) -> bool:
                temperature = self._normalize_temperature_arg(args, "temperature", "round")
                self._assert_setpoint_range("DHW setpoint", temperature, DHW_SETPOINT_MIN_C, DHW_SETPOINT_MAX_C)
                await self._trigger_selected_device_capability(args, "target_temperature.dhw", temperature)
                return True

            async def set_device_onoff(args: Args) -> bool:
                state = self._text(args.get("state"))
                if state not in ("on", "off"):
                    raise ValueError(f"Unsupported power state: {state}")
                await self._trigger_selected_device_capability(args, "onoff", state == "on")
                return True

            async def set_heating_mode(args: Args) -> bool:
                mode_id = self._text(args.get("mode"))
                modbus_mode = HEATING_MODE_TO_MODBUS.get(mode_id)
                if modbus_mode is None:
                    raise ValueError(f"Unsupported heating mode: {mode_id}")
                await self._trigger_selected_device_capability(args, "adlar_mode", str(modbus_mode))
                return True

            async def set_work_mode(args: Args) -> bool:
                mode = self._text(js_default(args.get("mode"), "Normal"))
                work_mode_id_to_user_mode(mode)
                await self._trigger_selected_device_capability(args, "adlar_enum_work_mode_modbus", mode)
                return True

            async def set_capacity(args: Args) -> bool:
                capacity = self._text(js_default(args.get("capacity"), "OFF"))
                enum_id_to_hot_water_curve(capacity)
                await self._trigger_selected_device_capability(args, "adlar_enum_capacity_set_modbus", capacity)
                return True

            async def set_heating_curve(args: Args) -> bool:
                curve = self._text(js_default(args.get("curve"), "OFF"))
                enum_id_to_heating_curve(curve)
                await self._trigger_selected_device_capability(args, "adlar_enum_countdown_set", curve)
                return True

            async def set_curve_for_mode(args: Args) -> bool:
                curve_id = self._text(js_default(args.get("curve"), "OFF"))
                target = self._resolve_curve_target(self._text(js_default(args.get("target"), "auto")),
                                                    args.get("device"))
                if target == "heating":
                    enum_id_to_heating_curve(curve_id)
                    await self._trigger_selected_device_capability(args, "adlar_enum_countdown_set", curve_id)
                    return True
                if target == "hot_water":
                    enum_id_to_hot_water_curve(curve_id)
                    await self._trigger_selected_device_capability(args, "adlar_enum_capacity_set_modbus", curve_id)
                    return True
                # Koelen en vloerverwarming hebben geen capability; rechtstreeks via de coördinator
                curve_value = enum_id_to_heating_curve(curve_id)
                selected = args.get("device")
                if not selected:
                    raise ValueError("No device selected for flow action")
                coordinator = getattr(selected, "coordinator", None)
                if not coordinator:
                    raise RuntimeError("Service coordinator not available")
                if target == "cooling":
                    await coordinator.set_cooling_curve(curve_value)
                else:
                    await coordinator.set_floor_heating_curve(curve_value)
                return True

            for card_id, handler in (
                ("set_target_temperature_modbus", set_target_temperature),
                ("set_setpoint_for_mode", set_setpoint_for_mode),
                ("set_hotwater_temperature_modbus", set_hotwater_temperature),
                ("set_device_onoff_modbus", set_device_onoff),
                ("set_heating_mode_modbus", set_heating_mode),
                ("set_work_mode_modbus", set_work_mode),
                ("set_capacity_modbus", set_capacity),
                ("set_heating_curve_modbus", set_heating_curve),
                ("set_curve_for_mode", set_curve_for_mode),
            ):
                self._register_capability_action(card_id, handler)
            self._logger("FlowCardManagerService: Modbus simple action cards registered")
        except Exception as err:  # noqa: BLE001
            self._logger("FlowCardManagerService: Error registering Modbus simple action cards:", err)

    def _register_capability_action(self, card_id: str, handler: Callable[[Args], Awaitable[bool]]) -> None:
        async def listener(args: Args) -> bool:
            self._logger("FlowCardManagerService: Modbus action triggered", {"cardId": card_id, "args": args})
            return await with_write_origin("flow", lambda: handler(args))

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
    def _current_mode(device: Any, what: str, choices: str) -> int:
        if not device:
            raise ValueError("No device selected for flow action")
        raw = device.get_capability_value("adlar_mode")
        mode = js_number(raw)
        if raw is None or not math.isfinite(mode):
            raise ValueError(f"Cannot resolve {what} automatically: current mode is unknown. "
                             f"Select {choices} explicitly.")
        return mode

    def _resolve_setpoint_capability(self, target: str, device: Any) -> str:
        explicit = {"heating": "target_temperature", "cooling": "target_temperature.cooling",
                    "floor": "target_temperature.floor"}
        if target != "auto":
            capability = explicit.get(target)
            if not capability:
                raise ValueError(f"Unsupported setpoint target: {target}")
            return capability
        mode = self._current_mode(device, "setpoint", "heating, cooling, or floor")
        resolved = mode_to_space_setpoint_target(int(mode)) if float(mode).is_integer() else None
        if not resolved:
            raise ValueError(f"Cannot resolve setpoint automatically in mode {js_str(mode)} (e.g. hot water or "
                             "reserve). Select heating, cooling, or floor explicitly.")
        return explicit[resolved]

    def _resolve_curve_target(self, target: str, device: Any) -> str:
        if target != "auto":
            if target not in ("heating", "cooling", "floor", "hot_water"):
                raise ValueError(f"Unsupported curve target: {target}")
            return target
        mode = self._current_mode(device, "curve", "heating, cooling, floor, or hot water")
        resolved = mode_to_space_setpoint_target(int(mode)) if float(mode).is_integer() else None
        if not resolved:
            raise ValueError(f"Cannot resolve curve automatically in mode {js_str(mode)} (e.g. hot water or "
                             "reserve). Select heating, cooling, floor, or hot water explicitly.")
        return resolved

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
            return current >= threshold
        if condition == "below":
            return current <= threshold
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
                current = self._text(self._cap("adlar_mode"))
                expected = HEATING_MODE_TO_MODBUS.get(self._text(args.get("mode")))
                return expected is not None and current == str(expected)

            def work_mode_is(args: Args) -> bool:
                log("FlowCardManagerService: Work mode condition triggered", {"args": args})
                return self._cap("adlar_enum_work_mode_modbus") == args.get("mode")

            def capacity_setting_is(args: Args) -> bool:
                log("FlowCardManagerService: Capacity setting condition triggered", {"args": args})
                return self._cap("adlar_enum_capacity_set_modbus") == args.get("capacity")

            def heating_curve_is(args: Args) -> bool:
                log("FlowCardManagerService: Heating curve condition triggered", {"args": args})
                return self._cap("adlar_enum_countdown_set") == args.get("curve")

            def fault_active(_args: Args) -> bool:
                count = js_number(js_default(self._cap("adlar_fault"), 0))
                text = self._text(self._cap("adlar_fault_active")).strip()
                return count > 0 or len(text) > 0

            def oil_return_active(_args: Args) -> bool:
                return self._cap(OIL_RETURN_STATE) is True

            def compressor_running(_args: Args) -> bool:
                frequency = js_number(js_default(self._cap("measure_frequency.compressor_freq"), 0))
                return self._cap("adlar_state_compressor_state") is True or frequency > 0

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
                ("device_power_is_modbus", device_power_is),
                ("target_temperature_is_modbus", target_temperature_is),
                ("hotwater_temperature_is_modbus", hotwater_temperature_is),
                ("heating_mode_is_modbus", heating_mode_is),
                ("work_mode_is_modbus", work_mode_is),
                ("capacity_setting_is_modbus", capacity_setting_is),
                ("heating_curve_is_modbus", heating_curve_is),
                ("fault_active_modbus", fault_active),
                ("compressor_running_modbus", compressor_running),
                ("oil_return_active_modbus", oil_return_active),
                ("temperature_above_modbus", above("measure_temperature.ambient", "temperature")),
                ("power_above_threshold_modbus", above("measure_power", "threshold")),
                ("total_consumption_above_modbus", above("meter_power", "threshold")),
                ("cop_efficiency_check_modbus", cop_efficiency_check),
                ("daily_cop_above_threshold_modbus", cop_above("adlar_cop_daily", 2.5, "Daily")),
                ("monthly_cop_above_threshold_modbus", cop_above("adlar_cop_monthly", 3.0, "Monthly")),
                ("cop_trend_analysis_modbus", cop_trend_analysis),
                ("price_in_cheapest_hours_modbus", price_in_cheapest_hours),
                ("price_trend_is_modbus", price_trend_is),
                ("price_vs_daily_average_modbus", price_vs_daily_average),
                ("temperature_differential_modbus", temperature_differential),
                ("water_flow_rate_check_modbus", water_flow_rate_check),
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

            self._flow_card_listeners["force_insight_analysis_modbus"] = self._homey.flow.get_action_card(
                "force_insight_analysis_modbus").register_run_listener(force_insight_analysis)
            self._flow_card_listeners["calculate_preheat_time_modbus"] = self._homey.flow.get_action_card(
                "calculate_preheat_time_modbus").register_run_listener(self._calculate_preheat_time)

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

            self._register_condition("insight_is_active_modbus", insight_is_active)
            self._register_condition("confidence_above_modbus", confidence_above)
            self._register_condition("savings_above_modbus", savings_above)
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

            self._flow_card_listeners["generate_performance_report_modbus"] = self._homey.flow.get_action_card(
                "generate_performance_report_modbus").register_run_listener(generate)
            self._report_ready_trigger_card = self._homey.flow.get_device_trigger_card(
                "performance_report_ready_modbus")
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

            async def calculate_linear_heating_curve(args: Args) -> dict:
                self._logger("FlowCardManagerService: Calculate linear heating curve action triggered",
                             {"args": args})
                outdoor = parse_flow_number(self._text(args.get("outdoor_temp")) if "outdoor_temp" in args
                                            else "undefined")
                if not math.isfinite(outdoor):
                    raise ValueError(f"Invalid outdoor temperature: '{self._text(args.get('outdoor_temp'))}'. "
                                     "Must be a number.")
                reference = args["reference_temp"]  # L29: aanvoer bij −15 °C
                slope = args["slope_grade"] / 10  # L28: helling per 10 °C
                intercept = reference - slope * (-15)
                supply = slope * outdoor + intercept
                clamped = max(20, min(65, js_round(supply * 10) / 10))
                formula = f"y = {js_str(slope)}x + {js_to_fixed_str(intercept, 1)}"
                self._logger(f"FlowCardManagerService: Heating curve: outdoor={js_str(outdoor)}°C → "
                             f"supply={js_str(clamped)}°C ({formula})")
                return {"supply_temperature": clamped, "formula": formula}

            async def calculate_time_based_value(args: Args) -> dict:
                self._logger("FlowCardManagerService: Calculate time-based value action triggered", {"args": args})
                result = time_schedule_calculator.evaluate(
                    args.get("schedule"), datetime.fromtimestamp(node_compat.now_ms() / 1000, UTC),
                    resolve_homey_timezone(self._homey))
                self._logger(f"FlowCardManagerService: Time schedule result: {js_str(result)}")
                return {"result_value": result}

            for card_id, listener in (
                ("get_seasonal_mode_modbus", get_seasonal_mode),
                ("calculate_curve_value_modbus", calculate_curve_value),
                ("calculate_linear_heating_curve_modbus", calculate_linear_heating_curve),
                ("calculate_time_based_value_modbus", calculate_time_based_value),
            ):
                self._flow_card_listeners[card_id] = \
                    self._homey.flow.get_action_card(card_id).register_run_listener(listener)
            self._logger("FlowCardManagerService: Utility action cards registered (5 cards)")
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

    async def update_settings(self, changed_keys: list[str]) -> None:
        if any(key in FLOW_SETTING_KEYS for key in changed_keys):
            self._logger("FlowCardManagerService: Flow settings changed, updating flow cards")
            await self.update_flow_cards()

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
