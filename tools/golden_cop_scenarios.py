"""Invoer voor de golden tests van fase 3 (COP en energie): schrijft tests/golden/cop_input.json.

Daarna: TZ=UTC node --import ./tools/ts_register.mjs tools/golden_cop.ts → tests/golden/cop.json.
"""
from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOUR = 3600_000


def ms(*args: int) -> int:
    return int(datetime(*args, tzinfo=UTC).timestamp() * 1000)


def base(**kw):
    return {"waterFlowRate": 20, "inletTemperature": 30, "outletTemperature": 35, "compressorFrequency": 50, **kw}


cop_cases = [
    ["direct_thermal", base(electricalPower=1500), {}],
    ["direct_thermal_outlier_high", base(waterFlowRate=60, outletTemperature=40, electricalPower=500), {}],
    ["direct_thermal_below_min", base(outletTemperature=30.2, electricalPower=2000), {}],
    ["direct_thermal_negative_delta", base(outletTemperature=28, electricalPower=1500), {}],
    ["direct_thermal_no_outlier_detection", base(waterFlowRate=60, outletTemperature=40, electricalPower=500),
     {"enableOutlierDetection": False}],
    ["direct_thermal_custom_thresholds", base(electricalPower=1500), {"customOutlierThresholds": {"minCOP": 1, "maxCOP": 3}}],
    ["forced_direct_thermal_idle", base(compressorFrequency=0, electricalPower=1500), {"forceMethod": "direct_thermal"}],
    ["power_module_single", base(internalPower=1600, powerModuleType=1, compressorFrequency=45), {}],
    ["power_module_three_phase", base(powerModuleType=2, voltageA=400, voltageB=401, voltageC=399, currentA=3,
                                      currentB=3.2, currentC=2.9), {}],
    ["power_module_three_phase_missing", base(powerModuleType=2, voltageA=400, voltageB=401, currentA=3, currentB=3.2,
                                              currentC=2.9, ambientTemperature=6), {}],
    ["forced_power_module_idle", base(compressorFrequency=0, internalPower=1600, powerModuleType=1),
     {"forceMethod": "power_module"}],
    ["power_estimation", base(compressorFrequency=60, fanMotorFrequency=40, waterFlowRate=18, inletTemperature=32,
                              outletTemperature=37), {}],
    ["power_estimation_defrost", base(compressorFrequency=95, fanMotorFrequency=5, waterFlowRate=70,
                                      isDefrosting=True), {}],
    ["refrigerant_circuit", {"highPressureTemperature": 45, "lowPressureTemperature": 0, "suctionTemperature": 5,
                             "dischargeTemperature": 70, "compressorFrequency": 55}, {}],
    ["refrigerant_circuit_high_span", {"highPressureTemperature": 50, "lowPressureTemperature": -5,
                                       "suctionTemperature": 0, "dischargeTemperature": 85, "compressorFrequency": 90}, {}],
    ["refrigerant_circuit_low_span", {"highPressureTemperature": 35.5, "lowPressureTemperature": 8,
                                      "suctionTemperature": 10, "dischargeTemperature": 30, "compressorFrequency": 20}, {}],
    ["refrigerant_circuit_idle", {"highPressureTemperature": 45, "lowPressureTemperature": 0, "suctionTemperature": 5,
                                  "dischargeTemperature": 70}, {}],
    ["carnot_estimation", {"outletTemperature": 40, "ambientTemperature": 5, "compressorFrequency": 60}, {}],
    ["carnot_estimation_low_freq", {"outletTemperature": 50, "ambientTemperature": -10, "compressorFrequency": 10}, {}],
    ["forced_carnot_idle", {"outletTemperature": 40, "ambientTemperature": 5, "compressorFrequency": 0},
     {"forceMethod": "carnot_estimation"}],
    ["valve_correlation_idle", {"eevPulseSteps": 300, "eviPulseSteps": 200, "inletTemperature": 30,
                                "outletTemperature": 38}, {}],
    ["forced_valve_correlation", {"eevPulseSteps": 300, "eviPulseSteps": 200, "inletTemperature": 30,
                                  "outletTemperature": 38, "compressorFrequency": 50}, {"forceMethod": "valve_correlation"}],
    ["forced_valve_correlation_extremes", {"eevPulseSteps": 50, "eviPulseSteps": 400, "inletTemperature": 30,
                                           "outletTemperature": 33, "compressorFrequency": 70},
     {"forceMethod": "valve_correlation"}],
    ["forced_valve_correlation_extremes2", {"eevPulseSteps": 500, "eviPulseSteps": 20, "inletTemperature": 30,
                                            "outletTemperature": 50, "compressorFrequency": 30},
     {"forceMethod": "valve_correlation"}],
    ["temperature_difference", {"inletTemperature": 30, "outletTemperature": 35, "compressorFrequency": 50}, {}],
    ["unknown_method", base(electricalPower=1500), {"forceMethod": "foo"}],
    ["insufficient_empty", {}, {}],
    ["insufficient_power_only", {"electricalPower": 1000}, {}],
    ["insufficient_power_flow", {"electricalPower": 1000, "waterFlowRate": 10}, {}],
    ["insufficient_power_temps", {"electricalPower": 1000, "inletTemperature": 30, "outletTemperature": 35,
                                  "ambientTemperature": 7, "fanMotorFrequency": 30}, {}],
    ["insufficient_no_compressor", {"electricalPower": 1000, "waterFlowRate": 10, "inletTemperature": 30,
                                    "outletTemperature": 35, "highPressureTemperature": 40,
                                    "lowPressureTemperature": 2}, {}],
    ["insufficient_compressor_off", {"electricalPower": 1000, "waterFlowRate": 10, "inletTemperature": 30,
                                     "outletTemperature": 35, "compressorFrequency": 0}, {}],
]
for i, (delta, ambient, freq, defrost, outlet) in enumerate([
    (0.5, -20, 50, False, None), (2, -10, 20, False, None), (5, 0, 50, False, 40), (8, 10, 80, False, None),
    (12, 20, 100, False, 52), (20, 30, 60, True, None), (4, 7, 0, False, None), (1, 0, 50, False, 60),
]):
    out = outlet if outlet is not None else 30 + delta
    cop_cases.append([f"forced_temperature_difference_{i}", {
        "inletTemperature": out - delta, "outletTemperature": out, "ambientTemperature": ambient,
        "compressorFrequency": freq, "isDefrosting": defrost}, {"forceMethod": "temperature_difference"}])

