"""Port van lib/shared/adaptive/external-price-input.ts: aangeleverde prijzen omzetten naar kale uurprijzen.

De prijsoptimalisatie werkt met één kale marktprijs per uur (€/kWh zonder btw, inkoopvergoeding en energiebelasting).
Twee instellingen zeggen wat de gebruiker aanlevert:

- ``price_input_interval``: ``hour`` (standaard) of ``quarter`` (kwartieren worden per uur gemiddeld);
- ``price_input_type``: ``market`` (standaard) of ``all_in`` (de toeslagen gaan er eerst af, zodat
  ``calculate_effective_price`` ze niet dubbel telt).

Met de standaardwaarden gaan de prijzen ongewijzigd door.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from ..js_compat import js_is_finite_number, js_parse_int, js_round

QUARTERS_PER_HOUR = 4


def resolve_price_input(get_setting: Callable[[str], Any]) -> dict[str, str]:
    """Een ontbrekende of onbekende waarde (apparaat van vóór deze instellingen) geeft de standaard."""
    return {
        "interval": "quarter" if get_setting("price_input_interval") == "quarter" else "hour",
        "type": "all_in" if get_setting("price_input_type") == "all_in" else "market",
    }


def _round6(value: float) -> float:
    """Op 6 decimalen: een prijs die precies op een drempel ligt, mag er niet net onder uitkomen."""
    return js_round(value * 1e6) / 1e6


def _average_per_hour(prices: Mapping[str, Any], to_market_price: Callable[[float], float],
                      price_range: Mapping[str, float]) -> dict[str, float]:
    """Het gemiddelde van de kale prijzen per uur; de eerste prijs hoort bij het eerste kwartier van het huidige uur."""
    hours: dict[int, tuple[float, int]] = {}
    for key, price in prices.items():
        quarter = js_parse_int(key)
        # `>= 0` is ook onwaar bij NaN: geen getal als sleutel
        if not quarter >= 0 or not js_is_finite_number(price):
            continue
        market_price = to_market_price(price)
        # Afgerond zoals de prijsoptimalisatie hem ziet, zodat de grens gelijk is aan die voor een prijs per uur
        if price_range["MIN"] <= _round6(market_price) <= price_range["MAX"]:
            hour = int(quarter // QUARTERS_PER_HOUR)
            # Optellen zoals in TypeScript; sum() rondt onderweg anders af
            total, count = hours.get(hour, (0, 0))
            hours[hour] = (total + market_price, count + 1)
    return {str(hour): _round6(total / count) for hour, (total, count) in hours.items()}


def to_hourly_market_prices(prices: dict[str, Any], *, interval: str, price_type: str,
                            surcharges: Mapping[str, float], price_range: Mapping[str, float]) -> dict[str, Any]:
    """Kale marktprijzen per uur, met de uren vanaf nu als sleutel (0 = begin van het huidige uur)."""
    storage_fee, energy_tax = surcharges["storageFee"], surcharges["energyTax"]
    vat = 1 + surcharges["vatPercentage"] / 100
    all_in = price_type == "all_in"

    def to_market_price(price: float) -> float:
        return (price - storage_fee - energy_tax) / vat if all_in else price

    if interval == "quarter":
        return _average_per_hour(prices, to_market_price, price_range)
    if not all_in:
        return prices
    # Wat geen getal is, blijft staan: de prijsoptimalisatie slaat het over en meldt het
    return {hour: _round6(to_market_price(price)) if js_is_finite_number(price) else price
            for hour, price in prices.items()}
