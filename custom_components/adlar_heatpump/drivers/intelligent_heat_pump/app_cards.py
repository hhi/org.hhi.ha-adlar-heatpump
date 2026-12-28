"""Port van de flowkaarten die `app.ts` van de hoofdrepo registreert (`initFlowCards`), voor de Tuya-driver.

In Homey registreert de app deze kaarten één keer; in de vertaallaag heeft elk device een eigen `homey.flow`, dus het
Tuya-device registreert ze bij het starten (zoals `registerPowerThresholdTrigger` in beide devices):

- de patroonkaarten van `lib/tuya/flow-helpers.ts` (instelacties, eenvoudige voorwaarden, alarmtriggers);
- `registerPowerThresholdTrigger` en `registerEnergyFlowThresholds`;
- de vier voorwaarden met eigen logica (`registerComplexConditions`);
- de run listeners van de triggers met een drempel of richting (`registerChangedTriggerRunListeners`);
- de rekenacties: curve, stooklijn L28/L29, tijdschema en seizoensmodus.

Niet geport: het zelfherstel (`SelfHealingRegistry`, zie "Niet geport" in docs/plan.md). In Homey zet dat een kaart
na 50 fouten per uur een uur lang uit, waarna elke flow van die kaart start; hier telt een fout niet mee en start de
flow bij een fout niet, zoals in Homey vóór die grens.

Sinds 3.16.5 accepteren zes triggers (buiten-, aanvoer- en retourtemperatuur, compressor- en ventilatorfrequentie,
waterdoorstroming) een waarde of drempel van 0 (`Number.isFinite`), leest `water_flow_rate_check` het veld
`flow_rate`, en vergelijkt `cop_calculation_method_is` met de methode van de laatste COP-berekening
(zoals Homey 3.16.5).
"""
from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from ...lib.shared import curve_calculator, node_compat, time_schedule_calculator
from ...lib.shared.energy_flow_thresholds import register_energy_flow_thresholds
from ...lib.shared.js_compat import js_is_finite_number, js_round, js_str
from ...lib.shared.power_threshold_monitor import register_power_threshold_trigger
from ...lib.shared.seasonal_mode_calculator import get_current_season
from ...lib.shared.utils.flow_number import parse_flow_number
from ...lib.shared.utils.time_format import resolve_homey_timezone
from ...lib.tuya.flow_helpers import (
    FLOW_PATTERNS,
    register_pulse_steps_alerts,
    register_simple_actions,
    register_simple_conditions,
    register_state_changes,
    register_temperature_alerts,
)

Args = dict[str, Any]

# Triggers met een drempel: kaart → veld van de kaart én van de state (v1.3.12: drempel, geen kruisingsrichting)
THRESHOLD_TRIGGERS = {
    "ambient_temperature_changed": "temperature",
    "inlet_temperature_changed": "temperature",
    "outlet_temperature_changed": "temperature",
    "compressor_efficiency_alert": "frequency",
    "fan_motor_efficiency_alert": "frequency",
    "water_flow_alert": "flow_rate",
    "coiler_temperature_alert": "temperature",
    "discharge_temperature_alert": "temperature",
    "suction_temperature_alert": "temperature",
    "high_pressure_temperature_alert": "temperature",
    "low_pressure_temperature_alert": "temperature",
    "incoiler_temperature_alert": "temperature",
    "tank_temperature_alert": "temperature",
    "economizer_inlet_temperature_alert": "temperature",
    "economizer_outlet_temperature_alert": "temperature",
    "eev_pulse_steps_alert": "pulse_steps",
    "evi_pulse_steps_alert": "pulse_steps",
}
# Deze zes controleren met Number.isFinite (3.16.5); de alarmkaarten met typeof
FINITE_TRIGGERS = {"ambient_temperature_changed", "inlet_temperature_changed", "outlet_temperature_changed",
                   "compressor_efficiency_alert", "fan_motor_efficiency_alert", "water_flow_alert"}
# COP-triggers: richting van de wijziging én drempel
COP_TRIGGERS = ("cop_efficiency_changed", "daily_cop_efficiency_changed", "monthly_cop_efficiency_changed")


