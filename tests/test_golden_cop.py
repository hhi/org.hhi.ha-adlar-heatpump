"""Golden tests van fase 3: COP, rolling COP, SCOP, vermogenskeuze en de COP-service tegen de TypeScript.

tests/golden/cop.json komt uit tools/golden_cop.ts met de invoer van tools/golden_cop_scenarios.py. Klok en
Math.random zijn in beide gelijk. Kommagetallen mogen in de laatste bits verschillen (sin/pow van de C-bibliotheek
tegen die van V8), daarom vergelijkt `same` getallen met een relatieve marge van 1e-12.
"""
from __future__ import annotations

import copy
import json
import math
from datetime import UTC, datetime
from pathlib import Path

import pytest

from custom_components.adlar_heatpump.homey.device import translate
from custom_components.adlar_heatpump.lib.modbus.protocol.adlar2_modbus_service import (
    Adlar2ModbusConfig,
    Adlar2ModbusService,
)
from custom_components.adlar_heatpump.lib.modbus.protocol.modbus_tcp_service import ModbusTcpConfig
from custom_components.adlar_heatpump.lib.modbus.services.modbus_cop_service import ModbusCOPService
from custom_components.adlar_heatpump.lib.modbus.services.scop_calculator import SCOPCalculator
from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.shared.cop_diagnostics import describe_cop
from custom_components.adlar_heatpump.lib.shared.measured_power import select_measured_power
from custom_components.adlar_heatpump.lib.shared.services import cop_calculator
from custom_components.adlar_heatpump.lib.shared.services.cop_calculator import COPCalculator
from custom_components.adlar_heatpump.lib.shared.services.rolling_cop_calculator import RollingCOPCalculator
from custom_components.adlar_heatpump.lib.shared.utils.cop_method_display import format_cop_method_display

GOLDEN = Path(__file__).parent / "golden"
INPUT = json.loads((GOLDEN / "cop_input.json").read_text())
EXPECTED = json.loads((GOLDEN / "cop.json").read_text())
SCENARIOS = json.loads((GOLDEN / "scenarios.json").read_text())["scenarios"]


def same(actual, expected, path="$") -> None:
    """Gelijk zoals JSON: None-waarden in dicts vallen weg (undefined), getallen met een kleine marge."""
    if isinstance(expected, dict):
        assert isinstance(actual, dict), f"{path}: {actual!r} is geen object"
        actual = {k: v for k, v in actual.items() if v is not None or k in expected}
        assert set(actual) == set(expected), f"{path}: sleutels {sorted(actual)} ≠ {sorted(expected)}"
        for key in expected:
            same(actual[key], expected[key], f"{path}.{key}")
    elif isinstance(expected, list):
        actual = list(actual) if isinstance(actual, tuple) else actual
        assert isinstance(actual, list) and len(actual) == len(expected), f"{path}: {actual!r} ≠ {expected!r}"
        for i, (a, e) in enumerate(zip(actual, expected, strict=True)):
            same(a, e, f"{path}[{i}]")
    elif isinstance(expected, (int, float)) and not isinstance(expected, bool):
        assert isinstance(actual, (int, float)) and not isinstance(actual, bool), f"{path}: {actual!r} ≠ {expected!r}"
        if isinstance(actual, float) and not math.isfinite(actual):
            raise AssertionError(f"{path}: {actual!r} ≠ {expected!r}")
        if isinstance(expected, int) and float(actual).is_integer():
            assert actual == expected, f"{path}: {actual!r} ≠ {expected!r}"
            return
        assert actual == pytest.approx(expected, rel=1e-12, abs=1e-12), f"{path}: {actual!r} ≠ {expected!r}"
    elif expected is None and isinstance(actual, float) and not math.isfinite(actual):
        pass  # JSON.stringify maakt van Infinity en NaN null
    else:
        assert actual == expected, f"{path}: {actual!r} ≠ {expected!r}"


