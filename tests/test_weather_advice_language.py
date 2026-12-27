"""Het weeradvies in de taal van Home Assistant; de sensor toonde altijd Nederlands."""
from __future__ import annotations

import re

import pytest

from custom_components.adlar_heatpump.lib.modbus.protocol.locales_data import LOCALES
from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.shared.adaptive import defrost_learner

from .test_golden_adaptive import SCENARIOS, build_weather, call, snake

# Scenario van de hoofdrepo → advies per taal
EXPECTED = {
    "en": "Wait 11h, 19% more efficient at 4°C",
    "nl": "Wacht 11u, 19% zuiniger bij 4°C",
    "de": "11 Std. warten, 19 % effizienter bei 4 °C",
    "fr": "Attendre 11 h, 19 % plus efficace à 4 °C",
    "es": "Wait 11h, 19% more efficient at 4°C",  # geen vertaling: Engels
}


async def advices(language: str, monkeypatch) -> set[str]:
    clock = {"now": 0}
    for module in (node_compat, defrost_learner):
        monkeypatch.setattr(module, "now_ms", lambda: clock["now"])
    texts = set()
    for scenario in (s for s in SCENARIOS if s["name"].startswith("weather_")):
        service, device = build_weather(scenario, clock)
        device.homey._get_language = lambda: language
        for name, *args in scenario["ops"]:
            if name == "@now":
                clock["now"] = args[0]
            elif name == "calculateAdvice":
                advice = await call(service.calculate_advice, args)
                if advice:
                    texts.add(advice["adviceText"])
            elif name != "getCapability":
                await call(getattr(service, snake(name)), args)
    return texts


@pytest.mark.parametrize("language", EXPECTED)
async def test_the_advice_follows_the_language(language, monkeypatch):
    texts = await advices(language, monkeypatch)
    assert EXPECTED[language] in texts
    messages = LOCALES[language if language in LOCALES else "en"]["forecast_advice"]
    starts = [re.split(r"__\w+__", text) for text in messages.values()]
    assert all(any(all(part in text for part in parts) for parts in starts) for text in texts), texts


def test_every_language_has_every_message_with_the_same_values():
    expected = {key: set(re.findall(r"__\w+__", text)) for key, text in LOCALES["en"]["forecast_advice"].items()}
    assert set(expected) == {"wait", "heat_now", "no_benefit"}
    for language in LOCALES:
        messages = LOCALES[language]["forecast_advice"]
        assert {key: set(re.findall(r"__\w+__", text)) for key, text in messages.items()} == expected, language