# Wat een berekening aan het gemiddelde bijdraagt: ontdooien, koelen, starten, meetfouten en standen
sample_cases = [[name, data, config] for name, data, config in cop_cases]
cold = {"outletTemperature": 28, "electricalPower": 1500}
for mode in (None, "Heat", "Heating", "Cool", "Cooling", "cold_floor", "Auto", "heating_dhw"):
    for defrosting in (False, True):
        for detection in (True, False):
            sample_cases.append([f"cold_water_{mode}_{defrosting}_{detection}",
                                 base(systemMode=mode, isDefrosting=defrosting, **cold),
                                 {"enableOutlierDetection": detection}])
sample_cases += [
    ["implausible_heat", base(waterFlowRate=300, outletTemperature=60, electricalPower=9000), {}],
    ["implausible_cold", base(waterFlowRate=300, outletTemperature=0, electricalPower=9000, isDefrosting=True), {}],
    ["start_low_cop", base(outletTemperature=30.3, electricalPower=1500, systemMode="Heating"), {}],
]

# Gemiddelde COP: [aantal, milliseconden sinds de vorige meting, meting, langste gat]. 34 dagen, met per dag een patroon van
# draaien, ontdooien, stilstand, schattingen, een verbroken verbinding en een klok die terugspringt.
rolling_start = ms(2026, 12, 1, 0) + 1234
minute = 60_000
rolling_samples: list[list] = []


