"""Port van het COP-deel van drivers/intelligent-heat-pump/device.ts: COP, SCOP, rolling COP, idle-perioden,
externe invoer en de ontdooistatistiek over 24 uur.

Een mixin voor het Tuya-device. Vervallen: de debugmethoden die alleen loggen (debugCOPCapabilityStatus,
debugDailyCOPIssue, debugExternalEnergyAccumulation, logDataAvailabilityForMethods, logCOPMethodSelection,
logCOPCalculationResult). Ze loggen in Homey alleen met DEBUG_LEVEL, dat standaard uit staat.

Opslag (3.16.3/3.16.4): elk geldig rolling-COP-punt wordt direct en op volgorde opgeslagen, vóór de COP getoond
wordt; de SCOP-uurmetingen gaan gebundeld na één minuut. Een mislukte schrijfactie wordt opnieuw geprobeerd.

De 24-uurs ontdooistatistiek gebruikt `Defrost24hCounter` (lib/shared, ook door de Modbus-driver gebruikt); dezelfde
store-sleutel en dezelfde afronding als device.ts.
"""
from __future__ import annotations

import asyncio
import math
import os
from collections.abc import Awaitable
from typing import Any, Literal

from ...lib.shared import node_compat
from ...lib.shared.cop_diagnostics import describe_cop
from ...lib.shared.defrost_24h_counter import Defrost24hCounter
from ...lib.shared.js_compat import js_round, js_to_fixed_str
from ...lib.shared.services.cop_calculator import COPCalculator
from ...lib.shared.services.rolling_cop_calculator import RollingCOPCalculator
from ...lib.shared.utils.cop_method_display import format_cop_method_display
from ...lib.shared.utils.external_value_age import is_external_value_fresh
from ...lib.tuya.constants_data import DEVICE_CONSTANTS
from ...lib.tuya.services.scop_calculator import SCOPCalculator

DEFROST_24H_STORE_KEY = "defrost_24h_history"
COP_CHANGE_THRESHOLD = 0.3
ROLLING_UPDATE_MS = 5 * 60 * 1000
COP_SAVE_DELAY_MS = 60 * 1000

COPStoreKey = Literal["rolling_cop_data", "scop_daily_data"]


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class _RollingDevice:
    """Het `device`-object van de rolling-COP-calculator (flowkaarten en capabilities)."""

    def __init__(self, device: Any) -> None:
        self._device = device

    async def trigger_flow_card(self, card_id: str, tokens: dict, state: dict | None = None) -> None:
        await self._device.trigger_flow_card(card_id, tokens, state or {})

    def get_capability_value(self, capability: str) -> Any:
        return self._device.get_capability_value(capability)


