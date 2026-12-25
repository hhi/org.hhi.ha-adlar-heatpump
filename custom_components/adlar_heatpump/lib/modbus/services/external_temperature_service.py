"""Port van lib/modbus/services/external-temperature-service.ts: de binnentemperatuur van een externe sensor.

De temperatuur komt binnen via de actie ``receive_external_indoor_temperature`` (in Homey een flowkaart) en wordt
in ``measure_temperature.indoor`` (en het oude ``adlar_external_indoor_temperature``) gezet; de adaptieve regeling
leest hem daar. Werkt met elke temperatuursensor.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from ...shared import node_compat
from ...shared.adaptive.indoor_staleness import (
    STORE_KEY_INDOOR_CHANGED_AT,
    classify_indoor_staleness,
    same_indoor_reading,
)
from ...shared.js_compat import js_is_number, js_round, js_str, js_to_fixed_str
from ...shared.utils.time_format import format_date_time_minutes, resolve_homey_timezone

_TTL_MS = 4 * 60 * 60 * 1000


class ExternalTemperatureService:
    def __init__(self, config: dict[str, Any]) -> None:
        self._device = config["device"]
        self._logger: Callable[..., None] = config.get("logger") or (lambda *args: None)
        self._last_received = 0
        self._last_changed = 0  # laatste keer dat de ontvangen waarde anders was dan de vorige
        stored = self._device.get_store_value(STORE_KEY_INDOOR_CHANGED_AT)
        if js_is_number(stored) and stored > 0:
            self._last_changed = stored
        self._logger("ExternalTemperatureService: Initialized (flow card pattern)")

    async def initialize(self) -> None:
        """Binnentemperatuur na een herstart terugzetten; ouder dan 4 uur vervalt (oude data is erger dan geen)."""
        stored = self._device.get_store_value("external_indoor_temp")
        stored_ts = self._device.get_store_value("external_indoor_temp_timestamp")
        if not js_is_number(stored):
            self._logger("ExternalTemperatureService: No stored indoor temperature — skipping restore")
            return
        age = node_compat.now_ms() - stored_ts if stored_ts else None
        if age is not None and age > _TTL_MS:
            self._logger(f"ExternalTemperatureService: Stored indoor temperature too old ({js_round(age / 60000)}min)"
                         " — skipping restore")
            return
        for capability in ("measure_temperature.indoor", "adlar_external_indoor_temperature"):
            if self._device.has_capability(capability):
                self._device.set_capability_value(capability, stored)
        if stored_ts:
            self._last_received = stored_ts
        self._logger(f"ExternalTemperatureService: Restored indoor temperature {js_str(stored)}°C from store")

    def get_indoor_temperature(self) -> float | None:
        """De binnentemperatuur uit ``measure_temperature.indoor``, of None (geen waarde, 0 of buiten −10…50 °C)."""
        if not self._device.has_capability("measure_temperature.indoor"):
            self._logger("ExternalTemperatureService: Capability measure_temperature.indoor not available")
            return None
        temperature = self._device.get_capability_value("measure_temperature.indoor")
        if temperature is None:
            self._logger("ExternalTemperatureService: No external indoor temperature received yet")
            return None
        if temperature == 0:  # bewaard door een eerdere versie: een ontbrekende meetwaarde, geen ijskoude kamer
            self._logger("ExternalTemperatureService: Indoor temperature 0°C ignored (missing reading)")
            return None
        if temperature < -10 or temperature > 50:
            self._logger("ExternalTemperatureService: Temperature out of valid range",
                         {"temperature": temperature, "validRange": "-20°C to +50°C"})
            return None
        self._logger("ExternalTemperatureService: Indoor temperature", {"temperature": temperature})
        return temperature

    async def receive_external_temperature(self, temperature: Any) -> None:
        """Binnentemperatuur ontvangen (de actie): capability, opslag en tijdstip bijwerken."""
        try:
            if not js_is_number(temperature) or temperature != temperature:
                raise ValueError(f"Invalid temperature value: {js_str(temperature)}")
            # Een mislukte omrekening of ontbrekende sensor geeft 0; het advies zou tot 8 °C te hoog worden
            if temperature == 0:
                raise ValueError(self._device.homey.__("errors.indoor_temperature_zero"))
            if temperature < -10 or temperature > 50:
                raise ValueError(f"Temperature out of valid range: {js_str(temperature)}°C (must be -10°C to +50°C)")
            previous = (self._device.get_capability_value("measure_temperature.indoor")
                        if self._device.has_capability("measure_temperature.indoor") else None)
            changed = self._last_changed == 0 or not same_indoor_reading(previous, temperature)
            for capability in ("measure_temperature.indoor", "adlar_external_indoor_temperature"):
                if self._device.has_capability(capability):
                    self._device.set_capability_value(capability, temperature)
            await self._device.set_store_value("external_indoor_temp", temperature)
            await self._device.set_store_value("external_indoor_temp_timestamp", node_compat.now_ms())
            self._last_received = node_compat.now_ms()
            if changed:
                self._last_changed = self._last_received
                await self._device.set_store_value(STORE_KEY_INDOOR_CHANGED_AT, self._last_changed)
            self._logger("ExternalTemperatureService: Received external indoor temperature",
                         {"temperature": temperature, "timestamp": node_compat.iso_string(self._last_received)})
            if self._device.has_capability("adlar_last_indoor_temp_received"):
                stamp = format_date_time_minutes(datetime.fromtimestamp(self._last_received / 1000, tz=UTC),
                                                 resolve_homey_timezone(self._device.homey))
                self._device.set_capability_value("adlar_last_indoor_temp_received",
                                                  f"{stamp} | {js_to_fixed_str(temperature, 1)}°C")
        except Exception as err:
            self._logger("ExternalTemperatureService: Error receiving external temperature",
                         {"temperature": temperature, "error": str(err)})
            raise

    def get_temperature_health(self, max_age_minutes: float = 10) -> dict:
        try:
            temperature = self.get_indoor_temperature()
            if temperature is None:
                return {"hasValidData": False, "temperature": None, "lastUpdated": None, "timeSinceUpdate": None,
                        "error": "No external indoor temperature received yet"}
            since = node_compat.now_ms() - self._last_received if self._last_received > 0 else None
            if since is not None and since > max_age_minutes * 60 * 1000:
                return {"hasValidData": False, "temperature": temperature, "lastUpdated": self._last_received,
                        "timeSinceUpdate": since,
                        "error": f"Data is stale ({js_round(since / 60000)} minutes old, max "
                                 f"{js_str(max_age_minutes)} minutes)"}
            return {"hasValidData": True, "temperature": temperature, "lastUpdated": self._last_received,
                    "timeSinceUpdate": since}
        except Exception as err:  # noqa: BLE001 - zoals de catch in de hoofdrepo
            return {"hasValidData": False, "temperature": None, "lastUpdated": None, "timeSinceUpdate": None,
                    "error": str(err)}

    def get_indoor_staleness(self, now: float | None = None) -> str:
        """'warn' na 12 uur en 'stale' na 24 uur zonder verandering; anders (of zonder waarde) 'fresh'."""
        now = node_compat.now_ms() if now is None else now
        if self.get_indoor_temperature() is None:
            return "fresh"
        if self._last_changed == 0:
            self._last_changed = now
            node_compat.spawn(self._device.set_store_value(STORE_KEY_INDOOR_CHANGED_AT, now))
            return "fresh"
        return classify_indoor_staleness(now - self._last_changed)

    def is_configured(self) -> bool:
        return self._device.has_capability("measure_temperature.indoor") and self.get_indoor_temperature() is not None

    def get_time_since_last_update(self) -> float | None:
        if self._last_received == 0:
            return None
        return node_compat.now_ms() - self._last_received

    def destroy(self) -> None:
        self._last_received = 0
        self._last_changed = 0
        self._logger("ExternalTemperatureService: Destroyed")