def run(minutes: int, sample: dict | None, step: int = 5, gap: int = 5) -> None:
    rolling_samples.append([minutes // step, step * minute, sample, gap * minute])


for day in range(34):
    heat = 3000 + 150 * (day % 9)
    run(180, {"thermalOutput": heat, "electricalPower": 900 + 25 * (day % 7)})
    run(10, {"thermalOutput": -2500, "electricalPower": 700}, step=2)
    run(120, {"thermalOutput": heat + 1234.5, "electricalPower": 1033.3})
    run(180, None, step=30)
    run(60 if day % 4 else 600, {"estimatedCOP": round(2.5 + (day % 5) * 0.31, 2)})
    rolling_samples.append([1, 3 * HOUR, {"thermalOutput": heat, "electricalPower": 1500 if day % 2 else 700}, minute])
    if day == 20:
        rolling_samples.append([1, -2 * HOUR, {"thermalOutput": heat, "electricalPower": 1000}, minute])
    if day % 6 == 5:
        run(26 * 60, None, step=60)
    else:
        run(240, {"thermalOutput": heat * (1.6 if day % 3 else 0.7), "electricalPower": 1200})
        run(300, None, step=30)

# SCOP: metingen in december 2025 en januari 2026, klok in januari 2026
scop_now = ms(2026, 1, 20, 12)
scop_measurements = []
methods = ["direct_thermal", "power_module", "power_estimation", "refrigerant_circuit", "carnot_estimation",
           "valve_correlation", "temperature_difference"]
for day in range(12):
    month, dom = (12, 10 + day) if day < 8 else (1, day - 6)
    year = 2025 if month == 12 else 2026
    ambient = [-11, -6, 1, 3, 7, 8, 12, 21, -8, 2, 6, 15][day]
    for hour in range(0, 24, 3):
        for minute in (5, 35):
            scop_measurements.append({
                "cop": round(2.5 + ((day * 7 + hour) % 10) * 0.15, 2),
                "method": methods[(day + hour) % 7],
                "timestamp": ms(year, month, dom, hour, minute),
                "ambientTemperature": ambient + (hour % 4) * 0.5,
                "loadRatio": 0.6, "confidence": "high"})
scop_measurements.append({"cop": 3, "method": "direct_thermal", "timestamp": ms(2025, 7, 1, 12),
                          "ambientTemperature": 20, "loadRatio": 0.2, "confidence": "high"})
scop_measurements.append({"cop": 3, "method": "direct_thermal", "timestamp": ms(2020, 12, 1, 12),
                          "ambientTemperature": 5, "loadRatio": 0.5, "confidence": "high"})

# Elke methode met elke meting (en elk paar metingen) die ontbreekt: een vaste methode rekent dan toch
FULL = {
    "electricalPower": 1500, "waterFlowRate": 18, "inletTemperature": 30, "outletTemperature": 35,
    "ambientTemperature": 7, "compressorFrequency": 45, "fanMotorFrequency": 40, "highPressureTemperature": 42,
    "lowPressureTemperature": 2, "suctionTemperature": 5, "dischargeTemperature": 70, "eevPulseSteps": 250,
    "eviPulseSteps": 120, "powerModuleType": 1, "internalPower": 1400, "isDefrosting": False, "systemMode": "heating",
}
missing_cases = [
    [method, list(missing)]
    for method in ("auto", "direct_thermal", "carnot_estimation", "temperature_difference", "refrigerant_circuit",
                   "valve_correlation", "power_module", "power_estimation")
    for count in range(3) for missing in itertools.combinations(FULL, count)
]
# Wat Tuya aanlevert: zonder koudemiddel, kleppen, ventilator en vermogensmodule
TUYA_MISSING = [key for key in FULL if key not in (
    "electricalPower", "waterFlowRate", "inletTemperature", "outletTemperature", "ambientTemperature",
    "compressorFrequency", "isDefrosting", "systemMode")]
missing_cases += [[method, [*TUYA_MISSING, *extra]] for method in dict.fromkeys(m for m, _ in missing_cases)
                  for extra in ([], ["electricalPower"], ["waterFlowRate"], ["outletTemperature"])]

data = {
    "missingData": FULL,
    "missingCases": missing_cases,
    "copCases": cop_cases,
    "sampleCases": sample_cases,
    "rolling": {"start": rolling_start, "samples": rolling_samples, "checkEvery": 29},
    "scop": {"now": scop_now, "measurements": scop_measurements},
    "measuredPower": [
        [1500, 1000, 3600000, None, 60000, 2000],
        [1500, 1000, 3600000, None, 60000, 3601001],
        [-1, 1000, 3600000, {"value": 800, "timestamp": 1500}, 60000, 2000],
        [None, 0, 3600000, {"value": 800, "timestamp": 1500}, 60000, 61500],
        [None, 0, 3600000, {"value": 800, "timestamp": 1500}, 60000, 61501],
        [0, 1000, 3600000, {"value": 800, "timestamp": 1500}, 60000, 1000],
        ["12", 1000, 3600000, {"value": -5, "timestamp": 1500}, 60000, 2000],
        [None, 0, 3600000, {"value": 0, "timestamp": 1500}, 60000, 1400],
    ],
    "copService": {
        "start": ms(2026, 12, 10, 6), "stepMs": 5 * 60_000, "steps": 40,
        "runs": [
            {"scenario": "running_x1", "external": {}},
            {"scenario": "power_unit_derived", "external": {}},
            {"scenario": "power_ac_derived", "external": {}},
            {"scenario": "power_none", "external": {}},
            {"scenario": "negative_faults_diy", "external": {}},
            {"scenario": "cop_small_delta", "external": {}},
            {"scenario": "x10_read_as_x1", "external": {}},
            {"scenario": "empty", "external": {}},
            {"scenario": "running_x1", "external": {"adlar_external_power": [2000, True],
                                                   "adlar_external_flow": [25, True],
                                                   "adlar_external_ambient": [3, False]}},
            {"scenario": "running_x1", "external": {"adlar_external_power": [0, True]}},
            {"scenario": "running_x1", "external": {"adlar_external_power": [2000, False],
                                                   "adlar_external_flow": [25, False]}},
            # Instelling cop_max_threshold: binnen 4–12 geldt ze, daarbuiten de constante MAX_VALID_COP
            {"scenario": "running_x1", "external": {}, "settings": {"cop_max_threshold": 5}},
            {"scenario": "running_x1", "external": {}, "settings": {"cop_max_threshold": 3}},
            {"scenario": "running_x1", "external": {}, "settings": {"cop_max_threshold": 12}},
            # Een meting telt hooguit een minuut, tenzij de gebruiker een langer interval instelt
            {"scenario": "running_x1", "external": {}, "settings": {"poll_superfast_s": 5}},
        ],
    },
}
for run_config in data["copService"]["runs"]:
    run_config.setdefault("settings", {}).setdefault("poll_superfast_s", 150)
(ROOT / "tests" / "golden" / "cop_input.json").write_text(json.dumps(data, indent=1) + "\n")
print(f"{len(cop_cases)} COP-gevallen, {sum(s[0] for s in rolling_samples)} metingen voor het gemiddelde, {len(scop_measurements)} SCOP-metingen")
