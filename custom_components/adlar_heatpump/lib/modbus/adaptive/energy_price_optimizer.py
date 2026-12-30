"""Port van lib/modbus/adaptive/energy-price-optimizer.ts: adviseert voorverwarmen of minderen naar de
stroomprijs van het huidige uur.

Categorieën (ruwe marktprijs, excl. btw): zeer laag (< P10) voorverwarmen maximaal, laag (P10–P30) gematigd, normaal
(P30–P70) aanhouden, hoog (P70–P90) gematigd minderen, zeer hoog (> P90) maximaal minderen. In de automatische
drempelstand zijn de drempels de percentielen van de ruwe prijzen van 12 uur terug tot 12 uur vooruit; met minder dan
12 prijzen gelden de vaste drempels, en bij een spreiding onder € 0,03/kWh telt elk uur als normaal.

Homey draait in UTC: uurgrenzen (``setMinutes(0, 0, 0)``, ``getHours()``) zijn hier daarom UTC-uren.
"""
from __future__ import annotations

import functools
import math
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from ...shared import node_compat
from ...shared.adaptive.price_day_advantage import calculate_day_advantage
from ...shared.js_compat import js_is_finite_number, js_object_entries, js_parse_int, js_str, js_to_fixed_str
from ...shared.utils.time_format import start_of_local_day

_HOUR = 3600000

VERY_LOW, LOW, NORMAL, HIGH, VERY_HIGH = "very_low", "low", "normal", "high", "very_high"


def _hour_start(ms: float) -> int:
    return int(ms) - int(ms) % _HOUR


def _utc_hour(ms: float) -> int:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).hour


def _price_text(value: Any) -> str:
    """Een (ongeldige) prijs zoals een template string hem toont; JSON-null wordt 'null'."""
    if value is None:
        return "null"
    return value if isinstance(value, str) else js_str(value)


def _total(values) -> float:
    total = 0
    for v in values:
        total += v
    return total


