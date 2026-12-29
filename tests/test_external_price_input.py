"""Prijzen per kwartier en all-in prijzen (instellingen price_input_interval en price_input_type)."""
from __future__ import annotations

import json
import math
from types import SimpleNamespace

import pytest

from custom_components.adlar_heatpump.lib.modbus.adaptive.energy_price_optimizer import EnergyPriceOptimizer
from custom_components.adlar_heatpump.lib.modbus.services.external_data_actions import ExternalDataActions
from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.shared.adaptive.external_price_count_notice import (
    PRICE_COUNT_NOTICE_STORE_KEY,
    count_sent_prices,
    is_unexpected_price_count,
)
from custom_components.adlar_heatpump.lib.shared.adaptive.external_price_input import (
    resolve_price_input,
    to_hourly_market_prices,
)
from custom_components.adlar_heatpump.lib.tuya.services.flow_card_manager_service import TuyaExternalDataActions

SURCHARGES = {"storageFee": 0.0182, "energyTax": 0.11085, "vatPercentage": 21}
RANGE = {"MIN": -1, "MAX": 5}


def all_in(market: float) -> float:
    return market * 1.21 + 0.0182 + 0.11085


def offsets(prices) -> dict:
    return {str(i): price for i, price in enumerate(prices)}


def convert(prices, interval: str, price_type: str, surcharges=None) -> dict:
    return to_hourly_market_prices(prices, interval=interval, price_type=price_type,
                                   surcharges=surcharges or SURCHARGES, price_range=RANGE)


@pytest.mark.parametrize("value", [None, "", "other", 15])
def test_missing_or_unknown_settings_give_the_defaults(value):
    assert resolve_price_input(lambda _key: value) == {"interval": "hour", "type": "market"}


def test_the_chosen_settings():
    settings = {"price_input_interval": "quarter", "price_input_type": "all_in"}
    assert resolve_price_input(settings.get) == {"interval": "quarter", "type": "all_in"}


def test_defaults_pass_the_prices_unchanged():
    prices = {"0": 0.1, "1": -0.02, "x": 0.3, "2": "a"}
    assert convert(prices, "hour", "market") is prices


