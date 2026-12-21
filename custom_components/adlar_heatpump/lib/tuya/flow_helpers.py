"""Port van lib/tuya/flow-helpers.ts: flowkaarten van de Tuya-driver die volgens een vast patroon werken.

In Homey registreert `app.ts` deze kaarten één keer voor de app. In de vertaallaag heeft elk device zijn eigen
`homey.flow`, dus het Tuya-device registreert ze bij het starten. `app` is een object met `homey`, `log` en `error`.
De triggerkaarten worden, zoals in de hoofdrepo, onder `<kaart-id zonder _>Trigger` op `app` bewaard.
"""
from __future__ import annotations

import os
from typing import Any, Literal, TypedDict

from ..shared.utils.indoor_target import clamp_indoor_target


class FlowCardPattern(TypedDict, total=False):
    cardId: str
    capabilityName: str
    pattern: Literal["temperature_alert", "pulse_steps_alert", "state_change", "simple_action", "simple_condition"]
    sensorType: str
    requiresCapability: str
    limitToIndoorTargetRange: bool  # begrenzen tot het bereik van de gewenste binnentemperatuur (v3.7.1, R9)


def _debug() -> bool:
    return os.environ.get("DEBUG") == "1"


def _store_triggers(app: Any, patterns: list[FlowCardPattern]) -> None:
    for pattern in patterns:
        card = app.homey.flow.get_device_trigger_card(pattern["cardId"])
        setattr(app, f"{pattern['cardId'].replace('_', '')}Trigger", card)


def register_temperature_alerts(app: Any, patterns: list[FlowCardPattern]) -> None:
    if getattr(app, "triggers", None) is None:
        app.triggers = {}
    for pattern in patterns:
        app.triggers[f"{pattern['cardId'].replace('_', '')}Trigger"] = app.homey.flow.get_device_trigger_card(
            pattern["cardId"])


def register_pulse_steps_alerts(app: Any, patterns: list[FlowCardPattern]) -> None:
    _store_triggers(app, patterns)


def register_state_changes(app: Any, patterns: list[FlowCardPattern]) -> None:
    _store_triggers(app, patterns)


def _value_args(args: dict) -> list[str]:
    return [key for key in args if key != "device"]


def register_simple_actions(app: Any, patterns: list[FlowCardPattern]) -> None:
    for pattern in patterns:
        card = app.homey.flow.get_action_card(pattern["cardId"])

        async def run(args: dict, state: Any = None, pattern: FlowCardPattern = pattern) -> bool:
            if _debug():
                app.log(f"Action flow card triggered: {pattern['cardId']}", {"args": args, "state": state})
            device = args["device"]
            capability = pattern.get("capabilityName")
            required = pattern.get("requiresCapability")
            if required and not device.has_capability(required):
                if _debug():
                    app.log(f"Action {pattern['cardId']} requires {required} capability, but device "
                            f"{device.get_name()} doesn't support it")
                raise RuntimeError(f"This action requires {required} capability which is not supported by this "
                                   "device")
            if not capability:
                if _debug():
                    app.log(f"No capability mapping for action {pattern['cardId']}")
                return False
            keys = _value_args(args)
            value = args[keys[0]] if keys else None
            # v3.7.1 (R9): begrenzen tot 15–25 °C in plaats van weigeren (bijv. vorstbeveiliging 7 °C)
            if pattern.get("limitToIndoorTargetRange"):
                requested = float(value)
                limited = clamp_indoor_target(requested)
                if limited["clamped"]:
                    app.log(f"Action {pattern['cardId']}: desired indoor temperature {requested}°C limited to "
                            f"{limited['value']}°C")
                value = limited["value"]
            try:
                # Via de capability-listener, zodat het commando de warmtepomp bereikt
                await device.trigger_capability_listener(capability, value)
                if _debug():
                    app.log(f"Action flow card result: {pattern['cardId']} - Triggered {capability} to {value} for "
                            f"device {device.get_name()}")
                return True
            except Exception as err:
                app.error(f"Failed to trigger {capability} to {value}:", err)
                raise

        card.register_run_listener(run)


