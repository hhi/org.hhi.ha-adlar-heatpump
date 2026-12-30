"""Port van lib/shared/adaptive/price-day-advantage.ts: hoeveel goedkoper één kWh vandaag in het goedkoopste blok is dan
gemiddeld.

Alleen prijzen tellen: hoeveel stroom de warmtepomp gaat gebruiken, is vooraf niet bekend.
"""
from __future__ import annotations

from datetime import UTC, datetime

from ..js_compat import js_is_finite_number
from ..utils.time_format import next_local_midnight, start_of_local_day

_MS_PER_HOUR = 3600 * 1000
MIN_KNOWN_SHARE = 0.75
"""Deel van de uren van vandaag dat bekend moet zijn; met minder zegt het gemiddelde te weinig over de dag."""


def calculate_day_advantage(prices: list[dict], block_hours: int, now_ms: float, time_zone: str) -> float | None:
    """Gemiddelde prijs van vandaag min die van het goedkoopste aaneengesloten blok (€/kWh); None met te weinig prijzen.

    Voorbije uren tellen mee, zodat het bedrag de hele dag gelijk blijft.
    """
    if not js_is_finite_number(block_hours) or block_hours != int(block_hours) or block_hours < 1:
        return None
    now = datetime.fromtimestamp(now_ms / 1000, tz=UTC)
    day_start = round(start_of_local_day(now, time_zone).timestamp() * 1000)
    day_end = round(next_local_midnight(now, time_zone).timestamp() * 1000)

    by_hour = {p["timestamp"]: p["price"] for p in prices
               if day_start <= p["timestamp"] < day_end and js_is_finite_number(p["price"])}
    if len(by_hour) < (day_end - day_start) / _MS_PER_HOUR * MIN_KNOWN_SHARE:
        return None

    cheapest = None
    for start in by_hour:
        block = [by_hour.get(start + i * _MS_PER_HOUR) for i in range(int(block_hours))]
        if None in block:
            continue  # het blok loopt voorbij middernacht of over een gat
        total = 0
        for price in block:
            total += price
        cheapest = total / block_hours if cheapest is None else min(cheapest, total / block_hours)
    if cheapest is None:
        return None

    total = 0
    for price in by_hour.values():
        total += price
    return max(0, total / len(by_hour) - cheapest)
