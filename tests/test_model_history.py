"""Port van test/unit/model-history.test.js (G19): de voorverwarmschatting gebruikt het gemiddelde van het geleerde
model (C, UA, P_int) over de afgelopen dag."""
from __future__ import annotations

import json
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


def test_the_mean_covers_c_ua_and_p_int_over_the_completed_hours():
    history = ModelHistory()
    fill_hours(history, START, 25, lambda h, _i: ({"C": 12, "UA": 0.2, "pInt": 0.2} if 15 <= h < 18
                                                  else {"C": 12, "UA": 0.16, "pInt": 0.3}))
    mean = history.get_mean(START + 24 * HOUR)
    assert close(mean["C"], 12)
    assert close(mean["UA"], (21 * 0.16 + 3 * 0.2) / 24)
    assert close(mean["pInt"], (21 * 0.3 + 3 * 0.2) / 24)


def test_an_hour_holds_the_mean_of_its_samples():
    history = ModelHistory()
    fill_hours(history, START, 19, lambda _h, i: {"C": 10 + (i % 2) * 2, "UA": 0.2, "pInt": 0.3})
    assert close(history.get_mean(START + 18 * HOUR)["C"], 11)


def test_fewer_than_18_hours_gives_none():
    history = ModelHistory()
    fill_hours(history, START, 18, lambda _h, _i: {"C": 12, "UA": 0.16, "pInt": 0.3})
    assert history.get_mean(START + 17 * HOUR) is None
    history.add_sample(START + 18 * HOUR, {"C": 12, "UA": 0.16, "pInt": 0.3})
    assert history.get_mean(START + 18 * HOUR)


def test_an_hour_with_fewer_than_6_samples_does_not_count():
    history = ModelHistory()
    fill_hours(history, START, 30, lambda _h, _i: {"C": 12, "UA": 0.16, "pInt": 0.3}, 5)
    assert history.get_hour_count() == 0
    assert history.get_mean(START + 30 * HOUR) is None


def test_hours_older_than_a_day_drop_out():
    history = ModelHistory()
    fill_hours(history, START, 24, lambda _h, _i: {"C": 20, "UA": 0.5, "pInt": 1})
    fill_hours(history, START + 24 * HOUR, 26, lambda _h, _i: {"C": 12, "UA": 0.16, "pInt": 0.3})
    assert history.get_hour_count() <= 25
    mean = history.get_mean(START + 49 * HOUR)
    assert close(mean["C"], 12) and close(mean["UA"], 0.16) and close(mean["pInt"], 0.3)


def test_after_a_gap_the_old_hours_no_longer_give_a_mean():
    history = ModelHistory()
    fill_hours(history, START, 25, lambda _h, _i: {"C": 12, "UA": 0.16, "pInt": 0.3})
    assert history.get_mean(START + 60 * HOUR) is None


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
    assert copy.get_mean(START + 24 * HOUR) == history.get_mean(START + 24 * HOUR)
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


def _momentary(service) -> dict:
    model = service.get_learner().get_model()
    return {key: model[key] for key in ("C", "UA", "pInt")}


async def test_the_pre_heat_model_is_momentary_until_the_day_fills_then_the_day_mean(clock):
    store: dict = {}
    service = make_building_model(building_device(store))
    await _learn(service, clock, 0, 12 * 12)
    assert service.get_pre_heat_model() == _momentary(service)
    await _learn(service, clock, 12 * 12 + 1, 24 * 12)
    hours = store["preheat_model_history"]["hours"]
    assert len(hours) == 24
    model = service.get_pre_heat_model()
    for key in ("C", "UA", "pInt"):
        assert close(model[key], sum(h[key] for h in hours) / len(hours))
    conditions = service.get_pre_heat_conditions()
    assert close(conditions["UA"], model["UA"]) and close(conditions["pInt"], model["pInt"])
    restarted = make_building_model(building_device(store))
    await restarted.initialize()
    assert restarted.get_pre_heat_model() == model
    await restarted.destroy()


@pytest.mark.parametrize("act", ["reset", "soft_reset"])
async def test_a_model_reset_and_a_profile_change_clear_the_history(clock, act):
    store: dict = {}
    service = make_building_model(building_device(store))
    await _learn(service, clock, 0, 24 * 12)
    assert len(store["preheat_model_history"]["hours"]) == 24
    await (service.reset() if act == "reset" else service.soft_reset("heavy"))
    assert store["preheat_model_history"] == {"hours": [], "current": None}
    assert service.get_pre_heat_model() == _momentary(service)
