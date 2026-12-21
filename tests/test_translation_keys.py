"""Elke sleutel die de port aan ``homey.__`` geeft, bestaat in de locales van de hoofdrepo.

Homey's ``__`` geeft bij een onbekende sleutel de sleutel zelf terug; dat viel in de echte test op als
``trend_descriptions.moderate_decline`` in de COP-trend (de generator nam toen maar een deel van de secties
over). Deze test zoekt in de code:

* letterlijke sleutels in ``__("...")``;
* f-strings ``__(f"sectie.{...}")``: de sectie moet bestaan;
* tekstconstanten van de vorm ``sectie.sleutel`` met een bekende sectie (sleutels die via een variabele
  bij ``__`` komen, zoals ``adaptive_control.indoor_unchanged_stale``).
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from custom_components.adlar_heatpump.homey.device import translate
from custom_components.adlar_heatpump.lib.modbus.protocol.locales_data import LOCALES

ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "adlar_heatpump"
LANGUAGES = ("en", "nl", "de", "fr")
GENERATED = {"locales_data.py", "adlar_modbus_registers.py", "adlar3_modbus_registers.py"}


def _resolves(language: str, key: str) -> bool:
    node = LOCALES[language]
    if key in node:  # sleutels met een punt of spatie op het hoogste niveau ("COP calculation disabled")
        return isinstance(node[key], str)
    for part in key.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    return isinstance(node, str)


def _is_translate_call(node: ast.AST) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "__"
            and len(node.args) >= 1)


def _scan() -> tuple[set[str], set[str], set[str]]:
    literal, sections, constants = set(), set(), set()
    known_sections = {s for s, v in LOCALES["en"].items() if isinstance(v, dict)}
    for path in ROOT.rglob("*.py"):
        if path.name in GENERATED:
            continue
        tree = ast.parse(path.read_text(), str(path))
        for node in ast.walk(tree):
            if _is_translate_call(node):
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    literal.add(arg.value)
                elif isinstance(arg, ast.JoinedStr) and arg.values and isinstance(arg.values[0], ast.Constant):
                    sections.add(str(arg.values[0].value).split(".")[0])
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                head, dot, tail = node.value.partition(".")
                if dot and head in known_sections and tail and " " not in node.value and "{" not in node.value:
                    constants.add(node.value)
    return literal, sections, constants


LITERAL, SECTIONS, CONSTANTS = _scan()


def test_scan_finds_keys():
    """De zoektocht vindt de bekende gevallen, anders bewijst de rest niets."""
    assert "COP calculation disabled" in LITERAL
    assert {"trend_descriptions", "scop_status"} <= SECTIONS
    assert "adaptive_control.indoor_unchanged_stale" in CONSTANTS


@pytest.mark.parametrize("language", LANGUAGES)
def test_literal_keys_exist(language):
    assert sorted(k for k in LITERAL if not _resolves(language, k)) == []


@pytest.mark.parametrize("language", LANGUAGES)
def test_fstring_sections_exist(language):
    assert sorted(s for s in SECTIONS if not isinstance(LOCALES[language].get(s), dict)) == []


@pytest.mark.parametrize("language", LANGUAGES)
def test_constant_keys_exist(language):
    assert sorted(k for k in CONSTANTS if not _resolves(language, k)) == []


@pytest.mark.parametrize("trend", ["strong_improvement", "moderate_improvement", "slight_improvement", "stable",
                                   "slight_decline", "moderate_decline", "significant_decline"])
def test_trend_descriptions_translate(trend):
    assert translate("nl", f"trend_descriptions.{trend}") != f"trend_descriptions.{trend}"
