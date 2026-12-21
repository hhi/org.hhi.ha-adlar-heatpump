"""Port van test/unit/energy-price-auto-thresholds.test.js, energy-price-blocks.test.js en
energy-price-negative.test.js (Modbus-optimalisatie; de Tuya-varianten vervallen)."""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from custom_components.adlar_heatpump.lib.modbus.adaptive.energy_price_optimizer import EnergyPriceOptimizer
from custom_components.adlar_heatpump.lib.modbus.services.external_data_actions import ExternalDataActions
from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.shared.utils.time_format import format_hour_minute, resolve_homey_timezone

from .adaptive_helpers import TestDevice

HOUR = 3600000


def utc(*args: int) -> int:
    return int(datetime(*args, tzinfo=UTC).timestamp() * 1000)


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def as_offsets(prices: list[float]) -> dict[str, float]:
    return {str(i): p for i, p in enumerate(prices)}


@pytest.fixture
def with_now(monkeypatch):
    real = node_compat.now_ms

    @contextmanager
    def at(now: int):
        monkeypatch.setattr(node_compat, "now_ms", lambda: now)
        try:
            yield
        finally:
            monkeypatch.setattr(node_compat, "now_ms", real)

    return at


def create_optimizer(lines: list[str] | None = None, **config) -> EnergyPriceOptimizer:
    sink = lines if lines is not None else []
    return EnergyPriceOptimizer({"thresholds": {"veryLow": 0.04, "low": 0.06, "normal": 0.1, "high": 0.12},
                                 "lookAheadHours": 4, "maxPreHeatOffset": 1.5,
                                 "logger": lambda msg, *_a: sink.append(str(msg)), **config})


# ── Automatische prijsdrempels (v3.11.0; NL day-ahead van 15 oktober 2026) ──

RECEIVED_AT = utc(2026, 10, 14, 22, 0, 2)
DAY_START = utc(2026, 10, 14, 22, 0, 0)
PRICES = [0.1928, 0.18755, 0.17548, 0.17175, 0.1689, 0.17763, 0.21203, 0.2437,
          0.25893, 0.2199, 0.19585, 0.15, 0.1062, 0.08715, 0.09093, 0.1214,
          0.173, 0.22908, 0.25123, 0.24218, 0.2142, 0.2107, 0.20493, 0.19445]


def at_local_hour(h: int) -> int:
    return DAY_START + h * HOUR + 30 * 60000


def auto_optimizer(with_now, lines: list[str] | None = None, mode: str = "auto") -> EnergyPriceOptimizer:
    opt = create_optimizer(lines, maxReduceOffset=-1)
    if mode:
        opt.set_threshold_mode(mode)
    with with_now(RECEIVED_AT):
        opt.set_external_prices(as_offsets(PRICES))
    return opt


def test_fixed_mode_keeps_the_2024_thresholds(with_now):
    opt = auto_optimizer(with_now, mode="")
    assert opt.get_threshold_mode() == "fixed"
    assert opt.get_current_price(at_local_hour(13))["category"] == "normal"
    assert sum(1 for h in range(24) if opt.get_current_price(at_local_hour(h))["category"] == "very_high") == 21


def test_auto_mode_makes_the_cheapest_hours_very_low_and_the_peak_very_high(with_now):
    opt = auto_optimizer(with_now)
    active = opt.get_active_thresholds(at_local_hour(13))
    assert active["source"] == "auto"
    assert active["sampleSize"] == 23
    assert abs(active["thresholds"]["veryLow"] - 0.10924) < 1e-9
    assert opt.get_current_price(at_local_hour(13))["category"] == "very_low"
    assert opt.get_current_price(at_local_hour(14))["category"] == "very_low"
    assert opt.get_current_price(at_local_hour(8))["category"] == "very_high"


def test_auto_mode_spreads_the_day_over_all_five_categories(with_now):
    opt = auto_optimizer(with_now)
    categories = {opt.get_current_price(at_local_hour(h))["category"] for h in range(24)}
    assert categories == {"very_low", "low", "normal", "high", "very_high"}


