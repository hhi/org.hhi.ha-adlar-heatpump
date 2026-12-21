"""Port van lib/modbus/services/wind-correction-service.ts: windcorrectie op de positionele basis.

Wind verhoogt het warmteverlies. De stooklijn bevat de gemiddelde wind al, dus alleen het verschil telt:

  T_eff      = T_buiten − β × (wind − referentiewind) × (kamerdoel − T_buiten)
  correctie  = helling van de lijn × (T_buiten − T_eff), begrensd tot ± wind_max_correction

β volgt uit de instelling wind_sensitivity; de referentiewind is het gemiddelde van de uurgemiddelden van de laatste
7 dagen (15 km/h tot er 24 uur bekend is). Alleen in de positionele stand met een stooklijn als basis. Windbron: de
actie (binnen 1 uur), anders Open-Meteo.
"""
from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

from ...shared import node_compat
from ...shared.adaptive.positional_pi_controller import app_curve_slope
from ...shared.js_compat import js_is_finite_number, js_is_number, js_or, js_round, js_str

WIND_SENSITIVITY_BETA = {"low": 0.002, "medium": 0.004, "high": 0.01}
WIND_REFERENCE_DEFAULT_KMH = 15
_REFERENCE_WINDOW_HOURS = 168
_REFERENCE_MIN_HOURS = 24
_HOUR_MS = 3_600_000
_LEGACY_STORE_KEYS = ("wind_learned_alpha", "wind_learning_count")
_STORE_KEY_REFERENCE_HOURS = "wind_reference_hours"
_STORE_KEY_TIMESTAMP = "external_wind_speed_timestamp"
_NONE = {"correction": 0, "outdoorShift": 0, "capped": False}


def wind_correction_for(inputs: dict) -> dict:
    """Windcorrectie op de stooklijn; negatief bij minder wind dan de referentie. 0 zonder warmtevraag of helling."""
    if not all(js_is_finite_number(v) for v in inputs.values()):
        return dict(_NONE)
    delta_t = inputs["roomTarget"] - inputs["outdoorTemp"]
    if delta_t <= 0 or inputs["curveSlope"] <= 0:
        return dict(_NONE)
    shift = inputs["beta"] * (inputs["windSpeed"] - inputs["referenceWind"]) * delta_t
    raw = inputs["curveSlope"] * shift
    limit = abs(inputs["maxCorrection"])
    correction = max(-limit, min(limit, raw))
    return {"correction": correction, "outdoorShift": shift, "capped": correction != raw}


def wind_sensitivity_from(value: Any) -> str:
    return value if value in ("low", "high") else "medium"


