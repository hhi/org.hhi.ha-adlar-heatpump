"""Port van test/unit/aurora3/dashboard-service.test.js, voor zover het dashboard hier bestaat.

De routes zijn acties (lib/aurora3/services/register_actions.py). Niet geport, omdat het onderdeel niet geport is:
de pagina's en hun bestanden (processchema, schema-renderer.js, stijlen), /api/control (de bedienbare entiteiten doen
dat, met dezelfde listeners: tests/test_aurora3_integration.py) en /api/capabilities (de enumtitels staan in de
vertalingen; zie de test daarvoor hieronder). test/unit/aurora3/schema-renderer.test.js test de pagina van het
processchema en vervalt daarom helemaal.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from custom_components.adlar_heatpump.lib.aurora3.protocol.adlar3_modbus_registers import register_bit_table
from custom_components.adlar_heatpump.lib.aurora3.protocol.adlar3_modbus_service import poll_groups_for_address
from custom_components.adlar_heatpump.lib.aurora3.services.register_actions import (
    Aurora3RegisterActions,
    RegisterActionError,
)

from .test_aurora3_modbus_service import create_service

TRANSLATIONS = Path(__file__).parent.parent / "custom_components" / "adlar_heatpump" / "translations"


def actions(**overrides) -> tuple[Aurora3RegisterActions, list]:
    calls: list = []

    async def read_register(addr, is_coil, is_input):
        calls.append(("read", addr, is_coil, is_input))
        return {42: 300, 40: 0xFFF6, 2105: 500}.get(addr, 0)

    async def write_expert(addr, raw, is_coil):
        calls.append(("write", addr, raw, is_coil))

    callbacks = {"read_register": read_register, "write_expert": write_expert,
                 "get_temperature_scale": lambda: "x10", **overrides}
    return Aurora3RegisterActions(**callbacks), calls


async def expect(status: int, coro) -> RegisterActionError:
    with pytest.raises(RegisterActionError) as info:
        await coro
    assert info.value.status == status, str(info.value)
    return info.value


# ── dashboard-service.test.js ─────────────────────────────────────────────────

def test_poll_groups_come_from_the_runtime_definitions_fastest_first():
    assert poll_groups_for_address(43, "input") == ["superfast", "fast"]
    assert poll_groups_for_address(9, "input") == ["medium", "once"]
    assert poll_groups_for_address(66, "input") == ["slow"]
    assert poll_groups_for_address(2101, "holding") == ["medium"]
    assert poll_groups_for_address(2101, "input") == []


async def test_snapshot_sensors_carry_their_poll_group():
    service, *_ = create_service({43: 350, 52: 600})
    sensors = service.get_snapshot().sensors
    assert sensors["aanvoerTA"].pollGroup == "superfast"
    assert sensors["dischargeTP"].pollGroup == "fast"


async def test_process_schema_snapshot_has_correctly_scaled_input_readings():
    """Het deel van de processchematest dat niet over de pagina gaat: de momentopname."""
    service, *_ = create_service()
    assert "fourWayValveState" not in service.get_snapshot().sensors
    service, *_ = create_service({64: 12, 80: 1, 81: 0})
    snap = service.get_snapshot()
    assert snap.sensors["waterFlow"].value == pytest.approx(1.2)
    assert snap.sensors["waterFlow"].unit == "m³/h"
    assert snap.cop.flowLpm == pytest.approx(20)
    assert (snap.sensors["mainPumpState"].address, snap.sensors["mainPumpState"].value) == (80, 1)
    assert (snap.sensors["fourWayValveState"].address, snap.sensors["fourWayValveState"].value) == (81, 0)


def test_bit_tables_exist_for_reg_9_38_39_2103_and_the_code_registers():
    assert register_bit_table(9, "input") == {"COOLING": 1, "HEATING": 2, "DHW": 4}
    assert register_bit_table(38, "input")["DEFROST"]
    assert list(register_bit_table(39, "input")) == ["AHS_REQUEST_ANTI_FREEZING", "AHS_REQUEST_DEFROSTING"]
    assert register_bit_table(2103, "holding") == {
        "FORCED_BACKUP_HEATER": 0x08, "SILENT_MODE_BIT4": 0x10, "SILENT_MODE_BIT5": 0x20, "DISINFECTION_ENABLED": 0x40,
    }
    codes = register_bit_table(90, "input")
    assert codes["E01"] == 1 and codes["E16"] == 0x8000
    assert register_bit_table(101, "input")["P96"] == 0x8000
    assert register_bit_table(40, "input") is None
    assert register_bit_table(2103, "input") is None


def test_get_registers_sends_input_descriptions_bit_tables_and_current_poll_groups():
    blocks = actions()[0].get_registers()

    def find(fc: str, address: int) -> dict:
        return next(r for b in blocks for r in b["registers"] if r["fc"] == fc and r["address"] == address)

    assert "external heating source during anti-freezing" in find("input", 39)["desc"]
    assert find("input", 9)["bits"]["DHW"]
    assert find("input", 90)["bits"]["E03"]
    assert find("holding", 2103)["bits"]["SILENT_MODE_BIT4"]
    assert find("input", 67)["pollGroups"] == ["slow"]
    assert find("input", 9)["pollGroups"] == ["medium", "once"]


def test_capability_enum_titles_are_in_the_translations():
    """/api/capabilities gaf de titel van een enumwaarde; in Home Assistant doen de vertalingen dat."""
    select = json.loads((TRANSLATIONS / "en.json").read_text())["entity"]["select"]
    assert select["adlar_silent_mode"]["state"]["1"] == "Level 1"
    assert select["adlar_mode_aurora3"]["state"]["2"] == "Heating"


def test_register_changelog_uses_the_current_poll_groups():
    entry = {"intervals": [], "firstSeen": 1, "lastChanged": 1, "previousChangedAt": None, "changeCount": 0,
             "pollChangeCount": 0, "actionChangeCount": 0, "cacheChangeCount": 0, "lastSource": "poll",
             "lastValue": 1, "previousValue": None}
    rows = actions(get_change_log=lambda mode=None: {9: entry, 67: entry, 2103: entry})[0].get_register_changelog()
    groups = {row["address"]: row["pollGroup"] for row in rows}
    assert groups == {9: "medium", 67: "slow", 2103: "medium"}


# ── Eigen tests: de regels van de routes ──────────────────────────────────────

async def test_expert_read_decodes_s16_scales_and_reads_fc04():
    acts, calls = actions()
    # Reg 42 (retour TE1, °C ×0,1) en Reg 40 (S16: -10 → -1,0 °C), beide via FC04
    assert await acts.read_register(42, is_input=True) == {
        "ok": True, "wireRawValue": 300, "rawValue": 300, "scaledValue": 30}
    assert (await acts.read_register(40, is_input=True))["scaledValue"] == -1
    # Holding Reg 2105 (tapwatersetpoint) via FC03
    assert (await acts.read_register(2105))["scaledValue"] == 50
    assert calls == [("read", 42, False, True), ("read", 40, False, True), ("read", 2105, False, False)]
    await expect(400, acts.read_register(70000))
    await expect(400, acts.read_register("42"))


async def test_expert_read_reports_not_connected():
    async def offline(*_args):
        raise ConnectionError("Niet verbonden")

    await expect(503, actions(read_register=offline)[0].read_register(42))


async def test_expert_write_only_checks_address_and_value_like_the_aurora3_dashboard():
    acts, calls = actions()
    assert await acts.write_register(2105, 460.4) == {"ok": True}
    assert await acts.write_register(2109, -1) == {"ok": True}  # geen alleen-lezenlijst, zoals in de hoofdrepo
    await expect(400, acts.write_register(2105, "460"))
    await expect(400, acts.write_register(-1, 1))
    await expect(400, acts.write_register(1, 2, True))
    assert calls == [("write", 2105, 460, False), ("write", 2109, 0xFFFF, False)]


async def test_missing_callbacks_are_unavailable():
    empty = Aurora3RegisterActions()
    await expect(503, empty.read_register(42))
    await expect(503, empty.write_register(2105, 1))
    for route in (empty.get_register_cache, empty.get_register_changelog, empty.get_modbus_stats):
        with pytest.raises(RegisterActionError) as info:
            route()
        assert info.value.status == 503


def test_register_cache_entries_carry_fc_scale_and_last_change():
    change = {"lastChanged": 5, "firstSeen": 1, "changeCount": 2}
    acts = actions(get_register_cache=lambda: {2105: 500, 40: 0xFFF6, 9: 4},
                   get_change_log=lambda mode=None: {2105: change})[0]
    rows = {row["address"]: row for row in acts.get_register_cache()}
    assert list(rows) == [9, 40, 2105]
    assert rows[40]["rawValue"] == -10 and rows[40]["scaledValue"] == -1 and rows[40]["fc"] == "input"
    assert rows[2105]["scaledValue"] == 50 and rows[2105]["fc"] == "holding"
    assert (rows[2105]["lastChanged"], rows[2105]["changeCount"]) == (5, 2)
    assert rows[9]["lastChanged"] is None and rows[9]["source"] == "cache"
