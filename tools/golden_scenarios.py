"""Schrijft tests/golden/scenarios.json: registerinhoud en functieaanroepen voor de golden tests.

Daarna: node --import ./tools/ts_register.mjs tools/golden_hoofdrepo.ts  (schrijft tests/golden/hoofdrepo.json)
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def u16(value: int) -> int:
    return value & 0xFFFF


BASE = {
    0x0000: 0x4000, 0x0001: 0, 0x0002: 0, 0x0003: 0, 0x0004: 0, 0x0027: 50,
    0x0040: 45, 0x0041: 600, 0x0042: 300, 0x0043: 100, 0x0044: 230, 0x0045: 55, 0x0046: 60,
    0x0047: 40, 0x0048: 45, 0x0049: 2, 0x004A: 8, 0x004B: 3, 0x004C: 30, 0x004D: 5, 0x004E: 70,
    0x004F: 30, 0x0050: 35, 0x0051: 20, 0x0052: 18, 0x0053: 7, 0x0054: 48, 0x0055: 33, 0x0057: 80,
    0x0058: 20, 0x0059: 40, 0x005A: 230, 0x005B: 520, 0x005C: 120, 0x005D: 4321,
    0x0073: 21, 0x0074: 36, 0x0075: 35, 0x0076: 231, 0x0077: 310, 0x0078: 229, 0x0079: 305, 0x007C: 32,
    0x00FA: 50, 0x00FB: 15,
    0x0300: 12, 0x0301: 45, 0x0302: 50, 0x0303: 35, 0x0304: 1, 0x0305: 1, 0x0307: 0,
    0x0314: 3, 0x0315: 2, 0x080B: 1,
    0x0360: 433, 0x0361: 1, 0x0362: 2, 0x0363: 143,
    0x0177: 2, 0x0174: 1, 0x011A: 5, 0x011B: 3, 0x0160: 5, 0x0197: 4, 0x0198: 6,
    0x0810: 1, 0x0811: u16(-5), 0x0812: 55,
}

TEMPS_X1 = [0x0047, 0x0048, 0x0049, 0x004A, 0x004B, 0x004C, 0x004D, 0x004E, 0x004F, 0x0050, 0x0051, 0x0052,
            0x0054, 0x0055, 0x0059, 0x0073, 0x0074, 0x0075, 0x007C, 0x00FA, 0x00FB,
            0x0300, 0x0301, 0x0302, 0x0303]


def scenario(name, registers, scale="x1", external_flow=None):
    return {"name": name, "scale": scale, "externalFlowLpm": external_flow,
            "registers": {f"0x{a:04x}": v for a, v in sorted(registers.items())}}


def main() -> None:
    x10 = {**BASE, **{a: BASE[a] * 10 for a in TEMPS_X1}}
    scenarios = [
        scenario("empty", {}),
        scenario("running_x1", BASE),
        scenario("running_x10", x10, scale="x10"),
        scenario("negative_faults_diy", {
            **BASE, 0x0000: 0x0100 | 0x0002 | 0x0008, 0x0001: 0x0001, 0x0002: 0b101, 0x0003: 2, 0x0004: 1,
            0x004A: u16(-7), 0x004B: u16(-12), 0x0049: u16(-15), 0x0810: 0, 0x0040: 0,
        }),
        scenario("power_unit_derived", {**BASE, 0x005C: 0}),
        scenario("power_ac_derived", {**BASE, 0x005A: 0, 0x005B: 0, 0x005C: 0, 0x0044: 232, 0x0045: 45}),
        scenario("power_none", {**BASE, 0x005A: 0, 0x005B: 0, 0x005C: 0, 0x0044: 0, 0x0045: 0}),
        scenario("cop_external_flow", {**BASE, 0x0058: 0}, external_flow=25),
        scenario("cop_small_delta", {**BASE, 0x004F: 35, 0x0050: 35}),
        scenario("unknown_mode_implausible_limits", {**BASE, 0x0304: 6, 0x00FA: 90, 0x00FB: 15}),
        scenario("x10_read_as_x1", x10),
    ]
    # interpolateCalibration met None: de kalibratiecurve van acInputCurrent
    calls = [
        ["decodeTemperatureRaw", [450, "x10"]], ["decodeTemperatureRaw", [45, "x1"]],
        ["decodeTemperatureRaw", [455, "x10"]],
        ["encodeTemperatureRaw", [40.5, "x10"]], ["encodeTemperatureRaw", [40.5, "x1"]],
        ["encodeTemperatureRaw", [-0.5, "x1"]], ["encodeTemperatureRaw", [2.25, "x10"]],
        ["temperatureScaleFromSetpoint", [45]], ["temperatureScaleFromSetpoint", [450]],
        ["temperatureScaleFromSetpoint", [95]], ["temperatureScaleFromSetpoint", [0]],
        ["resolveTemperatureScale", [2, 45, "x1"]], ["resolveTemperatureScale", [2, 450, "x1"]],
        ["resolveTemperatureScale", [2, None, "x10"]], ["resolveTemperatureScale", [3, 450, "x1"]],
        ["resolveTemperatureScale", [1, 0, "x1"]], ["resolveTemperatureScale", [None, 450, "x1"]],
        ["scaleRegisterValue", [0x0050, 35, "x1", 0.1]], ["scaleRegisterValue", [0x0050, 355, "x10", 0.1]],
        ["scaleRegisterValue", [0x0045, 55, "x1", 0.1]], ["scaleRegisterValue", [0x005C, 123, "x1", 0.01]],
        ["scaleRegisterValue", [0x0044, 231, "x10", 0.99]],
        ["decodeFaults", [0b101, 2, 1]], ["decodeFaults", [0xFFFF, 0xFFFF, 0xFFFF]],
        ["decodeFaults", [0, 0, 0, 0x0001, 0x0010, 0x0001, 0x0004, 0x0002]], ["decodeFaults", [0xFFFF] * 8],
        ["describeFault", ["F1.WRONG_PHASE"]], ["describeFault", ["SYS1_D2.AC_INPUT_OVERCURRENT"]],
        ["describeFault", ["F3.PLATE_HX_TEMP"]], ["describeFault", ["NO_DOT"]],
        ["decodeRelayStatus", [0b11, 0b1, None, None]], ["decodeRelayStatus", [0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF]],
        ["fanFreqToRpm", [10]], ["fanFreqToRpm", [33.3]], ["fanRpmToFreq", [600]], ["fanRpmToFreq", [555]],
        ["validateRefrigerant", [2]], ["validateRefrigerant", [3]], ["validateRefrigerant", [9]],
        ["getActiveMinFreqParam", ["heating", 5]], ["getActiveMinFreqParam", ["heating", -3]],
        ["getActiveMinFreqParam", ["hotwater", -12]], ["getActiveMinFreqParam", ["hotwater", -10]],
        ["protocolSupportsCoils", [129]], ["protocolSupportsCoils", [130]],
        ["calculateDIYCurveTemp", [-0.5, 55, -7]], ["calculateDIYCurveTemp", [-1.2, 60, 12.5]],
        ["encodeTemperature", [-7.25]], ["encodeTemperature", [45.05]], ["decodeTemperature", [65531]],
        ["decodeTemperature", [455]],
        ["interpolateCalibration", [3.3, None]], ["interpolateCalibration", [0, None]],
        ["interpolateCalibration", [100, None]],
        ["plausibleHeatingLimits", [15, 50]], ["plausibleHeatingLimits", [15.04, 49.96]],
        ["plausibleHeatingLimits", [1.5, 5]], ["plausibleHeatingLimits", [None, 50]],
        ["resolveEffectiveRange", [{"min": 20, "max": 60}, {"min": 15, "max": 50}, {"min": 18, "max": 60}]],
        ["resolveEffectiveRange", [{"min": 20, "max": 60}, None, {"min": 18, "max": 60}]],
        ["heatingCurveToEnumId", [0]], ["heatingCurveToEnumId", [8]], ["heatingCurveToEnumId", [14]],
        ["heatingCurveToEnumId", [9]], ["enumIdToHeatingCurve", ["L3"]], ["enumIdToHeatingCurve", ["H8"]],
        ["userModeToWorkModeId", [2]], ["workModeIdToUserMode", ["Boost"]], ["hotWaterCurveToEnumId", [4]],
        ["hotWaterCurveToEnumId", [5]], ["backwaterModeToEnumId", [3]], ["modeToSpaceSetpointTarget", [7]],
        ["modeToSpaceSetpointTarget", [2]],
    ]
    out = ROOT / "tests" / "golden" / "scenarios.json"
    out.write_text(json.dumps({"scenarios": scenarios, "calls": calls}, indent=1) + "\n")
    print(f"{len(scenarios)} scenario's, {len(calls)} aanroepen")


if __name__ == "__main__":
    main()