def register_simple_conditions(app: Any, patterns: list[FlowCardPattern]) -> None:
    for pattern in patterns:
        card = app.homey.flow.get_condition_card(pattern["cardId"])

        def run(args: dict, state: Any = None, pattern: FlowCardPattern = pattern) -> bool:
            if _debug():
                app.log(f"Condition flow card triggered: {pattern['cardId']}", {"args": args, "state": state})
            device = args["device"]
            capability = pattern.get("capabilityName")
            required = pattern.get("requiresCapability")
            if required and not device.has_capability(required):
                return False
            if not capability:
                return False
            try:
                current = device.get_capability_value(capability)
                if pattern["pattern"] == "simple_condition":
                    keys = _value_args(args)
                    threshold = args[keys[0]] if keys else None
                    return _js_number(current) > _js_number(threshold)
                return False
            except Exception as err:  # noqa: BLE001 - zoals de hoofdrepo: false bij een fout
                app.error(f"Failed to evaluate condition {pattern['cardId']}:", err)
                return False

        card.register_run_listener(run)


def _js_number(value: Any) -> float:
    """`Number(value)`: null en false 0, true 1, een tekst als getal, anders NaN (vergelijkingen met NaN zijn false)."""
    if value is None or value is False:
        return 0.0
    if value is True:
        return 1.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0.0
        try:
            return float(text)
        except ValueError:
            return float("nan")
    return float("nan")


FLOW_PATTERNS: dict[str, list[FlowCardPattern]] = {
    "temperatureAlerts": [
        {"cardId": "coiler_temperature_alert", "pattern": "temperature_alert", "sensorType": "coiler"},
        {"cardId": "high_pressure_temperature_alert", "pattern": "temperature_alert", "sensorType": "high_pressure"},
        {"cardId": "low_pressure_temperature_alert", "pattern": "temperature_alert", "sensorType": "low_pressure"},
        {"cardId": "incoiler_temperature_alert", "pattern": "temperature_alert", "sensorType": "incoiler"},
        {"cardId": "tank_temperature_alert", "pattern": "temperature_alert", "sensorType": "tank"},
        {"cardId": "suction_temperature_alert", "pattern": "temperature_alert", "sensorType": "suction"},
        {"cardId": "discharge_temperature_alert", "pattern": "temperature_alert", "sensorType": "discharge"},
        {"cardId": "economizer_inlet_temperature_alert", "pattern": "temperature_alert",
         "sensorType": "economizer_inlet"},
        {"cardId": "economizer_outlet_temperature_alert", "pattern": "temperature_alert",
         "sensorType": "economizer_outlet"},
    ],
    "pulseStepsAlerts": [
        {"cardId": "eev_pulse_steps_alert", "pattern": "pulse_steps_alert", "sensorType": "eev"},
        {"cardId": "evi_pulse_steps_alert", "pattern": "pulse_steps_alert", "sensorType": "evi"},
    ],
    "stateChanges": [],
    # Let op (Tuya-namen): set_capacity zet de warmwatercurve (DPS 11), set_heating_curve de stooklijn (DPS 13)
    "simpleActions": [
        {"cardId": "set_target_temperature", "pattern": "simple_action", "capabilityName": "target_temperature"},
        {"cardId": "set_desired_indoor_temperature", "pattern": "simple_action",
         "capabilityName": "target_temperature.indoor", "limitToIndoorTargetRange": True},
        {"cardId": "set_hotwater_temperature", "pattern": "simple_action", "capabilityName": "adlar_hotwater"},
        {"cardId": "set_heating_mode", "pattern": "simple_action", "capabilityName": "adlar_enum_mode"},
        {"cardId": "set_work_mode", "pattern": "simple_action", "capabilityName": "adlar_enum_work_mode"},
        {"cardId": "set_capacity", "pattern": "simple_action", "capabilityName": "adlar_enum_capacity_set"},
        {"cardId": "set_volume", "pattern": "simple_action", "capabilityName": "adlar_enum_volume_set"},
        {"cardId": "set_device_onoff", "pattern": "simple_action", "capabilityName": "onoff"},
        {"cardId": "set_water_mode", "pattern": "simple_action", "capabilityName": "adlar_enum_water_mode"},
        {"cardId": "set_heating_curve", "pattern": "simple_action", "capabilityName": "adlar_enum_countdown_set"},
    ],
    "simpleConditions": [
        {"cardId": "fault_active", "pattern": "simple_condition", "capabilityName": "adlar_fault"},
        {"cardId": "temperature_above", "pattern": "simple_condition",
         "capabilityName": "measure_temperature.around_temp"},
        {"cardId": "compressor_running", "pattern": "simple_condition",
         "capabilityName": "adlar_state_compressor_state"},
        {"cardId": "power_above_threshold", "pattern": "simple_condition", "capabilityName": "measure_power",
         "requiresCapability": "measure_power"},
        {"cardId": "total_consumption_above", "pattern": "simple_condition",
         "capabilityName": "meter_power.electric_total", "requiresCapability": "meter_power.electric_total"},
    ],
}
