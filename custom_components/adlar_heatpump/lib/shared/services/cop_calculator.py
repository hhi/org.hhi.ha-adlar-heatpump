"""Port van lib/shared/services/cop-calculator.ts: COP met de best beschikbare methode.

Invoer (COPDataSources) en uitkomst (COPCalculationResult) zijn dicts met de camelCase-sleutels van de hoofdrepo;
een ontbrekende waarde is None of ontbreekt. JavaScript-waarheid (`x || 0`, `x && x > 0`) is overgenomen via
js_truthy/js_or.
"""
from __future__ import annotations

import math
from typing import Any

from ...modbus.constants_data import DEVICE_CONSTANTS as DC
from ..js_compat import js_or, js_str, js_to_fixed, js_to_fixed_str, js_truthy

# Metingen waarmee gerekend wordt
_MEASUREMENTS = (
    "electricalPower", "waterFlowRate", "inletTemperature", "outletTemperature", "compressorFrequency",
    "ambientTemperature", "fanMotorFrequency", "highPressureTemperature", "lowPressureTemperature",
    "suctionTemperature", "dischargeTemperature", "eevPulseSteps", "eviPulseSteps",
)


def _missing_as_nan(data: dict) -> dict:
    """Een ontbrekende meting als NaN: dan is de COP ook NaN (onbekend), zoals met `undefined` in JavaScript.

    Een vaste methode rekent ook als er metingen ontbreken. Met None geeft rekenen in Python een fout.
    `min` en `max` geven NaN alleen door als die als eerste staat.
    """
    return {**data, **{key: math.nan for key in _MEASUREMENTS if data.get(key) is None}}


def _defined(value: Any) -> bool:
    """`value !== undefined && value !== null`."""
    return value is not None


def _source(data: dict, key: str) -> str:
    return "device" if js_truthy(data.get(key)) else "estimated"


