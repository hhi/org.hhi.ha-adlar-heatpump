"""De regels van hassfest voor vertalingen, voor alle vier de talen (hassfest zelf controleert alleen en.json; de
workflow .github/workflows/validate.yaml draait het echte hassfest), en de keuzesleutels van de acties."""
from __future__ import annotations

import json
import re
import string
from pathlib import Path

import pytest
import yaml

from custom_components.adlar_heatpump.driver_registry import DRIVERS
from custom_components.adlar_heatpump.flows import option_key
from custom_components.adlar_heatpump.services import DESCRIPTION_PLACEHOLDERS, SCHEMAS

COMPONENT = Path(__file__).resolve().parent.parent / "custom_components" / "adlar_heatpump"
LANGUAGES = ("en", "nl", "de", "fr")
KEY = re.compile(r"[a-z0-9-_]+")


def strings(data, path=()):
    if isinstance(data, dict):
        for key, value in data.items():
            yield from strings(value, (*path, key))
    elif isinstance(data, str):
        yield path, data


def placeholders(text: str) -> set[str]:
    return {field for _, field, _, _ in string.Formatter().parse(text) if field}


@pytest.mark.parametrize("lang", LANGUAGES)
def test_texts_have_no_surrounding_spaces_and_only_valid_placeholders(lang: str) -> None:
    data = json.loads((COMPONENT / "translations" / f"{lang}.json").read_text())
    for path, text in strings(data):
        assert text == text.strip(), path
        assert all(field.isidentifier() for field in placeholders(text)), path


@pytest.mark.parametrize("lang", LANGUAGES)
def test_selector_option_keys_are_lowercase(lang: str) -> None:
    selectors = json.loads((COMPONENT / "translations" / f"{lang}.json").read_text())["selector"]
    for name, selector in selectors.items():
        assert KEY.fullmatch(name), name
        assert all(KEY.fullmatch(key) and key[0] not in "-_" and key[-1] not in "-_"
                   for key in selector.get("options", {})), name


@pytest.mark.parametrize("lang", LANGUAGES)
def test_placeholders_in_action_descriptions_are_filled_in(lang: str) -> None:
    services = json.loads((COMPONENT / "translations" / f"{lang}.json").read_text())["services"]
    for action, texts in services.items():
        used = set()
        for _, text in strings(texts):
            used |= placeholders(text)
        assert used <= set(DESCRIPTION_PLACEHOLDERS.get(action, {})), (action, used)


def test_select_options_in_services_yaml_are_the_option_keys_of_the_card() -> None:
    services = yaml.safe_load((COMPONENT / "services.yaml").read_text())
    selects = {(action, name): field["selector"]["select"]["options"]
               for action, definition in services.items() for name, field in definition.get("fields", {}).items()
               if "select" in (field.get("selector") or {}) and "translation_key" in field["selector"]["select"]}
    assert selects[("set_heating_curve", "curve")][:2] == ["off", "h1"]
    assert selects[("set_work_mode", "mode")] == ["eco", "normal", "boost"]


@pytest.mark.parametrize("value", ["h2", "H2"])
def test_a_dropdown_accepts_the_key_and_the_homey_id_and_passes_the_homey_id_on(value: str) -> None:
    assert option_key("L8") == "l8"
    assert SCHEMAS["set_capacity"]({"capacity": value})["capacity"] == "H2"
    with pytest.raises(Exception):
        SCHEMAS["set_capacity"]({"capacity": "h9"})


def test_german_trigger_names_match_the_sensors() -> None:
    """Inlet is het water dat de warmtepomp in gaat (Rücklauf), outlet het water dat eruit komt (Vorlauf)."""
    data = json.loads((COMPONENT / "translations" / "de.json").read_text())
    sensors = data["entity"]["sensor"]
    for side, word in (("inlet", "Rücklauftemperatur"), ("outlet", "Vorlauftemperatur")):
        assert sensors[f"measure_temperature_{side}"]["name"].startswith(word)
        names = {key: name for key, name in data["device_automation"]["trigger_type"].items()
                 if key.startswith(f"{side}_temperature_") and "changed" in key}
        assert len(names) == 5 and all(name.startswith(word) for name in names.values()), names
        hints = [card["hint"]["de"] for driver in DRIVERS.values() for key, card in driver.triggers.items()
                 if key in names]
        assert hints and all(word in hint for hint in hints), hints
