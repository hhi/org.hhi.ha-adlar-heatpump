"""Port van test/unit/model-history.test.js: de app toont en gebruikt de mediaan van het geleerde model over een week."""
from __future__ import annotations

import json
import math
from datetime import UTC, datetime

import pytest

from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.shared.adaptive.model_history import ModelHistory

from .adaptive_helpers import building_device, make_building_model

HOUR = 3600 * 1000
START = int(datetime(2026, 11, 2, tzinfo=UTC).timestamp() * 1000)


def close(a: float, b: float) -> bool:
    return abs(a - b) < 1e-9


def fill_hours(history: ModelHistory, start_ms: int, hours: int, model_at, samples_per_hour: int = 12) -> None:
    for h in range(hours):
        for i in range(samples_per_hour):
            history.add_sample(start_ms + h * HOUR + i * 5 * 60 * 1000, model_at(h, i))


def test_a_house_of_0_16_stays_0_16_while_the_learned_heat_loss_sways():
    # Een schommeling van bijna twee dagen tussen 0,08 en 0,24 kW/K, en een dag waarop een raam openstond
    def learned(h: int) -> float:
        return 0.32 if 126 <= h < 150 else 0.16 + 0.08 * math.sin(2 * math.pi * h / 42)

    history = ModelHistory()
    fill_hours(history, START, 169, lambda h, _i: {"C": 12, "UA": learned(h), "pInt": 0.3, "g": 0.9})
    median = history.get_median(START + 168 * HOUR)
    assert abs(median["UA"] - 0.16) < 0.016
    assert close(median["C"], 12) and close(median["pInt"], 0.3) and close(median["g"], 0.9)
    average = sum(learned(h) for h in range(168)) / 168
    assert abs(median["UA"] - 0.16) < abs(average - 0.16)


def test_the_uncertainty_follows_from_the_spread_and_the_number_of_days():
    # UA gelijkmatig van 0,100 tot 0,200: mediaan 0,150, op 10 % 0,110 en op 90 % 0,190
    def uncertainty(days: int) -> float:
        history = ModelHistory()
        fill_hours(history, START, days * 24 + 1,
                   lambda h, _i: {"C": 12, "UA": 0.1 + 0.1 * (h * 5 % 24) / 23, "pInt": 0.3})
        return history.get_median(START + days * 24 * HOUR)["uncertainty"]

    assert uncertainty(1) == pytest.approx(0.04 / 0.15, abs=0.01)
    assert uncertainty(4) == pytest.approx(0.04 / 0.15 / 2, abs=0.01)


def test_an_hour_holds_the_mean_of_its_samples():
    history = ModelHistory()
    fill_hours(history, START, 19, lambda _h, i: {"C": 10 + (i % 2) * 2, "UA": 0.2, "pInt": 0.3})
    assert close(history.get_median(START + 18 * HOUR)["C"], 11)


def test_fewer_than_18_hours_gives_none():
    history = ModelHistory()
    fill_hours(history, START, 18, lambda _h, _i: {"C": 12, "UA": 0.16, "pInt": 0.3})
    assert history.get_median(START + 17 * HOUR) is None
    history.add_sample(START + 18 * HOUR, {"C": 12, "UA": 0.16, "pInt": 0.3})
    assert history.get_median(START + 18 * HOUR)


def test_an_hour_with_fewer_than_6_samples_does_not_count():
    history = ModelHistory()
    fill_hours(history, START, 30, lambda _h, _i: {"C": 12, "UA": 0.16, "pInt": 0.3}, 5)
    assert history.get_hour_count() == 0
    assert history.get_median(START + 30 * HOUR) is None


def test_hours_older_than_a_week_drop_out():
    history = ModelHistory()
    fill_hours(history, START, 168, lambda _h, _i: {"C": 20, "UA": 0.5, "pInt": 1})
    fill_hours(history, START + 168 * HOUR, 170, lambda _h, _i: {"C": 12, "UA": 0.16, "pInt": 0.3})
    assert history.get_hour_count() <= 169
    median = history.get_median(START + 337 * HOUR)
    assert close(median["C"], 12) and close(median["UA"], 0.16) and close(median["pInt"], 0.3)
    assert median["uncertainty"] == 0
    assert len(json.dumps(history.get_state())) < 15000


def test_after_a_gap_of_more_than_a_week_the_old_hours_no_longer_give_a_model():
    history = ModelHistory()
    fill_hours(history, START, 25, lambda _h, _i: {"C": 12, "UA": 0.16, "pInt": 0.3})
    assert history.get_median(START + 100 * HOUR)
    assert history.get_median(START + 200 * HOUR) is None