class Clock:
    now = 0


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(node_compat, "now_ms", lambda: c.now)
    return c


class Lcg:
    """Dezelfde Math.random als tools/golden_cop.ts."""

    def __init__(self) -> None:
        self.seed = 1

    def __call__(self) -> float:
        self.seed = (self.seed * 16807) % 2147483647
        return self.seed / 2147483647


def nl(key: str) -> str:
    return translate("nl", key)


def en(key: str) -> str:
    return translate("en", key)


# ── COPCalculator, describeCOP en formatCopMethodDisplay ─────────────────────

@pytest.mark.parametrize("index", range(len(INPUT["copCases"])), ids=[c[0] for c in INPUT["copCases"]])
def test_cop_calculator_matches_hoofdrepo(index, clock, monkeypatch):
    name, data, config = INPUT["copCases"][index]
    expected = EXPECTED["copCases"][index]
    clock.now = int(datetime(2026, 12, 10, 12, tzinfo=UTC).timestamp() * 1000)
    rng = Lcg()
    rng.seed = index + 1
    monkeypatch.setattr(cop_calculator, "random_source", rng)
    result = COPCalculator.calculate_cop({k: v for k, v in data.items() if v is not None}, config)
    same(result, expected["result"])
    same(describe_cop(result, data), expected["describe"])
    same({"nl": format_cop_method_display(result, nl), "en": format_cop_method_display(result, en)},
         expected["display"])


# ── RollingCOPCalculator ─────────────────────────────────────────────────────

class TriggerDevice:
    def __init__(self) -> None:
        self.triggers: list = []

    async def trigger_flow_card(self, card_id, tokens, state=None):
        self.triggers.append([card_id, tokens, state])

    def get_capability_value(self, _cap):
        return 3.456


@pytest.mark.parametrize("index", range(len(INPUT["rolling"]["configs"])),
                         ids=[json.dumps(c) for c in INPUT["rolling"]["configs"]])
async def test_rolling_cop_matches_hoofdrepo(index, clock):
    config = INPUT["rolling"]["configs"][index]
    expected = EXPECTED["rolling"][index]
    device = TriggerDevice()
    logs: list[str] = []
    calc = RollingCOPCalculator({**config, "logger": lambda msg, *a: logs.append(msg), "device": device})
    checks = []
    for i, point in enumerate(INPUT["rolling"]["points"]):
        clock.now = point["timestamp"] + 60_000
        calc.add_data_point(dict(point))
        if (i + 1) % INPUT["rolling"]["checkEvery"] == 0:
            checks.append({
                "index": i,
                "rolling": calc.calculate_rolling_cop(),
                "daily": calc.get_daily_cop(),
                "dailyIdle": calc.get_daily_cop_with_idle_awareness(),
                "hourly": calc.get_hourly_cop(),
                "weekly": calc.get_weekly_cop(),
                "monthly": calc.get_monthly_cop(),
                "trend": calc.get_trend_analysis(6),
                "diagnostics": calc.get_diagnostic_info(),
            })
    same(checks, expected["checks"])
    same(device.triggers, expected["triggers"])
    same(logs, expected["logs"])
    exported = json.loads(json.dumps(calc.export_data()))
    same(exported, expected["exported"])
    clock.now += 2 * 60 * 60 * 1000
    restored = RollingCOPCalculator()
    restored.import_data(copy.deepcopy(exported))
    same(restored.get_daily_cop(), expected["restoredDaily"])


# ── SCOPCalculator ───────────────────────────────────────────────────────────

class ScopLogger:
    def __init__(self) -> None:
        self.logs: list[str] = []

    def log(self, *args) -> None:
        self.logs.append(" ".join(str(a) for a in args))

    def error(self, *args) -> None:
        pass


