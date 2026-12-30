"""Invoer voor de golden tests van fase 4 (adaptieve regeling): schrijft tests/golden/adaptive_input.json.

Elk scenario maakt één object (of roept losse functies aan) en voert een reeks bewerkingen uit; de uitkomst van
elke bewerking wordt vergeleken. Daarna: node --no-deprecation --import ./tools/ts_register.mjs
tools/golden_adaptive.ts → tests/golden/adaptive.json.
"""
from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MIN = 60_000
HOUR = 3_600_000
T0 = int(datetime(2026, 1, 12, 0, 0, tzinfo=UTC).timestamp() * 1000)


class Lcg:
    """Vaste pseudotoeval (Park-Miller), zodat de invoer reproduceerbaar is."""

    def __init__(self, seed: int = 7) -> None:
        self.seed = seed

    def next(self) -> float:
        self.seed = (self.seed * 16807) % 2147483647
        return self.seed / 2147483647


def house_samples(hours: int, *, seed: int = 7, start: int = T0, gaps: tuple = (), spikes: tuple = (),
                  c: float = 12.0, ua: float = 0.25, step_min: float = 5, delay_min: float = 0) -> list[dict]:
    """Een eenvoudig gesimuleerd huis: binnentemperatuur uit warmtebalans, buiten een dagcurve, verwarming aan/uit."""
    rnd = Lcg(seed)
    t_in = 20.0
    room_heat = 0.0
    samples = []
    n = int(hours * 60 / step_min)
    for k in range(n):
        ts = start + int(k * step_min * MIN)
        hour = (ts // HOUR) % 24
        t_out = 4 + 5 * math.sin((hour - 9) / 24 * 2 * math.pi) + (rnd.next() - 0.5)
        heating = 3.5 if (hour < 7 or hour >= 15) and rnd.next() > 0.2 else 0.4 * rnd.next()
        solar = max(0.0, 400 * math.sin((hour - 6) / 12 * math.pi)) if 6 <= hour <= 18 else 0.0
        dt = step_min / 60
        room_heat = heating if delay_min <= 0 else room_heat + (1 - math.exp(-step_min / delay_min)) * (heating - room_heat)
        t_in += dt / c * (room_heat - ua * (t_in - t_out) + 0.5 * solar / 1000 + 0.3)
        if k in gaps:
            continue
        reading = round(t_in + (rnd.next() - 0.5) * 0.05, 2)
        if k in spikes:
            reading += 3
        samples.append({"timestamp": ts, "tIndoor": reading, "tOutdoor": round(t_out, 2),
                        "pHeating": round(heating, 3), "solarRadiation": round(solar, 1)})
    return samples


def learner_scenarios() -> list[dict]:
    scenarios = []
    for name, config, samples in (
        ("learner_average", {"forgettingFactor": 0.999, "initialCovariance": 100, "minSamplesForConfidence": 288},
         house_samples(72, gaps=(40, 41, 300), spikes=(500,))),
        ("learner_dynamic_pint_delay", {"forgettingFactor": 0.998, "initialCovariance": 100,
                                        "minSamplesForConfidence": 288, "buildingProfile": "heavy",
                                        "enableDynamicPInt": True, "timeZone": "Europe/Amsterdam",
                                        "emitterDelayMinutes": 90},
         house_samples(60, seed=11, c=20, ua=0.18)),
        ("learner_light_lambda_clamp", {"forgettingFactor": 0.97, "initialCovariance": 100,
                                        "minSamplesForConfidence": 288, "buildingProfile": "light"},
         house_samples(30, seed=3, c=6, ua=0.4)),
    ):
        ops: list = []
        for i, s in enumerate(samples):
            ops.append(["addMeasurement", {**s, "deltaTPerHour": 0}])
            if i % 25 == 0:
                ops.append(["getModel"])
                ops.append(["getExcitationDiagnostics"])
                ops.append(["getPredictionRmse24h"])
        ops += [["getState"], ["predictTemperature", 19.5, 2.0, 150, 3.0, 4]]
        if name == "learner_average":
            ops += [["applyEmitterDelay", 120, "average"], ["getModel"], ["softReset", "passive"], ["getState"],
                    ["setDynamicPInt", True, "average"], ["getState"], ["setForgettingFactor", 2], ["getState"]]
        scenarios.append({"name": name, "class": "BuildingModelLearner", "config": config, "ops": ops})

    # Terugzetten: geldige, corrupte en niet-PSD toestand
    good = {"theta": [1 / 15, 0.3 / 15, 0.5 / 15, 0.3 / 15], "P": [[0.5, 0.1, 0, 0], [0.1, 0.4, 0, 0], [0, 0, 0.3, 0],
                                                                  [0, 0, 0, 0.2]], "sampleCount": 400,
            "lastMeasurement": {"timestamp": T0, "tIndoor": 20, "tOutdoor": 5, "pHeating": 2, "deltaTPerHour": 0}}
    not_psd = {**good, "P": [[0.5, 0.9, 0, 0], [0.9, 0.4, 0, 0], [0, 0, 0.3, 0], [0, 0, 0, 0.2]],
               "emitterDelayMinutes": 30}
    corrupt = {**good, "theta": [1, 0.3, 0.5, 0.3]}
    for name, state in (("restore_good", good), ("restore_not_psd", not_psd), ("restore_corrupt", corrupt)):
        ops = [["restoreState", state], ["getState"], ["getModel"]]
        ops += [["addMeasurement", {**s, "deltaTPerHour": 0}] for s in house_samples(3, start=T0 + 5 * MIN)]
        ops += [["getState"], ["applyEmitterDelay", 30, "average"], ["getState"]]
        scenarios.append({"name": name, "class": "BuildingModelLearner",
                          "config": {"forgettingFactor": 0.999, "initialCovariance": 100,
                                     "minSamplesForConfidence": 288}, "ops": ops})
    return scenarios


def emitter_scenarios() -> list[dict]:
    scenarios = []
    for name, start, samples in (("emitter_floor", 180, house_samples(130, seed=5, c=18, ua=0.22, gaps=(900,), delay_min=150)),
                                 ("emitter_radiator", 30, house_samples(100, seed=9, delay_min=40))):
        ops: list = []
        for i, s in enumerate(samples):
            ops.append(["addSample", {**s, "pIntMultiplier": 1 if (s["timestamp"] // HOUR) % 24 < 18 else 1.8}])
            if i == 700:
                ops.append(["interrupt"])
            if i % 200 == 0:
                ops.append(["getDiagnostics"])
        ops += [["getState"], ["setStartMinutes", 60], ["getDiagnostics"]]
        scenarios.append({"name": name, "class": "EmitterDelayEstimator", "args": [start], "ops": ops})
    state_ops = [["addSample", s] for s in house_samples(3, seed=2)]
    scenarios.append({"name": "emitter_restore", "class": "EmitterDelayEstimator", "args": [60],
                      "ops": [*state_ops, ["getState"], ["restoreState", {"version": 2, "rows": []}],
                              ["restoreState", {"version": 1, "rows": [], "learnedMinutes": 45}], ["getDiagnostics"]]})
    # Korte vertraging: 0 wordt nooit gekozen, een passende startwaarde blijft staan en een oude 0 vervalt
    for start, seed in ((30, 3), (60, 4), (180, 6), (100, 8)):
        ops = []
        for i, s in enumerate(house_samples(110, seed=seed, delay_min=10)):
            ops.append(["addSample", s])
            if i % 72 == 0:
                ops.append(["getDiagnostics"])
        ops += [["getDiagnostics"], ["setStartMinutes", 240], ["getDiagnostics"], ["setStartMinutes", 30],
                ["getDiagnostics"], ["restoreState", {"version": 1, "rows": [], "learnedMinutes": 0}],
                ["getDiagnostics"]]
        scenarios.append({"name": f"emitter_short_{start}", "class": "EmitterDelayEstimator", "args": [start],
                          "ops": ops})
    return scenarios


def history_scenarios() -> list[dict]:
    model_ops: list = []
    power_ops: list = []
    rnd = Lcg(13)
    week = Lcg(17)
    week_ops: list = []
    # Tien dagen: de mediaan loopt over zeven dagen, met en zonder g (oude bewaarde uren kennen g niet)
    for k in range(12 * 240):
        ts = T0 + k * 5 * MIN
        model = {"C": 12 + 3 * week.next(), "UA": 0.12 + week.next() / 10, "pInt": week.next()}
        week_ops.append(["addSample", ts, {**model, "g": 0.4 + week.next()} if k >= 300 else model])
        if k % 144 == 0:
            week_ops += [["getMedian", ts], ["getMean", ts]]
    week_ops += [["getState"], ["getHourCount"]]
    for k in range(12 * 40):
        ts = T0 + k * 5 * MIN + (3 * HOUR if k > 12 * 30 else 0)
        model_ops.append(["addSample", ts, {"C": 12 + rnd.next(), "UA": 0.2 + rnd.next() / 10, "pInt": rnd.next()}])
        power_ops.append(["addSample", ts, 4 * rnd.next()])
        if k % 60 == 0:
            model_ops += [["getMedian", ts], ["getMean", ts]]
            power_ops.append(["getMaxHourlyMeanKw", ts])
    model_ops += [["getState"], ["getMedian", T0 + 44 * HOUR], ["getMean", T0 + 44 * HOUR], ["addSample", T0, {"C": -1, "UA": 1, "pInt": 0}],
                  ["restoreState", {"hours": [{"hour": 5, "C": 10, "UA": 0.2, "pInt": 0.1}, {"hour": 3, "C": 0}],
                                    "current": {"hour": 6, "C": 20, "UA": 0.4, "pInt": 0.2, "count": 2}}],
                  ["getState"], ["clear"], ["getHourCount"]]
    power_ops += [["getState"], ["restoreState", {"hours": [{"hour": 9, "meanKw": 30}, {"hour": 2, "meanKw": -1}],
                                                  "current": None}], ["getState"]]
    return [
        {"name": "model_history", "class": "ModelHistory", "ops": model_ops},
        {"name": "model_history_week", "class": "ModelHistory", "ops": week_ops},
        {"name": "heating_power_history", "class": "HeatingPowerHistory", "ops": power_ops},
        {"name": "thermal_power", "functions": [["HeatingPowerHistory.thermalPowerKw", w, cop]
                                                for w, cop in ((1000, 3.5), (2000, 12), (8000, 4), (0, 3), (500, None),
                                                               (500, -1))]},
    ]


def controller_scenarios() -> list[dict]:
    pi_ops: list = []
    rnd = Lcg(17)
    indoor = 19.0
    last_rec = None
    for k in range(80):
        error = 20.5 - indoor
        pause = "coast" if k in (10, 11) else ("defrost" if k == 30 else None)
        current = last_rec if k % 7 else (last_rec + 2 if last_rec is not None else None)
        pi_ops.append(["step", {"error": error, "currentSetpoint": current, "lastRecommendation": last_rec,
                                "lastRawRecommendation": None if last_rec is None else last_rec + 0.3,
                                "range": {"min": 25, "max": 45}, "pause": pause}])
        last_rec = 30 + round(error * 3)
        indoor += 0.08 * error + (rnd.next() - 0.5) * 0.1
        if k == 50:
            pi_ops += [["output", 0.4], ["setParams", {"kp": 3, "tiHours": 6}], ["getIntegral"]]
    pi_ops += [["restoreIntegral", 99], ["getIntegral"], ["restoreIntegral", "x"], ["getIntegral"]]

    hc_ops: list = []
    for k in range(60):
        hc_ops.append(["calculateAction", {"indoorTemp": 18.5 + k * 0.06, "targetTemp": 21, "timestamp": T0 + k * MIN}])
        if k == 20:
            hc_ops += [["setThermalInertia", 12], ["setDynamicDeadbandUA", 0.6], ["getStatus"]]
        if k == 40:
            hc_ops += [["setThermalInertia", 0], ["setDynamicDeadbandUA", 0], ["updateParameters", 3, 2, 0.5]]
    hc_ops += [["getStatus"], ["getErrorHistory"], ["restoreHistory", list(range(30))], ["getStatus"]]
    return [
        {"name": "positional_pi", "class": "PositionalPIController", "args": [{"kp": 3, "tiHours": 3}], "ops": pi_ops},
        {"name": "heating_controller", "class": "HeatingController", "args": [{}], "ops": hc_ops},
    ]


def function_scenarios() -> list[dict]:
    calls: list = []
    for tau in (-1, 3, 7, 15, 30, 60, 100):
        for delta in (-1, 0.3, 1, 2.5, 6):
            calls.append(["calculatePreHeatDuration", tau, delta, 48])
    conditions = {"UA": 0.25, "pInt": 0.3, "outdoorTemp": 2, "maxHeatingPowerKw": 6}
    for tau in (20, 60):
        for indoor in (16, 18.5, 19.8, 20.6):
            calls.append(["estimatePreHeatDuration", tau, indoor, 21, conditions, 48])
            calls.append(["estimatePreHeatDuration", tau, indoor, 21, {**conditions, "maxHeatingPowerKw": 1}, 24])
            calls.append(["estimatePreHeatDuration", tau, indoor, 21, None, 48])
    for mode in ("classic", "positional_radiator", "positional_floor", "positional_manual", None):
        calls.append(["resolveControlParams", {"adaptive_control_mode": mode, "adaptive_pos_kp": 4,
                                               "adaptive_pos_ti": -1, "adaptive_coast_enabled": False}])
    calls += [["diyCurveToAppCurve", -0.5, 55], ["diyCurveToAppCurve", 0.5, 55], ["diyCurveToAppCurve", -2, 70],
              ["fixedCurveFor", "hl4"], ["fixedCurveFor", "none"], ["curvePresetFor", "positional_floor"],
              ["appCurveValue", 45, 30, -3.4], ["plausibleCurveValue", 80], ["plausibleCurveValue", 42.5]]
    for src in ("auto", "app"):
        for hp in (None, 38, 90):
            for out in (None, 5):
                calls.append(["resolveBasis", {"curveSource": src, "heatPumpCurve": hp,
                                               "appCurve": {"atMinus15": 50, "atPlus15": 35}, "outdoorTemp": out,
                                               "flatBasis": 33}])
    for raw, prev in ((35.4, None), (35.6, 35), (35.8, 35), (34.25, 35), (-2.5, None)):
        calls.append(["roundRecommendation", raw, prev])
    calls += [["roomTargetShift", {"efficiency": 1.2, "cost": 0.9}], ["roomTargetShift", {"efficiency": -0.2, "cost": 0.1}],
              ["limitTargetShift", 1.0, 0.0, 300000], ["limitTargetShift", -1.0, 0.5, 600000],
              ["limitTargetShift", 1.0, 0.0, 0], ["appCurveSlope", {"atMinus15": 50, "atPlus15": 35}],
              ["basisFeedforward", 0.5, {"value": 40, "source": "app_curve"}, {"atMinus15": 50, "atPlus15": 35}],
              ["basisFeedforward", 0.5, {"value": 40, "source": "flat"}, {"atMinus15": 50, "atPlus15": 35}]]
    for setting, control, mode in (("radiator", None, None), ("auto", "positional_floor", None),
                                   ("auto", "classic", "3"), ("auto", "classic", "heating"), ("auto", "classic", 5),
                                   ("auto", None, "cooling")):
        calls.append(["resolveEmitterType", setting, control, mode])
    for kind, litres in (("radiator", 0), ("floor", 250), ("unknown", "x"), ("radiator", 5000), ("floor", 12.6)):
        calls.append(["emitterDelayStartMinutes", kind, litres])
    for ms_ in (None, 1, 11 * HOUR, 12 * HOUR, 30 * HOUR):
        calls.append(["classifyIndoorStaleness", ms_])
    calls += [["sameIndoorReading", 20.1, 20.104], ["sameIndoorReading", None, 20], ["sameIndoorReading", 20, 20.01]]
    for v in (None, 3, "x", 0.05, 12):
        calls += [["resolvePiKp", v], ["resolvePiDeadband", v], ["resolveCopTarget", v], ["resolveMaxPreHeatOffset", v]]
    calls += [["resolveCopStrategy", "aggressive"], ["resolveCopStrategy", "wild"], ["clampIndoorTarget", 7],
              ["clampIndoorTarget", 21.5], ["isExternalValueFresh", T0, T0 + HOUR, HOUR],
              ["isExternalValueFresh", "x", T0, HOUR], ["shouldShowBlocked", {"blockingReason": "x",
                                                                              "blockingReasonKey": "building_model.blocked_defrost",
                                                                              "blockingStreak": 6, "sampleCount": 3}],
              ["getPIntMultiplier", 5], ["getPIntMultiplier", 12], ["getPIntMultiplier", 20],
              ["BuildingModelLearner.forgettingFactorMigration", 0.99], ["BuildingModelLearner.forgettingFactorMigration", 0.999]]
    for date in (T0 + 11 * HOUR + 40 * MIN, T0 + 23 * HOUR + 30 * MIN):
        for zone in ("Europe/Amsterdam", "America/New_York"):
            calls += [["getZonedHour", {"date": date}, zone], ["getZonedMinuteOfDay", {"date": date}, zone],
                      ["formatDateTimeMinutes", {"date": date}, zone], ["startOfLocalDay", {"date": date}, zone],
                      ["nextLocalTime", 7, 0, zone, {"date": date}], ["getZonedDate", {"date": date}, zone]]
        calls.append(["getSolarHour", {"date": date}, 5])
        calls.append(["getSolarHour", {"date": date}, -80])
    return [{"name": "functions", "functions": calls}]


def defrost_scenarios() -> list[dict]:
    ops: list = [["getDefrostPenalty", 0, None], ["getDefrostPenalty", 2, 90], ["getDefrostPenalty", 10, 95]]
    rnd = Lcg(23)
    t = T0
    for k in range(40):
        t += int((30 + 40 * rnd.next()) * MIN)
        ops += [["@now", t], ["recordEvent", -6 + (k % 7) * 2 + rnd.next(), 120 + 300 * rnd.next(), 85]]
    ops += [["recordEvent", 1, 5], ["getDefrostPenalty", -5, None], ["getDefrostPenalty", 1.3, 85],
            ["getDefrostPenalty", -6.9, None], ["getQualifiedBucketCount"], ["getState"], ["getEventCount"]]
    return [{"name": "defrost_learner", "class": "DefrostLearner", "args": [{}], "ops": ops}]


def decision_scenarios() -> list[dict]:
    heat = {"temperatureAdjustment": 1.2, "reason": "PI", "priority": "medium"}
    cops = [None, {"action": "maintain", "magnitude": 0, "priority": "low", "reason": "ok"},
            {"action": "decrease", "magnitude": 2, "priority": "medium-high", "reason": "cop laag"},
            {"action": "increase", "magnitude": 1, "priority": "high", "reason": "cop"}]
    prices = [None, {"action": "reduce", "magnitude": -0.5, "priority": "medium", "reason": "duur"},
              {"action": "reduce", "magnitude": -1, "priority": "high", "reason": "zeer duur"},
              {"action": "preheat", "magnitude": 0.75, "priority": "medium", "reason": "goedkoop"},
              {"action": "preheat", "magnitude": 1.5, "priority": "high", "reason": "zeer goedkoop"}]
    thermals = [None, {"adjustment": 0, "reason": "geen", "priority": "low"},
                {"adjustment": 0.4, "reason": "model", "priority": "low"}]
    coasts = [None, {"adjustment": -3, "reason": "uitlopen", "priority": "high", "strength": 0.8},
              {"adjustment": 0, "reason": "vertraging", "priority": "high", "strength": 0.8}]
    ops: list = []
    k = 0
    for cop in cops:
        for price in prices:
            for thermal in thermals:
                coast = coasts[k % 3]
                metrics = {"copConfidence": (k % 4) / 3, "buildingModelConfidence": 0.3 + (k % 3) * 0.3,
                           "priceDataAvailable": k % 5 != 0, "thermalExcluded": k % 7 == 0}
                ops.append(["combineActionsWithThermal", heat if k % 6 else None, cop, price, thermal, metrics, coast])
                k += 1
    ops += [["getComfortAnchor"], ["setPriorities", {"comfort": 0.5, "efficiency": 0.2, "cost": 0.3, "thermal": 0}],
            ["getPriorities"], ["getComfortAnchor"], ["combineActionsWithThermal", heat, cops[2], prices[1], thermals[2],
                                                      {"copConfidence": 1, "buildingModelConfidence": 0.9,
                                                       "priceDataAvailable": True}],
            ["destroy"], ["getPriorities"]]
    return [{"name": "weighted_decision", "class": "WeightedDecisionMaker",
             "args": [{"comfort": 0.6, "efficiency": 0.25, "cost": 0.15, "thermal": 0.2}], "ops": ops}]


def cop_optimizer_scenarios() -> list[dict]:
    rnd = Lcg(29)
    ops: list = []
    ts = T0
    # Runs met een koude start (hoge COP op lauw water), tapwater, een gat, een korte run en een lange run
    for run in range(230):
        outdoor, setpoint = -8 + 6 * (run % 4) + rnd.next(), 30 + 4 * (run % 3) + rnd.next()
        minutes = {7: 10, 50: 900}.get(run, 30 + 5 * int(10 * rnd.next()))
        ops.append(["compressorStopped", ts])
        for k in range(minutes // 5 + 1):
            ts += 25 * MIN if run == 20 and k == 3 else 5 * MIN
            cop = 4 + 0.08 * (outdoor - 7) - 0.05 * (setpoint - 35) + max(0, 3 - k) + (rnd.next() - 0.5) * 0.4
            ops.append(["addMeasurement", {
                "timestamp": ts, "outdoorTemp": round(outdoor, 1), "setpoint": round(setpoint, 1),
                "supplyTemp": None if run % 10 == 3 else round(setpoint + (18 if run % 9 == 4 else 2 * rnd.next()), 1),
                "cop": round(cop, 2), "electricPower": None if run % 11 == 5 else round(900 + 600 * rnd.next())}])
        ts += 5 * MIN
        ops.append(["compressorStopped", ts])
        ts += 40 * MIN
        if run % 40 == 0:
            ops.append(["getDiagnostics"])
    ops += [["addMeasurement", {"timestamp": ts, "outdoorTemp": 5, "setpoint": 35, "cop": 0}],
            ["addMeasurement", {"timestamp": ts, "outdoorTemp": None, "setpoint": 35, "cop": 4}]]
    learned = [[k, o, sp, c] for k, (o, sp, c) in enumerate(
        [(o, sp, c) for o, sp, c in ((-4, 36, 3.1), (0, 34, 3.6), (6, 31, 4.4)) for _ in range(5)]
        + [(o, sp, c) for o, sp, c in ((-4, 42, 2.6), (0, 40, 2.9), (6, 38, 3.2)) for _ in range(5)])]

    def state(*last: float) -> dict:
        """Geleerde runs, met als laatste een run met deze buitentemperatuur, ingestelde temperatuur en COP."""
        runs = [*learned, [len(learned), *last]]
        return {"history": [{"timestamp": ts - (len(runs) - 1 - k) * 90 * MIN, "outdoorTemp": o, "setpoint": sp, "cop": c,
                             "minutes": 40} for k, o, sp, c in runs]}

    questions = [["calculateAction", daily, out, sup, ts + age * HOUR]
                 for daily, out, sup, age in ((2.2, 1, 45, 0), (0, 1, 45, 23.9), (3.6, 1, 45, 1), (2.2, 1, 45, 24.1),
                                              (2.2, -4, 38.5, 1), (2.2, -4, 39, 1), (2.2, 0, 33.7, 1), (2.2, 9, 44, 1),
                                              (2.2, 31, 45, 1), (2.2, 2.9, 41.3, 1), (2.2, 1, 26, 1), (2.2, 1, 24, 1))]
    ops += questions
    for last in ((1, 45, 2.0), (1, 45, 2.6), (1, 43.3, 3.0), (-4, 39, 3.3), (3, 41, 3.45), (1, 45, 4.2), (1, 26, 2.1)):
        ops += [["restoreState", state(*last)], ["updateStrategy", "aggressive"], *questions,
                ["updateStrategy", "conservative"], *questions, ["updateStrategy", "balanced"], *questions]
    ops += [["updateMinAcceptableCOP", 3], ["updateTargetCOP", 4.5], ["updateMinSupplyTemp", 22],
            ["updateMaxSupplyTemp", 52.5], ["getDiagnostics"], *questions, ["getState"],
            ["restoreState", {"history": [{"timestamp": 1, "outdoorTemp": 4, "supplyTemp": 36, "cop": 4}],
                              "optimalSettings": [[4, 36], [0, 0]]}], ["calculateAction", 2, 0, 30, ts], ["getState"],
            ["getEstimatedCopAtTemp", 3], ["destroy"], ["getState"]]
    return [{"name": "cop_optimizer", "class": "COPOptimizer",
             "config": {"minAcceptableCOP": 2.5, "targetCOP": 3.5, "strategy": "balanced", "minSupplyTemp": 25,
                        "maxSupplyTemp": 55, "historySize": 150}, "ops": ops}]


def day_advantage_scenarios() -> list[dict]:
    """Voordeel per kWh in het goedkoopste blok: gewone dagen, beide klokwissels en dagen met ontbrekende uren."""
    rnd = Lcg(41)
    functions = []
    for start, hours in ((T0, 24), (1774738800000, 23), (1792879200000, 25)):
        for missing in (0, 5, 8):
            prices = [{"timestamp": start - 12 * HOUR + k * HOUR, "price": round(0.3 * rnd.next() - 0.05, 4)}
                      for k in range(60) if not missing or k % missing]
            for block in (1, 4, 8, 0, 2.5):
                for zone in ("Europe/Amsterdam", "UTC"):
                    functions.append(["calculateDayAdvantage", prices, block, start + (hours - 2) * HOUR, zone])
    functions.append(["calculateDayAdvantage", [], 4, T0, "UTC"])
    return [{"name": "price_day_advantage", "functions": functions}]


def clear_sky_scenarios() -> list[dict]:
    functions = []
    for day in range(0, 365, 26):
        for hour in range(0, 24, 2):
            date = {"date": T0 + (day * 24 + hour) * HOUR + 17 * MIN}
            for lat, lon in ((52.37, 4.9), (43.6, 1.4), (69.6, 18.9), (None, None)):
                for surface in ("horizontal", "tilted"):
                    functions.append(["limitToClearSky", 5000, surface, date, lat, lon])
    functions.append(["limitToClearSky", 40, "horizontal", {"date": T0 + 12 * HOUR}, 52, 5])
    return [{"name": "clear_sky", "functions": functions}]


def price_scenarios() -> list[dict]:
    rnd = Lcg(31)
    base = T0 + 6 * HOUR + 17 * MIN
    prices = {str(h): round(0.02 + 0.12 * rnd.next() - (0.05 if h in (13, 14) else 0), 4) for h in range(30)}
    messy = {"10": 0.1, "2": 0.07, "x": 0.1, "-1": 0.2, "3": 9, "4": None, "1": "0.05", "05": 0.08, "0": -0.02}
    config = {"thresholds": {"veryLow": 0.04, "low": 0.06, "normal": 0.1, "high": 0.12}, "maxPreHeatOffset": 1.5,
              "maxReduceOffset": -1.0, "lookAheadHours": 4}
    ops: list = [["@now", base], ["calculateAction", 20, 21], ["setExternalPrices", prices], ["getPriceData"]]
    ops += [["setFinancialComponents", {"storageFee": 0.02, "energyTax": 0.11, "vatPercentage": 21}]]
    for h in range(0, 26, 1):
        ops += [["@now", base + h * HOUR], ["calculateAction", 20.5, 21], ["getActiveThresholds"],
                ["getDayAdvantage", 3, base + h * HOUR, "UTC"], ["getEffectivePrice"], ["isLocalMinimum", 3], ["isLocalMaximum", 3]]
        if h == 8:
            ops += [["setThresholdMode", "auto"], ["getThresholdMode"]]
        if h == 12:
            ops += [["setThermalCapacity", 30], ["setPriceMode", "market"], ["getPriceMode"]]
        if h == 16:
            ops += [["setThermalCapacity", 0], ["setPriceMode", "market_plus"], ["setMaxPreHeatOffset", 1.2]]
    ops += [["@now", base], ["findCheapestBlock", 3], ["findMostExpensiveBlock", 4], ["findCheapestBlock", 0],
            ["findCheapestBlock", 40], ["getPriceStatistics"], ["getPriceStatistics", 6], ["calculatePriceTrend", 8],
            ["calculatePriceTrend", 1], ["getDayAdvantage", 4, base, "Europe/Amsterdam"],
            ["getDayAdvantage", 1, base + 26 * HOUR, "UTC"], ["getDeviationFromAverage", base], ["getDeviationFromAverage", base, 100],
            ["calculateCurrentCost", 1500], ["accumulateCost", 0.25], ["accumulateCost", -1],
            ["getAccumulatedDailyCost"], ["calculateDailyCost", 12, "Europe/Amsterdam"], ["resetDailyCost"],
            ["calculateDailyCost", 12, "Europe/Amsterdam"], ["accumulateHourlyCost", 10], ["accumulateHourlyCost", 10.4],
            ["@now", base + HOUR], ["accumulateHourlyCost", 11], ["accumulateHourlyCost", 11.3],
            ["getAccumulatedHourlyCost"], ["getFinancialComponents"], ["getState"],
            ["@now", base + 3 * HOUR], ["setExternalPrices", messy, base], ["getPriceData"], ["getState"],
            ["setExternalPrices", {"0": 0.05}, base - 5 * HOUR], ["setExternalPrices", {}],
            ["setExternalPrices", {"a": 3}], ["setExternalPrices", "x"]]
    flat = {str(h): 0.08 + (h % 2) * 0.001 for h in range(20)}
    ops += [["setThresholdMode", "auto"], ["setExternalPrices", flat], ["calculateAction", 20, 21],
            ["getActiveThresholds"], ["setExternalPrices", {"0": 0.03, "1": 0.2}], ["getActiveThresholds"],
            ["restoreState", {"priceData": [{"timestamp": base + 3 * HOUR - 17 * MIN, "price": 0.01, "category": "x"}],
                              "lastFetch": 5, "recentPrices": [{"timestamp": 1, "price": "x"}, {"timestamp": 2, "price": 3}],
                              "currentHour": 9, "accumulatedHourlyCost": 4, "hourStartEnergy": 2}],
            ["getState"], ["calculateAction", 18, 21],
            ["restoreState", {"priceData": None, "lastFetch": 0, "currentHour": 7, "accumulatedHourlyCost": 4,
                              "hourStartEnergy": 2, "priceMode": "market", "financialComponents":
                                  {"storageFee": 0, "energyTax": 0, "vatPercentage": 9}}],
            ["getState"], ["destroy"], ["getState"]]
    return [{"name": "energy_price", "class": "EnergyPriceOptimizer", "config": config, "ops": ops}]


def weather_scenarios() -> list[dict]:
    rnd = Lcg(37)
    times = [f"2026-01-12T{h % 24:02d}:00" if h < 24 else f"2026-01-13T{h % 24:02d}:00" for h in range(48)]

    def response(rising: bool, nulls: bool = False) -> dict:
        temps = [(-3 + h * 0.6 if rising else 8 - h * 0.7) + rnd.next() for h in range(48)]
        return {"latitude": 52.1, "longitude": 5.2, "hourly": {
            "time": times, "temperature_2m": [round(t, 1) for t in temps],
            "relative_humidity_2m": [round(70 + 30 * rnd.next()) for _ in range(48)],
            "wind_speed_10m": None if nulls else [round(30 * rnd.next(), 1) for _ in range(48)],
            "shortwave_radiation": [round(200 * rnd.next()) for _ in range(48)]}}

    def advice_ops() -> list:
        out = []
        for t in (-12, -4, -0.5, 0, 3, 6.5, 12, 20):
            out += [["estimateCop", t], ["estimateCop", t, 90], ["estimateCop", t, 85, 20], ["estimateCop", t, 60, 0]]
        for t in (-3, 2, 8, 15):
            out += [["calculateAdvice", t], ["calculateAdvice", t, 4]]
        return out + [["getCurrentCopCorrectionPct"], ["getCurrentSolarRadiation"], ["getCurrentWindSpeed"],
                      ["getTempAt", 0], ["getTempAt", 47], ["getTempAt", 48], ["hasFreshForecast"]]

    defrost_events = [[-6 + (k % 7) * 2 + 0.3, 150 + 20 * k, 88] for k in range(30)]
    return [
        {"name": "weather_linear", "class": "WeatherForecastService",
         "device": {"settings": {"forecast_location_lat": 52.1}, "capabilities": ["adlar_openmeteo_last_fetch"],
                    "values": {}, "responses": [response(True)]},
         "ops": [["@now", T0 + 5 * MIN], ["calculateAdvice", 3], ["isLocationUserSet"], ["updateForecast"],
                 ["getCapability", "adlar_openmeteo_last_fetch"], *advice_ops(), ["@now", T0 + 2 * HOUR],
                 ["hasFreshForecast"], ["updateForecast"], ["@now", T0 + 7 * HOUR], ["updateForecast"]]},
        {"name": "weather_learned", "class": "WeatherForecastService",
         "device": {"settings": {"forecast_location_lat": 52.1, "forecast_location_lon": 5.2},
                    "capabilities": [], "values": {"adlar_building_tau": 9}, "responses": [response(True, True)]},
         "copLookup": [[-4, 2.4], [0, 2.9], [6, 3.6], [12, 4.4], [-12, -1]], "defrostEvents": defrost_events,
         "ops": [["@now", T0], ["isLocationUserSet"], ["updateForecast"], *advice_ops()]},
        {"name": "weather_dropping", "class": "WeatherForecastService",
         "device": {"settings": {}, "capabilities": ["adlar_openmeteo_last_fetch"],
                    "values": {"adlar_building_tau": 2}, "responses": [response(False)]},
         "ops": [["@now", T0], ["isLocationUserSet"], ["updateForecast"],
                 ["getCapability", "adlar_openmeteo_last_fetch"], *advice_ops()]},
    ]


def main() -> None:
    scenarios = (learner_scenarios() + emitter_scenarios() + history_scenarios() + controller_scenarios()
                 + function_scenarios() + defrost_scenarios() + decision_scenarios() + cop_optimizer_scenarios()
                 + price_scenarios() + weather_scenarios() + day_advantage_scenarios() + clear_sky_scenarios())
    (ROOT / "tests" / "golden" / "adaptive_input.json").write_text(json.dumps({"scenarios": scenarios}) + "\n")
    print(f"{len(scenarios)} scenario's")


if __name__ == "__main__":
    main()
