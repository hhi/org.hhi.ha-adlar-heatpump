"""Port van de invoeracties uit lib/modbus/services/flow-card-manager-service.ts (besluit D in docs/plan.md).

De handlers van de flowkaarten ``receive_external_*_modbus`` en ``set_desired_indoor_temperature_modbus``. In Home
Assistant zijn het acties van de koppeling (services.py); de rest van de flowkaarten volgt in fase 6.
"""
from __future__ import annotations

import json
import math
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from ...shared import node_compat
from ...shared.adaptive.external_price_count_notice import report_unexpected_price_count
from ...shared.adaptive.external_price_input import resolve_price_input, to_hourly_market_prices
from ...shared.js_compat import js_json_stringify, js_round, js_str, js_to_fixed_str
from ...shared.utils.indoor_target import clamp_indoor_target
from ...shared.utils.time_format import format_date_time_minutes, format_hour_minute, resolve_homey_timezone


def _is_number(value: Any) -> bool:
    """``typeof value === 'number' && !Number.isNaN(value)``."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and not math.isnan(value)


def _parse_float(text: str) -> float:
    """``parseFloat``: het langste getal aan het begin van de tekst, anders NaN."""
    match = re.match(r"\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?|[+-]?Infinity)", text)
    if not match:
        return math.nan
    token = match.group(1)
    if token.endswith("Infinity"):
        return -math.inf if token.startswith("-") else math.inf
    return float(token)


class ExternalDataActions:
    # Ontdooien: in Modbus `adlar_defrosting`; de Tuya-driver zet hier `adlar_state_defrost_state`
    DEFROST_CAPABILITY = "adlar_defrosting"

    def __init__(self, device: Any, logger: Callable[..., None],
                 on_external_power_data: Callable[[float], Awaitable[None]],
                 on_external_prices_data: Callable[[Any], Awaitable[None]]) -> None:
        self._device = device
        self._logger = logger
        self._on_external_power_data = on_external_power_data
        self._on_external_prices_data = on_external_prices_data

    def _register_received(self, capability: str) -> None:
        """Modbus houdt het tijdstip van ontvangst bij (de Tuya-driver niet)."""
        self._device.register_external_data_received(capability)

    def _format_diagnostic_timestamp(self) -> str:
        now = datetime.fromtimestamp(node_compat.now_ms() / 1000, UTC)
        return format_date_time_minutes(now, resolve_homey_timezone(self._device.homey))

    # ── Vermogen, doorstroming, buitentemperatuur ──────────────────────────────

    async def receive_external_power_data(self, power_value: float) -> None:
        self._logger(f"FlowCardManagerService: 📊 Received external power data: {js_str(power_value)}W")
        device = self._device
        try:
            if device.has_capability("adlar_external_power"):
                device.set_capability_value("adlar_external_power", power_value)
                self._register_received("adlar_external_power")
                self._logger(f"FlowCardManagerService: External power data updated: {js_str(power_value)}W")

                if device.has_capability("defrost_active_power"):
                    is_defrosting = device.get_capability_value(self.DEFROST_CAPABILITY) or False
                    device.set_capability_value("defrost_active_power", power_value if is_defrosting else 0)

                await self._on_external_power_data(power_value)
        except Exception as err:
            self._logger("FlowCardManagerService: Error receiving external power data:", err)
            raise

    async def receive_external_flow_data(self, flow_value: float) -> None:
        self._logger(f"FlowCardManagerService: 🌊 Received external flow data: {js_str(flow_value)}L/min")
        device = self._device
        try:
            if device.has_capability("adlar_external_flow"):
                device.set_capability_value("adlar_external_flow", flow_value)
                self._register_received("adlar_external_flow")
                self._logger(f"FlowCardManagerService: External flow data updated: {js_str(flow_value)} L/min")
                device.emit("external-data:flow", flow_value)
        except Exception as err:
            self._logger("FlowCardManagerService: Error receiving external flow data:", err)
            raise

    async def receive_external_ambient_data(self, temperature_value: float) -> None:
        self._logger(f"FlowCardManagerService: 🌡️ Received external ambient data: {js_str(temperature_value)}°C")
        device = self._device
        try:
            if device.has_capability("adlar_external_ambient"):
                device.set_capability_value("adlar_external_ambient", temperature_value)
                self._register_received("adlar_external_ambient")
                self._logger(f"FlowCardManagerService: External ambient temperature updated: "
                             f"{js_str(temperature_value)}°C")

                # Bewaard voor na een herstart
                await device.set_store_value("external_outdoor_temp", temperature_value)
                await device.set_store_value("external_outdoor_temp_timestamp", node_compat.now_ms())

                if device.has_capability("adlar_last_outdoor_temp_received"):
                    ts = self._format_diagnostic_timestamp()
                    device.set_capability_value("adlar_last_outdoor_temp_received",
                                                f"{ts} | {js_to_fixed_str(temperature_value, 1)}°C")

                device.emit("external-data:ambient", temperature_value)
        except Exception as err:
            self._logger("FlowCardManagerService: Error receiving external ambient data:", err)
            raise

    # ── Binnentemperatuur ──────────────────────────────────────────────────────

    async def receive_external_indoor_temperature(self, temperature_value_raw: Any) -> None:
        if isinstance(temperature_value_raw, (int, float)) and not isinstance(temperature_value_raw, bool):
            temperature_value = float(temperature_value_raw)
        elif isinstance(temperature_value_raw, str):
            temperature_value = _parse_float(temperature_value_raw)
        else:
            raise ValueError("Temperature value must be a number or numeric string")

        if math.isnan(temperature_value) or not math.isfinite(temperature_value):
            raise ValueError(f'Temperature value must be a valid number (received: "{js_str(temperature_value_raw)}")')

        self._logger(f"FlowCardManagerService: 🏠 Received external indoor temperature: {js_str(temperature_value)}°C")
        coordinator = getattr(self._device, "coordinator", None)
        adaptive_control = coordinator.get_adaptive_control() if coordinator else None
        if adaptive_control:
            await adaptive_control.receive_external_temperature(temperature_value)

    async def set_desired_indoor_temperature(self, requested: float) -> None:
        """v3.7.1 (R9): begrensd tot 15–25 °C in plaats van een fout (bijv. vorstbeveiliging van 7 °C)."""
        result = clamp_indoor_target(requested)
        temperature = result["value"]
        if result["clamped"]:
            self._logger(f"FlowCardManagerService: Desired indoor temperature {js_str(requested)}°C limited to "
                         f"{js_str(temperature)}°C")
        await self._device.trigger_capability_listener("target_temperature.indoor", temperature)

    # ── Energieprijzen ─────────────────────────────────────────────────────────

    async def receive_external_energy_prices(self, prices_json_raw: str) -> None:
        self._logger(f"FlowCardManagerService: 💰 Received external energy prices ({len(prices_json_raw)} chars)")
        device = self._device
        try:
            self._logger(f"FlowCardManagerService: Received external energy prices ({len(prices_json_raw)} chars)")

            # Twee vormen: een lijst [0.0829, 0.083, ...] (index = uren vanaf nu) of {"0": 0.2747, "1": 0.2510, ...}
            try:
                parsed = json.loads(prices_json_raw)
                if isinstance(parsed, list):
                    prices_object: dict[str, Any] = {
                        str(i): price for i, price in enumerate(parsed) if _is_number(price)}
                    self._logger(f"FlowCardManagerService: Converted array format ({len(parsed)} entries) to "
                                 "hour-offset object")
                elif isinstance(parsed, dict):
                    prices_object = parsed
                else:
                    raise ValueError('Prices must be an array [0.11, 0.10, ...] or object {"0":0.11, "1":0.10, ...}')
            except ValueError as err:
                device.error("❌ FlowCardManagerService: Failed to parse prices JSON:", err)
                raise ValueError(f"Invalid JSON format: {err}") from err

            if not prices_object:
                raise ValueError("Prices object must contain at least one hour:price entry")

            coordinator = getattr(device, "coordinator", None)
            adaptive = coordinator.get_adaptive_control() if coordinator else None
            energy_optimizer = adaptive.get_energy_price_optimizer() if adaptive else None
            if not energy_optimizer:
                raise RuntimeError("Price optimizer not available. Enable adaptive control and price optimization in "
                                   "settings.")

            # Kwartierprijzen en all-in prijzen worden kale marktprijzen per uur
            price_input = resolve_price_input(device.get_setting)
            prices_object = to_hourly_market_prices(
                prices_object, interval=price_input["interval"], price_type=price_input["type"],
                surcharges=energy_optimizer.get_financial_components(),
                price_range=energy_optimizer.EXTERNAL_PRICE_RANGE)
            self._logger(f"FlowCardManagerService: Energy prices received per {price_input['interval']} as "
                         f"{price_input['type']} prices")

            energy_optimizer.set_external_prices(prices_object)
            await report_unexpected_price_count(device, prices_json_raw, price_input["interval"], self._logger)
            self._logger(f"FlowCardManagerService: External energy prices updated: {len(prices_object)} hours received")

            if device.has_capability("energy_prices_data"):
                device.set_capability_value("energy_prices_data", self._rich_price_data(energy_optimizer))

            await self._on_external_prices_data(prices_object)
        except Exception as err:
            device.error("❌ FlowCardManagerService: Error receiving external energy prices:", err)
            raise

    def _rich_price_data(self, energy_optimizer: Any) -> str:
        """Het uurschema met categorie en advies, en de goedkoopste en duurste blokken (tijden in de tijdzone van HA)."""
        time_zone = resolve_homey_timezone(self._device.homey)
        price_data = energy_optimizer.get_price_data()
        cheapest = energy_optimizer.find_cheapest_block(4)
        expensive = energy_optimizer.find_most_expensive_block(2)

        def hour(moment: float | datetime) -> str:
            if not isinstance(moment, datetime):
                moment = datetime.fromtimestamp(moment / 1000, UTC)
            return format_hour_minute(moment, time_zone)

        def advice(category: str) -> str:
            if category in ("very_low", "low"):
                return "preheat"
            if category in ("high", "very_high"):
                return "reduce"
            return "maintain"

        schedule = [{"hour": hour(pd["timestamp"]), "price": js_round(pd["price"] * 10000) / 10000,
                     "category": pd["category"], "advice": advice(pd["category"])} for pd in price_data]
        summary: dict[str, Any] = {}
        for name, block in (("cheapestBlock", cheapest), ("expensiveBlock", expensive)):
            if block:
                summary[name] = {"start": hour(block["startTime"]), "end": hour(block["endTime"]),
                                 "avgPrice": js_round(block["avgPrice"] * 10000) / 10000,
                                 "hours": block["totalHours"]}
        return js_json_stringify({"timestamp": node_compat.iso_string(node_compat.now_ms()),
                                  "hoursAvailable": len(price_data), "summary": summary, "schedule": schedule})

    # ── Wind en zon ────────────────────────────────────────────────────────────

    async def receive_external_wind_data(self, wind_speed: Any) -> None:
        self._logger(f"FlowCardManagerService: 💨 Received external wind speed: {js_str(wind_speed)} km/h")
        await self._receive_weather_value(
            wind_speed, "wind speed", "Wind speed", 200, "km/h", "adlar_external_wind_speed", "external_wind_speed",
            "adlar_last_wind_received", "km/h", "Error receiving external wind data:")

    async def receive_external_solar_power(self, power_value: Any) -> None:
        self._logger(f"FlowCardManagerService: ☀️ Received external solar power: {js_str(power_value)} W")
        await self._receive_weather_value(
            power_value, "solar power", "Solar power", 50000, "W", "adlar_external_solar_power", "external_solar_power",
            "adlar_last_solar_power_received", "W", "Error receiving external solar power:")

    async def receive_external_solar_radiation(self, radiation_value: Any) -> None:
        self._logger(f"FlowCardManagerService: 🌞 Received external solar radiation: {js_str(radiation_value)} W/m²")
        await self._receive_weather_value(
            radiation_value, "solar radiation", "Solar radiation", 1500, "W/m²", "adlar_external_solar_radiation",
            "external_solar_radiation", "adlar_last_solar_radiation_received", "W/m²",
            "Error receiving external solar radiation:")

    async def _receive_weather_value(self, value: Any, name: str, title: str, maximum: float, unit: str,
                                     capability: str, store_key: str, diagnostic: str, diagnostic_unit: str,
                                     error_text: str) -> None:
        device = self._device
        try:
            if not _is_number(value):
                raise ValueError(f"Invalid {name} value: {js_str(value)}")
            if value < 0 or value > maximum:
                raise ValueError(f"{title} out of valid range: {js_str(value)} {unit} "
                                 f"(must be 0-{maximum} {unit})")
            if device.has_capability(capability):
                device.set_capability_value(capability, value)
                self._logger(f"FlowCardManagerService: External {name} updated: {js_str(value)} {unit}")

            await device.set_store_value(store_key, value)
            await device.set_store_value(f"{store_key}_timestamp", node_compat.now_ms())

            if device.has_capability(diagnostic):
                ts = self._format_diagnostic_timestamp()
                device.set_capability_value(diagnostic, f"{ts} | {js_to_fixed_str(value, 0)}{diagnostic_unit}")
        except Exception as err:
            self._logger(f"FlowCardManagerService: {error_text}", err)
            raise