class COPCalculator:
    """COP-calculator: de zeven methoden uit de documentatie, in volgorde van nauwkeurigheid."""

    @classmethod
    def calculate_cop(cls, data: dict, config: dict | None = None) -> dict:
        config = config or {}
        force = config.get("forceMethod")
        if force and force != "auto":
            return cls._calculate_with_method(data, force, config)
        if cls._can_use_direct_thermal(data):
            return cls._calculate_with_method(data, "direct_thermal", config)
        if cls._can_use_power_module(data):
            return cls._calculate_with_method(data, "power_module", config)
        if cls._can_use_power_estimation(data):
            return cls._calculate_with_method(data, "power_estimation", config)
        if cls._can_use_refrigerant_circuit(data):
            return cls._calculate_with_method(data, "refrigerant_circuit", config)
        if cls._can_use_carnot_estimation(data):
            return cls._calculate_with_method(data, "carnot_estimation", config)
        if cls._can_use_valve_correlation(data):
            return cls._calculate_with_method(data, "valve_correlation", config)
        if cls._can_use_temperature_difference(data):
            return cls._calculate_with_method(data, "temperature_difference", config)
        return {
            "cop": 0, "method": "insufficient_data", "confidence": "low", "isOutlier": False, "dataSources": {},
            "diagnosticInfo": cls._generate_diagnostic_info(data),
        }

    @classmethod
    def _calculate_with_method(cls, data: dict, method: str, config: dict) -> dict:
        calculators = {
            "direct_thermal": cls._calculate_direct_thermal,
            "carnot_estimation": cls._calculate_carnot_estimation,
            "temperature_difference": cls._calculate_temperature_difference,
            "refrigerant_circuit": cls._calculate_refrigerant_circuit,
            "valve_correlation": cls._calculate_valve_correlation,
            "power_module": cls._calculate_power_module,
            "power_estimation": cls._calculate_power_estimation,
        }
        if method in calculators:
            result = calculators[method](_missing_as_nan(data))
        else:
            result = {
                "cop": 0, "method": "insufficient_data", "confidence": "low", "isOutlier": False,
                "diagnosticInfo": {"primaryIssue": "unknown_method",
                                   "troubleshootingHint": f"Invalid COP calculation method: {method}"},
                "dataSources": {},
            }
        # Zonder gemeten vermogen geeft de deling oneindig: de COP is dan onbekend, geen uitschieter
        if not math.isfinite(result["cop"]):
            result["cop"] = math.nan
        if config.get("enableOutlierDetection") is not False:
            cls._detect_outliers(result, config.get("customOutlierThresholds"))
        return result

    # ── Methode 1: direct thermisch ───────────────────────────────────────────

    @staticmethod
    def _calculate_direct_thermal(data: dict) -> dict:
        water_flow_rate = data.get("waterFlowRate")
        inlet_temp = data.get("inletTemperature")
        outlet_temp = data.get("outletTemperature")
        electrical_power = data.get("electricalPower")
        compressor_freq = js_or(data.get("compressorFrequency"), 0)
        if compressor_freq <= 0:
            return {
                "cop": 0, "method": "idle_mode", "confidence": "high", "isOutlier": False,
                "dataSources": {
                    "electricalPower": {"value": electrical_power, "source": "device"},
                    "waterFlowRate": {"value": water_flow_rate, "source": "device"},
                    "temperatureDifference": {"value": outlet_temp - inlet_temp, "source": "device"},
                    "compressorFrequency": {"value": compressor_freq, "source": _source(data, "compressorFrequency")},
                },
                "outlierReason": "Compressor not running - detecting backup heater operation, not heat pump",
                "calculationDetails": {"thermalOutput": 0},
            }
        mass_flow_rate = water_flow_rate / 60
        temperature_difference = outlet_temp - inlet_temp
        thermal_output = mass_flow_rate * DC["WATER_SPECIFIC_HEAT_CAPACITY"] * temperature_difference
        cop = _div(thermal_output, electrical_power)
        return {
            "cop": cop, "method": "direct_thermal", "confidence": "high", "isOutlier": False,
            "dataSources": {
                "electricalPower": {"value": electrical_power, "source": "device"},
                "waterFlowRate": {"value": water_flow_rate, "source": "device"},
                "temperatureDifference": {"value": temperature_difference, "source": "device"},
            },
            "calculationDetails": {"thermalOutput": thermal_output, "massFlowRate": mass_flow_rate},
        }

    # ── Methode 2: Carnot ─────────────────────────────────────────────────────

    @staticmethod
    def _calculate_carnot_estimation(data: dict) -> dict:
        outlet_temp = data.get("outletTemperature")
        ambient_temp = data.get("ambientTemperature")
        compressor_freq = js_or(data.get("compressorFrequency"), 0)
        if compressor_freq <= 0:
            return {
                "cop": 0, "method": "idle_mode", "confidence": "high", "isOutlier": False,
                "dataSources": {
                    "ambientTemperature": {"value": ambient_temp, "source": "device"},
                    "compressorFrequency": {"value": compressor_freq, "source": _source(data, "compressorFrequency")},
                },
                "outlierReason": "Compressor not running (frequency ≤ 0 Hz)",
            }
        hot_k = outlet_temp + DC["CELSIUS_TO_KELVIN"]
        cold_k = ambient_temp + DC["CELSIUS_TO_KELVIN"]
        carnot_cop = _div(hot_k, hot_k - cold_k)
        ce = DC["CARNOT_EFFICIENCY"]
        efficiency_factor = min(max(ce["BASE_EFFICIENCY"] + (compressor_freq / 100) * ce["FREQUENCY_FACTOR"],
                                    ce["MIN_EFFICIENCY"]), ce["MAX_EFFICIENCY"])
        return {
            "cop": carnot_cop * efficiency_factor, "method": "carnot_estimation", "confidence": "medium",
            "isOutlier": False,
            "dataSources": {
                "ambientTemperature": {"value": ambient_temp, "source": "device"},
                "temperatureDifference": {"value": outlet_temp - ambient_temp, "source": "calculated"},
            },
            "calculationDetails": {"carnotCOP": carnot_cop, "efficiencyFactor": efficiency_factor},
        }

    # ── Methode 3: temperatuurverschil ────────────────────────────────────────

    @classmethod
    def _calculate_temperature_difference(cls, data: dict) -> dict:
        inlet_temp = data.get("inletTemperature")
        outlet_temp = data.get("outletTemperature")
        temperature_difference = outlet_temp - inlet_temp
        ambient_measured = cls._is_measured_temperature(data.get("ambientTemperature"))
        ambient_temp = data["ambientTemperature"] if ambient_measured else 10  # 0 °C is een meting
        compressor_freq = js_or(data.get("compressorFrequency"), 0)
        is_defrosting = js_or(data.get("isDefrosting"), False)
        if compressor_freq <= 0:
            return {
                "cop": 0, "method": "idle_mode", "confidence": "high", "isOutlier": False,
                "dataSources": {
                    "temperatureDifference": {"value": temperature_difference, "source": "calculated"},
                    "compressorFrequency": {"value": compressor_freq, "source": _source(data, "compressorFrequency")},
                },
                "outlierReason": "Compressor not running (frequency ≤ 0 Hz)",
                "calculationDetails": {"thermalOutput": 0},
            }
        base_cop = cls._base_cop_from_temperature(temperature_difference, inlet_temp, outlet_temp)
        base_cop *= cls._ambient_correction(ambient_temp)
        base_cop *= cls._load_correction(compressor_freq, temperature_difference)
        base_cop *= cls._operation_correction(inlet_temp, outlet_temp, ambient_temp)
        if is_defrosting:
            base_cop = max(base_cop * 0.5, DC["COP_RANGES"]["DURING_DEFROST_MIN"])
        final_cop = max(min(base_cop, 6.5), 1.5)
        return {
            "cop": js_to_fixed(final_cop, 2), "method": "temperature_difference", "confidence": "low",
            "isOutlier": False,
            "dataSources": {
                "temperatureDifference": {"value": temperature_difference, "source": "device"},
                "ambientTemperature": {"value": ambient_temp,
                                       "source": "device" if ambient_measured else "estimated"},
                "compressorFrequency": {"value": compressor_freq, "source": _source(data, "compressorFrequency")},
            },
        }

    @staticmethod
    def _base_cop_from_temperature(temp_diff: float, inlet_temp: float, outlet_temp: float) -> float:  # noqa: ARG004
        if temp_diff <= 1:
            return 2.0
        if temp_diff <= 3:
            return 2.2 + (temp_diff - 1) * 0.25
        if temp_diff <= 6:
            return 2.7 + (temp_diff - 3) * 0.2
        if temp_diff <= 10:
            return 3.3 + (temp_diff - 6) * 0.15
        if temp_diff <= 15:
            return 3.9 + (temp_diff - 10) * 0.08
        max_cop = 4.3
        efficiency_penalty = max((temp_diff - 15) * 0.05, 0)
        return max(max_cop - efficiency_penalty, 3.5)

    @staticmethod
    def _ambient_correction(ambient_temp: float) -> float:
        if ambient_temp >= 15:
            return 1.1 + (ambient_temp - 15) * 0.01
        if ambient_temp >= 5:
            return 1.0 + (ambient_temp - 5) * 0.01
        if ambient_temp >= -5:
            return 1.0 - (5 - ambient_temp) * 0.02
        if ambient_temp >= -15:
            return 0.85 - (-5 - ambient_temp) * 0.015
        return max(0.65, 0.7 - (-15 - ambient_temp) * 0.01)

    @staticmethod
    def _load_correction(compressor_freq: float, temp_diff: float) -> float:
        normalized_freq = max(0.2, min(1.0, compressor_freq / 80))
        load_intensity = max(0.3, min(1.0, temp_diff / 12))
        combined_load = (normalized_freq * 0.7) + (load_intensity * 0.3)
        load_deviation = abs(combined_load - 0.7)
        if load_deviation <= 0.1:
            return 1.05
        if load_deviation <= 0.2:
            return 1.0 - load_deviation * 0.25
        return max(0.85, 0.95 - load_deviation * 0.5)

    @staticmethod
    def _operation_correction(inlet_temp: float, outlet_temp: float, ambient_temp: float) -> float:  # noqa: ARG004
        correction = 1.0
        temperature_lift = abs(outlet_temp - ambient_temp)
        if temperature_lift <= 30:
            correction *= 1.02
        elif temperature_lift >= 45:
            correction *= 0.95
        if 35 <= outlet_temp <= 45:
            correction *= 1.01
        elif outlet_temp >= 50:
            correction *= 0.97 - (outlet_temp - 50) * 0.005
        return correction

    # ── Methode 4: koudemiddelcircuit ─────────────────────────────────────────

    @staticmethod
    def _calculate_refrigerant_circuit(data: dict) -> dict:
        high = data.get("highPressureTemperature")
        low = data.get("lowPressureTemperature")
        suction = data.get("suctionTemperature")
        discharge = data.get("dischargeTemperature")
        compressor_freq = js_or(data.get("compressorFrequency"), 0)
        if compressor_freq <= 0:
            return {
                "cop": 0, "method": "idle_mode", "confidence": "high", "isOutlier": False,
                "dataSources": {
                    "refrigerantCircuit": {"value": "No circulation - compressor off", "source": "calculated"},
                    "compressorFrequency": {"value": compressor_freq, "source": _source(data, "compressorFrequency")},
                },
                "outlierReason": "Compressor not running (frequency ≤ 0 Hz)",
                "calculationDetails": {"thermalOutput": 0, "refrigerantEfficiency": 0},
            }
        k = DC["CELSIUS_TO_KELVIN"]
        high_k, low_k, suction_k, discharge_k = high + k, low + k, suction + k, discharge + k
        temperature_span = discharge_k - suction_k
        theoretical_cop = _div(high_k, high_k - low_k)
        efficiency = 0.45
        if temperature_span > 60:
            efficiency *= 0.9
        elif temperature_span < 30:
            efficiency *= 0.85
        else:
            efficiency *= 1.05
        efficiency += (compressor_freq / 100 - 0.5) * 0.1
        efficiency = max(0.25, min(0.65, efficiency))
        return {
            "cop": theoretical_cop * efficiency, "method": "refrigerant_circuit", "confidence": "high",
            "isOutlier": False,
            "dataSources": {
                "refrigerantCircuit": {"value": f"HP:{js_str(high)}°C LP:{js_str(low)}°C", "source": "internal"},
                "temperatureDifference": {"value": temperature_span - k, "source": "calculated"},
            },
            "calculationDetails": {"carnotCOP": theoretical_cop, "refrigerantEfficiency": efficiency,
                                   "efficiencyFactor": efficiency},
        }

    # ── Methode 5: klepstanden ────────────────────────────────────────────────

    @staticmethod
    def _calculate_valve_correlation(data: dict) -> dict:
        eev = data.get("eevPulseSteps")
        evi = data.get("eviPulseSteps")
        inlet_temp = data.get("inletTemperature")
        outlet_temp = data.get("outletTemperature")
        compressor_freq = js_or(data.get("compressorFrequency"), 0)
        if compressor_freq <= 0:
            return {
                "cop": 0, "method": "idle_mode", "confidence": "high", "isOutlier": False,
                "dataSources": {
                    "valvePositions": {"value": f"EEV:{js_str(eev)}, EVI:{js_str(evi)} (no operation)",
                                       "source": "device"},
                    "compressorFrequency": {"value": compressor_freq, "source": _source(data, "compressorFrequency")},
                },
                "outlierReason": "Compressor not running (frequency ≤ 0 Hz)",
                "calculationDetails": {"thermalOutput": 0, "valveEfficiencyFactor": 0},
            }
        temperature_difference = outlet_temp - inlet_temp
        factor = 1.0
        if eev < 100:
            factor *= 0.7
        elif eev > 450:
            factor *= 0.8
        else:
            factor *= 1.0 + math.sin(((eev - 100) / 350) * math.pi) * 0.15
        if evi < 50:
            factor *= 0.85
        elif evi > 350:
            factor *= 0.9
        else:
            factor *= 1.0 + math.sin(((evi - 50) / 300) * math.pi) * 0.1
        base_cop = 2.0
        if temperature_difference > 5:
            base_cop = 2.5 + (temperature_difference - 5) * 0.12
        cop = min(base_cop * factor, 6.5)
        frequency_factor = 0.9 + (compressor_freq / 100) * 0.2
        return {
            "cop": cop * frequency_factor, "method": "valve_correlation", "confidence": "medium", "isOutlier": False,
            "dataSources": {
                "valvePositions": {"value": f"EEV:{js_str(eev)} EVI:{js_str(evi)}", "source": "internal"},
                "temperatureDifference": {"value": temperature_difference, "source": "internal"},
            },
            "calculationDetails": {"valveEfficiencyFactor": factor, "efficiencyFactor": frequency_factor},
        }

    # ── Methode 6: vermogensmodule ────────────────────────────────────────────

    @staticmethod
    def _calculate_power_module(data: dict) -> dict:
        compressor_freq = js_or(data.get("compressorFrequency"), 0)
        if compressor_freq <= 0:
            return {
                "cop": 0, "method": "idle_mode", "confidence": "high", "isOutlier": False,
                "dataSources": {"compressorFrequency": {"value": compressor_freq, "source": "internal"}},
                "calculationDetails": {"calculatedPower": 0},
                "outlierReason": "Compressor not running (frequency ≤ 0 Hz) - detected backup heater operation",
            }
        calculated_power = 0
        power_source = "unknown"
        internal_power = data.get("internalPower")
        if data.get("powerModuleType") == 1 and js_truthy(internal_power) and internal_power > 0:
            calculated_power = internal_power
            power_source = "single_phase_internal"
        elif data.get("powerModuleType") == 2:
            volts = [js_or(data.get(f"voltage{p}"), 0) for p in "ABC"]
            amps = [js_or(data.get(f"current{p}"), 0) for p in "ABC"]
            avg_voltage = (volts[0] + volts[1] + volts[2]) / 3
            avg_current = (amps[0] + amps[1] + amps[2]) / 3
            calculated_power = math.sqrt(3) * avg_voltage * avg_current * 0.85
            power_source = "three_phase_calculated"
        water_flow_rate = data.get("waterFlowRate")
        mass_flow_rate = water_flow_rate / 60
        temperature_difference = data.get("outletTemperature") - data.get("inletTemperature")
        thermal_output = mass_flow_rate * DC["WATER_SPECIFIC_HEAT_CAPACITY"] * temperature_difference
        details = {"thermalOutput": thermal_output, "calculatedPower": calculated_power,
                   "massFlowRate": mass_flow_rate}
        if data.get("powerModuleType") == 2:
            details["powerFactor"] = 0.85
        return {
            "cop": _div(thermal_output, calculated_power), "method": "power_module", "confidence": "high",
            "isOutlier": False,
            "dataSources": {
                "powerModule": {"value": f"{js_str(calculated_power)}W ({power_source})", "source": "internal"},
                "waterFlowRate": {"value": water_flow_rate, "source": "internal"},
                "temperatureDifference": {"value": temperature_difference, "source": "internal"},
            },
            "calculationDetails": details,
        }

    # ── Methode 7: vermogensschatting ─────────────────────────────────────────

    @staticmethod
    def _calculate_power_estimation(data: dict) -> dict:
        compressor_freq = data.get("compressorFrequency")
        fan_freq = data.get("fanMotorFrequency")
        water_flow_rate = data.get("waterFlowRate")
        is_defrosting = js_or(data.get("isDefrosting"), False)
        c = DC["POWER_ESTIMATION"]
        comp_norm = max(min((compressor_freq - c["COMPRESSOR_MIN_FREQUENCY"])
                            / (c["COMPRESSOR_MAX_FREQUENCY"] - c["COMPRESSOR_MIN_FREQUENCY"]), 1), 0)
        compressor_power = (c["COMPRESSOR_BASE_POWER"] + (c["COMPRESSOR_MAX_POWER"] - c["COMPRESSOR_BASE_POWER"])
                            * (comp_norm ** c["COMPRESSOR_POWER_CURVE_EXPONENT"]))
        fan_norm = max(min((fan_freq - c["FAN_MIN_FREQUENCY"]) / (c["FAN_MAX_FREQUENCY"] - c["FAN_MIN_FREQUENCY"]), 1), 0)
        fan_power = c["FAN_BASE_POWER"] + (c["FAN_MAX_POWER"] - c["FAN_BASE_POWER"]) * (fan_norm ** c["FAN_POWER_CURVE_EXPONENT"])
        flow_norm = min(water_flow_rate / 50, 1)
        auxiliary_power = c["AUXILIARY_POWER_BASE"] + c["AUXILIARY_POWER_VARIABLE"] * flow_norm
        total = compressor_power + fan_power + auxiliary_power
        if is_defrosting:
            total *= c["DEFROST_POWER_MULTIPLIER"]
        mass_flow_rate = water_flow_rate / 60
        temperature_difference = data.get("outletTemperature") - data.get("inletTemperature")
        thermal_output = mass_flow_rate * DC["WATER_SPECIFIC_HEAT_CAPACITY"] * temperature_difference
        return {
            "cop": _div(thermal_output, total), "method": "power_estimation", "confidence": "high", "isOutlier": False,
            "dataSources": {
                "electricalPower": {"value": total, "source": "estimated"},
                "waterFlowRate": {"value": water_flow_rate, "source": "internal"},
                "temperatureDifference": {"value": temperature_difference, "source": "internal"},
                "powerEstimation": {"value": f"Comp:{js_str(compressor_freq)}Hz Fan:{js_str(fan_freq)}Hz",
                                    "source": "internal"},
            },
            "calculationDetails": {
                "thermalOutput": thermal_output, "calculatedPower": total, "massFlowRate": mass_flow_rate,
                "compressorPower": compressor_power, "fanPower": fan_power, "auxiliaryPower": auxiliary_power,
                "compressorFreqNormalized": comp_norm, "fanFreqNormalized": fan_norm,
                "defrostMultiplier": c["DEFROST_POWER_MULTIPLIER"] if is_defrosting else 1.0,
            },
        }

    # ── Welke methode kan ─────────────────────────────────────────────────────

    @staticmethod
    def _can_use_direct_thermal(d: dict) -> bool:
        return (js_truthy(d.get("waterFlowRate")) and d["waterFlowRate"] > 0
                and _defined(d.get("inletTemperature")) and _defined(d.get("outletTemperature"))
                and js_truthy(d.get("electricalPower")) and d["electricalPower"] > 0
                and _defined(d.get("compressorFrequency")) and d["compressorFrequency"] > 0)

    @staticmethod
    def _can_use_carnot_estimation(d: dict) -> bool:
        return (_defined(d.get("outletTemperature")) and _defined(d.get("ambientTemperature"))
                and js_truthy(d.get("compressorFrequency")) and d["compressorFrequency"] > 0)

    @staticmethod
    def _can_use_temperature_difference(d: dict) -> bool:
        return (_defined(d.get("inletTemperature")) and _defined(d.get("outletTemperature"))
                and _defined(d.get("compressorFrequency")) and d["compressorFrequency"] > 0)

    @staticmethod
    def _can_use_refrigerant_circuit(d: dict) -> bool:
        return all(_defined(d.get(k)) for k in ("highPressureTemperature", "lowPressureTemperature",
                                                 "suctionTemperature", "dischargeTemperature"))

    @staticmethod
    def _can_use_valve_correlation(d: dict) -> bool:
        return all(_defined(d.get(k)) for k in ("eevPulseSteps", "eviPulseSteps", "inletTemperature",
                                                 "outletTemperature"))

    @staticmethod
    def _can_use_power_module(d: dict) -> bool:
        has_water_flow = js_truthy(d.get("waterFlowRate")) and d["waterFlowRate"] > 0
        has_temperatures = _defined(d.get("inletTemperature")) and _defined(d.get("outletTemperature"))
        has_compressor = _defined(d.get("compressorFrequency")) and d["compressorFrequency"] > 0
        if not has_water_flow or not has_temperatures or not has_compressor:
            return False
        if d.get("powerModuleType") == 1 and js_truthy(d.get("internalPower")) and d["internalPower"] > 0:
            return True
        if d.get("powerModuleType") == 2:
            return (all(js_truthy(d.get(f"voltage{p}")) for p in "ABC")
                    and all(js_truthy(d.get(f"current{p}")) for p in "ABC"))
        return False

    @staticmethod
    def _can_use_power_estimation(d: dict) -> bool:
        return (_defined(d.get("compressorFrequency")) and d["compressorFrequency"] > 0
                and _defined(d.get("fanMotorFrequency")) and d["fanMotorFrequency"] > 0
                and js_truthy(d.get("waterFlowRate")) and d["waterFlowRate"] > 0
                and _defined(d.get("inletTemperature")) and _defined(d.get("outletTemperature")))

    # ── Uitschieters en diagnose ──────────────────────────────────────────────

    @staticmethod
    def _detect_outliers(result: dict, custom: dict | None = None) -> None:
        min_cop = custom["minCOP"] if custom and custom.get("minCOP") is not None else DC["MIN_VALID_COP"]
        max_cop = custom["maxCOP"] if custom and custom.get("maxCOP") is not None else DC["MAX_VALID_COP"]
        if result["cop"] == 0 and "Compressor not running" in (result.get("outlierReason") or ""):
            return
        if result["cop"] < min_cop:
            result["isOutlier"] = True
            result["outlierReason"] = (f"COP {js_to_fixed_str(result['cop'], 2)} below minimum threshold "
                                       f"({js_str(min_cop)})")
        elif result["cop"] > max_cop:
            result["isOutlier"] = True
            result["outlierReason"] = (f"COP {js_to_fixed_str(result['cop'], 2)} above maximum threshold "
                                       f"({js_str(max_cop)})")
        if result["method"] == "direct_thermal" and result["cop"] > 12:
            result["isOutlier"] = True
            result["outlierReason"] = ("Extremely high COP suggests measurement error "
                                       "(flow meter or power meter malfunction)")

    @staticmethod
    def _is_valid_value(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0

    @staticmethod
    def _is_measured_temperature(value: Any) -> bool:
        """Anders dan bij de overige waarden zijn 0 °C en lager gewone buitentemperaturen."""
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

    @classmethod
    def _generate_diagnostic_info(cls, d: dict) -> dict:
        valid = cls._is_valid_value
        missing: list[str] = []
        secondary: list[str] = []
        has_power = valid(d.get("electricalPower"))
        has_flow = valid(d.get("waterFlowRate"))
        has_delta = valid(d.get("inletTemperature")) and valid(d.get("outletTemperature"))
        has_compressor = valid(d.get("compressorFrequency"))
        has_ambient = cls._is_measured_temperature(d.get("ambientTemperature"))
        has_refrigerant = valid(d.get("highPressureTemperature")) and valid(d.get("lowPressureTemperature"))
        if not has_power:
            primary, hint = "no_power_measurement", "enable_power_monitoring"
            missing.append("electrical_power")
        elif not has_flow and not has_delta:
            primary, hint = "no_thermal_measurement", "check_temperature_sensors"
            missing += ["water_flow_rate", "temperature_difference"]
        elif not has_flow:
            primary, hint = "no_water_flow", "check_flow_sensor"
            missing.append("water_flow_rate")
        elif not has_delta:
            primary, hint = "no_temperature_difference", "check_temperature_sensors"
            missing.append("temperature_difference")
        elif not has_compressor:
            primary, hint = "no_compressor_data", "check_compressor_communication"
            missing.append("compressor_frequency")
        else:
            primary, hint = "insufficient_sensor_data", "check_multiple_sensors"
        if not has_ambient:
            secondary.append("no_ambient_temperature")
        if not has_refrigerant:
            secondary.append("no_refrigerant_circuit_data")
        if not valid(d.get("fanMotorFrequency")):
            secondary.append("no_fan_data")
        return {"missingRequiredData": missing, "primaryIssue": primary, "secondaryIssues": secondary,
                "troubleshootingHint": hint}

    @staticmethod
    def get_method_description(method: str) -> str:
        return {
            "idle_mode": "Heat pump idle - compressor not running (COP = 0, no heat pump operation)",
            "direct_thermal": "Direct thermal calculation using water flow and temperature difference (±5% accuracy)",
            "power_module": "Internal power module calculation using built-in power monitoring (±8% accuracy)",
            "power_estimation": ("Power estimation using compressor/fan frequencies and system modeling "
                                 "(±10% accuracy)"),
            "refrigerant_circuit": ("Refrigerant circuit analysis using pressure/temperature relationships "
                                    "(±12% accuracy)"),
            "carnot_estimation": ("Carnot-based estimation using compressor frequency and ambient temperature "
                                  "(±15% accuracy)"),
            "valve_correlation": "Valve position correlation using EEV/EVI positions and temperatures (±20% accuracy)",
            "temperature_difference": ("Temperature difference estimation using empirical relationships "
                                       "(±30% accuracy)"),
            "insufficient_data": "Insufficient data for COP calculation",
        }.get(method, "Unknown calculation method")


def _div(a: float, b: float) -> float:
    """Delen zoals JavaScript: door nul geeft Infinity of NaN in plaats van een fout."""
    if b == 0:
        if a == 0 or a != a:
            return math.nan
        return math.copysign(math.inf, a) * (math.copysign(1, b))
    return a / b
