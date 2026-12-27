"""Golden tests: de Python-port geeft dezelfde uitkomst als de TypeScript van de hoofdrepo.

tests/golden/hoofdrepo.json komt uit tools/golden_hoofdrepo.ts (zie tools/golden_scenarios.py).
"""
from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path

import pytest

from custom_components.adlar_heatpump.lib.modbus.protocol import adlar_enum_mappers as E
from custom_components.adlar_heatpump.lib.modbus.protocol import adlar_modbus_registers as R
from custom_components.adlar_heatpump.lib.modbus.protocol.adlar2_modbus_service import (
    Adlar2ModbusConfig,
    Adlar2ModbusService,
)
from custom_components.adlar_heatpump.lib.modbus.protocol.modbus_tcp_service import ModbusTcpConfig
from custom_components.adlar_heatpump.lib.shared.adaptive import setpoint_range as S

GOLDEN = Path(__file__).parent / "golden"
SCENARIOS = json.loads((GOLDEN / "scenarios.json").read_text())
EXPECTED = json.loads((GOLDEN / "hoofdrepo.json").read_text())


def snake(name: str) -> str:
    name = name.replace("DIY", "Diy")
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def python_function(name: str):
    py = snake(name)
    for module in (R, E, S):
        if hasattr(module, py):
            return getattr(module, py)
    raise AssertionError(f"Geen Python-functie voor {name} ({py})")


@pytest.mark.parametrize("case", EXPECTED["calls"], ids=lambda c: f"{c['name']}{c['args']}")
def test_functions_match_hoofdrepo(case):
    args = list(case["args"])
    if case["name"] == "interpolateCalibration" and args[1] is None:
        args[1] = list(R.SENSOR_REGISTERS["acInputCurrent"]["calibrationCurve"])
    result = python_function(case["name"])(*args)
    if isinstance(result, tuple):
        result = list(result)
    assert result == case["result"]


def python_snapshot(scenario: dict) -> dict:
    service = Adlar2ModbusService(Adlar2ModbusConfig(
        transport=ModbusTcpConfig(host="127.0.0.1"), temperatureRegisterScale=scenario["scale"]))
    for address, value in scenario["registers"].items():
        service.tcp.cache[int(address, 16)] = value
    if scenario["externalFlowLpm"] is not None:
        service.set_external_flow(scenario["externalFlowLpm"])
    snap = service.get_snapshot()
    calc = snap.diy.calcSetpoint if snap.diy else None
    data = dataclasses.asdict(snap)
    data.pop("ts")
    data.pop("diagnostics")
    data["status"].pop("oilReturn")  # nieuw in de hoofdrepo 3.19.0; zie test_oil_return.py
    if calc:
        data["diy"]["calcSetpoint"] = [calc(-7), calc(0)]
    # undefined valt in JSON weg; in Python is het None
    if data["diy"] is None:
        data.pop("diy")
    if data["cop"].get("reason") is None:
        data["cop"].pop("reason", None)
    return data


@pytest.mark.parametrize("scenario", SCENARIOS["scenarios"], ids=lambda s: s["name"])
async def test_snapshot_matches_hoofdrepo(scenario):
    expected = next(s["snapshot"] for s in EXPECTED["snapshots"] if s["name"] == scenario["name"])
    assert python_snapshot(scenario) == expected


# ── Registercatalogus van het expertdashboard (GET /api/registers) ────────────

REGISTERS = json.loads((GOLDEN / "registers.json").read_text())


@pytest.mark.parametrize("case", REGISTERS, ids=lambda c: f"{c['scale']}-{c['language'][:2]}")
def test_register_catalog_matches_hoofdrepo(case):
    from custom_components.adlar_heatpump.lib.modbus.services.register_actions import localized_register_blocks

    actual = json.loads(json.dumps(localized_register_blocks(case["scale"], case["language"])))
    expected = case["blocks"]
    assert [b["id"] for b in actual] == [b["id"] for b in expected]
    for got, want in zip(actual, expected):
        assert got == want, f"blok {want['id']} wijkt af"