def test_auto_mode_falls_back_to_the_fixed_thresholds_with_fewer_than_12_prices(with_now):
    lines: list[str] = []
    opt = create_optimizer(lines, maxReduceOffset=-1)
    opt.set_threshold_mode("auto")
    with with_now(RECEIVED_AT):
        opt.set_external_prices(as_offsets(PRICES[:6]))
    active = opt.get_active_thresholds(at_local_hour(2))
    assert active["source"] == "fallback"
    assert active["sampleSize"] == 6
    assert active["thresholds"]["high"] == 0.12
    assert any("fixed thresholds used" in line for line in lines)


def test_auto_mode_treats_a_flat_day_as_normal(with_now):
    opt = create_optimizer(maxReduceOffset=-1)
    opt.set_threshold_mode("auto")
    with with_now(RECEIVED_AT):
        opt.set_external_prices(as_offsets([0.1 + (h % 3) * 0.005 for h in range(24)]))
    assert opt.get_active_thresholds(at_local_hour(12))["source"] == "flat"
    for h in range(24):
        assert opt.get_current_price(at_local_hour(h))["category"] == "normal"


def test_ended_hours_are_kept_for_the_window_and_survive_a_restart(with_now):
    opt = auto_optimizer(with_now)
    noon = DAY_START + 12 * HOUR + 2000
    with with_now(noon):
        opt.set_external_prices(as_offsets(PRICES[12:]))
    assert len(opt.get_price_data()) == 12
    assert opt.get_active_thresholds(at_local_hour(12))["sampleSize"] == 24
    state = json.loads(json.dumps(opt.get_state()))
    assert len(state["recentPrices"]) == 12
    restored = create_optimizer(maxReduceOffset=-1)
    restored.set_threshold_mode("auto")
    with with_now(noon):
        restored.restore_state(state)
    assert restored.get_active_thresholds(at_local_hour(12))["sampleSize"] == 24
    assert restored.get_current_price(at_local_hour(13))["category"] == "very_low"


def test_a_stored_state_without_the_buffer_still_restores(with_now):
    opt = auto_optimizer(with_now, mode="")
    old_state = json.loads(json.dumps(opt.get_state()))
    assert old_state.pop("recentPrices") == []
    restored = create_optimizer(maxReduceOffset=-1)
    with with_now(RECEIVED_AT):
        restored.restore_state(old_state)
    assert len(restored.get_state()["recentPrices"]) == 0
    assert len(restored.get_price_data()) == 24


def test_the_category_of_the_average_uses_the_raw_price(with_now):
    opt = create_optimizer(maxReduceOffset=-1)
    opt.set_financial_components({"storageFee": 0.0182, "energyTax": 0.11085, "vatPercentage": 21})
    opt.set_price_mode("all_in")
    with with_now(RECEIVED_AT):
        opt.set_external_prices(as_offsets(PRICES))
    avg = opt.get_average_price(at_local_hour(12), 4)
    assert avg["category"] == "high"
    assert avg["price"] > 0.25


def test_switching_back_to_fixed_restores_the_fixed_categories(with_now):
    opt = auto_optimizer(with_now)
    assert opt.get_current_price(at_local_hour(13))["category"] == "very_low"
    opt.set_threshold_mode("fixed")
    assert opt.get_active_thresholds(at_local_hour(13))["source"] == "fixed"
    assert opt.get_current_price(at_local_hour(13))["category"] == "normal"


# ── Goedkoopste en duurste blokken ──

def block_optimizer() -> EnergyPriceOptimizer:
    opt = create_optimizer(maxReduceOffset=1.0)
    opt.set_price_mode("market")
    return opt


def offset_of(opt: EnergyPriceOptimizer, moment: datetime) -> int:
    first = opt.get_price_data()[0]["timestamp"]
    return round((moment.timestamp() * 1000 - first) / HOUR)


def span_ms(block: dict) -> float:
    return (block["endTime"] - block["startTime"]).total_seconds() * 1000


def test_cheapest_block_never_bridges_a_gap():
    opt = block_optimizer()
    opt.set_external_prices({"0": 0.10, "1": 0.01, "8": 0.01, "16": 0.01, "17": 0.01, "18": 0.20, "19": 0.20,
                             "20": 0.20})
    block = opt.find_cheapest_block(4)
    assert offset_of(opt, block["startTime"]) == 16
    assert span_ms(block) == 4 * HOUR
    assert abs(block["avgPrice"] - (0.01 + 0.01 + 0.20 + 0.20) / 4) < 1e-9