def test_quarters_are_averaged_per_hour():
    quarters = [0.1, 0.2, 0.3, 0.4, -0.05, -0.05, 0.05, 0.05, 0.3]
    assert convert(offsets(quarters), "quarter", "market") == {"0": 0.25, "1": 0, "2": 0.3}
    day = convert(offsets(i // 4 / 100 for i in range(96)), "quarter", "market")
    assert day == offsets(i / 100 for i in range(24))


def test_quarters_are_added_up_like_in_typescript():
    """Gelijk aan de TypeScript, ook als het gemiddelde precies tussen twee afrondingen valt."""
    assert convert(offsets([0.14641, 0.33251, 0.11722, 0.46685]), "quarter", "market") == {"0": 0.265748}


def test_unusable_quarters_do_not_count():
    prices = {"0": 0.1, "1": 90, "2": math.nan, "3": 0.3, "4": "a", "-1": 0.5, "x": 0.5}
    assert convert(prices, "quarter", "market") == {"0": 0.2}


def test_the_price_limit_applies_to_the_bare_price_per_quarter_as_per_hour():
    limit = all_in(RANGE["MAX"])
    for price in (5.2, all_in(0.3), limit, all_in(RANGE["MIN"]), -0.95):
        assert convert(offsets([price] * 4), "quarter", "all_in") == convert({"0": price}, "hour", "all_in"), price
    assert convert(offsets([limit + 0.01, all_in(0.1), all_in(0.3), 90]), "quarter", "all_in") == {"0": 0.2}
    assert convert(offsets([5.2, 0.1, 0.3, 0.2]), "quarter", "market") == {"0": 0.2}


def test_all_in_prices_lose_the_surcharges_once():
    market = [0.08, 0.04, 0, -0.05]
    assert convert(offsets(map(all_in, market)), "hour", "all_in") == offsets(market)
    none = {"storageFee": 0, "energyTax": 0, "vatPercentage": 0}
    assert convert({"0": 0.2258}, "hour", "all_in", none) == {"0": 0.2258}
    assert convert({"0": "a"}, "hour", "all_in") == {"0": "a"}


def test_all_in_prices_per_quarter():
    quarters = map(all_in, [0.06, 0.08, 0.1, 0.12, 0.2, 0.2, 0.2, 0.2])
    assert convert(offsets(quarters), "quarter", "all_in") == {"0": 0.09, "1": 0.2}


def create(actions_class, settings: dict):
    """De actie van een driver met de echte prijsoptimalisatie."""
    optimizer = EnergyPriceOptimizer({
        "thresholds": {"veryLow": 0.04, "low": 0.06, "normal": 0.1, "high": 0.12},
        "lookAheadHours": 4, "maxPreHeatOffset": 1.5, "logger": lambda *_: None})
    optimizer.set_financial_components(SURCHARGES)
    optimizer.set_price_mode("all_in")
    stored: list[dict] = []

    async def on_prices(prices):
        stored.append(prices)

    async def on_power(_value):
        return None

    store: dict = {}
    notices: list[str] = []

    async def set_store_value(key, value):
        store[key] = value

    async def create_notification(options):
        notices.append(options["excerpt"])

    homey = SimpleNamespace(notifications=SimpleNamespace(create_notification=create_notification))
    setattr(homey, "__", lambda key, tokens: f"{key} {tokens['count']}")
    device = SimpleNamespace(
        get_setting=settings.get, has_capability=lambda _id: False, error=lambda *_: None,
        get_name=lambda: "Heat pump", get_store_value=store.get, set_store_value=set_store_value, homey=homey,
        store=store, notices=notices,
        coordinator=SimpleNamespace(get_adaptive_control=lambda: SimpleNamespace(
            get_energy_price_optimizer=lambda: optimizer)))
    actions = actions_class(device, lambda *_: None, on_external_power_data=on_power,
                            on_external_prices_data=on_prices)
    return optimizer, stored, lambda prices: actions.receive_external_energy_prices(json.dumps(prices)), device


# Aurora III gebruikt de acties van Modbus
@pytest.mark.parametrize("actions_class", [ExternalDataActions, TuyaExternalDataActions])
async def test_the_action_converts_before_storing(actions_class):
    optimizer, stored, send, _ = create(actions_class, {})
    await send([0.08, 0.2])
    assert stored == [{"0": 0.08, "1": 0.2}]
    assert optimizer.get_effective_price() == pytest.approx(all_in(0.08))

    optimizer, stored, send, _ = create(actions_class,
                                        {"price_input_interval": "quarter", "price_input_type": "all_in"})
    await send([all_in(0.03)] * 4 + [all_in(0.2)] * 4)
    assert stored == [{"0": 0.03, "1": 0.2}]
    assert optimizer.get_effective_price() == pytest.approx(all_in(0.03), abs=1e-6)
    assert optimizer.get_current_price(node_compat.now_ms())["category"] == "very_low"


async def test_only_unusable_quarters_give_an_error_and_keep_the_known_prices():
    optimizer, stored, send, _ = create(ExternalDataActions, {"price_input_interval": "quarter"})
    await send([0.08] * 8)
    with pytest.raises(ValueError):
        await send([90] * 4)
    assert len(stored) == 1
    assert optimizer.get_current_price(node_compat.now_ms())["price"] == 0.08


def test_the_number_of_prices_counts_empty_places_and_the_highest_offset():
    assert count_sent_prices("[0.1, null, 0.2, null]") == 4
    assert count_sent_prices('{"0":0.1,"23":0.2,"x":1,"-1":1}') == 24
    assert count_sent_prices('{"x":1}') == 0


@pytest.mark.parametrize("hour", range(24))
def test_a_right_choice_is_never_reported(hour):
    for hours in (24 - hour, 48 - hour, 49 - hour):
        assert not is_unexpected_price_count(hours, "hour")
        assert not is_unexpected_price_count(hours * 4, "quarter")
        assert is_unexpected_price_count(hours, "quarter") is (hours % 4 != 0)
        if hours > 24:
            assert is_unexpected_price_count(hours * 4, "hour")
    # Een lijst die om kwart over, half of kwart voor begint in plaats van op het hele uur
    for late in (1, 2, 3):
        assert is_unexpected_price_count((48 - hour) * 4 - late, "quarter")


@pytest.mark.parametrize("actions_class", [ExternalDataActions, TuyaExternalDataActions])
async def test_an_unexpected_number_of_prices_is_used_and_reported_once(actions_class):
    settings: dict = {}
    _, stored, send, device = create(actions_class, settings)
    await send([0.1] * 35)
    assert device.notices == []
    await send([0.1] * 140)
    await send([0.1] * 136)
    assert device.notices == ["Heat pump: flow_notices.price_count_per_hour 140"]
    assert len(stored) == 3

    settings["price_input_interval"] = "quarter"
    for count in (136, 35, 32, 31):
        await send([0.1] * count)
    assert device.notices[1:] == ["Heat pump: flow_notices.price_count_per_quarter 35"]

    # Elke dag een verkeerde lijst blijft bij één melding; na twee dagen zonder volgt er weer een
    for days, expected in ((1, 2), (2, 3)):
        device.store[PRICE_COUNT_NOTICE_STORE_KEY]["at"] = node_compat.now_ms() - days * 24 * 60 * 60 * 1000
        await send([0.1] * 35)
        assert len(device.notices) == expected


async def test_a_failed_notice_does_not_stop_the_prices_and_is_tried_again():
    _, stored, send, device = create(ExternalDataActions, {})

    async def fail(_options):
        raise RuntimeError("no notifications")

    device.homey.notifications.create_notification = fail
    await send([0.1] * 96)
    assert len(stored) == 1
    assert device.store == {}
