"""Port van lib/shared/adaptive/external-price-count-notice.ts: melden dat het aantal prijzen niet bij de instelling
``price_input_interval`` past.

De prijzen worden gewoon gebruikt: het aantal is een sterke aanwijzing, geen bewijs (om 16:00 zijn 32 prijzen de uren
tot het eind van morgen of de kwartieren tot het eind van vandaag).
"""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from .. import node_compat
from ..js_compat import js_is_finite_number, js_parse_int

# Store: de gemelde instelling en het tijdstip van de laatste onverwachte lijst
PRICE_COUNT_NOTICE_STORE_KEY = "external_price_count_notice"

_MESSAGES = {"hour": "flow_notices.price_count_per_hour", "quarter": "flow_notices.price_count_per_quarter"}

# Day-ahead-prijzen lopen hoogstens tot het eind van morgen: 49 uur op de dag dat de klok teruggaat
_MAX_HOURLY_PRICES = 50
_QUARTERS_PER_HOUR = 4

# Twee dagen zonder onverwachte lijst: wie elke dag een verkeerde lijst stuurt, krijgt één melding
_REPEAT_AFTER_MS = 48 * 60 * 60 * 1000


def count_sent_prices(prices_json: str) -> int:
    """Het aantal uren of kwartieren in de aangeleverde lijst, lege plaatsen meegeteld."""
    prices = json.loads(prices_json)
    if isinstance(prices, list):
        return len(prices)
    offsets = [offset for offset in map(js_parse_int, prices) if offset >= 0]
    return int(max(offsets)) + 1 if offsets else 0


def is_unexpected_price_count(count: int, interval: str) -> bool:
    """Per uur: meer prijzen dan day-ahead-prijzen kunnen zijn. Per kwartier: geen heel aantal uren, dus het zijn
    uurprijzen of de lijst begint niet bij het begin van het uur."""
    return count % _QUARTERS_PER_HOUR != 0 if interval == "quarter" else count > _MAX_HOURLY_PRICES


async def report_unexpected_price_count(target: Any, prices_json: str, interval: str,
                                        logger: Callable[..., None]) -> None:
    """Eén melding bij een onverwacht aantal prijzen. Geeft nooit een fout: de prijzen zijn al verwerkt."""
    try:
        count = count_sent_prices(prices_json)
        if not is_unexpected_price_count(count, interval):
            return
        logger(f"Energy prices: {count} prices do not match the setting 'per {interval}'")

        now = node_compat.now_ms()
        last = target.get_store_value(PRICE_COUNT_NOTICE_STORE_KEY) or {}
        at = last.get("at")
        if last.get("interval") != interval or not js_is_finite_number(at) or now - at >= _REPEAT_AFTER_MS:
            text = target.homey.__(_MESSAGES[interval], {"count": count})
            await target.homey.notifications.create_notification({"excerpt": f"{target.get_name()}: {text}"})
        await target.set_store_value(PRICE_COUNT_NOTICE_STORE_KEY, {"interval": interval, "at": now})
    except Exception as err:  # noqa: BLE001
        logger("Energy prices: failed to report the number of prices", {"error": str(err)})
