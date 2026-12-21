"""Port van lib/modbus/services/snapshot-trigger-service.ts: flowtriggers uit opeenvolgende Modbus-momentopnames.

Vergelijkt elke momentopname met de vorige en roept de trigger aan bij een wijziging van ten minste de drempel van de
kaart (0,5 °C, 2 °C, 20 stappen, 1 L/min of 5 Hz), bij een andere stand of werkmodus en bij een nieuwe storing.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ...shared.js_compat import js_round
from ..protocol.adlar_enum_mappers import user_mode_to_work_mode_id
from ..protocol.adlar_modbus_registers import MODE_OPTIONS, describe_fault

CARD_PROFILES: dict[str, dict] = {
    "ambient_temperature_changed_modbus": {"threshold": 0.5, "stateField": "temperature"},
    "inlet_temperature_changed_modbus": {"threshold": 0.5, "stateField": "temperature"},
    "outlet_temperature_changed_modbus": {"threshold": 0.5, "stateField": "temperature"},
    "coiler_temperature_alert_modbus": {"threshold": 2, "stateField": "temperature"},
    "incoiler_temperature_alert_modbus": {"threshold": 2, "stateField": "temperature"},
    "tank_temperature_alert_modbus": {"threshold": 2, "stateField": "temperature"},
    "suction_temperature_alert_modbus": {"threshold": 2, "stateField": "temperature"},
    "discharge_temperature_alert_modbus": {"threshold": 2, "stateField": "temperature"},
    "economizer_inlet_temperature_alert_modbus": {"threshold": 2, "stateField": "temperature"},
    "economizer_outlet_temperature_alert_modbus": {"threshold": 2, "stateField": "temperature"},
    "high_pressure_temperature_alert_modbus": {"threshold": 2, "stateField": "temperature"},
    "low_pressure_temperature_alert_modbus": {"threshold": 2, "stateField": "temperature"},
    "eev_pulse_steps_alert_modbus": {"threshold": 20, "stateField": "pulse_steps"},
    "evi_pulse_steps_alert_modbus": {"threshold": 20, "stateField": "pulse_steps"},
    "water_flow_alert_modbus": {"threshold": 1, "stateField": "flow_rate"},
    "compressor_efficiency_alert_modbus": {"threshold": 5, "stateField": "frequency"},
    "fan_motor_efficiency_alert_modbus": {"threshold": 5, "stateField": "frequency"},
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
        self._last_work_mode: int | None = None

    def detect(self, snap: Any, trigger: TriggerFn) -> None:
        self._detect_changed_triggers(snap, trigger)
        self._detect_alert_triggers(snap, trigger)

    @staticmethod
    def _sensor(snap: Any, key: str) -> float | None:
        """``snap.sensors.<key>?.value``"""
        sensor = snap.sensors.get(key)
        return None if sensor is None else sensor.value

    def _detect_changed_triggers(self, snap: Any, trigger: TriggerFn) -> None:
        self._detect_numeric_change("ambient", self._sensor(snap, "ambientT1"), "ambient_temperature_changed_modbus",
                                    trigger, lambda v: {"current_temperature": _round1(v)})
        self._detect_inlet_outlet_change("inlet", self._sensor(snap, "inletT6"), "inlet_temperature_changed_modbus",
                                         "inlet_temperature_value_changed", trigger)
        self._detect_inlet_outlet_change("outlet", self._sensor(snap, "outletT7"),
                                         "outlet_temperature_changed_modbus", "outlet_temperature_value_changed",
                                         trigger)

        mode = snap.control.mode
        if self._last_heating_mode is not None and mode != self._last_heating_mode:
            trigger("heating_mode_changed",
                    {"mode": _mode_name(mode), "previous_mode": _mode_name(self._last_heating_mode)}, {})
        self._last_heating_mode = mode

        work_mode = snap.control.userMode
        if self._last_work_mode is not None and work_mode != self._last_work_mode:
            trigger("work_mode_changed", {"mode": user_mode_to_work_mode_id(work_mode),
                                          "previous_mode": user_mode_to_work_mode_id(self._last_work_mode)}, {})
        self._last_work_mode = work_mode

        current = snap.status.activeFaults
        for fault in [f for f in current if f not in self._last_active_faults]:
            trigger("fault_detected_modbus", {"fault_code": fault, "fault_description": describe_fault(fault)},
                    {"faultCode": fault, "fault_description": describe_fault(fault)})
        self._last_active_faults = list(current)

    def _detect_alert_triggers(self, snap: Any, trigger: TriggerFn) -> None:
        for key, sensor, card in (
            ("dhwTank", "dhwTankTemp", "tank_temperature_alert_modbus"),
            ("outerCoil", "outerCoilT2", "coiler_temperature_alert_modbus"),
            ("innerCoil", "innerCoilT3", "incoiler_temperature_alert_modbus"),
            ("suction", "suctionT4", "suction_temperature_alert_modbus"),
            ("exhaust", "exhaustT5", "discharge_temperature_alert_modbus"),
            ("econIn", "econInT8", "economizer_inlet_temperature_alert_modbus"),
            ("econOut", "econOutT9", "economizer_outlet_temperature_alert_modbus"),
            ("hpSat", "hpSatTemp", "high_pressure_temperature_alert_modbus"),
            ("lpSat", "lpSatTemp", "low_pressure_temperature_alert_modbus"),
        ):
            self._detect_numeric_change(key, self._sensor(snap, sensor), card, trigger,
                                        lambda v: {"current_temperature": _round1(v), "threshold_temperature": v})
        self._detect_numeric_change("eevStep", self._sensor(snap, "eevStep"), "eev_pulse_steps_alert_modbus", trigger,
                                    lambda v: {"current_pulse_steps": js_round(v), "threshold_pulse_steps": v})
        self._detect_numeric_change("eviStep", self._sensor(snap, "eviStep"), "evi_pulse_steps_alert_modbus", trigger,
                                    lambda v: {"current_pulse_steps": js_round(v), "threshold_pulse_steps": v})
        self._detect_numeric_change("waterFlow", self._sensor(snap, "waterFlow"), "water_flow_alert_modbus", trigger,
                                    lambda v: {"current_flow_rate": _round1(v), "threshold_flow_rate": v})
        self._detect_numeric_change("compFreq", self._sensor(snap, "compRunningFreq"),
                                    "compressor_efficiency_alert_modbus", trigger,
                                    lambda v: {"current_frequency": _round1(v), "threshold_frequency": v})
        self._detect_numeric_change("fanSpeed", self._sensor(snap, "fanSpeed"), "fan_motor_efficiency_alert_modbus",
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
