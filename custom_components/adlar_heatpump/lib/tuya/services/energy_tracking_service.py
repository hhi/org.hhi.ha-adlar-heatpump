"""Port van lib/tuya/services/energy-tracking-service.ts: gemeten vermogen, kWh-tellers en dagreset.

Kopie van de Modbus-port met de verschillen van de hoofdrepo: het interne vermogen staat in
`measure_power.internal` (DPS 104), de totale kWh in `meter_power.electric_total` (met de capability als terugval
als de store leeg is), het dagverbruik ook in `meter_power.power_consumption`, en ontdooien is
`adlar_state_defrost_state`.

measure_power en de kWh-tellers zijn van deze service. Kosten (adlar_energy_cost_*) lopen via de
EnergyPriceOptimizer van de adaptieve regeling (de coördinator geeft die door met set_energy_price_optimizer;
zonder optimizer doet de kostentak niets). Flowtriggers gaan via de vertaallaag (homey.flow).
"""
from __future__ import annotations

import math
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from ...shared import node_compat
from ...shared.energy_flow_thresholds import EnergyFlowThresholds
from ...shared.js_compat import js_or, js_round, js_str, js_to_fixed_str
from ...shared.measured_power import select_measured_power
from ...shared.power_threshold_monitor import PowerThresholdMonitor
from ...shared.utils.time_format import (
    local_date_string,
    next_local_midnight,
    resolve_homey_timezone,
    start_of_local_day,
)
from ..constants_data import DEVICE_CONSTANTS as DC