def test_most_expensive_block_never_bridges_a_gap():
    opt = block_optimizer()
    opt.set_external_prices({"0": 0.50, "1": 0.05, "2": 0.05, "5": 0.50, "9": 0.30, "10": 0.30})
    block = opt.find_most_expensive_block(2)
    assert offset_of(opt, block["startTime"]) == 9
    assert span_ms(block) == 2 * HOUR
    assert abs(block["avgPrice"] - 0.30) < 1e-9


def test_duplicate_hour_plus_a_gap_is_not_a_contiguous_block():
    opt = block_optimizer()
    opt.set_external_prices({"0": 0.01, "1": 0.01, "01": 0.01, "3": 0.01})
    assert opt.find_cheapest_block(4) is None
    assert opt.find_most_expensive_block(4) is None


def test_only_gaps_returns_none():
    opt = block_optimizer()
    opt.set_external_prices({"0": 0.10, "2": 0.05, "4": 0.20, "6": 0.01})
    assert opt.find_cheapest_block(2) is None
    assert opt.find_most_expensive_block(2) is None
    assert opt.find_cheapest_block(1)


def test_contiguous_data_still_finds_the_cheapest_block():
    opt = block_optimizer()
    opt.set_external_prices([0.20, 0.15, 0.05, 0.04, 0.06, 0.03, 0.25])
    block = opt.find_cheapest_block(4)
    assert offset_of(opt, block["startTime"]) == 2
    assert span_ms(block) == 4 * HOUR


def test_format_hour_minute_uses_the_given_timezone():
    def at(text: str) -> datetime:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))

    assert format_hour_minute(at("2026-10-24T18:00:00Z"), "Europe/Amsterdam") == "20:00"
    assert format_hour_minute(at("2026-10-25T18:00:00Z"), "Europe/Amsterdam") == "19:00"
    assert format_hour_minute(at("2026-10-24T18:00:00Z"), "UTC") == "18:00"
    assert format_hour_minute(at("2026-10-24T18:30:00Z"), "Europe/Amsterdam") == "20:30"
    assert format_hour_minute(at("2026-10-24T22:00:00Z"), "Europe/Amsterdam") == "00:00"


def test_resolve_homey_timezone_prefers_the_clock():
    """De hoofdrepo valt terug op de tijdzone van het proces; Home Assistant geeft altijd een tijdzone, de port valt
    daarom terug op UTC."""
    assert resolve_homey_timezone(SimpleNamespace(clock=SimpleNamespace(get_timezone=lambda: "Europe/Amsterdam"))) \
        == "Europe/Amsterdam"
    assert resolve_homey_timezone(SimpleNamespace(clock=SimpleNamespace(get_timezone=lambda: ""))) == "UTC"


async def test_energy_prices_data_uses_the_timezone_and_blocks_skip_gaps():
    optimizer = block_optimizer()
    device = TestDevice(capabilities=["energy_prices_data"], with_defaults=False, timezone="Asia/Tokyo")
    device.coordinator = SimpleNamespace(get_adaptive_control=lambda: SimpleNamespace(
        get_energy_price_optimizer=lambda: optimizer))

    async def no_callback(_prices):
        return None

    actions = ExternalDataActions(device, lambda *a: None, on_external_power_data=no_callback,
                                  on_external_prices_data=no_callback)
    prices = [0.30, 0.30, 0.30, 0.01, None, None, None, None, None, None, 0.01, 0.01, 0.20, 0.20, 0.25]
    await actions.receive_external_energy_prices(json.dumps(prices))
    data = json.loads(device.get_capability_value("energy_prices_data"))
    price_data = optimizer.get_price_data()

    def tokyo(ts: float) -> str:
        return f"{(datetime.fromtimestamp(ts / 1000, UTC).hour + 9) % 24:02d}:00"

    assert [s["hour"] for s in data["schedule"]] == [tokyo(p["timestamp"]) for p in price_data]
    first = price_data[0]["timestamp"]
    assert data["summary"]["cheapestBlock"]["start"] == tokyo(first + 10 * HOUR)
    assert data["summary"]["cheapestBlock"]["end"] == tokyo(first + 14 * HOUR)
    assert data["summary"]["cheapestBlock"]["avgPrice"] == 0.105
    assert data["summary"]["expensiveBlock"]["start"] == tokyo(first)
    assert data["summary"]["expensiveBlock"]["end"] == tokyo(first + 2 * HOUR)


