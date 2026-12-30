"""Golden tests van fase 4: de bibliotheek van de adaptieve regeling tegen de TypeScript van de hoofdrepo.

tests/golden/adaptive.json komt uit tools/golden_adaptive.ts met de invoer van tools/golden_adaptive_scenarios.py.
Elk scenario maakt een object en voert bewerkingen uit; de uitkomst van elke bewerking wordt vergeleken. Getallen
mogen in de laatste bits verschillen (exp/log/sin van de C-bibliotheek tegen die van V8); de leerder rekent die
verschillen over duizenden stappen door, daarom is de marge hier 1e-9.
"""
from __future__ import annotations

import copy
import inspect
import json
import math
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from custom_components.adlar_heatpump.homey.device import Homey
from custom_components.adlar_heatpump.lib.modbus.adaptive import (
    cop_optimizer,
    energy_price_optimizer,
    heating_controller,
    weighted_decision_maker,
)
from custom_components.adlar_heatpump.lib.shared.adaptive import (
    building_model_blocking,
    building_model_learner,
    defrost_learner,
    emitter_delay,
    heating_power_history,
    indoor_staleness,
    model_history,
    optimizer_settings,
    pi_controller_settings,
    positional_pi_controller,
    price_day_advantage,
)
from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.shared.services import weather_forecast_service
from custom_components.adlar_heatpump.lib.shared.utils import (
    clear_sky,
    external_value_age,
    indoor_target,
    preheat_calculator,
    time_format,
)

GOLDEN = Path(__file__).parent / "golden"
SCENARIOS = json.loads((GOLDEN / "adaptive_input.json").read_text())["scenarios"]
EXPECTED = json.loads((GOLDEN / "adaptive.json").read_text())

MODULES = (building_model_learner, emitter_delay, model_history, heating_power_history, positional_pi_controller,
           indoor_staleness, optimizer_settings, pi_controller_settings, building_model_blocking, defrost_learner,
           preheat_calculator, indoor_target, external_value_age, time_format, heating_controller,
           weighted_decision_maker, cop_optimizer, energy_price_optimizer, weather_forecast_service,
           clear_sky, price_day_advantage)
NAMES = {"getPredictionRmse24h": "get_prediction_rmse_24h", "setDynamicDeadbandUA": "set_dynamic_deadband_ua"}
REL = 1e-9


def snake(name: str) -> str:
    return NAMES.get(name) or re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name).lower()


def lookup(name: str):
    for module in MODULES:
        if hasattr(module, name):
            return getattr(module, name)
    raise AssertionError(f"Geen Python-tegenhanger voor {name}")


def resolve(name: str):
    if "." in name:
        owner, member = name.split(".")
        return getattr(lookup(owner), snake(member))
    return lookup(snake(name))


def arg(value):
    if isinstance(value, dict) and list(value) == ["date"]:
        return datetime.fromtimestamp(value["date"] / 1000, tz=UTC)
    return value


def plain(value):
    """Zoals tools/golden_adaptive.ts: een datum als uitkomst wordt {date: ms}, een datum in een object een
    ISO-tekst (Date.toJSON); de rest een kopie op het moment van de bewerking."""
    if isinstance(value, datetime):
        return {"date": int(value.timestamp() * 1000)}
    return _nested(value)


