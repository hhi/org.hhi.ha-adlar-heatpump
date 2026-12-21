"""Port van lib/aurora3/services/snapshot-trigger-service.ts: flowtriggers uit opeenvolgende Aurora III-momentopnames.

Kopie van de Modbus-port met de verschillen van de hoofdrepo: kaarten met `_aurora3`, de sensornamen van Aurora III,
de modusnamen van Reg 4-2100 (Off, Cooling, Heating, Auto), geen werkmodus, geen binnenspoel-, economizer- en
druktemperaturen, de storingsomschrijving is de code zelf, en het debiet (m³/h) gaat in L/min naar de kaart.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ...shared.js_compat import js_round

MODE_OPTIONS: dict[int, str] = {0: "Off", 1: "Cooling", 2: "Heating", 4: "Auto"}

CARD_PROFILES: dict[str, dict] = {
    "ambient_temperature_changed_aurora3": {"threshold": 0.5, "stateField": "temperature"},
    "inlet_temperature_changed_aurora3": {"threshold": 0.5, "stateField": "temperature"},
    "outlet_temperature_changed_aurora3": {"threshold": 0.5, "stateField": "temperature"},
    "coiler_temperature_alert_aurora3": {"threshold": 2, "stateField": "temperature"},
    "tank_temperature_alert_aurora3": {"threshold": 2, "stateField": "temperature"},
    "suction_temperature_alert_aurora3": {"threshold": 2, "stateField": "temperature"},
    "discharge_temperature_alert_aurora3": {"threshold": 2, "stateField": "temperature"},
    "eev_pulse_steps_alert_aurora3": {"threshold": 20, "stateField": "pulse_steps"},
    "evi_pulse_steps_alert_aurora3": {"threshold": 20, "stateField": "pulse_steps"},
    "water_flow_alert_aurora3": {"threshold": 1, "stateField": "flow_rate"},
    "compressor_efficiency_alert_aurora3": {"threshold": 5, "stateField": "frequency"},
    "fan_motor_efficiency_alert_aurora3": {"threshold": 5, "stateField": "frequency"},
}

TriggerFn = Callable[[str, dict, dict], None]


def _round1(value: float) -> float:
    return js_round(value * 10) / 10


def _mode_name(mode: int) -> str:
    return MODE_OPTIONS.get(mode, str(mode))


class SnapshotTriggerService:
    def __init__(self) -> None:
        self._last_values: dict[str, float] = {}
        self._last_heating_mode: int | None = None
        self._last_active_faults: list[str] = []

    def detect(self, snap: Any, trigger: TriggerFn) -> None:
        self._detect_changed_triggers(snap, trigger)
        self._detect_alert_triggers(snap, trigger)

    @staticmethod
    def _sensor(snap: Any, key: str) -> float | None:
        """``snap.sensors.<key>?.value``"""
        sensor = snap.sensors.get(key)
        return None if sensor is None else sensor.value

    def _detect_changed_triggers(self, snap: Any, trigger: TriggerFn) -> None:
        self._detect_numeric_change("ambient", self._sensor(snap, "ambientT4"), "ambient_temperature_changed_aurora3",
                                    trigger, lambda v: {"current_temperature": _round1(v)})
        self._detect_inlet_outlet_change("inlet", self._sensor(snap, "retourTE1"), "inlet_temperature_changed_aurora3",
                                         "inlet_temperature_value_changed_aurora3", trigger)
        self._detect_inlet_outlet_change("outlet", self._sensor(snap, "aanvoerTA"),
                                         "outlet_temperature_changed_aurora3",
                                         "outlet_temperature_value_changed_aurora3", trigger)

        mode = snap.control.mode
        if self._last_heating_mode is not None and mode != self._last_heating_mode:
            trigger("heating_mode_changed",
                    {"mode": _mode_name(mode), "previous_mode": _mode_name(self._last_heating_mode)}, {})
        self._last_heating_mode = mode

        current = snap.status.activeFaults
        for fault in [f for f in current if f not in self._last_active_faults]:
            trigger("fault_detected_aurora3", {"fault_code": fault, "fault_description": fault},
                    {"faultCode": fault, "fault_description": fault})
        self._last_active_faults = list(current)

    def _detect_alert_triggers(self, snap: Any, trigger: TriggerFn) -> None:
        for key, sensor, card in (
            ("dhwTank", "dhwTankTemp", "tank_temperature_alert_aurora3"),
            ("outerCoil", "outerCoilT3", "coiler_temperature_alert_aurora3"),
            ("suction", "suctionTH", "suction_temperature_alert_aurora3"),
            ("exhaust", "dischargeTP", "discharge_temperature_alert_aurora3"),
        ):
            self._detect_numeric_change(key, self._sensor(snap, sensor), card, trigger,
                                        lambda v: {"current_temperature": _round1(v), "threshold_temperature": v})
        self._detect_numeric_change("eevStep", self._sensor(snap, "eevStep"), "eev_pulse_steps_alert_aurora3",
                                    trigger, lambda v: {"current_pulse_steps": js_round(v), "threshold_pulse_steps": v})
        self._detect_numeric_change("eviStep", self._sensor(snap, "eviStep"), "evi_pulse_steps_alert_aurora3",
                                    trigger, lambda v: {"current_pulse_steps": js_round(v), "threshold_pulse_steps": v})
        self._detect_numeric_change("waterFlow", self._flow_liters_per_minute(snap.sensors.get("waterFlow")),
                                    "water_flow_alert_aurora3", trigger,
                                    lambda v: {"current_flow_rate": _round1(v), "threshold_flow_rate": v})
        self._detect_numeric_change("compFreq", self._sensor(snap, "compRunningFreq"),
                                    "compressor_efficiency_alert_aurora3", trigger,
                                    lambda v: {"current_frequency": _round1(v), "threshold_frequency": v})
        self._detect_numeric_change("fanSpeed", self._sensor(snap, "fanSpeed"), "fan_motor_efficiency_alert_aurora3",
                                    trigger, lambda v: {"current_fan_frequency": _round1(v), "threshold_frequency": v})

    def _detect_inlet_outlet_change(self, key: str, value: float | None, threshold_card: str, change_card: str,
                                    trigger: TriggerFn) -> None:
        if value is None:
            return
        previous = self._last_values.get(key)
        if previous is not None and abs(value - previous) >= 0.5:
            condition = "above" if value > previous else "below"
            trigger(threshold_card, {"current_temperature": _round1(value)},
                    {"condition": condition, "temperature": value, "currentValue": value})
            trigger(change_card, {"current_temperature": _round1(value), "previous_temperature": _round1(previous),
                                  "delta_temperature": _round1(value - previous)}, {})
        self._last_values[key] = value

    def _detect_numeric_change(self, key: str, value: float | None, card: str, trigger: TriggerFn,
                               tokens_for_value: Callable[[float], dict]) -> None:
        if value is None:
            return
        profile = CARD_PROFILES.get(card, {"threshold": 0.5, "stateField": "currentValue"})
        previous = self._last_values.get(key)
        if previous is not None and abs(value - previous) >= profile["threshold"]:
            condition = "above" if value > previous else "below"
            trigger(card, tokens_for_value(value),
                    {"condition": condition, profile["stateField"]: value, "currentValue": value})
        self._last_values[key] = value

    @staticmethod
    def _flow_liters_per_minute(flow: Any) -> float | None:
        if flow is None or flow.value is None:
            return None
        return (flow.value * 1000) / 60 if flow.unit == "m³/h" else flow.value
