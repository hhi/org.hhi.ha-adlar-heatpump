"""Port van test/unit/cop-method-display.test.js (hoofdrepo): tekst van adlar_cop_method.

De vertaalstub doet wat Homey's `__()` doet: de sleutel zelf als een vertaling ontbreekt.
"""
from __future__ import annotations

from custom_components.adlar_heatpump.homey.device import translate
from custom_components.adlar_heatpump.lib.modbus.protocol.locales_data import LOCALES
from custom_components.adlar_heatpump.lib.shared.utils.cop_method_display import (
    format_cop_method_disabled,
    format_cop_method_display,
)


def NL(key: str) -> str:  # noqa: N802
    return translate("nl", key)


def MISSING(key: str) -> str:  # noqa: N802
    return key


def result(**overrides) -> dict:
    return {"cop": 3.5, "method": "direct_thermal", "confidence": "high", "isOutlier": False, **overrides}


def test_a_valid_cop_shows_the_method_with_its_confidence():
    assert format_cop_method_display(result(), NL) == "Direct Thermisch 🟢"
    assert format_cop_method_display(result(confidence="medium"), NL) == "Direct Thermisch 🟡"
    assert format_cop_method_display(result(confidence="low"), NL) == "Direct Thermisch 🔴"


def test_no_valid_cop_shows_low_confidence():
    assert format_cop_method_display(result(cop=0), NL) == "Direct Thermisch 🔴"


def test_missing_data_shows_the_diagnostic():
    insufficient = result(cop=0, method="insufficient_data", confidence="low",
                          diagnosticInfo={"primaryIssue": "no_power_measurement"})
    assert format_cop_method_display(insufficient, NL) == "! Geen Vermogen Data 🔴"


def test_an_outlier_shows_the_method_and_the_localized_outlier_marker():
    assert format_cop_method_display(result(cop=9.8, isOutlier=True), NL) == "Direct Thermisch ⚠ Uitschieter"


def test_compressor_off_and_disabled_are_localized():
    assert format_cop_method_display(result(cop=0, method="idle_mode"), NL) == "Compressor uit"
    assert format_cop_method_disabled(NL) == "Uitgeschakeld"


def test_a_missing_translation_falls_back_to_readable_text_never_the_raw_key():
    assert format_cop_method_display(result(cop=0, method="idle_mode"), MISSING) == "Compressor off"
    assert format_cop_method_display(result(), MISSING) == "direct_thermal 🟢"
    assert format_cop_method_disabled(MISSING) == "Disabled"


def test_the_new_texts_exist_in_all_four_languages():
    for lang in ("en", "nl", "de", "fr"):
        for key in ("idle_mode", "outlier", "disabled"):
            assert LOCALES[lang]["cop_method"][key], f"{lang}: cop_method.{key}"


def test_homey_translate_falls_back_to_english_then_the_key():
    assert translate("xx", "cop_method.idle_mode") == "Compressor off"
    assert translate("nl", "cop_method.does_not_exist") == "cop_method.does_not_exist"
