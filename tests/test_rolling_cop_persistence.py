"""Port van test/unit/rolling-cop-persistence.test.js: export/import via JSON (zoals de store) houdt de
koppeling met het device, zodat de flowkaart voor de COP-trend na een herstart nog afgaat."""
from __future__ import annotations

import asyncio
import json
import time

from custom_components.adlar_heatpump.lib.shared.services.rolling_cop_calculator import RollingCOPCalculator


class Device:
    def __init__(self, triggered: list) -> None:
        self.triggered = triggered

    async def trigger_flow_card(self, card_id, tokens, state=None):
        self.triggered.append({"cardId": card_id, "tokens": tokens})

    def get_capability_value(self, capability):
        return 3.5


def point(minutes_ago: int, cop: float) -> dict:
    return {"timestamp": int(time.time() * 1000) - minutes_ago * 60 * 1000, "cop": cop, "method": "test",
            "confidence": "high"}


async def fire_trend_change(calculator: RollingCOPCalculator) -> None:
    calculator._last_trend = "stable"
    calculator._check_and_trigger_trend_change({"trend": "improving", "trendStrength": 0.4})
    await asyncio.sleep(0)


def test_export_data_stores_only_the_data_points():
    calculator = RollingCOPCalculator({"device": Device([])})
    calculator.add_data_point(point(30, 3.2))
    exported = calculator.export_data()
    assert list(exported) == ["dataPoints"]
    assert len(exported["dataPoints"]) == 1


async def test_trend_flow_card_fires_after_export_import_through_json():
    before = RollingCOPCalculator({"device": Device([])})
    before.add_data_point(point(60, 3.0))
    before.add_data_point(point(30, 3.4))
    stored = json.loads(json.dumps(before.export_data()))

    triggered: list = []
    after = RollingCOPCalculator({"device": Device(triggered)})
    after.import_data(stored)

    assert len(after.export_data()["dataPoints"]) == 2
    await fire_trend_change(after)
    assert len(triggered) == 1
    assert triggered[0]["cardId"] == "cop_trend_detected"
    assert triggered[0]["tokens"]["current_daily_cop"] == 3.5


async def test_a_config_stored_by_an_older_version_is_ignored_on_import():
    triggered: list = []
    calculator = RollingCOPCalculator({"timeWindow": 24 * 60, "device": Device(triggered)})
    calculator.import_data({"dataPoints": [point(30, 3.1)], "config": {"device": {}, "timeWindow": 5}})

    assert calculator.config["timeWindow"] == 24 * 60
    assert callable(calculator._device.get_capability_value)
    assert len(calculator.export_data()["dataPoints"]) == 1
    await fire_trend_change(calculator)
    assert len(triggered) == 1


async def test_only_the_24_hour_window_changes_the_trend_trigger():
    events = []
    calc = RollingCOPCalculator({"device": Device(events), "minDataPoints": 6})
    for minutes in (400, 300, 240, 40, 30, 20, 10, 5, 1):
        calc.add_data_point(point(minutes, 2.8 if minutes >= 240 else 3.8))

    assert calc.get_daily_cop()["trend"] == "improving"
    assert calc.get_hourly_cop()["trend"] == "stable"
    await asyncio.sleep(0)
    assert events == []
    assert calc.get_daily_cop()["trend"] == "improving"
    assert events == []
