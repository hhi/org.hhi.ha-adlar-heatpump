"""Port van lib/shared/services/weather-forecast-service.ts: haalt de temperatuurverwachting op bij Open-Meteo en
geeft advies over het moment van verwarmen op basis van de verwachte COP.

De COP komt uit geleerde data (de COP-optimalisatie) of een lineair model, met een correctie voor wind (betere
convectie over de verdamper) en voor ontdooien (geleerd, of een statisch vochtmodel).
"""
from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from ...modbus.constants_data import DEVICE_CONSTANTS
from .. import node_compat
from ..js_compat import js_is_finite_number, js_is_number, js_round, js_str, js_to_fixed_str
from ..utils.time_format import format_date_time_minutes, resolve_homey_timezone


def _parse_time(text: str) -> float:
    """``new Date(text).getTime()`` in Homey (UTC): een tijd zonder zone telt als UTC."""
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.timestamp() * 1000


def _at(values: Any, index: int) -> Any:
    """``array?.[index]``: None als de reeks ontbreekt of te kort is."""
    if not isinstance(values, list) or index >= len(values):
        return None
    return values[index]


class WeatherForecastService:
    API_BASE = "https://api.open-meteo.com/v1/forecast"
    CACHE_DURATION_MS = 1 * 60 * 60 * 1000
    MAX_CACHE_AGE_MS = 6 * 60 * 60 * 1000
    FORECAST_HOURS = 48
    DEFAULT_LAT = 52.37
    DEFAULT_LON = 4.90
    COP_REFERENCE_TEMP = 7
    COP_REFERENCE_VALUE = 4.0
    COP_TEMP_COEFFICIENT = 0.08
    SAVINGS_THRESHOLD_PCT = 5
    GOOD_ENOUGH_RATIO = 0.90

    def __init__(self, options: dict[str, Any]) -> None:
        self._device = options["device"]
        self._logger: Callable[..., None] = options.get("logger") or (lambda *args: None)
        self._cop_lookup: Callable[[float], float | None] | None = options.get("copLookup")
        self._defrost_learner = options.get("defrostLearner")
        self._forecast: dict | None = None
        self._update_interval: Any = None
        self._logger(f"WeatherForecastService: Initialized (COP source: "
                     f"{'learned' if self._cop_lookup else 'linear model'}, defrost: "
                     f"{'learned' if self._defrost_learner else 'static model'})")

    def set_cop_lookup(self, lookup: Callable[[float], float | None] | None) -> None:
        self._cop_lookup = lookup
        self._logger(f"WeatherForecastService: COP source changed to {'learned' if lookup else 'linear model'}")

    def set_defrost_learner(self, learner: Any) -> None:
        self._defrost_learner = learner
        self._logger(f"WeatherForecastService: Defrost source changed to {'learned' if learner else 'static model'}")

    def start_updates(self, interval_ms: float = 1 * 60 * 60 * 1000) -> None:
        if self._update_interval:
            self.stop_updates()
        self._logger(f"WeatherForecastService: Starting updates every {js_str(interval_ms / 1000 / 60)} minutes")
        homey = self._device.homey
        homey.spawn(self._update_logged("Initial fetch failed"))
        self._update_interval = homey.set_interval(
            lambda: homey.spawn(self._update_logged("Periodic fetch failed")), interval_ms)

    async def _update_logged(self, label: str) -> None:
        try:
            await self.update_forecast()
        except Exception as err:  # noqa: BLE001 - zoals .catch((err) => log)
            self._logger(f"WeatherForecastService: {label}: {err}")

    def stop_updates(self) -> None:
        if self._update_interval:
            self._device.homey.clear_interval(self._update_interval)
            self._update_interval = None
            self._logger("WeatherForecastService: Stopped updates")

    async def update_forecast(self, settings: Mapping[str, Any] | None = None) -> dict | None:
        """Verwachting ophalen; bij een fout de laatste (hoogstens 6 uur oud) of None.

        ``settings`` zijn de nieuwe instellingen tijdens on_settings; Homey bewaart ze pas daarna."""
        if settings is None:
            settings = self._device.get_settings()
        lat = settings.get("forecast_location_lat")
        lon = settings.get("forecast_location_lon")
        lat = self.DEFAULT_LAT if lat is None else lat
        lon = self.DEFAULT_LON if lon is None else lon
        hourly_params = "temperature_2m,relative_humidity_2m,wind_speed_10m,shortwave_radiation"
        url = (f"{self.API_BASE}?latitude={js_str(lat)}&longitude={js_str(lon)}&hourly={hourly_params}"
               f"&forecast_hours={self.FORECAST_HOURS}&timezone=auto")
        self._logger("WeatherForecastService: Fetching from Open-Meteo API")
        try:
            data = await self._http_get(url)
            now = node_compat.now_ms()
            h = data["hourly"]
            hourly = []
            for index, time in enumerate(h["time"]):
                temperature = _at(h.get("temperature_2m"), index)
                hourly.append({
                    "hour": index, "timestamp": _parse_time(time),
                    "temperature": temperature if js_is_finite_number(temperature) else None,
                    "humidity": _at(h.get("relative_humidity_2m"), index),
                    "windSpeed": _at(h.get("wind_speed_10m"), index),
                    "solarRadiation": _at(h.get("shortwave_radiation"), index),
                })
            self._forecast = {"receivedAt": now, "validUntil": now + self.CACHE_DURATION_MS,
                              "latitude": data.get("latitude"), "longitude": data.get("longitude"), "hourly": hourly}
            self._logger(f"WeatherForecastService: Received {len(hourly)} hours of forecast data")

            if self._device.has_capability("adlar_openmeteo_last_fetch"):
                current = hourly[0] if hourly else {}
                stamp = format_date_time_minutes(datetime.fromtimestamp(now / 1000, tz=UTC),
                                                 resolve_homey_timezone(self._device.homey))

                def part(label: str, key: str, digits: int, unit: str) -> str:
                    value = current.get(key)
                    return f"{label}:{js_to_fixed_str(value, digits)}{unit}" if value is not None else f"{label}:?"

                text = " | ".join([stamp, part("T", "temperature", 1, "°C"), part("W", "windSpeed", 0, "km/h"),
                                   part("S", "solarRadiation", 0, "W/m²"), part("H", "humidity", 0, "%")])
                await _maybe_await(self._device.set_capability_value("adlar_openmeteo_last_fetch", text))
            return self._forecast
        except Exception as err:  # noqa: BLE001 - zoals de catch in de hoofdrepo
            self._logger(f"WeatherForecastService: Fetch error: {err}")
            if self._forecast and node_compat.now_ms() - self._forecast["receivedAt"] < self.MAX_CACHE_AGE_MS:
                self._logger("WeatherForecastService: Using cached forecast (fallback)")
                return self._forecast
            return None

    async def _http_get(self, url: str) -> Any:
        """GET met een tijdslimiet van 10 s, via de HTTP-sessie van Home Assistant."""
        fetch = getattr(self._device.homey, "fetch_json", None)
        if fetch is None:
            raise RuntimeError("fetch is not available")
        return await fetch(url, 10000)

    def is_location_user_set(self) -> bool:
        """Of de gebruiker de locatie heeft ingesteld (de instelling begint op Amsterdam)."""
        settings = self._device.get_settings()
        lat, lon = settings.get("forecast_location_lat"), settings.get("forecast_location_lon")
        if not js_is_number(lat) or not js_is_number(lon):
            return False
        return abs(lat - self.DEFAULT_LAT) > 0.005 or abs(lon - self.DEFAULT_LON) > 0.005

    def get_temp_at(self, hours_ahead: int) -> float | None:
        if not self._forecast or hours_ahead < 0 or hours_ahead >= len(self._forecast["hourly"]):
            return None
        return self._forecast["hourly"][hours_ahead]["temperature"]

    def estimate_cop(self, outdoor_temp: float, humidity: float | None = None, wind_speed: float | None = None) -> float:
        """COP bij een buitentemperatuur: basis (geleerd of lineair), + windeffect, × ontdooicorrectie."""
        if self._cop_lookup:
            learned = self._cop_lookup(outdoor_temp)
            base = (max(1.5, min(7.0, learned)) if learned is not None and learned > 0
                    else self._linear_cop_model(outdoor_temp))
        else:
            base = self._linear_cop_model(outdoor_temp)
        effective = self._effective_evaporator_temp(outdoor_temp, wind_speed)
        if effective != outdoor_temp:
            base += (effective - outdoor_temp) * self.COP_TEMP_COEFFICIENT
        factor = (self._defrost_learner.get_defrost_penalty(outdoor_temp, humidity) if self._defrost_learner
                  else self._static_defrost_fallback(outdoor_temp, humidity))
        return max(1.5, min(7.0, base * factor))

    def _linear_cop_model(self, outdoor_temp: float) -> float:
        cop = self.COP_REFERENCE_VALUE + (outdoor_temp - self.COP_REFERENCE_TEMP) * self.COP_TEMP_COEFFICIENT
        return max(1.5, min(7.0, cop))

    @staticmethod
    def _effective_evaporator_temp(temperature: float, wind_speed: float | None) -> float:
        """Wind verbetert de warmteoverdracht over de verdamper (hoogstens +2 °C; geen gevoelstemperatuur)."""
        if wind_speed is None or wind_speed <= 0:
            return temperature
        c = DEVICE_CONSTANTS["FORECAST_WIND_EVAPORATOR"]
        if temperature > c["TEMP_UPPER_LIMIT"]:
            return temperature
        below = max(0, c["TEMP_UPPER_LIMIT"] - temperature)
        factor = min(below / c["TEMP_UPPER_LIMIT"], 1.0)
        boost = c["CONVECTION_FACTOR"] * math.sqrt(wind_speed) * factor
        return temperature + min(c["MAX_TEMP_BOOST"], boost)

    @staticmethod
    def _static_defrost_fallback(temperature: float, humidity: float | None) -> float:
        c = DEVICE_CONSTANTS["FORECAST_DEFROST"]
        if temperature < c["TEMP_LOW"] or temperature > c["TEMP_HIGH"]:
            return 1.0
        if humidity is None:
            temp_factor = max(0, 1.0 - abs(temperature) / c["TEMP_HIGH"])
            return 1.0 - (c["FALLBACK_MAX_PENALTY"] * 0.5 * temp_factor)
        if humidity <= c["HUMIDITY_THRESHOLD"]:
            return 1.0
        temp_factor = max(0, 1.0 - abs(temperature) / c["TEMP_HIGH"])
        humidity_factor = (humidity - c["HUMIDITY_THRESHOLD"]) / (100.0 - c["HUMIDITY_THRESHOLD"])
        return 1.0 - (c["FALLBACK_MAX_PENALTY"] * temp_factor * humidity_factor)

    def calculate_advice(self, current_outdoor_temp: float, max_delay_hours: int = 12) -> dict | None:
        """Advies over het moment van verwarmen uit de verwachting: stijgend (wachten), dalend (nu) of stabiel.

        Bij stijgend het eerste uur dat 90 % van het grootste voordeel haalt, begrensd door τ/3 van het gebouw.
        """
        if not self._forecast or len(self._forecast["hourly"]) < 2:
            self._logger("WeatherForecastService: No forecast data for advice")
            return None
        hourly = self._forecast["hourly"]
        current_cop = self.estimate_cop(current_outdoor_temp)
        look_ahead = min(max_delay_hours, len(hourly) - 1)

        peak_hour, peak_cop = 0, current_cop
        trough_hour, trough_temp, trough_cop = 0, current_outdoor_temp, current_cop
        for h in range(1, look_ahead + 1):
            entry = hourly[h] if h < len(hourly) else None
            if not entry or entry.get("temperature") is None:
                continue
            cop = self.estimate_cop(entry["temperature"], entry.get("humidity"), entry.get("windSpeed"))
            if cop > peak_cop:
                peak_hour, peak_cop = h, cop
            if cop < trough_cop:
                trough_hour, trough_temp, trough_cop = h, entry["temperature"], cop

        pct_rising = (1 - current_cop / peak_cop) * 100 if current_cop > 0 else 0
        pct_dropping = (1 - trough_cop / current_cop) * 100 if current_cop > 0 else 0
        threshold = self.SAVINGS_THRESHOLD_PCT
        humidity_now = hourly[0].get("humidity") if hourly else None

        if pct_rising >= threshold and peak_hour > 0:
            good_enough = current_cop + (peak_cop - current_cop) * self.GOOD_ENOUGH_RATIO
            best_hour = peak_hour
            for h in range(1, peak_hour):
                entry = hourly[h]
                if entry and entry.get("temperature") is not None:
                    if self.estimate_cop(entry["temperature"], entry.get("humidity"),
                                         entry.get("windSpeed")) >= good_enough:
                        best_hour = h
                        break
            if not self._is_delay_feasible(best_hour):
                best_hour = self._get_max_feasible_delay()
                if best_hour <= 0:
                    return self._build_stable_advice(current_outdoor_temp, current_cop)
            best_entry = hourly[best_hour] if 0 <= best_hour < len(hourly) else None
            if not best_entry or best_entry.get("temperature") is None:
                return self._build_stable_advice(current_outdoor_temp, current_cop)
            best_temp = best_entry["temperature"]
            best_cop = self.estimate_cop(best_temp, best_entry.get("humidity"), best_entry.get("windSpeed"))
            savings = (1 - current_cop / best_cop) * 100
            if savings < threshold:
                return self._build_stable_advice(current_outdoor_temp, current_cop)
            suffix = self._get_defrost_suffix(current_outdoor_temp, humidity_now)
            return {
                "delayHours": best_hour, "expectedCop": best_cop, "currentCop": current_cop,
                "expectedTemp": best_temp, "currentTemp": current_outdoor_temp, "pctSavings": js_round(savings),
                "trend": "rising",
                "adviceText": self._device.homey.__("forecast_advice.wait", {
                    "hours": js_str(best_hour), "percent": js_round(savings),
                    "temperature": js_to_fixed_str(best_temp, 0)}) + suffix,
            }

        if pct_dropping >= threshold and trough_hour > 0:
            suffix = self._get_defrost_suffix(current_outdoor_temp, humidity_now)
            return {
                "delayHours": -trough_hour, "expectedCop": trough_cop, "currentCop": current_cop,
                "expectedTemp": trough_temp, "currentTemp": current_outdoor_temp,
                "pctSavings": -js_round(pct_dropping), "trend": "dropping",
                "adviceText": self._device.homey.__("forecast_advice.heat_now", {
                    "hours": trough_hour, "percent": js_round(pct_dropping)}) + suffix,
            }
        return self._build_stable_advice(current_outdoor_temp, current_cop)

    def _build_stable_advice(self, current_temp: float, current_cop: float) -> dict:
        hourly = (self._forecast or {}).get("hourly") or []
        suffix = self._get_defrost_suffix(current_temp, hourly[0].get("humidity") if hourly else None)
        return {"delayHours": 0, "expectedCop": current_cop, "currentCop": current_cop, "expectedTemp": current_temp,
                "currentTemp": current_temp, "pctSavings": 0, "trend": "stable",
                "adviceText": self._device.homey.__("forecast_advice.no_benefit") + suffix}

    def _get_defrost_suffix(self, outdoor_temp: float, humidity: float | None) -> str:
        """Bijvoorbeeld " (❄️-9%)" als er genoeg geleerd is en de straf boven de weergavedrempel ligt."""
        if not self._defrost_learner or self._defrost_learner.get_qualified_bucket_count() == 0:
            return ""
        pct = js_round((1 - self._defrost_learner.get_defrost_penalty(outdoor_temp, humidity)) * 100)
        return "" if pct < 3 else f" (❄️-{pct}%)"

    def _building_tau(self) -> Any:
        try:
            return self._device.get_capability_value("adlar_building_tau")
        except Exception:  # noqa: BLE001 - capability niet beschikbaar
            return None

    def _is_delay_feasible(self, delay_hours: float) -> bool:
        """Het uitstel mag niet langer zijn dan τ/3 van het gebouw."""
        tau = self._building_tau()
        if tau is None or tau <= 0:
            return True
        return delay_hours <= tau / 3

    def _get_max_feasible_delay(self) -> int:
        tau = self._building_tau()
        if tau is None or tau <= 0:
            return 12
        return math.floor(tau / 3)

    def has_fresh_forecast(self) -> bool:
        return bool(self._forecast) and node_compat.now_ms() < self._forecast["validUntil"]

    def get_forecast(self) -> dict | None:
        return self._forecast

    def get_current_cop_correction_pct(self) -> float | None:
        """Netto COP-correctie (%) van het huidige uur: wind positief, ontdooien negatief."""
        if not self._forecast or not self._forecast["hourly"]:
            return None
        current = self._forecast["hourly"][0]
        temperature = current.get("temperature")
        if temperature is None:
            return None
        base = self.estimate_cop(temperature)
        corrected = self.estimate_cop(temperature, current.get("humidity"), current.get("windSpeed"))
        if base == 0:
            return None
        return js_round(((corrected - base) / base) * 1000) / 10

    def get_current_solar_radiation(self) -> float | None:
        if not self._forecast or not self._forecast["hourly"]:
            return None
        return self._forecast["hourly"][0].get("solarRadiation")

    def get_current_wind_speed(self) -> float | None:
        if not self._forecast or not self._forecast["hourly"]:
            return None
        return self._forecast["hourly"][0].get("windSpeed")

    def destroy(self) -> None:
        self.stop_updates()
        self._forecast = None
        self._logger("WeatherForecastService: Destroyed")


async def _maybe_await(value: Any) -> None:
    if hasattr(value, "__await__"):
        await value