# ── Negatieve prijzen en herstel na een herstart (v3.4.1; NL day-ahead van 25 oktober 2026) ──

NEG_RECEIVED_AT = utc(2026, 10, 25, 0, 0, 2)
PRICES_UTC = [-0.0018, -0.00293, -0.00165, -0.00095, -0.0016, -0.0012, 0.00013, -0.00025,
              -0.0016, -0.0028, -0.0031, -0.00385, -0.0045, -0.00158, 0.00155, 0.0178,
              0.088, 0.13405, 0.1082, 0.0886, 0.07513, 0.05348, 0.03318]


def neg_optimizer(lines: list[str] | None = None) -> EnergyPriceOptimizer:
    return create_optimizer(lines, maxReductionOffset=1)


def test_negative_prices_are_kept_and_the_cheapest_block_is_09_to_13(with_now):
    opt = neg_optimizer()
    with with_now(NEG_RECEIVED_AT):
        opt.set_external_prices(as_offsets(PRICES_UTC))
        block = opt.find_cheapest_block(4)
    data = opt.get_price_data()
    assert len(data) == 23
    assert sum(1 for p in data if p["price"] < 0) == 13
    assert iso(block["startTime"]) == "2026-10-25T09:00:00.000Z"
    assert iso(block["endTime"]) == "2026-10-25T13:00:00.000Z"
    assert block["avgPrice"] < 0


def test_restored_prices_keep_their_clock_times_and_past_hours_are_dropped(with_now):
    lines: list[str] = []
    opt = neg_optimizer(lines)
    restart = utc(2026, 10, 25, 9, 30)
    with with_now(restart):
        opt.set_external_prices(as_offsets(PRICES_UTC), NEG_RECEIVED_AT)
        data = opt.get_price_data()
        assert iso(datetime.fromtimestamp(data[0]["timestamp"] / 1000, UTC)) == "2026-10-25T09:00:00.000Z"
        assert len(data) == 14
        assert opt.get_current_price(restart)["price"] == -0.0028
        assert iso(opt.find_cheapest_block(4)["startTime"]) == "2026-10-25T09:00:00.000Z"
        assert iso(opt.find_most_expensive_block(2)["startTime"]) == "2026-10-25T17:00:00.000Z"
    assert any("9 past hours dropped" in line for line in lines)


def test_prices_outside_minus_1_to_5_are_skipped_with_a_warning(with_now):
    lines: list[str] = []
    opt = neg_optimizer(lines)
    with with_now(NEG_RECEIVED_AT):
        opt.set_external_prices({"0": -2, "1": 10, "2": 0.1, "3": -0.5})
    assert [p["price"] for p in opt.get_price_data()] == [0.1, -0.5]
    assert any(line.startswith("⚠️") and "2 of 4 prices" in line for line in lines)


def test_deviation_from_the_average_uses_effective_prices_and_stays_finite(with_now):
    opt = neg_optimizer()
    with with_now(NEG_RECEIVED_AT):
        opt.set_external_prices(as_offsets(PRICES_UTC))
    at = utc(2026, 10, 25, 12, 30)
    with with_now(at):
        deviation = opt.get_deviation_from_average(at, 6)
    assert deviation["current"] < deviation["average"]
    assert deviation["deviationPercent"] < 0 and deviation["deviationPercent"] == deviation["deviationPercent"]
    flat = neg_optimizer()
    with with_now(NEG_RECEIVED_AT):
        flat.set_external_prices(as_offsets([0.002, -0.002, 0.002, -0.002, 0.002, -0.002]))
        d0 = flat.get_deviation_from_average(NEG_RECEIVED_AT, 6)
        assert abs(d0["average"]) < 1e-12
        assert abs(d0["deviationPercent"] - 40) < 1e-6
        assert flat.get_deviation_from_average(NEG_RECEIVED_AT + 10 * HOUR, 6) is None