class WindCorrectionService:
    FLOW_CARD_TTL_MS = 1 * 60 * 60 * 1000

    def __init__(self, config: dict[str, Any]) -> None:
        self._device = config["device"]
        self._logger: Callable[..., None] = config.get("logger") or (lambda *args: None)
        self._weather_forecast: Any = None
        self._reference_hours: list[float] = []
        self._current_hour_start = 0
        self._current_hour_sum = 0.0
        self._current_hour_count = 0
        self._restore_state()
        node_compat.spawn(self._remove_legacy_store_keys(), lambda err: self._logger(
            "WindCorrectionService: Error removing old store values", {"error": str(err)}))
        self._logger("WindCorrectionService: Initialized")

    def _restore_state(self) -> None:
        try:
            stored = self._device.get_store_value(_STORE_KEY_REFERENCE_HOURS)
            if isinstance(stored, list):
                self._reference_hours = [v for v in stored if js_is_finite_number(v) and 0 <= v <= 200][
                    -_REFERENCE_WINDOW_HOURS:]
            self._logger("WindCorrectionService: Restored reference hours", len(self._reference_hours))
        except Exception as err:  # noqa: BLE001 - zoals de catch in de hoofdrepo
            self._logger("WindCorrectionService: Error restoring state", {"error": str(err)})

    async def _remove_legacy_store_keys(self) -> None:
        """Het leren van α is vervallen; de opgeslagen waarden daarvan één keer verwijderen."""
        for key in _LEGACY_STORE_KEYS:
            if self._device.get_store_value(key) is not None:
                await self._device.unset_store_value(key)
                self._logger(f"WindCorrectionService: Removed old store value {key}")

    async def _persist_reference_hours(self) -> None:
        try:
            await self._device.set_store_value(_STORE_KEY_REFERENCE_HOURS, list(self._reference_hours))
        except Exception as err:  # noqa: BLE001
            self._logger("WindCorrectionService: Error persisting reference wind", {"error": str(err)})

    def set_weather_forecast_service(self, service: Any) -> None:
        self._weather_forecast = service

    def get_wind_speed(self) -> float | None:
        """Windsnelheid: de actie (binnen 1 uur), anders Open-Meteo, anders None."""
        try:
            if self._device.has_capability("adlar_external_wind_speed"):
                wind = self._device.get_capability_value("adlar_external_wind_speed")
                received = self._device.get_store_value(_STORE_KEY_TIMESTAMP)
                fresh = (js_is_finite_number(received) and received > 0
                         and node_compat.now_ms() - received < self.FLOW_CARD_TTL_MS)
                if wind is not None and 0 <= wind <= 200 and fresh:
                    return wind
            if self._weather_forecast:
                forecast_wind = self._weather_forecast.get_current_wind_speed()
                if forecast_wind is not None and 0 <= forecast_wind <= 200:
                    return forecast_wind
            return None
        except Exception as err:  # noqa: BLE001
            self._logger("WindCorrectionService: Error reading wind speed", {"error": str(err)})
            return None

    async def receive_external_wind_speed(self, wind_speed: Any) -> None:
        try:
            if not js_is_number(wind_speed) or wind_speed != wind_speed:
                raise ValueError(f"Invalid wind speed value: {js_str(wind_speed)}")
            if wind_speed < 0 or wind_speed > 200:
                raise ValueError(f"Wind speed out of valid range: {js_str(wind_speed)} km/h (must be 0-200 km/h)")
            if self._device.has_capability("adlar_external_wind_speed"):
                self._device.set_capability_value("adlar_external_wind_speed", wind_speed)
            await self._device.set_store_value("external_wind_speed", wind_speed)
            received = node_compat.now_ms()
            await self._device.set_store_value(_STORE_KEY_TIMESTAMP, received)
            self._logger("WindCorrectionService: Received external wind speed",
                         {"windSpeed": wind_speed, "timestamp": node_compat.iso_string(received)})
        except Exception as err:
            self._logger("WindCorrectionService: Error receiving wind speed",
                         {"windSpeed": wind_speed, "error": str(err)})
            raise

    def _record_wind_sample(self, wind_speed: float, now: float | None = None) -> None:
        """Monster bij het lopende uur; bij een nieuw uur gaat het uurgemiddelde naar het referentievenster."""
        now = node_compat.now_ms() if now is None else now
        hour_start = math.floor(now / _HOUR_MS) * _HOUR_MS
        if self._current_hour_count > 0 and hour_start != self._current_hour_start:
            mean = self._current_hour_sum / self._current_hour_count
            self._reference_hours.append(js_round(mean * 10) / 10)
            if len(self._reference_hours) > _REFERENCE_WINDOW_HOURS:
                del self._reference_hours[: len(self._reference_hours) - _REFERENCE_WINDOW_HOURS]
            self._current_hour_sum = 0
            self._current_hour_count = 0
            node_compat.spawn(self._persist_reference_hours())
        if self._current_hour_count == 0:
            self._current_hour_start = hour_start
        self._current_hour_sum += wind_speed
        self._current_hour_count += 1

    def get_reference_wind(self) -> dict:
        hours = len(self._reference_hours)
        if hours < _REFERENCE_MIN_HOURS:
            return {"value": WIND_REFERENCE_DEFAULT_KMH, "hours": hours, "source": "default"}
        total = 0
        for value in self._reference_hours:
            total += value
        return {"value": total / hours, "hours": hours, "source": "measured"}

    def calculate_correction(self, request: dict) -> dict:
        """Windcorrectie voor deze regelronde; verzamelt de wind ook als er geen correctie geldt (klassieke stand)."""
        wind = self.get_wind_speed()
        reference = self.get_reference_wind()
        sensitivity = wind_sensitivity_from(self._device.get_setting("wind_sensitivity"))
        beta = WIND_SENSITIVITY_BETA[sensitivity]
        max_correction = js_or(self._device.get_setting("wind_max_correction"), 3.0)

        def result(skipped: str | None, outcome: dict) -> dict:
            return {**outcome, "windSpeed": wind, "referenceWind": reference["value"],
                    "referenceSource": reference["source"], "sensitivity": sensitivity, "beta": beta,
                    "skipped": skipped}

        if not self._device.get_setting("wind_correction_enabled"):
            return result("disabled", dict(_NONE))
        if wind is None:
            return result("no_wind_data", dict(_NONE))
        self._record_wind_sample(wind)
        basis = request.get("basis")
        if basis is None:
            return result("classic_mode", dict(_NONE))
        if basis.get("source") == "flat":
            return result("flat_basis", dict(_NONE))
        outcome = wind_correction_for({
            "windSpeed": wind, "referenceWind": reference["value"], "beta": beta,
            "roomTarget": request["roomTarget"], "outdoorTemp": request["outdoorTemp"],
            "curveSlope": app_curve_slope(request["appCurve"]), "maxCorrection": max_correction,
        })
        return result(None, outcome)

    async def destroy(self) -> None:
        await self._persist_reference_hours()
        self._logger("WindCorrectionService: Destroyed")