def test_scop_matches_hoofdrepo(clock):
    clock.now = INPUT["scop"]["now"]
    logger = ScopLogger()
    calc = SCOPCalculator(logger)
    added = [calc.add_cop_measurement(dict(m)) for m in INPUT["scop"]["measurements"]]
    exported = json.loads(json.dumps(calc.export_data()))
    restored = SCOPCalculator(logger)
    restored.import_data(copy.deepcopy(exported))
    expected = EXPECTED["scop"]
    same(added, expected["added"])
    same(calc.calculate_scop(), expected["result"])
    same(calc.get_seasonal_summary(), expected["summary"])
    same(exported, expected["exported"])
    same(restored.calculate_scop(), expected["restored"])
    same(logger.logs, expected["logs"])


# ── selectMeasuredPower ──────────────────────────────────────────────────────

@pytest.mark.parametrize("index", range(len(INPUT["measuredPower"])))
def test_select_measured_power_matches_hoofdrepo(index):
    args = INPUT["measuredPower"][index]
    same(select_measured_power(*args), EXPECTED["measuredPower"][index])


# ── ModbusCOPService.processSnapshot ─────────────────────────────────────────

def snapshot_of(name: str):
    scenario = next(s for s in SCENARIOS if s["name"] == name)
    service = Adlar2ModbusService(Adlar2ModbusConfig(
        transport=ModbusTcpConfig(host="127.0.0.1"), temperatureRegisterScale=scenario["scale"]))
    for address, value in scenario["registers"].items():
        service.tcp.cache[int(address, 16)] = value
    if scenario["externalFlowLpm"] is not None:
        service.set_external_flow(scenario["externalFlowLpm"])
    return service.get_snapshot()


class CopDevice:
    def __init__(self, external: dict, settings: dict | None = None) -> None:
        self.external = external
        self.settings = settings or {}
        self.values = {cap: value for cap, (value, _fresh) in external.items()}
        self.store: dict = {}
        self.triggers: list = []

        class Homey:
            def __(self, key):
                return translate("nl", key)

        self.homey = Homey()

    def has_capability(self, cap):
        return not cap.startswith("adlar_external_") or cap in self.external

    def get_capability_value(self, cap):
        return self.values.get(cap)

    def get_store_value(self, key):
        return self.store.get(key)

    def get_setting(self, key):
        return self.settings.get(key)

    async def set_store_value(self, key, value):
        self.store[key] = json.loads(json.dumps(value))

    def log(self, *args):
        pass

    def error(self, *args):
        pass

    async def trigger_flow_card(self, card_id, tokens, state=None):
        self.triggers.append([card_id, tokens, state])


@pytest.mark.parametrize("index", range(len(INPUT["copService"]["runs"])),
                         ids=[f"{r['scenario']}-{'-'.join(r['external']) or 'intern'}"
                              f"{''.join(f'-{k}={v}' for k, v in r.get('settings', {}).items())}"
                              for r in INPUT["copService"]["runs"]])
async def test_cop_service_matches_hoofdrepo(index, clock):
    run = INPUT["copService"]["runs"][index]
    expected = EXPECTED["copService"][index]
    device = CopDevice(run["external"], run.get("settings"))
    clock.now = INPUT["copService"]["start"]
    service = ModbusCOPService(device=device,
                               is_external_capability_fresh=lambda cap: run["external"].get(cap, [None, False])[1])
    snap = snapshot_of(run["scenario"])
    steps = []
    for i in range(INPUT["copService"]["steps"]):
        clock.now = INPUT["copService"]["start"] + i * INPUT["copService"]["stepMs"]
        sets: list = []

        def set_value(cap, value, sets=sets):
            sets.append([cap, value])
            device.values[cap] = value

        service.process_snapshot(snap, set_value)
        steps.append(sets)
    await service.save()
    same(steps, expected["steps"])
    same(service.get_cop_diagnostic(), expected["diagnostic"])
    same(device.triggers, expected["triggers"])
    same(device.store, expected["store"])