def _is_number(value: Any) -> bool:
    """`typeof value === 'number'`."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _or_zero(value: Any) -> Any:
    """`value || 0` voor een capability-waarde: null, 0 en NaN worden 0."""
    if value is None or value is False or (_is_number(value) and (value == 0 or math.isnan(value))):
        return 0
    return value


class _AppHost:
    """Wat flow-helpers van `app` gebruikt: `homey`, `log` en `error`, en de bewaarde triggerkaarten."""

    def __init__(self, device: Any) -> None:
        self.homey = device.homey
        self.log = device.log
        self.error = device.error


def register_app_flow_cards(device: Any) -> None:
    """`initFlowCards` van app.ts, voor de `homey.flow` van dit device."""
    flow = device.homey.flow
    host = _AppHost(device)
    register_temperature_alerts(host, FLOW_PATTERNS["temperatureAlerts"])
    register_pulse_steps_alerts(host, FLOW_PATTERNS["pulseStepsAlerts"])
    register_state_changes(host, FLOW_PATTERNS["stateChanges"])
    register_simple_actions(host, FLOW_PATTERNS["simpleActions"])
    register_simple_conditions(host, FLOW_PATTERNS["simpleConditions"])

    register_power_threshold_trigger(flow)
    register_energy_flow_thresholds(flow)
    _register_complex_conditions(device)
    _register_changed_trigger_run_listeners(device)
    _register_calculator_cards(device)


# ── registerComplexConditions ──────────────────────────────────────────────────


def _register_complex_conditions(device: Any) -> None:
    flow = device.homey.flow

    def guarded(name: str, field: str, check: Any, valid: Any = _is_number) -> Any:
        def run(args: Args) -> bool:
            try:
                if not args or args.get("device") is None or not valid(args.get(field)):
                    device.error(f"{name}: Invalid args", {"args": args})
                    return False
                return bool(check(args["device"], args[field]))
            except Exception as err:  # noqa: BLE001 - zoals de hoofdrepo: fout → false
                device.error(f"{name} runListener error:", err)
                return False
        return run

    def temperature_differential(target: Any, differential: float) -> bool:
        inlet = target.get_capability_value("measure_temperature.temp_top")
        outlet = target.get_capability_value("measure_temperature.temp_bottom")
        # Een ontbrekende meting is geen 0 °C: zonder beide temperaturen is er geen verschil
        if not js_is_finite_number(inlet) or not js_is_finite_number(outlet):
            return False
        return abs(inlet - outlet) > differential

    def electrical_balance(target: Any, tolerance: float) -> bool:
        currents = [_or_zero(target.get_capability_value(cap))
                    for cap in ("measure_current.cur_current", "measure_current.b_cur", "measure_current.c_cur")]
        average = sum(currents) / 3
        allowed = (tolerance / 100) * average
        return all(abs(current - average) <= allowed for current in currents)

    def water_flow_rate(target: Any, flow_rate: float) -> bool:
        return _or_zero(target.get_capability_value("measure_water")) > flow_rate

    def pulse_steps_differential(target: Any, differential: float) -> bool:
        eev = _or_zero(target.get_capability_value("adlar_measure_pulse_steps_temp_current"))
        evi = _or_zero(target.get_capability_value("adlar_measure_pulse_steps_effluent_temp"))
        return abs(eev - evi) > differential

    for card_id, field, check, valid in (
        ("temperature_differential", "differential", temperature_differential, _is_number),
        ("electrical_balance_check", "tolerance", electrical_balance, _is_number),
        ("water_flow_rate_check", "flow_rate", water_flow_rate, js_is_finite_number),
        ("system_pulse_steps_differential", "differential", pulse_steps_differential, _is_number),
    ):
        flow.get_condition_card(card_id).register_run_listener(guarded(card_id, field, check, valid))

    def cop_method(args: Args) -> bool:
        target = (args or {}).get("device")
        diagnostic = target.get_cop_diagnostic() if hasattr(target, "get_cop_diagnostic") else None
        return isinstance(args.get("method"), str) and (diagnostic or {}).get("method") == args["method"]

    flow.get_condition_card("cop_calculation_method_is").register_run_listener(cop_method)


# ── registerChangedTriggerRunListeners ─────────────────────────────────────────


def _register_changed_trigger_run_listeners(device: Any) -> None:
    flow = device.homey.flow

    async def cop_trend(args: Args, state: Args | None = None) -> bool:
        return args.get("trend_type") == "any" or args.get("trend_type") == (state or {}).get("trend")

    flow.get_device_trigger_card("cop_trend_detected").register_run_listener(cop_trend)

    def threshold_listener(card_id: str, field: str) -> Any:
        valid = js_is_finite_number if card_id in FINITE_TRIGGERS else _is_number

        async def run(args: Args, state: Args | None = None) -> bool:
            try:
                state = state or {}
                if not state.get("condition") or not valid(state.get(field)):
                    device.error(f"{card_id}: Invalid state object", {"state": state})
                    return False
                if not args or not args.get("condition") or not valid(args.get(field)):
                    device.error(f"{card_id}: Invalid args object", {"args": args})
                    return False
                current, threshold = state[field], args[field]
                return current >= threshold if args["condition"] == "above" else current <= threshold
            except Exception as err:  # noqa: BLE001 - zoals de hoofdrepo: fout → flow start niet
                device.error(f"{card_id} runListener error:", err)
                return False
        return run

    for card_id, field in THRESHOLD_TRIGGERS.items():
        flow.get_device_trigger_card(card_id).register_run_listener(threshold_listener(card_id, field))

    def cop_listener(card_id: str) -> Any:
        async def run(args: Args, state: Args | None = None) -> bool:
            try:
                state = state or {}
                if not state.get("condition") or not _is_number(state.get("cop_value")):
                    device.error(f"{card_id}: Invalid state", {"state": state})
                    return False
                if not args or not args.get("condition") or not _is_number(args.get("threshold")):
                    device.error(f"{card_id}: Invalid args", {"args": args})
                    return False
                if args["condition"] == "above":
                    return state["condition"] == "above" and state["cop_value"] >= args["threshold"]
                return state["condition"] == "below" and state["cop_value"] <= args["threshold"]
            except Exception as err:  # noqa: BLE001
                device.error(f"{card_id} runListener error:", err)
                return False
        return run

    for card_id in COP_TRIGGERS:
        flow.get_device_trigger_card(card_id).register_run_listener(cop_listener(card_id))
    device.log("Changed trigger runListeners registered successfully")


# ── Rekenacties ────────────────────────────────────────────────────────────────


def _parse_number(raw: Any, kind_error: str, invalid: str) -> float:
    """Een getal of een tekst met een getal, met punt of komma, zoals de rekenkaarten van app.ts."""
    if _is_number(raw):
        value = float(raw)
    elif isinstance(raw, str):
        value = parse_flow_number(raw)
    else:
        raise ValueError(kind_error)
    if math.isnan(value) or not math.isfinite(value):
        raise ValueError(invalid)
    return value


def _now() -> datetime:
    return datetime.fromtimestamp(node_compat.now_ms() / 1000, UTC)


def _register_calculator_cards(device: Any) -> None:
    flow = device.homey.flow

    async def calculate_curve_value(args: Args) -> dict:
        raw, curve = args.get("input_value"), args.get("curve")
        try:
            value = _parse_number(raw, "Input value must be a number or numeric string",
                                  f'Input value must be a valid number (received: "{js_str(raw)}")')
            if not curve or not isinstance(curve, str) or not curve.strip():
                raise ValueError("Curve definition cannot be empty")
            result = curve_calculator.evaluate(value, curve)
            device.log(f"Curve calculation successful: {js_str(value)} → {js_str(result)}")
            return {"result_value": result}
        except Exception as err:
            device.error("Curve calculation failed:", err)
            raise ValueError(f"Curve calculation failed: {err}") from err

    async def calculate_linear_heating_curve(args: Args) -> dict:
        raw, reference, slope_grade = args.get("outdoor_temp"), args.get("reference_temp"), args.get("slope_grade")
        reference_outdoor = -15  # Adlar: L29 geldt bij −15 °C
        try:
            outdoor = _parse_number(raw, "Outdoor temperature must be a number or numeric string",
                                    f'Outdoor temperature must be valid (received: "{js_str(raw)}")')
            if not _is_number(reference) or not _is_number(slope_grade) \
                    or math.isnan(reference) or math.isnan(slope_grade):
                raise ValueError("All parameters must be valid numbers")
            slope = slope_grade / 10  # L28: helling per 10 °C
            intercept = reference - slope * reference_outdoor
            supply = js_round((slope * outdoor + intercept) * 10) / 10
            formula = f"y = {js_str(js_round(slope * 100) / 100)}x + {js_str(js_round(intercept * 100) / 100)}"
            device.log(f"Custom stooklijn (L29={js_str(reference)}, L28={js_str(slope_grade)}): "
                       f"{js_str(outdoor)}°C → {js_str(supply)}°C ({formula})")
            return {"supply_temperature": supply, "formula": formula}
        except Exception as err:
            device.error("Adlar Custom heating curve calculation failed:", err)
            raise ValueError(f"Custom heating curve failed: {err}") from err

    async def calculate_time_based_value(args: Args) -> dict:
        schedule = args.get("schedule")
        try:
            if not schedule or not isinstance(schedule, str) or not schedule.strip():
                raise ValueError("Schedule definition cannot be empty")
            result = time_schedule_calculator.evaluate(schedule, _now(), resolve_homey_timezone(device.homey))
            device.log(f"Time schedule calculation successful: {js_str(result)}")
            return {"result_value": result}
        except Exception as err:
            device.error("Time schedule calculation failed:", err)
            raise ValueError(f"Time schedule calculation failed: {err}") from err

    async def get_seasonal_mode(_args: Args) -> dict:
        try:
            season = get_current_season(_now(), resolve_homey_timezone(device.homey))
            device.log(f"Seasonal mode: {season['mode']} ({js_str(season['daysUntilSeasonChange'])} days until change)")
            return {"mode": season["mode"], "is_heating_season": season["isHeatingSeason"],
                    "is_cooling_season": season["isCoolingSeason"],
                    "days_until_season_change": season["daysUntilSeasonChange"]}
        except Exception as err:
            device.error("Seasonal mode calculation failed:", err)
            raise ValueError(f"Seasonal mode calculation failed: {err}") from err

    for card_id, listener in (
        ("calculate_curve_value", calculate_curve_value),
        ("calculate_linear_heating_curve", calculate_linear_heating_curve),
        ("calculate_time_based_value", calculate_time_based_value),
        ("get_seasonal_mode", get_seasonal_mode),
    ):
        flow.get_action_card(card_id).register_run_listener(listener)