class TuyaCOPMixin:
    """Verwacht de methoden van HomeyDevice en `trigger_flow_card`."""

    def _init_cop_state(self) -> None:
        self.cop_settings: dict | None = None
        self.cop_diagnostic: dict | None = None
        self.scop_calculator: SCOPCalculator | None = None
        self.rolling_cop_calculator: RollingCOPCalculator | None = None
        self._cop_calculation_interval: Any = None
        self._scop_update_interval: Any = None
        self._idle_check_interval: Any = None
        self._defrost24h_refresh_interval: Any = None
        self._last_rolling_cop_update = 0
        self._last_cop_data_point_time = 0
        self._compressor_state_history: list[dict] = []
        self._last_cop_outlier_status = False
        self._last_cop_value: float = 0
        self.defrost24h = Defrost24hCounter()
        self._stopping = False
        self._rolling_cop_write: asyncio.Future | None = None
        self._pending_cop_data: set[str] = set()
        self._cop_save_timeout: Any = None
        self._cop_save_in_progress: asyncio.Task | None = None

    # ── Logboek per categorie (DEBUG_LEVEL, zoals device.ts) ───────────────────

    @staticmethod
    def _should_log(category: str) -> bool:
        if os.environ.get("DEBUG") == "1" and not os.environ.get("DEBUG_LEVEL"):
            level = "core"
        else:
            level = os.environ.get("DEBUG_LEVEL") or "none"
        if level in ("all", category):
            return True
        return level == "cop" and category in ("cop", "scop", "energy")

    def _category_log(self, category: str, *args: Any) -> None:
        if self._should_log(category):
            self.log(*args)

    def get_rolling_cop_calculator(self) -> RollingCOPCalculator | None:
        return self.rolling_cop_calculator

    # ── SCOP ───────────────────────────────────────────────────────────────────

    def _scop_status_message(self, status_key: str) -> str:
        text = self.homey.__(f"scop_status.{status_key}")
        return text if text and text != f"scop_status.{status_key}" else status_key

    def _add_cop_measurement_to_scop(self, cop_result: dict, combined: dict) -> None:
        if self._stopping or not self.scop_calculator or not self.has_capability("adlar_scop"):
            return
        try:
            method = cop_result["method"]
            method = {"power_estimation": "power_module", "insufficient_data": "temperature_difference"}.get(method,
                                                                                                          method)
            measurement = {
                "cop": cop_result["cop"], "method": method, "timestamp": node_compat.now_ms(),
                "ambientTemperature": combined.get("ambientTemperature") or 10,
                "loadRatio": self._estimate_load_ratio(combined), "confidence": cop_result["confidence"],
            }
            # De COP draait elke 30 s; SCOP houdt de eerste geldige meting per UTC-uur
            if not self.scop_calculator.add_cop_measurement(measurement):
                return
            self._schedule_cop_data_save("scop_daily_data")
            self._write_scop_result("📊 SCOP updated")
        except Exception as err:  # noqa: BLE001
            self.error("Failed to add COP measurement to SCOP calculator:", err)

    def _write_scop_result(self, label: str) -> None:
        result = self.scop_calculator.calculate_scop()
        if result:
            rounded = js_round(result["scop"] * 10) / 10
            self.set_capability_value("adlar_scop", rounded)
            self.set_capability_value("adlar_scop_quality", result["dataQuality"])
            self._category_log("scop", f"{label}: {rounded} (confidence: {result['confidence']}, "
                                       f"coverage: {js_round(result['seasonalCoverage'] * 100)}%)")
        else:
            self.set_capability_value("adlar_scop_quality", self._scop_status_message("insufficient_data"))
            self._category_log("scop", "📊 SCOP: Insufficient seasonal data for calculation")

    @staticmethod
    def _estimate_load_ratio(data: dict) -> float:
        frequency = data.get("compressorFrequency")
        if frequency and frequency > 0:
            base = min(frequency / 120, 1.0)
            ambient = data.get("ambientTemperature")
            if ambient is not None:
                adjustment = 0.2 if ambient < 0 else 0.1 if ambient < 5 else 0
                return min(base + adjustment, 1.0)
            return base
        return 0.5

    def _start_scop_update_interval(self) -> None:
        def update() -> None:
            try:
                self._update_scop_capabilities()
            except Exception as err:  # noqa: BLE001
                self.error("Error during SCOP update:", err)

        self._scop_update_interval = self.homey.set_interval(update, DEVICE_CONSTANTS["SCOP_CALCULATION_INTERVAL_MS"])
        self.log("Started SCOP update interval (daily)")

    def _update_scop_capabilities(self) -> None:
        if not self.scop_calculator or not self.has_capability("adlar_scop"):
            return
        try:
            self._write_scop_result("📊 SCOP daily update")
        except Exception as err:  # noqa: BLE001
            self.error("Failed to update SCOP capabilities:", err)

    # ── Rolling COP ────────────────────────────────────────────────────────────

    async def _initialize_rolling_cop(self) -> None:
        try:
            self.rolling_cop_calculator = RollingCOPCalculator({
                "timeWindow": 24 * 60, "minDataPoints": 12, "weightingMethod": "runtime_weighted",
                "trendSensitivity": 0.15, "logger": self.log, "device": _RollingDevice(self),
            })
            saved = self.get_store_value("rolling_cop_data")
            if saved:
                try:
                    self.rolling_cop_calculator.import_data(saved)
                    self._category_log("cop", "📈 Rolling COP data restored from device store")
                except Exception as err:  # noqa: BLE001
                    self._category_log("cop", "No rolling COP data to restore:", err)
            self._category_log("cop", "📈 Rolling COP calculator initialized")
        except Exception as err:  # noqa: BLE001
            self.error("Failed to initialize rolling COP calculator:", err)

    def _save_rolling_cop_data(self) -> Awaitable[bool]:
        """Schrijfacties op volgorde, elk met een eigen kopie: een oudere stand overschrijft nooit een nieuwere."""
        data = self.rolling_cop_calculator.export_data() if self.rolling_cop_calculator else None
        if not data:
            return self._rolling_cop_write if self._rolling_cop_write is not None else _resolved(True)
        snapshot = {"dataPoints": list(data["dataPoints"])}
        previous = self._rolling_cop_write

        async def write() -> bool:
            if previous is not None:
                await asyncio.wait({previous})
            try:
                await self.set_store_value("rolling_cop_data", snapshot)
                self._pending_cop_data.discard("rolling_cop_data")
                return True
            except Exception as err:  # noqa: BLE001
                self.error("Failed to save rolling_cop_data:", err)
                self._schedule_cop_data_save("rolling_cop_data")
                return False

        self._rolling_cop_write = asyncio.ensure_future(write())
        return self._rolling_cop_write

    def _schedule_cop_data_save(self, key: COPStoreKey | None = None) -> None:
        if key:
            self._pending_cop_data.add(key)
        if self._stopping or self._cop_save_timeout or self._cop_save_in_progress or not self._pending_cop_data:
            return

        # SCOP-uurmetingen bundelen en mislukte schrijfacties opnieuw proberen zolang de app draait
        def fire() -> None:
            self._cop_save_timeout = None

            async def run() -> None:
                try:
                    await self._save_pending_cop_data()
                finally:
                    self._cop_save_in_progress = None
                    self._schedule_cop_data_save()

            self._cop_save_in_progress = self.homey.spawn(run())

        self._cop_save_timeout = self.homey.set_timeout(fire, COP_SAVE_DELAY_MS)

    async def _save_pending_cop_data(self) -> None:
        pending = list(self._pending_cop_data)
        self._pending_cop_data.clear()

        async def save(key: str) -> None:
            if key == "rolling_cop_data":
                await self._save_rolling_cop_data()
                return
            try:
                if self.scop_calculator:
                    await self.set_store_value(key, self.scop_calculator.export_data())
            except Exception as err:  # noqa: BLE001
                self._pending_cop_data.add(key)
                self.error(f"Failed to save {key}:", err)

        await asyncio.gather(*(save(key) for key in pending))

    async def _add_cop_measurement_to_rolling(self, cop_result: dict, combined: dict) -> bool:
        if self._stopping or not self.rolling_cop_calculator:
            return False
        try:
            cop = cop_result.get("cop")
            if not cop or cop <= 0 or not math.isfinite(cop):
                self._category_log("cop", "⚠️ Rolling COP: Skipping sample — invalid COP value", cop)
                return False
            point = {
                "timestamp": node_compat.now_ms(), "cop": cop, "method": cop_result["method"],
                "confidence": cop_result["confidence"], "electricalPower": combined.get("electricalPower"),
                "thermalOutput": (cop_result.get("calculationDetails") or {}).get("thermalOutput"),
                "ambientTemperature": combined.get("ambientTemperature"),
                "compressorRuntime": self._get_compressor_runtime(),
            }
            self.rolling_cop_calculator.add_data_point(point)
            self._last_cop_data_point_time = point["timestamp"]
            saved = await self._save_rolling_cop_data()
            if not saved or self._stopping:
                return False
            total = len(self.rolling_cop_calculator.export_data()["dataPoints"])
            self._category_log("cop", "📈 Rolling COP: Added data point with COP", cop, f"(total points: {total})")
            return True
        except Exception as err:  # noqa: BLE001
            self.error("Failed to add COP measurement to rolling calculator:", err)
            return False

    async def _settle_cop_writes(self) -> None:
        """Bij afsluiten: lopende en openstaande schrijfacties afmaken."""
        for task in (self._cop_save_in_progress, self._rolling_cop_write):
            if task is not None:
                await asyncio.wait({task})
        await self._save_pending_cop_data()

    def _cancel_cop_save_timeout(self) -> None:
        if self._cop_save_timeout:
            self.homey.clear_timeout(self._cop_save_timeout)
            self._cop_save_timeout = None

    def _trend_text(self, trend_key: str) -> str:
        return self.homey.__(f"trend_descriptions.{trend_key}")

    def force_refresh_trend_capability(self) -> None:
        try:
            if not self.has_capability("adlar_cop_trend"):
                self._category_log("cop", "⚠️ adlar_cop_trend capability not available")
                return
            analysis = self.rolling_cop_calculator.get_trend_analysis(24) if self.rolling_cop_calculator else None
            key = analysis["trendKey"] if analysis else "stable"
            self.set_capability_value("adlar_cop_trend", self._trend_text(key))
        except Exception as err:  # noqa: BLE001
            self.error("Failed to force refresh trend capability:", err)

    def _update_rolling_cop_capabilities(self) -> None:
        calc = self.rolling_cop_calculator
        if not calc:
            return
        try:
            daily = calc.get_daily_cop_with_idle_awareness() or calc.get_daily_cop()
            diagnostics = calc.get_diagnostic_info()
            if daily and self.has_capability("adlar_cop_daily"):
                self.set_capability_value("adlar_cop_daily", daily["averageCOP"])
                self._category_log("cop", "📅 Daily COP updated:", daily["averageCOP"])
            elif not daily:
                if self.has_capability("adlar_cop_daily"):
                    self.set_capability_value("adlar_cop_daily", None)
                reason = (f"idle ratio: {js_to_fixed_str(diagnostics['idleRatio'] * 100, 1)}%, data age: "
                          f"{js_to_fixed_str(diagnostics['dataFreshness'], 1)}h") if diagnostics \
                    else "no data points in rolling window"
                self._category_log("cop", f"⚠️ Daily COP set to null - {reason}")

            weekly = calc.get_weekly_cop()
            if weekly and self.has_capability("adlar_cop_weekly"):
                self.set_capability_value("adlar_cop_weekly", weekly["averageCOP"])
            monthly = calc.get_monthly_cop()
            if monthly and self.has_capability("adlar_cop_monthly"):
                self.set_capability_value("adlar_cop_monthly", monthly["averageCOP"])

            calc.check_and_trigger_cop_changes(daily["averageCOP"] if daily else None,
                                               monthly["averageCOP"] if monthly else None)

            trend = calc.get_trend_analysis(24)
            if trend and self.has_capability("adlar_cop_trend"):
                self.set_capability_value("adlar_cop_trend", self._trend_text(trend["trendKey"]))
        except Exception as err:  # noqa: BLE001
            self.error("Failed to update rolling COP capabilities:", err)

    def _get_compressor_runtime(self) -> int:
        """Looptijd van de compressor in de laatste 30 minuten (0–30)."""
        state = self.get_capability_value("adlar_state_compressor_state")
        now = node_compat.now_ms()
        history = self._compressor_state_history
        if not history or history[-1]["running"] != state:
            history.append({"timestamp": now, "running": state})
            cutoff = now - 48 * 60 * 60 * 1000
            self._compressor_state_history = history = [e for e in history if e["timestamp"] >= cutoff]
        period_start = now - 30 * 60 * 1000
        minutes = 0.0
        for i in range(len(history) - 1, -1, -1):
            entry = history[i]
            if entry["timestamp"] < period_start:
                break
            end = history[i + 1]["timestamp"] if i + 1 < len(history) else now
            duration = (end - max(entry["timestamp"], period_start)) / 60000
            if entry["running"] and duration > 0:
                minutes += duration
        return js_round(max(0, min(30, minutes)))

    # ── Idle-perioden ──────────────────────────────────────────────────────────

    def _start_idle_monitoring(self) -> None:
        def check() -> None:
            self.homey.spawn(self._idle_tracking_safely())

        self._idle_check_interval = self.homey.set_interval(check, 30 * 60 * 1000)
        self.log("Started idle period monitoring (30 minute intervals)")

    async def _idle_tracking_safely(self) -> None:
        try:
            await self._handle_idle_period_tracking()
        except Exception as err:  # noqa: BLE001
            self.error("Error during idle period tracking:", err)

    def _stop_idle_monitoring(self) -> None:
        if self._idle_check_interval:
            self.homey.clear_interval(self._idle_check_interval)
            self._idle_check_interval = None
            self.log("Stopped idle period monitoring")

    async def _handle_idle_period_tracking(self) -> None:
        if self._stopping or not self.rolling_cop_calculator:
            return
        now = node_compat.now_ms()
        since_last = now - self._last_cop_data_point_time if self._last_cop_data_point_time > 0 else 0
        if not self.get_capability_value("adlar_state_compressor_state") and since_last > 60 * 60 * 1000:
            self.rolling_cop_calculator.add_data_point({
                "timestamp": now, "cop": 0, "method": "idle_period", "confidence": "high",
                "compressorRuntime": 0, "electricalPower": self._get_idle_power_consumption(),
                "isIdlePeriod": True,
            })
            self._last_cop_data_point_time = now
            if not await self._save_rolling_cop_data() or self._stopping:
                return
            self._category_log("cop", "🕒 Added idle period data point (COP: 0) - compressor idle for > 1 hour")
            self._update_rolling_cop_capabilities()

    def _get_idle_power_consumption(self) -> float:
        power = self.get_capability_value("measure_power")
        if power and power < 500:
            return power
        return 50  # pompen, regeling en elektronica

    # ── Externe invoer ─────────────────────────────────────────────────────────

    def _get_external_device_data(self) -> dict:
        data: dict = {}
        power = self.get_capability_value("adlar_external_power") if self.has_capability(
            "adlar_external_power") else None
        if _is_number(power) and not math.isnan(power) and power > 0:
            data["electricalPower"] = power
        for capability, key in (("adlar_external_flow", "waterFlowRate"),
                                ("adlar_external_ambient", "ambientTemperature")):
            value = self.get_capability_value(capability) if self.has_capability(capability) else None
            if _is_number(value) and not math.isnan(value):
                data[key] = value
        return data

    async def _expire_stale_external_ambient(self) -> None:
        """Geen buitentemperatuur via de flowkaart binnen het uur: terug naar de sensor van de warmtepomp."""
        if not self.has_capability("adlar_external_ambient"):
            return
        if self.get_capability_value("adlar_external_ambient") is None:
            return
        timestamp = self.get_store_value("external_outdoor_temp_timestamp")
        if is_external_value_fresh(timestamp, node_compat.now_ms(), DEVICE_CONSTANTS["EXTERNAL_DATA_TTL_MS"]):
            return
        self.set_capability_value("adlar_external_ambient", None)
        self.log("External ambient expired (TTL 1h), building model/COP revert to the heat pump ambient sensor")

    async def reset_external_energy_total(self) -> None:
        if not self.has_capability("adlar_external_energy_total"):
            self._category_log("cop", "⚠️ External energy total capability not available")
            return
        self.set_capability_value("adlar_external_energy_total", 0)
        self.homey.set_timeout(lambda: self.homey.spawn(
            self._clear_setting("reset_external_energy_total", "Failed to clear reset setting:")), 1000)

    async def reset_external_energy_daily(self) -> None:
        self.log("🔄 Resetting external energy daily counter...")
        if not self.has_capability("adlar_external_energy_daily"):
            self.log("⚠️ External energy daily capability not available")
            return
        self.set_capability_value("adlar_external_energy_daily", 0)
        await self.set_store_value("external_daily_consumption_kwh", 0)
        self.log("✅ External energy daily reset to 0.000 kWh")
        self.homey.set_timeout(lambda: self.homey.spawn(
            self._clear_setting("reset_external_energy_daily", "Failed to clear daily reset setting:")), 1000)

    async def _clear_setting(self, key: str, failure: str) -> None:
        try:
            await self.set_settings({key: False})
        except Exception as err:  # noqa: BLE001
            self.error(failure, err)

    def get_cop_diagnostic(self) -> dict | None:
        """`getCOPDiagnostic`: de diagnose van de laatste COP-berekening; geen als COP uitstaat."""
        if self.cop_settings is not None and self.cop_settings.get("enableCOP") is False:
            return None
        return self.cop_diagnostic

    # ── Starten en stoppen ─────────────────────────────────────────────────────

    def _load_cop_settings(self) -> None:
        settings = self.get_settings()
        self.cop_settings = {
            "enableCOP": settings.get("cop_calculation_enabled") is not False,
            "calculationMethod": settings.get("cop_calculation_method") or "auto",
            "enableOutlierDetection": settings.get("cop_outlier_detection_enabled") is not False,
            "customOutlierThresholds": {
                "minCOP": settings.get("cop_min_threshold") or DEVICE_CONSTANTS["MIN_VALID_COP"],
                "maxCOP": settings.get("cop_max_threshold") or DEVICE_CONSTANTS["MAX_VALID_COP"],
            },
        }

    def _restore_scop_data(self) -> None:
        saved = self.get_store_value("scop_daily_data")
        if saved and self.scop_calculator:
            try:
                self.scop_calculator.import_data(saved)
            except Exception as err:  # noqa: BLE001
                self._category_log("scop", "No SCOP data to restore:", err)

    async def _initialize_cop(self) -> None:  # noqa: C901, PLR0912 - volgt initializeCOP
        try:
            self.scop_calculator = SCOPCalculator(self.homey)
            self._restore_scop_data()
            if self.has_capability("adlar_scop_quality"):
                self.set_capability_value("adlar_scop_quality", self._scop_status_message("initializing"))

            self._load_cop_settings()

            if self.has_capability("adlar_cop"):
                if self.cop_settings["enableCOP"]:
                    self._start_cop_calculation_interval()
                    self._start_idle_monitoring()
                    if self.has_capability("adlar_scop_quality"):
                        self.set_capability_value("adlar_scop_quality", self._scop_status_message("collecting"))
                elif self.has_capability("adlar_scop_quality"):
                    disabled = self.homey.__("COP calculation disabled")
                    self.set_capability_value("adlar_scop_quality", disabled or "COP calculation disabled")

            if self.has_capability("adlar_scop") and self.scop_calculator:
                self._start_scop_update_interval()

            if self.has_capability("adlar_external_power"):
                self.set_capability_value("adlar_external_power", None)
            if self.has_capability("defrost_active_power"):
                self.set_capability_value("defrost_active_power", 0)

            # v2.9.14: 24-uurs ontdooitellers herstellen en bijhouden
            if self.has_capability("adlar_defrost_count_24h") or self.has_capability("adlar_defrost_minutes_24h"):
                self.defrost24h = Defrost24hCounter.restore(self.get_store_value(DEFROST_24H_STORE_KEY))
                self._update_defrost24h_capabilities()
                self._start_defrost24h_refresh()

            if self.has_capability("adlar_external_flow"):
                self.set_capability_value("adlar_external_flow", None)

            # Buitentemperatuur van de flowkaart terugzetten, maar alleen als die recent is
            if self.has_capability("adlar_external_ambient"):
                stored = self.get_store_value("external_outdoor_temp")
                stored_ts = self.get_store_value("external_outdoor_temp_timestamp")
                restorable = stored is not None and is_external_value_fresh(
                    stored_ts, node_compat.now_ms(), DEVICE_CONSTANTS["EXTERNAL_DATA_RESTORE_TTL_MS"])
                self.set_capability_value("adlar_external_ambient", stored if restorable else None)

            stored_indoor = self.get_store_value("external_indoor_temp")
            for capability in ("adlar_external_indoor_temperature", "measure_temperature.indoor"):
                if self.has_capability(capability):
                    self.set_capability_value(capability, stored_indoor)

            if self.has_capability("target_temperature.indoor") \
                    and self.get_capability_value("target_temperature.indoor") is None:
                self.set_capability_value("target_temperature.indoor", 20.0)
                self.log("Desired indoor temperature subcapability initialized with default: 20.0°C")

            if self.has_capability("adlar_external_energy_total"):
                total = self.get_store_value("external_cumulative_energy_kwh") or 0
                self.set_capability_value("adlar_external_energy_total", total)

            if self.has_capability("adlar_external_energy_daily") \
                    and self.get_capability_value("adlar_external_energy_daily") is None:
                self.set_capability_value("adlar_external_energy_daily", 0)
        except Exception as err:  # noqa: BLE001
            self.error("Error initializing COP system:", err)

    def _start_cop_calculation_interval(self) -> None:
        async def run() -> None:
            try:
                await self._expire_stale_external_ambient()
                await self._calculate_and_update_cop()
            except Exception as err:  # noqa: BLE001
                self.error("Error during COP calculation:", err)

        self._cop_calculation_interval = self.homey.set_interval(
            lambda: self.homey.spawn(run()), DEVICE_CONSTANTS["COP_CALCULATION_INTERVAL_MS"])
        self._category_log("cop", "Started COP calculation interval")

    def _stop_cop_calculation_interval(self) -> None:
        if self._cop_calculation_interval:
            self.homey.clear_interval(self._cop_calculation_interval)
            self._cop_calculation_interval = None

    def _stop_scop_update_interval(self) -> None:
        if self._scop_update_interval:
            self.homey.clear_interval(self._scop_update_interval)
            self._scop_update_interval = None

    # ── Ontdooien over 24 uur (v2.9.14) ────────────────────────────────────────

    def _record_defrost_event(self, duration_sec: float) -> None:
        self.defrost24h.record(duration_sec)
        node_compat.spawn(self.set_store_value(DEFROST_24H_STORE_KEY, self.defrost24h.get_events()),
                          lambda err: self.error("Failed to persist defrost_24h_history:", err))
        self._update_defrost24h_capabilities()

    def _update_defrost24h_capabilities(self) -> None:
        stats = self.defrost24h.get_stats()
        if self.has_capability("adlar_defrost_count_24h"):
            self.set_capability_value("adlar_defrost_count_24h", stats["count"])
        if self.has_capability("adlar_defrost_minutes_24h"):
            self.set_capability_value("adlar_defrost_minutes_24h", stats["minutes"])

    def _start_defrost24h_refresh(self) -> None:
        self._defrost24h_refresh_interval = self.homey.set_interval(self._update_defrost24h_capabilities,
                                                                    30 * 60 * 1000)

    def _stop_defrost24h_refresh(self) -> None:
        if self._defrost24h_refresh_interval:
            self.homey.clear_interval(self._defrost24h_refresh_interval)
            self._defrost24h_refresh_interval = None

    def update_defrost_active_power(self) -> None:
        """Bij ontdooien het externe vermogen tonen, anders 0."""
        if not self.has_capability("defrost_active_power"):
            return
        defrosting = self.get_capability_value("adlar_state_defrost_state") or False
        external = self.get_capability_value("adlar_external_power")
        self.set_capability_value("defrost_active_power", external if defrosting and external is not None else 0)

    # ── COP berekenen ──────────────────────────────────────────────────────────

    def _gather_device_data_sources(self) -> dict:
        data: dict = {}

        def number(capability: str) -> Any:
            if not self.has_capability(capability):
                return None
            value = self.get_capability_value(capability)
            return value if _is_number(value) else None

        power = number("measure_power")
        if power is not None and power > 0:
            data["electricalPower"] = power
        flow = number("measure_water")
        if flow is not None and flow > 0:
            data["waterFlowRate"] = flow
        for capability, key in (("measure_temperature.temp_top", "inletTemperature"),
                                ("measure_temperature.temp_bottom", "outletTemperature"),
                                ("measure_temperature.around_temp", "ambientTemperature"),
                                ("measure_frequency.compressor_strength", "compressorFrequency")):
            value = number(capability)
            if value is not None:
                data[key] = value
        if self.has_capability("adlar_state_defrost_state"):
            data["isDefrosting"] = bool(self.get_capability_value("adlar_state_defrost_state"))
        if self.has_capability("adlar_enum_mode"):
            mode = self.get_capability_value("adlar_enum_mode")
            if isinstance(mode, str):
                data["systemMode"] = mode
        return data

    def _cop_method_text(self, result: dict) -> str:
        return format_cop_method_display(result, self.homey.__)

    def _trigger(self, card_id: str, tokens: dict, state: dict | None = None) -> None:
        node_compat.spawn(self.trigger_flow_card(card_id, tokens, state or {}),
                          lambda err: self.error(f"Failed to trigger {card_id}:", err))

    async def _calculate_and_update_cop(self) -> None:  # noqa: C901 - volgt calculateAndUpdateCOP
        if self._stopping:
            return
        if not self.has_capability("adlar_cop") or not (self.cop_settings or {}).get("enableCOP"):
            self._category_log("cop", "❌ COP calculation skipped - capability not available or disabled")
            return
        try:
            # Externe waarden gaan voor die van het apparaat
            combined = {**self._gather_device_data_sources(), **self._get_external_device_data()}
            settings = self.cop_settings or {}
            config = {
                "forceMethod": settings.get("calculationMethod") or "auto",
                "enableOutlierDetection": settings.get("enableOutlierDetection") is not False,
                "customOutlierThresholds": settings.get("customOutlierThresholds") or {"minCOP": 0.5, "maxCOP": 8.0},
            }
            result = COPCalculator.calculate_cop(combined, config)
            self.cop_diagnostic = describe_cop(result, combined)

            if result["isOutlier"] and not self._last_cop_outlier_status:
                self._trigger("cop_outlier_detected", {
                    "outlier_cop": js_round(result["cop"] * 100) / 100,
                    "outlier_reason": result.get("outlierReason") or "Unknown reason",
                    "calculation_method": result["method"]})
            self._last_cop_outlier_status = result["isOutlier"]

            if result["cop"] > 0 and not result["isOutlier"]:
                # Homey kan herstarten zonder onUninit: eerst het punt bewaren, dan de COP tonen
                if not await self._add_cop_measurement_to_rolling(result, combined) or self._stopping:
                    return
                rounded = js_round(result["cop"] * 100) / 100
                self.set_capability_value("adlar_cop", rounded)
                if self._last_cop_value > 0 and abs(rounded - self._last_cop_value) >= COP_CHANGE_THRESHOLD:
                    delta = rounded - self._last_cop_value
                    self._trigger("cop_efficiency_changed", {
                        "current_cop": rounded, "previous_cop": self._last_cop_value,
                        "change": js_round(delta * 100) / 100, "calculation_method": result["method"],
                        "confidence_level": result["confidence"],
                    }, {"condition": "above" if delta > 0 else "below", "cop_value": rounded})
                self._last_cop_value = rounded
                self.set_capability_value("adlar_cop_method", self._cop_method_text(result))
                self._add_cop_measurement_to_scop(result, combined)
                now = node_compat.now_ms()
                if now - self._last_rolling_cop_update >= ROLLING_UPDATE_MS:
                    self._update_rolling_cop_capabilities()
                    self._last_rolling_cop_update = now
            elif result["isOutlier"]:
                # Een ontbrekende meting is geen gemeten nul
                self.set_capability_value("adlar_cop", None)
                self.set_capability_value("adlar_cop_method", self._cop_method_text(result))
                if self.has_capability("adlar_cop"):
                    self._trigger("cop_outlier_detected", {
                        "outlier_cop": result["cop"],
                        "outlier_reason": result.get("outlierReason") or "Unknown reason",
                        "calculation_method": result["method"]})
            else:
                # Een expliciete nul in rust blijft; een mislukte meting is onbekend
                self.set_capability_value("adlar_cop", self.cop_diagnostic["acceptedCOP"])
                self.set_capability_value("adlar_cop_method", self._cop_method_text(result))

            self._check_cop_efficiency_triggers(result)
        except Exception as err:  # noqa: BLE001
            self.error("❌ Error calculating COP:", err)

    def _check_cop_efficiency_triggers(self, result: dict) -> None:
        """Na het zetten van adlar_cop: de vorige waarde is dan al de nieuwe (zoals device.ts)."""
        cop = result.get("cop")
        if not cop or cop <= 0 or result.get("isOutlier"):
            return
        previous = self.get_capability_value("adlar_cop") or 0
        if abs(cop - previous) > 0.5 and previous > 0:
            if cop >= 4.0:
                condition, threshold = "above", 4.0
            elif cop < 3.0:
                condition, threshold = "below", 3.0
            else:
                condition, threshold = ("above" if cop > previous else "below"), 3.0
            self._trigger("cop_efficiency_changed", {
                "current_cop": cop, "threshold_cop": threshold, "calculation_method": result["method"],
                "confidence_level": result["confidence"],
            }, {"condition": condition, "cop_value": cop})

    # ── Opruimen ───────────────────────────────────────────────────────────────

    def _stop_cop_timers(self) -> None:
        self._stop_cop_calculation_interval()
        self._stop_idle_monitoring()
        self._stop_defrost24h_refresh()
        self._stop_scop_update_interval()
        self._cancel_cop_save_timeout()

    def _release_cop_calculators(self) -> None:
        if self.scop_calculator:
            try:
                self.scop_calculator.destroy()
            except Exception as err:  # noqa: BLE001
                self.error("Error destroying SCOP calculator:", err)
            self.scop_calculator = None
        if self.rolling_cop_calculator:
            try:
                self.rolling_cop_calculator.destroy()
                self.log("Rolling COP calculator destroyed - memory released")
            except Exception as err:  # noqa: BLE001
                self.error("Error destroying Rolling COP calculator:", err)
            self.rolling_cop_calculator = None


async def _resolved(value: bool) -> bool:
    return value
