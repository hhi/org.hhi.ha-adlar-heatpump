"""Port van lib/aurora3/services/modbus-cop-service.ts: COP per snapshot, gemiddelden en SCOP voor de Aurora III.

Subklasse van de Modbus-port met de verschillen van de hoofdrepo:
  - De COP- en SCOP-calculator van Aurora III (zonder methode `refrigerant_circuit`).
  - Met `cop_calculation_enabled` uit worden de COP-capabilities gewist (0, methode "uitgeschakeld", trend en
    SCOP-kwaliteit 'disabled') en wordt niets berekend.
  - Geen instelling `cop_max_threshold`: de calculator gebruikt zijn standaardgrenzen.
  - Databronnen: geen eigen vermogensregister (alleen het afgeleide vermogen en `unitPower`), debiet in m³/h omgerekend
    naar L/min, de sensornamen van Aurora III, geen druk- en economizertemperaturen; ventilator-rpm / 15 (vast in
    de service, geen registerconstante).
"""
from __future__ import annotations

from typing import Any

from ...shared.cop_diagnostics import describe_cop
from ...shared.js_compat import js_to_fixed
from ...shared.services.rolling_cop_calculator import to_cop_sample
from ...shared.utils.cop_method_display import format_cop_method_disabled, format_cop_method_display
from ...modbus.services.modbus_cop_service import (
    CapabilitySetter,
    ModbusCOPService as _ModbusCOPService,
    _first_defined,
    _first_positive,
    _sensor,
)
from .cop_calculator import COPCalculator
from .scop_calculator import SCOPCalculator

FAN_RPM_MULTIPLIER = 15

SCOP_SUPPORTED_METHODS = frozenset({
    "direct_thermal", "power_module", "power_estimation", "carnot_estimation", "valve_correlation",
    "temperature_difference",
})


class ModbusCOPService(_ModbusCOPService):
    scop_calculator_class = SCOPCalculator
    scop_supported_methods = SCOP_SUPPORTED_METHODS

    def process_snapshot(self, snap: Any, set_value: CapabilitySetter) -> None:
        if self.device.get_setting("cop_calculation_enabled") is False:
            self._add_rolling_sample(None)
            self._clear_cop_capabilities(set_value)
            return
        data = self._gather_device_data_sources(snap)
        translate = self.device.homey.__
        # Een expliciete nul van een externe meter mag niet terugvallen op een interne schatting.
        if data.get("electricalPower") == 0:
            self._diagnostic = describe_cop({"cop": 0, "method": "insufficient_data", "isOutlier": False}, data)
            set_value("adlar_cop", None)
            set_value("adlar_cop_method", format_cop_method_display(
                {"cop": 0, "method": "insufficient_data", "confidence": "low", "isOutlier": False}, translate))
            self._add_rolling_sample(None)
            self._maybe_update_rolling_cop_capabilities(set_value)
            return
        result = COPCalculator.calculate_cop(data, {"enableOutlierDetection": True})
        self._diagnostic = describe_cop(result, data)
        self._add_rolling_sample(to_cop_sample(result, data))
        method_display = format_cop_method_display(result, translate)
        if result["cop"] > 0 and not result["isOutlier"]:
            set_value("adlar_cop", js_to_fixed(result["cop"], 2))
            set_value("adlar_cop_method", method_display)
            self._add_scop_measurement(result, data, snap)
        else:
            set_value("adlar_cop", self._diagnostic["acceptedCOP"])
            set_value("adlar_cop_method", method_display)
        self._maybe_update_rolling_cop_capabilities(set_value)

    def _clear_cop_capabilities(self, set_value: CapabilitySetter) -> None:
        self._diagnostic = None
        set_value("adlar_cop", 0)
        set_value("adlar_cop_method", format_cop_method_disabled(self.device.homey.__))
        set_value("adlar_cop_daily", 0)
        set_value("adlar_cop_weekly", 0)
        set_value("adlar_cop_monthly", 0)
        set_value("adlar_cop_trend", "disabled")
        set_value("adlar_scop", 0)
        set_value("adlar_scop_quality", "disabled")

    def _gather_device_data_sources(self, snap: Any) -> dict:
        fresh = self._is_external_capability_fresh
        external_power = self._number_capability("adlar_external_power") if fresh("adlar_external_power") else None
        external_flow = self._number_capability("adlar_external_flow") if fresh("adlar_external_flow") else None
        external_ambient = self._number_capability("adlar_external_ambient")
        unit_power = _sensor(snap, "unitPower")
        internal_power_w = _first_positive(
            snap.power.derivedPowerKw * 1000,
            unit_power * 1000 if unit_power is not None else None,
        )
        voltage_a = _first_positive(_sensor(snap, "unitVoltage"), _sensor(snap, "acVoltage"))
        current_a = _first_positive(_sensor(snap, "unitCurrent"), _sensor(snap, "acCurrent"))
        voltage_b = _first_positive(_sensor(snap, "bPhaseVoltage"))
        current_b = _first_positive(_sensor(snap, "bPhaseCurrent"))
        voltage_c = _first_positive(_sensor(snap, "cPhaseVoltage"))
        current_c = _first_positive(_sensor(snap, "cPhaseCurrent"))
        fan_speed = _sensor(snap, "fanSpeed")
        return {
            "electricalPower": external_power if external_power is not None and external_power >= 0
            else internal_power_w,
            "waterFlowRate": _first_positive(external_flow, self._to_liters_per_minute(snap.sensors.get("waterFlow"))),
            "inletTemperature": _sensor(snap, "retourTE1"),
            "outletTemperature": _sensor(snap, "aanvoerTA"),
            "compressorFrequency": _sensor(snap, "compRunningFreq"),
            "ambientTemperature": _first_defined(external_ambient, _sensor(snap, "ambientT4")),
            "fanMotorFrequency": fan_speed / FAN_RPM_MULTIPLIER if fan_speed is not None else None,
            "suctionTemperature": _sensor(snap, "suctionTH"),
            "dischargeTemperature": _sensor(snap, "dischargeTP"),
            "eevPulseSteps": _sensor(snap, "eevStep"),
            "eviPulseSteps": _sensor(snap, "eviStep"),
            "powerModuleType": self._infer_power_module_type(internal_power_w, voltage_b, current_b, voltage_c,
                                                             current_c),
            "voltageA": voltage_a, "currentA": current_a,
            "voltageB": voltage_b, "currentB": current_b,
            "voltageC": voltage_c, "currentC": current_c,
            "internalPower": internal_power_w,
            "isDefrosting": snap.status.defrosting,
            "systemMode": snap.control.modeName,
        }

    @staticmethod
    def _to_liters_per_minute(flow_sensor: Any) -> float | None:
        if flow_sensor is None or flow_sensor.value is None:
            return None
        return (flow_sensor.value * 1000) / 60 if flow_sensor.unit == "m³/h" else flow_sensor.value


__all__ = ["FAN_RPM_MULTIPLIER", "ModbusCOPService"]