class EnergyPriceOptimizer:
    EXTERNAL_PRICE_RANGE = {"MIN": -1, "MAX": 5}
    AUTO_THRESHOLDS = {"WINDOW_HOURS": 12, "MIN_SAMPLES": 12, "MIN_SPREAD": 0.03}
    RECENT_HOURS = 25
    """Zoveel voorbije uren blijven bewaard: een hele dag, ook als de klok teruggaat."""

    def __init__(self, config: dict[str, Any]) -> None:
        self._config = dict(config)
        self._logger: Callable[..., None] = config.get("logger") or (lambda *args: None)
        self._price_data: list[dict] = []
        self._last_fetch = 0
        self._threshold_mode = "fixed"
        self._recent_prices: list[dict] = []
        self._last_threshold_source: str | None = None
        self._accumulated_daily_cost = 0
        self._last_energy_total = 0
        self._accumulated_hourly_cost = 0
        self._hour_start_energy = 0
        self._current_hour = _utc_hour(node_compat.now_ms())
        self._financial = {"storageFee": 0, "energyTax": 0, "vatPercentage": 0}
        self._price_mode = "all_in"
        self._thermal_capacity = 0

    @staticmethod
    def _fmt_thresholds(t: dict) -> dict[str, str]:
        return {key: f"€{js_to_fixed_str(t[key], 4)}/kWh" for key in ("veryLow", "low", "normal", "high")}

    def set_thresholds(self, thresholds: dict) -> None:
        self._config["thresholds"] = thresholds
        self._logger("EnergyPriceOptimizer: Thresholds updated", self._fmt_thresholds(thresholds))

    def set_threshold_mode(self, mode: str) -> None:
        """Vaste drempels (uit de instellingen) of automatische (percentielen)."""
        self._threshold_mode = "auto" if mode == "auto" else "fixed"
        self._last_threshold_source = None
        self._logger(f"EnergyPriceOptimizer: Threshold mode set to {self._threshold_mode}")

    def get_threshold_mode(self) -> str:
        return self._threshold_mode

    @staticmethod
    def _percentile(ordered: list[float], q: float) -> float:
        pos = (len(ordered) - 1) * q
        lo, hi = math.floor(pos), math.ceil(pos)
        return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)

    def _get_window_prices(self, timestamp: float) -> list[float]:
        """Ruwe prijzen van WINDOW_HOURS vóór tot WINDOW_HOURS na het uur van ``timestamp``, één per uur."""
        start = _hour_start(timestamp)
        span = self.AUTO_THRESHOLDS["WINDOW_HOURS"] * _HOUR
        by_hour: dict[float, float] = {}
        for p in [*self._recent_prices, *self._price_data]:
            if start - span <= p["timestamp"] <= start + span:
                by_hour[p["timestamp"]] = p["price"]
        return list(by_hour.values())

    def get_active_thresholds(self, timestamp: float | None = None) -> dict:
        """Drempels die op ``timestamp`` gelden: fixed, auto, flat (te weinig spreiding) of fallback (te weinig prijzen)."""
        if timestamp is None:
            timestamp = node_compat.now_ms()
        fixed = self._config["thresholds"]
        if self._threshold_mode != "auto":
            return {"thresholds": fixed, "source": "fixed", "sampleSize": 0}

        prices = sorted(self._get_window_prices(timestamp))
        if len(prices) < self.AUTO_THRESHOLDS["MIN_SAMPLES"]:
            result = {"thresholds": fixed, "source": "fallback", "sampleSize": len(prices)}
        else:
            p10 = self._percentile(prices, 0.1)
            p90 = self._percentile(prices, 0.9)
            if p90 - p10 < self.AUTO_THRESHOLDS["MIN_SPREAD"]:
                result = {"thresholds": {"veryLow": -math.inf, "low": -math.inf, "normal": math.inf,
                                         "high": math.inf}, "source": "flat", "sampleSize": len(prices)}
            else:
                result = {"thresholds": {"veryLow": p10, "low": self._percentile(prices, 0.3),
                                         "normal": self._percentile(prices, 0.7), "high": p90},
                          "source": "auto", "sampleSize": len(prices)}

        if result["source"] != self._last_threshold_source:
            self._last_threshold_source = result["source"]
            if result["source"] == "fallback":
                self._logger(f"⚠️ EnergyPriceOptimizer: only {len(prices)} prices within ±12 hours, "
                             "fixed thresholds used")
            elif result["source"] == "flat":
                self._logger("EnergyPriceOptimizer: price spread below €0.03/kWh, all hours count as normal")
            else:
                self._logger(f"EnergyPriceOptimizer: automatic thresholds from {len(prices)} prices",
                             self._fmt_thresholds(result["thresholds"]))
        return result

    def _categorize_price(self, price: float, timestamp: float | None = None) -> str:
        t = self.get_active_thresholds(timestamp)["thresholds"]
        if price < t["veryLow"]:
            return VERY_LOW
        if price < t["low"]:
            return LOW
        if price < t["normal"]:
            return NORMAL
        if price < t["high"]:
            return HIGH
        return VERY_HIGH

    def calculate_action(self, current_indoor_temp: float, target_temp: float) -> dict | None:
        if not self._price_data:
            self._logger("EnergyPriceOptimizer: No price data available")
            return None
        now = node_compat.now_ms()
        current = self.get_current_price(now)
        future = self.get_average_price(now, self._config["lookAheadHours"])
        if not current:
            self._logger("EnergyPriceOptimizer: No current price found")
            return None

        category = current["category"]
        price = current["price"]
        price_str = js_to_fixed_str(price, 4)
        future_price = None if future is None else future["price"]

        def action(kind: str, magnitude: float, priority: str, reason: str) -> dict:
            result = {"action": kind, "magnitude": magnitude, "priority": priority, "reason": reason,
                      "currentPrice": price}
            if future_price is not None:
                result["futurePrice"] = future_price
            return result

        # Voorverwarmen schaalt met de thermische massa: min(2,0; C/20) als C > 15
        thermal_boost = (min(2.0, self._thermal_capacity / 20) if self._thermal_capacity > 15
                         else self._config["maxPreHeatOffset"])
        reduce_offset = self._config["maxReduceOffset"]

        if category == VERY_LOW:
            if current_indoor_temp < target_temp + thermal_boost:
                reason = (f"Very low price (€{price_str}/kWh) - thermal storage boost "
                          f"(C={js_to_fixed_str(self._thermal_capacity, 0)} kWh/°C)" if self._thermal_capacity > 15
                          else f"Very low price (€{price_str}/kWh) - pre-heating maximally")
                return action("preheat", thermal_boost, "high", reason)
        elif category == LOW:
            low_boost = thermal_boost / 2
            if current_indoor_temp < target_temp + low_boost:
                return action("preheat", low_boost, "medium", f"Low price (€{price_str}/kWh) - pre-heating moderately")
        elif category == HIGH:
            if current_indoor_temp > target_temp + reduce_offset / 2:
                return action("reduce", reduce_offset / 2, "medium",
                              f"High price (€{price_str}/kWh) - reducing moderately")
        elif category == VERY_HIGH:
            if current_indoor_temp > target_temp + reduce_offset:
                return action("reduce", reduce_offset, "high",
                              f"Very high price (€{price_str}/kWh) - reducing maximally")
        else:
            return action("maintain", 0, "low", f"Normal price (€{price_str}/kWh) - maintaining")
        return action("maintain", 0, "low", "No optimization action needed")

    def get_current_price(self, timestamp: float) -> dict | None:
        """Prijs van het uur van ``timestamp``; de categorie wordt steeds opnieuw met de huidige drempels bepaald."""
        start = _hour_start(timestamp)
        found = next((p for p in self._price_data if _hour_start(p["timestamp"]) == start), None)
        if not found:
            return None
        return {**found, "category": self._categorize_price(found["price"], timestamp)}

    def get_average_price(self, timestamp: float, hours_ahead: float) -> dict | None:
        """Gemiddelde effectieve prijs over de komende uren; categorie naar de gemiddelde ruwe prijs."""
        end = timestamp + hours_ahead * _HOUR
        future = [p for p in self._price_data if timestamp <= p["timestamp"] <= end]
        if not future:
            return None
        avg = _total(self._calculate_effective_price(p["price"]) for p in future) / len(future)
        avg_raw = _total(p["price"] for p in future) / len(future)
        return {"timestamp": timestamp + (hours_ahead / 2) * _HOUR, "price": avg,
                "category": self._categorize_price(avg_raw, timestamp)}

    def _is_contiguous_window(self, start_index: int, hours: int) -> bool:
        for j in range(start_index + 1, start_index + hours):
            if self._price_data[j]["timestamp"] - self._price_data[j - 1]["timestamp"] != _HOUR:
                return False
        return True

    def _find_block(self, hours: int, cheapest: bool) -> dict | None:
        if hours <= 0 or hours > 12:
            self._logger("EnergyPriceOptimizer: Invalid block hours", {"hours": hours})
            return None
        if len(self._price_data) < hours:
            self._logger("EnergyPriceOptimizer: Insufficient price data for block analysis",
                         {"required": hours, "available": len(self._price_data)})
            return None
        best_avg = math.inf if cheapest else -math.inf
        best_index = -1
        for i in range(len(self._price_data) - hours + 1):
            if not self._is_contiguous_window(i, hours):
                continue
            avg = _total(self._calculate_effective_price(p["price"]) for p in self._price_data[i:i + hours]) / hours
            if (avg < best_avg) if cheapest else (avg > best_avg):
                best_avg, best_index = avg, i
        if best_index < 0:
            self._logger("EnergyPriceOptimizer: No contiguous price block found",
                         {"required": hours, "available": len(self._price_data)})
            return None
        return {
            "startTime": datetime.fromtimestamp(self._price_data[best_index]["timestamp"] / 1000, tz=UTC),
            "endTime": datetime.fromtimestamp((self._price_data[best_index + hours - 1]["timestamp"] + _HOUR) / 1000,
                                              tz=UTC),
            "avgPrice": best_avg, "totalHours": hours,
        }

    def find_cheapest_block(self, hours: int) -> dict | None:
        """Goedkoopste blok van N aaneengesloten uren (1–12), effectieve prijzen."""
        return self._find_block(hours, True)

    def get_day_advantage(self, block_hours: int, timestamp: float, time_zone: str) -> float | None:
        """Hoeveel goedkoper één kWh vandaag in het goedkoopste blok is dan gemiddeld (€/kWh); None met te weinig prijzen.

        Anders dan ``find_cheapest_block`` over de uren van vandaag, ook de voorbije, en niet over die van morgen.
        """
        prices = [{"timestamp": p["timestamp"], "price": self._calculate_effective_price(p["price"])}
                  for p in [*self._recent_prices, *self._price_data]]
        return calculate_day_advantage(prices, block_hours, timestamp, time_zone)

    def find_most_expensive_block(self, hours: int) -> dict | None:
        """Duurste blok van N aaneengesloten uren (1–12), effectieve prijzen."""
        return self._find_block(hours, False)

    def get_price_statistics(self, hours_ahead: float | None = None) -> dict | None:
        data = self._price_data
        if hours_ahead is not None:
            now = node_compat.now_ms()
            data = [p for p in self._price_data if now <= p["timestamp"] <= now + hours_ahead * _HOUR]
        if not data:
            self._logger("EnergyPriceOptimizer: No price data available for statistics")
            return None
        prices = [self._calculate_effective_price(p["price"]) for p in data]
        avg = _total(prices) / len(prices)
        ordered = sorted(prices)
        mid = len(ordered) // 2
        median = (ordered[mid - 1] + ordered[mid]) / 2 if len(ordered) % 2 == 0 else ordered[mid]
        variance = _total((p - avg) ** 2 for p in prices) / len(prices)
        return {"min": min(prices), "max": max(prices), "avg": avg, "median": median,
                "stdDev": math.sqrt(variance), "sampleSize": len(prices)}

    def calculate_price_trend(self, hours_ahead: float) -> dict | None:
        """Trend met lineaire regressie over de komende uren; zekerheid is R²."""
        now = node_compat.now_ms()
        future = [p for p in self._price_data if now <= p["timestamp"] <= now + hours_ahead * _HOUR]
        if len(future) < 3:
            self._logger("EnergyPriceOptimizer: Insufficient data for trend analysis",
                         {"required": 3, "available": len(future)})
            return None
        n = len(future)
        x = list(range(n))
        y = [self._calculate_effective_price(p["price"]) for p in future]
        sum_x, sum_y = _total(x), _total(y)
        sum_xy = _total(v * y[i] for i, v in enumerate(x))
        sum_x2 = _total(v * v for v in x)
        slope = (n * sum_xy - sum_x * sum_y) / (n * sum_x2 - sum_x * sum_x)
        mean_y = sum_y / n
        ss_total = _total((v - mean_y) ** 2 for v in y)
        intercept = (sum_y - slope * sum_x) / n
        ss_residual = _total((v - (slope * x[i] + intercept)) ** 2 for i, v in enumerate(y))
        r_squared = 1 - (ss_residual / ss_total) if ss_total != 0 else (math.nan if ss_residual == 0 else -math.inf)
        trend = "rising" if slope > 0.0001 else ("falling" if slope < -0.0001 else "stable")
        confidence = max(0, min(1, r_squared)) if r_squared == r_squared else math.nan
        return {"trend": trend, "slope": slope, "confidence": confidence}

    def _window_prices(self, window_hours: float) -> tuple[dict | None, list[float]]:
        now = node_compat.now_ms()
        current = self.get_current_price(now)
        if not current:
            return None, []
        start, end = now - window_hours * _HOUR, now + window_hours * _HOUR
        return current, [p["price"] for p in self._price_data if start <= p["timestamp"] <= end]

    def is_local_minimum(self, window_hours: float) -> bool:
        current, prices = self._window_prices(window_hours)
        return bool(current and prices and current["price"] <= min(prices))

    def is_local_maximum(self, window_hours: float) -> bool:
        current, prices = self._window_prices(window_hours)
        return bool(current and prices and current["price"] >= max(prices))

    def calculate_current_cost(self, current_power_watts: float) -> float:
        effective = self.get_effective_price()
        if effective == 0:
            return 0
        return (current_power_watts / 1000) * effective

    def _calculate_effective_price(self, raw_price: float) -> float:
        """Effectieve prijs naar de prijsstand: markt + btw, + opslag (market_plus), + energiebelasting (all_in)."""
        f = self._financial
        market_inc_vat = raw_price * (1 + f["vatPercentage"] / 100)
        if self._price_mode == "market":
            return market_inc_vat
        if self._price_mode == "market_plus":
            return market_inc_vat + f["storageFee"]
        return market_inc_vat + f["storageFee"] + f["energyTax"]

    def get_effective_price(self, timestamp: float | None = None) -> float:
        current = self.get_current_price(node_compat.now_ms() if timestamp is None else timestamp)
        if not current:
            return 0
        return self._calculate_effective_price(current["price"])

    def set_price_mode(self, mode: str) -> None:
        self._price_mode = mode
        self._logger(f"EnergyPriceOptimizer: Price mode set to {mode}")

    def get_price_mode(self) -> str:
        return self._price_mode

    def set_max_pre_heat_offset(self, offset: float) -> None:
        """Hoogste voorverwarming (instelling price_max_preheat_offset), zolang de geleerde massa ≤ 15 kWh/°C."""
        self._config["maxPreHeatOffset"] = offset
        self._logger(f"EnergyPriceOptimizer: maxPreHeatOffset updated to {js_str(offset)}°C")

    def set_thermal_capacity(self, c: float) -> None:
        """Thermische massa uit het gebouwmodel (0 = standaard voorverwarming)."""
        self._thermal_capacity = max(0, c)
        if c > 0:
            self._logger("EnergyPriceOptimizer: Thermal capacity set",
                         {"C": js_to_fixed_str(c, 1), "maxPreHeatBoost": js_to_fixed_str(min(2.0, c / 20), 2)})

    def get_thermal_capacity(self) -> float:
        return self._thermal_capacity

    def accumulate_cost(self, delta_kwh: float) -> float:
        if delta_kwh <= 0:
            return 0
        effective = self.get_effective_price()
        if effective == 0:
            self._logger("EnergyPriceOptimizer: No price data available for cost accumulation")
            return 0
        increment = delta_kwh * effective
        self._accumulated_daily_cost += increment
        self._logger(f"EnergyPriceOptimizer: Cost accumulated: +€{js_to_fixed_str(increment, 4)} "
                     f"({js_to_fixed_str(delta_kwh, 4)} kWh × €{js_to_fixed_str(effective, 4)}/kWh), "
                     f"daily total: €{js_to_fixed_str(self._accumulated_daily_cost, 2)}")
        return increment

    def get_accumulated_daily_cost(self) -> float:
        return self._accumulated_daily_cost

    def accumulate_hourly_cost(self, current_energy_total: float) -> float:
        """Kosten van het lopende uur uit de energieteller; bij een nieuw uur begint de teller opnieuw."""
        hour = _utc_hour(node_compat.now_ms())
        if hour != self._current_hour:
            self._logger(f"EnergyPriceOptimizer: Hour boundary crossed ({self._current_hour} → {hour}), "
                         "resetting hourly cost")
            self._accumulated_hourly_cost = 0
            self._hour_start_energy = current_energy_total
            self._current_hour = hour
        if self._hour_start_energy == 0:
            self._hour_start_energy = current_energy_total
        delta = current_energy_total - self._hour_start_energy
        effective = self.get_effective_price()
        if effective > 0 and delta > 0:
            self._accumulated_hourly_cost = delta * effective
        self._logger("EnergyPriceOptimizer DEBUG: Hourly Cost Check"
                     f" - Total={js_to_fixed_str(current_energy_total, 3)}"
                     f", Start={js_to_fixed_str(self._hour_start_energy, 3)}"
                     f", Delta={js_to_fixed_str(delta, 5)}"
                     f", Price={js_to_fixed_str(effective, 3)}"
                     f", Cost={js_to_fixed_str(self._accumulated_hourly_cost, 4)}")
        return self._accumulated_hourly_cost

    def get_accumulated_hourly_cost(self) -> float:
        return self._accumulated_hourly_cost

    def reset_daily_cost(self) -> None:
        previous = self._accumulated_daily_cost
        self._accumulated_daily_cost = 0
        self._last_energy_total = 0
        self._logger(f"EnergyPriceOptimizer: Daily cost reset (previous: €{js_to_fixed_str(previous, 2)})")

    def set_financial_components(self, components: dict) -> None:
        self._financial = {**self._financial, **components}
        f = self._financial
        self._logger("EnergyPriceOptimizer: Financial components updated: "
                     f"storage=€{js_to_fixed_str(f['storageFee'], 4)}/kWh, "
                     f"tax=€{js_to_fixed_str(f['energyTax'], 4)}/kWh, VAT={js_str(f['vatPercentage'])}%")

    def get_financial_components(self) -> dict:
        return dict(self._financial)

    def calculate_daily_cost(self, daily_consumption_kwh: float, time_zone: str | None = None) -> float:
        """Opgebouwde dagkosten, of (zonder opbouw) een schatting met de gemiddelde prijs van vandaag."""
        if self._accumulated_daily_cost > 0:
            return self._accumulated_daily_cost
        now = datetime.fromtimestamp(node_compat.now_ms() / 1000, tz=UTC)
        today = start_of_local_day(now, time_zone or "UTC").timestamp() * 1000
        prices = [p for p in self._price_data if p["timestamp"] >= today]
        if not prices:
            return 0
        return daily_consumption_kwh * (_total(p["price"] for p in prices) / len(prices))

    def get_price_data(self) -> list[dict]:
        return self._price_data

    def set_external_prices(self, prices: Any, received_at: float | None = None) -> None:
        """Uurprijzen uit een actie, als {"0": 0.11, "1": 0.10, ...} met uren vanaf het uur van ontvangst.

        Negatieve prijzen zijn geldig; alleen waarden buiten EXTERNAL_PRICE_RANGE vallen weg, net als uren die al
        voorbij zijn (zodat teruggezette prijzen na een herstart hun kloktijd houden).
        """
        now = node_compat.now_ms()
        anchor = _hour_start(now if received_at is None else received_at)
        current_hour_start = _hour_start(now)
        low, high = self.EXTERNAL_PRICE_RANGE["MIN"], self.EXTERNAL_PRICE_RANGE["MAX"]
        skipped = expired = 0
        if not isinstance(prices, (dict, list)):
            raise ValueError("Invalid prices object: must be an object with hour offsets as keys")
        entries = (js_object_entries(prices) if isinstance(prices, dict)
                   else [(str(i), v) for i, v in enumerate(prices)])
        if not entries:
            raise ValueError("Invalid prices object: must contain at least one price entry")

        new_data: list[dict] = []
        for offset_str, price in entries:
            offset = js_parse_int(offset_str)
            if offset != offset or offset < 0:
                self._logger(f"EnergyPriceOptimizer: Skipping invalid hour offset: {offset_str}")
                continue
            if not js_is_finite_number(price) or price < low or price > high:
                self._logger(f"EnergyPriceOptimizer: Skipping invalid price for hour {offset}: "
                             f"{_price_text(price)} "
                             f"(valid: {low} to {high} €/kWh)")
                skipped += 1
                continue
            timestamp = anchor + offset * _HOUR
            if timestamp < current_hour_start:
                expired += 1
                continue
            new_data.append({"timestamp": timestamp, "price": price, "category": self._categorize_price(price)})

        if not new_data:
            raise ValueError("No valid price entries found in input")
        new_data.sort(key=lambda p: p["timestamp"])
        self._keep_recent_prices(current_hour_start)
        self._price_data = new_data
        self._last_fetch = now

        def by_offset(a: str, b: str) -> int:
            d = js_parse_int(a) - js_parse_int(b)
            return 0 if d != d else (-1 if d < 0 else (1 if d > 0 else 0))

        keys = sorted([k for k, _ in entries], key=functools.cmp_to_key(by_offset))
        dropped = f", {expired} past hours dropped" if expired > 0 else ""
        self._logger(f"EnergyPriceOptimizer: Set {len(new_data)} external prices (hours {', '.join(keys)}){dropped}")
        if skipped > 0 and skipped >= len(entries) / 4:
            self._logger(f"⚠️ EnergyPriceOptimizer: {skipped} of {len(entries)} prices were outside {low} to {high} "
                         "€/kWh and were skipped")

    def _keep_recent_prices(self, current_hour_start: int) -> None:
        """Voorbije uren bewaren, voor de automatische drempels en het voordeel van vandaag."""
        oldest = current_hour_start - self.RECENT_HOURS * _HOUR
        by_hour: dict[float, dict] = {}
        for p in [*self._recent_prices, *self._price_data]:
            if oldest <= p["timestamp"] < current_hour_start:
                by_hour[p["timestamp"]] = p
        self._recent_prices = sorted(by_hour.values(), key=lambda p: p["timestamp"])

    def get_deviation_from_average(self, timestamp: float, min_samples: int = 6) -> dict | None:
        """Afwijking van de huidige effectieve prijs van het gemiddelde, relatief aan max(|gemiddelde|, 0,005)."""
        if not self.get_current_price(timestamp):
            return None
        stats = self.get_price_statistics()
        if not stats or stats["sampleSize"] < min_samples:
            return None
        current = self.get_effective_price(timestamp)
        average = stats["avg"]
        return {"current": current, "average": average,
                "deviationPercent": ((current - average) / max(abs(average), 0.005)) * 100,
                "sampleSize": stats["sampleSize"]}

    def get_state(self) -> dict:
        return {
            "priceData": self._price_data, "lastFetch": self._last_fetch, "recentPrices": self._recent_prices,
            "accumulatedDailyCost": self._accumulated_daily_cost, "lastEnergyTotal": self._last_energy_total,
            "financialComponents": self._financial, "priceMode": self._price_mode,
            "accumulatedHourlyCost": self._accumulated_hourly_cost, "hourStartEnergy": self._hour_start_energy,
            "currentHour": self._current_hour,
        }

    def restore_state(self, state: dict) -> None:
        self._price_data = state.get("priceData") or []
        self._last_fetch = state.get("lastFetch") or 0
        recent = state.get("recentPrices")
        self._recent_prices = ([p for p in recent if isinstance(p, dict) and js_is_finite_number(p.get("timestamp"))
                                and js_is_finite_number(p.get("price"))] if isinstance(recent, list) else [])
        self._accumulated_daily_cost = state.get("accumulatedDailyCost") or 0
        self._last_energy_total = state.get("lastEnergyTotal") or 0
        if state.get("financialComponents"):
            self._financial = state["financialComponents"]
        if state.get("priceMode"):
            self._price_mode = state["priceMode"]
        self._accumulated_hourly_cost = state.get("accumulatedHourlyCost") or 0
        self._hour_start_energy = state.get("hourStartEnergy") or 0
        hour = _utc_hour(node_compat.now_ms())
        if state.get("currentHour") == hour and state.get("currentHour") is not None:
            self._current_hour = state["currentHour"]
        else:
            self._current_hour = hour
            self._accumulated_hourly_cost = 0
            self._hour_start_energy = 0
            self._logger("EnergyPriceOptimizer: Hour changed during restart, resetting hourly cost")

    def destroy(self) -> None:
        size = len(self._price_data)
        self._price_data = []
        self._recent_prices = []
        self._last_fetch = 0
        self._logger(f"EnergyPriceOptimizer: Destroyed - released {size} price data points")