def _nested(value):
    if isinstance(value, datetime):
        return node_compat.iso_string(value.timestamp() * 1000)
    if isinstance(value, dict):
        return {k: _nested(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_nested(v) for v in value]
    return value


def same(actual, expected, path="$") -> None:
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
        assert math.isfinite(actual), f"{path}: {actual!r} ≠ {expected!r}"
        assert actual == pytest.approx(expected, rel=REL, abs=REL), f"{path}: {actual!r} ≠ {expected!r}"
    elif expected is None and isinstance(actual, float) and not math.isfinite(actual):
        pass  # JSON.stringify maakt van Infinity en NaN null
    else:
        assert actual == expected, f"{path}: {actual!r} ≠ {expected!r}"


class FakeDevice:
    """Nep-device voor de weerservice, gelijk aan dat in tools/golden_adaptive.ts."""

    def __init__(self, spec: dict) -> None:
        # Het weeradvies van de hoofdrepo is hier nog alleen Nederlands; test_weather_advice_language.py doet de rest
        self.homey = Homey(lambda: "Europe/Amsterdam", lambda: "nl")
        self._spec = spec
        self.values = dict(spec["values"])
        responses = [copy.deepcopy(r) for r in spec["responses"]]

        async def fetch_json(url: str, timeout_ms: float):  # noqa: ARG001
            if not responses:
                raise RuntimeError("network down")
            return responses.pop(0)

        self.homey.fetch_json = fetch_json

    def get_settings(self):
        return self._spec["settings"]

    def has_capability(self, capability):
        return capability in self._spec["capabilities"]

    def get_capability_value(self, capability):
        return self.values.get(capability)

    def set_capability_value(self, capability, value):
        self.values[capability] = value

    def get_capability(self, capability):
        return self.values.get(capability)


def build_weather(scenario: dict, clock: dict) -> tuple:
    device = FakeDevice(scenario["device"])
    learner = None
    if scenario.get("defrostEvents"):
        learner = defrost_learner.DefrostLearner({})
        for i, (t, d, h) in enumerate(scenario["defrostEvents"]):
            clock["now"] = 1000000 + i * 3600000
            learner.record_event(t, d, h)
    table = scenario.get("copLookup")

    def lookup(t):
        rounded = math.floor(t + 0.5)
        return next((cop for k, cop in table if k == rounded), None)

    service = weather_forecast_service.WeatherForecastService(
        {"device": device, "copLookup": lookup if table else None, "defrostLearner": learner})
    return service, device


async def call(fn, args):
    result = fn(*[arg(a) for a in args])
    if inspect.isawaitable(result):
        result = await result
    return result


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s["name"])
async def test_adaptive_matches_hoofdrepo(scenario, monkeypatch):
    clock = {"now": 0}
    monkeypatch.setattr(defrost_learner, "now_ms", lambda: clock["now"])
    monkeypatch.setattr(node_compat, "now_ms", lambda: clock["now"])
    expected = EXPECTED[scenario["name"]]
    if "functions" in scenario:
        for i, (name, *args) in enumerate(scenario["functions"]):
            same(plain(await call(resolve(name), args)), expected[i], f"{name}{args}")
        return

    device = None
    if "device" in scenario:
        obj, device = build_weather(scenario, clock)
    else:
        cls = lookup(scenario["class"])
        obj = cls(scenario["config"]) if "config" in scenario else cls(*scenario.get("args", []))
    for i, (name, *args) in enumerate(scenario["ops"]):
        if name == "@now":
            clock["now"] = args[0]
            continue
        fn = device.get_capability if name == "getCapability" else getattr(obj, snake(name))
        want = expected[i]
        if isinstance(want, dict) and list(want) == ["error"]:
            with pytest.raises(Exception, match=re.escape(want["error"])):
                await call(fn, args)
            continue
        result = await call(fn, args)
        same(plain(result), want, f"op {i} {name}")


async def test_weather_advice_skips_missing_temperatures_and_requires_data_at_the_chosen_hour():
    service, _ = build_weather({
        "device": {"values": {"adlar_building_tau": 3}, "responses": [], "settings": {}, "capabilities": []},
    }, {"now": 0})
    service._forecast = {"hourly": [{"temperature": None}, {"temperature": None}, {"temperature": 15}]}
    assert service.get_current_cop_correction_pct() is None
    assert service.calculate_advice(1)["trend"] == "stable"
    service._device.set_capability_value("adlar_building_tau", 9)
    assert service.calculate_advice(1)["delayHours"] == 2