def test_hours_from_before_3_19_2_have_no_solar_gain_and_still_count_for_the_rest():
    history, first = ModelHistory(), START // HOUR
    history.restore_state({"hours": [{"hour": first + i, "C": 12, "UA": 0.16, "pInt": 0.3} for i in range(24)],
                           "current": None})
    median = history.get_median(START + 24 * HOUR)
    assert close(median["UA"], 0.16) and "g" not in median


def test_add_sample_reports_a_completed_hour_and_ignores_an_invalid_model():
    history = ModelHistory()
    model = {"C": 12, "UA": 0.16, "pInt": 0.3}
    for i in range(12):
        assert history.add_sample(START + i * 5 * 60 * 1000, model) is False
    assert history.add_sample(START + HOUR, model) is True
    for bad in ({"C": 0, "UA": 0.16, "pInt": 0.3}, {"C": 12, "UA": -1, "pInt": 0.3},
                {"C": 12, "UA": 0.16, "pInt": float("nan")}, None):
        assert history.add_sample(START + HOUR + 60000, bad) is False
    assert history.get_state()["current"]["count"] == 1


def test_clear_forgets_every_hour():
    history = ModelHistory()
    fill_hours(history, START, 25, lambda _h, _i: {"C": 12, "UA": 0.16, "pInt": 0.3})
    history.clear()
    assert history.get_hour_count() == 0
    assert history.get_state()["current"] is None


def test_state_survives_a_round_trip_and_invalid_state_is_rejected():
    history = ModelHistory()
    fill_hours(history, START, 25, lambda h, _i: {"C": 12 + h / 10, "UA": 0.16, "pInt": 0.3})
    copy = ModelHistory()
    assert copy.restore_state(json.loads(json.dumps(history.get_state()))) is True
    assert copy.get_median(START + 24 * HOUR) == history.get_median(START + 24 * HOUR)
    assert copy.get_state() == history.get_state()
    empty = ModelHistory()
    assert empty.restore_state(None) is False
    assert empty.restore_state({"hours": [{"hour": "x", "C": 12, "UA": 0.16, "pInt": 0.3},
                                          {"hour": 5, "C": 12, "UA": 0, "pInt": 0.3}],
                                "current": {"hour": 6, "C": 0, "UA": 0, "pInt": 0, "count": 3}}) is False
    assert empty.get_hour_count() == 0


# ── BuildingModelService (Modbus) ──

@pytest.fixture
def clock(monkeypatch):
    now = {"ms": START}
    monkeypatch.setattr(node_compat, "now_ms", lambda: now["ms"])
    return now


async def _learn(service, clock, first: int, last: int) -> None:
    for i in range(first, last + 1):
        clock["ms"] = START + i * 5 * 60 * 1000
        await service.collect_and_learn()


async def test_the_app_uses_the_momentary_model_until_the_day_fills_then_the_median(clock):
    store: dict = {}
    service = make_building_model(building_device(store))
    await _learn(service, clock, 0, 12 * 12)
    assert service.get_stable_model() == service.get_learner().get_model()
    await _learn(service, clock, 12 * 12 + 1, 24 * 12)
    hours = store["preheat_model_history"]["hours"]
    assert len(hours) == 24

    def median(key: str) -> float:
        values = sorted(h[key] for h in hours)
        return (values[11] + values[12]) / 2

    model = service.get_stable_model()
    for key in ("C", "UA", "pInt", "g"):
        assert close(model[key], median(key)), key
    assert close(model["tau"], median("C") / median("UA"))
    assert model["confidence"] <= service.get_learner().get_model()["confidence"]
    status = await service.get_diagnostic_status()
    assert (status["confidence"], status["tau"]) == (model["confidence"], model["tau"])
    conditions = service.get_pre_heat_conditions()
    assert (conditions["UA"], conditions["pInt"]) == (model["UA"], model["pInt"])
    restarted = make_building_model(building_device(store))
    await restarted.initialize()
    assert {**restarted.get_stable_model(), "confidence": 0} == {**model, "confidence": 0}
    await restarted.destroy()


@pytest.mark.parametrize("act", ["reset", "soft_reset"])
async def test_a_model_reset_and_a_profile_change_clear_the_history(clock, act):
    store: dict = {}
    service = make_building_model(building_device(store))
    await _learn(service, clock, 0, 24 * 12)
    assert len(store["preheat_model_history"]["hours"]) == 24
    await (service.reset() if act == "reset" else service.soft_reset("heavy"))
    assert store["preheat_model_history"] == {"hours": [], "current": None}
    assert service.get_stable_model() == service.get_learner().get_model()