INTERNAL_POWER_TTL_MS = 60_000


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class EnergyTrackingService:
    def __init__(self, *, device: Any, read_internal_power: Callable[[], dict | None] | None = None,
                 logger: Callable[..., None] | None = None, energy_price_optimizer: Any = None) -> None:
        self.device = device
        self._read_internal_power = read_internal_power
        self._logger = logger or (lambda *args: None)
        self._energy_price_optimizer = energy_price_optimizer
        self._energy_thresholds = EnergyFlowThresholds(device, self._logger)
        self._power_threshold_monitor = PowerThresholdMonitor(device, self._logger)
        self._energy_tracking_interval: Any = None
        self._daily_reset_timeout: Any = None
        self._last_external_power_update = 0
        self._power_update_in_progress = False
        self._is_enabled = False
        self._is_device_connected = False
        self._energy_calculation_in_progress = False
        self._last_power_measurement: dict | None = None
        self._current_cumulative_energy = 0.0

    def get_current_power_measurement(self) -> dict | None:
        return self._last_power_measurement

    async def update_intelligent_power_measurement(self) -> dict | None:
        """Echte externe of interne metingen bijhouden; zonder meting blijft het vermogen onbekend."""
        if not self._is_enabled or self._power_update_in_progress:
            return self._last_power_measurement
        self._power_update_in_progress = True
        try:
            now = node_compat.now_ms()
            external: Any = None
            if self.device.has_capability("adlar_external_power"):
                external = self.device.get_capability_value("adlar_external_power")
                if external is not None and now > self._last_external_power_update + DC["EXTERNAL_DATA_TTL_MS"]:
                    self.device.set_capability_value("adlar_external_power", None)
                    external = None
            internal: dict | None = None
            if self._is_device_connected:
                if self._read_internal_power:
                    internal = self._read_internal_power()
                else:
                    value = self._get_internal_power_measurement()
                    if value is not None:
                        internal = {"value": value, "timestamp": now}
            measurement = select_measured_power(external, self._last_external_power_update,
                                                DC["EXTERNAL_DATA_TTL_MS"], internal, INTERNAL_POWER_TTL_MS, now)
            previous = self._last_power_measurement
            self._last_power_measurement = measurement
            if (self.device.get_setting("enable_power_measurements") is not False
                    and self.device.has_capability("measure_power")):
                self.device.set_capability_value("measure_power", js_round(measurement["value"]) if measurement
                                                 else None)
            if measurement:
                await self._power_threshold_monitor.check(measurement["value"], now)
                await self._update_cumulative_energy(previous, now)
            else:
                # De integratie onderbreken: de volgende meting mag dit gat niet opvullen.
                await self.device.set_store_value("last_energy_update", now)
                await self.device.set_store_value("last_external_energy_update", now)
            return measurement
        except Exception as err:  # noqa: BLE001
            self._last_power_measurement = None
            self._logger("EnergyTrackingService: Error updating measured power:", err)
            return None
        finally:
            self._power_update_in_progress = False

    def _get_internal_power_measurement(self) -> float | None:
        try:
            value = self.device.get_capability_value("measure_power.internal")
            if _finite(value) and value >= 0:
                return value
        except Exception as err:  # noqa: BLE001
            self._logger("Could not access internal power capability:", err)
        return None

    def _local_day(self, timestamp: float) -> str:
        return local_date_string(timestamp, resolve_homey_timezone(self.device.homey))

    async def _initialize_energy_tracking(self) -> None:
        try:
            now = node_compat.now_ms()
            old_timestamp = self.device.get_store_value("last_energy_update")
            previous_day = self.device.get_store_value("energy_tracking_day")
            if previous_day is None:
                previous_day = (self._local_day(old_timestamp) if _finite(old_timestamp) else None)
            if previous_day and previous_day != self._local_day(now):
                await self._perform_daily_reset()
            await self.device.set_store_value("energy_tracking_day", self._local_day(now))
            await self.device.set_store_value("last_energy_update", now)
            await self.device.set_store_value("last_external_energy_update", now)

            stored_energy = self.device.get_store_value("cumulative_energy_kwh")
            if _finite(stored_energy):
                self._current_cumulative_energy = stored_energy
            else:
                # Terugval op de capability als de store leeg is (oude installaties)
                capability_energy = self.device.get_capability_value("meter_power.electric_total")
                if _finite(capability_energy):
                    self._current_cumulative_energy = capability_energy

            if self.device.has_capability("meter_power.electric_total"):
                current_total = self.device.get_capability_value("meter_power.electric_total")
                if not js_or(current_total, 0) and self._current_cumulative_energy > 0:
                    self.device.set_capability_value("meter_power.electric_total", self._current_cumulative_energy)
                    self._logger(f"EnergyTrackingService: Restored cumulative energy: "
                                 f"{js_str(self._current_cumulative_energy)} kWh")

            await self._restore_capability("adlar_external_energy_total", "external_cumulative_energy_kwh",
                                           "Restored external energy: {} kWh")
            await self._restore_capability("adlar_external_energy_daily", "external_daily_consumption_kwh",
                                           "Restored external daily energy: {} kWh")
            await self._restore_capability("adlar_energy_cost_hourly", "hourly_cost_cache",
                                           "Restored hourly cost: €{}", money=True)
            await self._restore_capability("adlar_energy_cost_daily", "daily_cost_cache",
                                           "Restored daily cost: €{}", money=True)
        except Exception as err:  # noqa: BLE001
            self._logger("EnergyTrackingService: Error initializing energy tracking:", err)

    async def _restore_capability(self, capability: str, store_key: str, message: str, *, money: bool = False) -> None:
        if not self.device.has_capability(capability):
            return
        if not money and js_or(self.device.get_capability_value(capability), 0):
            return
        stored = js_or(self.device.get_store_value(store_key), 0)
        if stored > 0:
            self.device.set_capability_value(capability, stored)
            shown = js_to_fixed_str(stored, 2) if money else js_str(stored)
            self._logger(f"EnergyTrackingService: {message.format(shown)}")

    async def _update_cumulative_energy(self, previous: dict | None, current_time: float) -> None:
        if not self._is_enabled:
            return
        if self._energy_calculation_in_progress:
            self._logger("EnergyTrackingService: Skipping update - calculation already in progress")
            return
        self._energy_calculation_in_progress = True
        try:
            current_power = previous["value"] if previous else 0
            last_update = previous["timestamp"] if previous else current_time
            valid_until = previous.get("validUntil") if previous else None
            interval_end = min(current_time, valid_until if valid_until is not None else current_time)
            consecutive = current_time - last_update <= 60_000
            hours_elapsed = max(0, interval_end - last_update) / (1000 * 60 * 60) if consecutive else 0

            if current_power > 0 and hours_elapsed > 0:
                increment = (current_power / 1000) * hours_elapsed
                previous_total = self._current_cumulative_energy
                new_total = previous_total + increment
                self._current_cumulative_energy = new_total
                await self.device.set_store_value("cumulative_energy_kwh", new_total)
                if self.device.has_capability("meter_power.electric_total"):
                    self.device.set_capability_value("meter_power.electric_total", js_round(new_total * 100) / 100)
                await self._energy_thresholds.check(
                    "total_consumption_milestone", previous_total, new_total, "lifetime",
                    lambda threshold: {"total_consumption": js_round(new_total * 100) / 100,
                                       "milestone_value": threshold})
                day = self._local_day(current_time)
                if self.device.get_store_value("energy_tracking_day") != day:
                    await self._perform_daily_reset(current_time)
                previous_daily = js_or(self.device.get_store_value("daily_consumption_kwh"), 0)
                daily = previous_daily + increment
                await self.device.set_store_value("daily_consumption_kwh", daily)
                if self.device.has_capability("meter_power.power_consumption"):
                    self.device.set_capability_value("meter_power.power_consumption", js_round(daily * 100) / 100)
                await self._energy_thresholds.check(
                    "daily_consumption_threshold", previous_daily, daily, day,
                    lambda threshold: {"daily_consumption": js_round(daily * 100) / 100,
                                       "threshold_value": threshold,
                                       "exceeded_by": js_round((daily - threshold) * 100) / 100})
                await self._accumulate_costs(current_power, increment, current_time, daily, day)
                self._logger(f"EnergyTrackingService: Energy updated: +{js_to_fixed_str(increment * 1000, 1)}Wh "
                             f"(power: {js_str(current_power)}W, time: {js_to_fixed_str(hours_elapsed * 60, 1)}min)")

            if previous and previous.get("source") == "external" and hours_elapsed > 0:
                await self._update_external_energy((current_power / 1000) * hours_elapsed)
            # Nul is ook een geldige meting en schuift de cursor door.
            await self.device.set_store_value("last_energy_update", current_time)
            await self.device.set_store_value("last_external_energy_update", current_time)
        except Exception as err:  # noqa: BLE001
            self._logger("EnergyTrackingService: Error updating cumulative energy:", err)
        finally:
            self._energy_calculation_in_progress = False

    async def _accumulate_costs(self, current_power: float, increment: float, current_time: float,
                                daily: float, day: str) -> None:
        """Kosten via de EnergyPriceOptimizer; zonder optimizer gebeurt er niets."""
        optimizer = self._energy_price_optimizer
        if not optimizer or not optimizer.get_current_price(current_time):
            return
        effective_price = optimizer.get_effective_price()
        self._logger(f"EnergyTrackingService DEBUG: Power={js_str(current_power)}W, "
                     f"Increment={js_to_fixed_str(increment * 1000, 4)}Wh, "
                     f"Price=€{js_to_fixed_str(effective_price, 4)}/kWh")
        previous_cost = optimizer.get_accumulated_daily_cost()
        optimizer.accumulate_cost(increment)
        daily_cost = optimizer.get_accumulated_daily_cost()
        if self.device.has_capability("adlar_energy_cost_daily"):
            rounded_cost = js_round(daily_cost * 10000) / 10000
            self.device.set_capability_value("adlar_energy_cost_daily", rounded_cost)
            await self.device.set_store_value("daily_cost_cache", rounded_cost)
        if self.device.has_capability("adlar_energy_cost_hourly"):
            hourly_cost = js_round(optimizer.accumulate_hourly_cost(self._current_cumulative_energy) * 10000) / 10000
            self.device.set_capability_value("adlar_energy_cost_hourly", hourly_cost)
            await self.device.set_store_value("hourly_cost_cache", hourly_cost)
        await self.device.set_store_value("energy_optimizer_state", optimizer.get_state())
        if self.device.get_setting("price_optimizer_enabled"):
            def tokens(_threshold: float) -> dict:
                zone = resolve_homey_timezone(self.device.homey)
                now = datetime.fromtimestamp(current_time / 1000, tz=UTC)
                start = start_of_local_day(now, zone).timestamp() * 1000
                end = next_local_midnight(now, zone).timestamp() * 1000
                prices = [item["price"] for item in optimizer.get_price_data() if start <= item["timestamp"] < end]
                return {"daily_cost": daily_cost, "daily_consumption": daily,
                        "average_price": sum(prices) / len(prices) if prices else 0}

            await self._energy_thresholds.check("daily_cost_threshold", previous_cost, daily_cost, day, tokens)

    async def _update_external_energy(self, increment: float) -> None:
        if increment <= 0:
            return
        stored = self.device.get_store_value("external_cumulative_energy_kwh")
        capability = (self.device.get_capability_value("adlar_external_energy_total")
                      if self.device.has_capability("adlar_external_energy_total") else None)
        base = stored if _finite(stored) else (capability if capability is not None else 0)
        total = base + increment
        await self.device.set_store_value("external_cumulative_energy_kwh", total)
        if self.device.has_capability("adlar_external_energy_total"):
            self.device.set_capability_value("adlar_external_energy_total", js_round(total * 1000) / 1000)
        stored_daily = self.device.get_store_value("external_daily_consumption_kwh")
        daily = (stored_daily if stored_daily is not None else 0) + increment
        await self.device.set_store_value("external_daily_consumption_kwh", daily)
        if self.device.has_capability("adlar_external_energy_daily"):
            self.device.set_capability_value("adlar_external_energy_daily", js_round(daily * 1000000) / 1000000)

    def _start_energy_tracking_interval(self) -> None:
        def tick() -> None:
            node_compat.spawn(self.update_intelligent_power_measurement(), lambda err: self._logger(
                "EnergyTrackingService: Error in energy tracking interval:", err))

        self._energy_tracking_interval = self.device.homey.set_interval(tick, DC["ENERGY_TRACKING_INTERVAL_MS"])
        self._logger("EnergyTrackingService: Started energy tracking interval")

    def _stop_energy_tracking_interval(self) -> None:
        if self._energy_tracking_interval:
            self.device.homey.clear_interval(self._energy_tracking_interval)
            self._energy_tracking_interval = None
            self._logger("EnergyTrackingService: Stopped energy tracking interval")

    def _schedule_midnight_reset(self, from_: datetime | None = None) -> None:
        """Reset om lokale middernacht; na elke reset opnieuw gepland (dagen van 23 of 25 uur)."""
        if self._daily_reset_timeout:
            self.device.homey.clear_timeout(self._daily_reset_timeout)
            self._daily_reset_timeout = None
        time_zone = resolve_homey_timezone(self.device.homey)
        midnight = next_local_midnight(from_ or datetime.fromtimestamp(node_compat.now_ms() / 1000, tz=UTC),
                                       time_zone)
        ms_until = max(0, midnight.timestamp() * 1000 - node_compat.now_ms())
        self._logger(f"EnergyTrackingService: Scheduling midnight reset in {js_round(ms_until / 60000)} minutes "
                     f"({time_zone})")

        def fire() -> None:
            self._daily_reset_timeout = None
            node_compat.spawn(self._perform_daily_reset(), lambda err: self._logger(
                "EnergyTrackingService: Error in daily reset timeout:", err))
            self._schedule_midnight_reset(midnight)

        self._daily_reset_timeout = self.device.homey.set_timeout(fire, ms_until)

    async def _perform_daily_reset(self, timestamp: float | None = None) -> None:
        day = self._local_day(node_compat.now_ms() if timestamp is None else timestamp)
        if self.device.get_store_value("energy_tracking_day") == day:
            return
        self._logger("EnergyTrackingService: Performing daily reset at midnight")
        try:
            if self.device.has_capability("adlar_external_energy_daily"):
                self.device.set_capability_value("adlar_external_energy_daily", 0)
                await self.device.set_store_value("external_daily_consumption_kwh", 0)
            if self.device.has_capability("meter_power.power_consumption"):
                self.device.set_capability_value("meter_power.power_consumption", 0)
            await self.device.set_store_value("daily_consumption_kwh", 0)
            self.reset_daily_cost()
            saved_optimizer = self.device.get_store_value("energy_optimizer_state")
            if isinstance(saved_optimizer, dict):
                await self.device.set_store_value("energy_optimizer_state", {
                    **saved_optimizer, "accumulatedDailyCost": 0, "lastEnergyTotal": 0})
            if self.device.has_capability("adlar_energy_cost_daily"):
                self.device.set_capability_value("adlar_energy_cost_daily", 0)
                await self.device.set_store_value("daily_cost_cache", 0)
            await self.device.set_store_value("hourly_cost_cache", 0)
            await self.device.set_store_value("energy_tracking_day", day)
            self._logger("EnergyTrackingService: Daily reset completed")
        except Exception as err:  # noqa: BLE001
            self._logger("EnergyTrackingService: Error during daily reset:", err)

    async def set_connection_state(self, connected: bool) -> None:
        """Verbindingsstatus van de warmtepomp; een externe meting blijft bruikbaar als die offline is."""
        if (self._is_device_connected != connected and self._last_power_measurement
                and self._last_power_measurement.get("source") == "internal"):
            self._last_power_measurement = None
        self._is_device_connected = connected
        await self.update_intelligent_power_measurement()

    async def receive_external_power_data(self, power_value: float) -> None:
        if not _finite(power_value) or power_value < 0:
            raise ValueError("External power must be a finite non-negative number of watts")
        self._last_external_power_update = node_compat.now_ms()
        try:
            if self.device.has_capability("adlar_external_power"):
                self.device.set_capability_value("adlar_external_power", power_value)
                self._logger(f"EnergyTrackingService: External power data received: {js_str(power_value)}W")
                if self.device.has_capability("defrost_active_power"):
                    defrosting = js_or(self.device.get_capability_value("adlar_state_defrost_state"), False)
                    self.device.set_capability_value("defrost_active_power", power_value if defrosting else 0)
                await self.update_intelligent_power_measurement()
        except Exception as err:  # noqa: BLE001
            self._logger("EnergyTrackingService: Error receiving external power data:", err)

    async def initialize(self) -> None:
        if self._is_enabled:
            return
        self._is_enabled = True
        self._last_power_measurement = None
        await self._initialize_energy_tracking()
        self._start_energy_tracking_interval()
        self._schedule_midnight_reset()
        await self.update_intelligent_power_measurement()
        self._logger("EnergyTrackingService: Always-on measured energy tracking initialized")

    async def on_settings(self, old_settings: dict, new_settings: dict, changed_keys: list[str]) -> None:
        """Meten staat altijd aan; weergave-instellingen zetten de energieboekhouding niet uit."""

    def destroy(self) -> None:
        self._logger("EnergyTrackingService: Destroying service")
        self._is_enabled = False
        self._power_threshold_monitor.reset()
        self._last_power_measurement = None
        self._stop_energy_tracking_interval()
        if self._daily_reset_timeout:
            self.device.homey.clear_timeout(self._daily_reset_timeout)
            self._daily_reset_timeout = None
        self._logger("EnergyTrackingService: Service destroyed - all timers cleared")

    def set_energy_price_optimizer(self, optimizer: Any) -> None:
        self._energy_price_optimizer = optimizer
        self._logger("EnergyTrackingService: EnergyPriceOptimizer injected")

    def reset_daily_cost(self) -> None:
        if self._energy_price_optimizer:
            self._energy_price_optimizer.reset_daily_cost()
            self._logger("EnergyTrackingService: Daily cost reset delegated to EnergyPriceOptimizer")
