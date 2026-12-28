"""Port van drivers/intelligent-heat-pump/device.ts — de Tuya-warmtepomp (Aurora I/II via Tuya local).

Het COP-deel staat in cop.py, de DPS-verwerking in dps.py.

Vervallen:
- de terugval op een tweede, directe tuyapi-verbinding (besluit G, docs/plan.md);
- live-widget, info-instellingen en log_level (zoals bij Modbus);
- de dashboard-HTTP-server en dashboard_port: het dashboarddevice blijft; de acties komen met de koppeling per driver;
- de hernoem-migraties van oude Homey-apparaten (adlar_connection_status van enum naar tekst,
  adlar_countdowntimer naar adlar_firmware_mcu, de oude stooklijn-capabilities): de port kent zulke apparaten niet.

Anders dan in Homey:
- de migraties die een capability toevoegen, voegen geen capability toe die handleOptionalCapabilities direct daarna
  weer zou verwijderen; het eindresultaat is gelijk, zonder entiteiten die bij elke start komen en gaan;
- de prijsdrempels: zoals bij Modbus begint elk apparaat als een nieuw gekoppeld Homey-apparaat (automatisch);
- wat onSettings in Homey als melding teruggeeft, komt in het logboek.
"""
from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime
from typing import Any

from ...homey.device import HomeyDevice, SettingsError
from ...lib.shared import node_compat
from ...lib.shared.adaptive.building_model_learner import BuildingModelLearner
from ...lib.shared.adaptive.price_threshold_mode_migration import (
    PRICE_THRESHOLD_MIGRATION_FLAG,
    use_auto_thresholds_for_new_device,
)
from ...lib.shared.adaptive.setpoint_range import (
    SETPOINT_RANGE_MIN_GAP,
    is_setpoint_range_valid,
    resolve_max_setpoint,
)
from ...lib.shared.error_types import TuyaErrorCategorizer
from ...lib.shared.js_compat import js_round, js_str
from ...lib.shared.utils.time_format import format_hour_minute, next_local_midnight, resolve_homey_timezone
from ...lib.tuya.constants_data import DEVICE_CONSTANTS
from ...lib.tuya.definitions.adlar_mapping import ALL_CAPABILITIES
from ...lib.tuya.indoor_temperature_capabilities import (
    INDOOR_MEASUREMENT_CAPABILITIES,
    INDOOR_TARGET_CAPABILITIES,
    STORE_KEY_EXTERNAL_INDOOR_TEMP,
    is_received_indoor_temperature,
    keep_indoor_measurement,
    keep_indoor_target,
)
from ...lib.tuya.services.dashboard_device import TuyaDashboardDevice
from ...lib.tuya.services.service_coordinator import ServiceCoordinator
from .app_cards import register_app_flow_cards
from .capabilities_data import CAPABILITIES
from .cop import TuyaCOPMixin
from .dps import TuyaDpsMixin

DRIVER_CAPABILITIES = list(CAPABILITIES)
# Instelbaar volgens het manifest (capabilitiesOptions en de eigen capabilities van de app)
SETTABLE_CAPABILITIES = [cap for cap, entry in CAPABILITIES.items() if entry["setable"]]

CONNECTION_DIAGNOSTIC_CAPABILITIES = ["adlar_daily_disconnect_count", "adlar_zombie_detections_daily",
                                      "adlar_connection_diagnostics"]
WEATHER_FORECAST_DEFAULTS = {"adlar_forecast_advice": "N/A", "adlar_optimal_delay": 0,
                             "adlar_forecast_cop_correction": 0}
ENERGY_PRICE_CAPABILITIES = [
    "energy_prices_data", "adlar_energy_price_current", "adlar_energy_price_next", "adlar_energy_price_category",
    "adlar_energy_cost_hourly", "adlar_energy_cost_daily", "adlar_price_forecast_4h", "adlar_price_forecast_24h",
    "adlar_cheapest_block_start", "adlar_price_savings_potential",
]
PRICE_DEFAULTS = {"energy_prices_data": "{}", "adlar_price_forecast_24h": 0, "adlar_price_forecast_4h": 0,
                  "adlar_price_savings_potential": 0, "adlar_cheapest_block_start": "N/A"}

# handleOptionalCapabilities: (groep, capabilities)
POWER_CAPABILITIES = ["measure_power", "meter_power.power_consumption", "meter_power.electric_total",
                      "measure_current.cur_current", "measure_current.b_cur", "measure_current.c_cur",
                      "measure_voltage.voltage_current", "measure_voltage.bv", "measure_voltage.cv"]
SLIDER_CAPABILITIES = ["adlar_enum_volume_set", "adlar_enum_water_mode", "adlar_hotwater"]
COP_CAPABILITIES = ["adlar_cop", "adlar_cop_method", "adlar_external_power", "adlar_external_energy_total",
                    "adlar_external_energy_daily", "adlar_external_flow", "adlar_external_ambient", "adlar_scop",
                    "adlar_scop_quality", "adlar_cop_daily", "adlar_cop_weekly", "adlar_cop_monthly",
                    "adlar_cop_trend"]
CURVE_PICKER_CAPABILITIES = ["adlar_enum_capacity_set", "adlar_picker_countdown_set"]
BUILDING_MODEL_CAPABILITIES = ["adlar_building_c", "adlar_building_ua", "adlar_building_tau", "adlar_building_g",
                               "adlar_building_pint", "adlar_building_emitter_delay", "building_model_diagnostics",
                               "adlar_external_wind_speed", "adlar_external_solar_power",
                               "adlar_external_solar_radiation"]
BUILDING_INSIGHTS_CAPABILITIES = ["building_insight_insulation", "building_insight_preheating",
                                  "building_insight_thermal_storage", "building_insight_profile",
                                  "building_insights_diagnostics"]
ADAPTIVE_CONTROL_CAPABILITIES = ["adlar_simulated_target", "adaptive_control_diagnostics"]

# De migraties van onInit (capability, beginwaarde of None)
MIGRATION_CAPABILITIES: list[tuple[str, Any]] = [
    ("adlar_connection_status", None), ("adlar_firmware_mcu", None), ("adlar_sensor_capacity_set", None),
    ("adlar_picker_countdown_set", None), ("adlar_connection_active", None),
    ("adlar_external_indoor_temperature", None),
    *[(cap, None) for cap in ("adlar_building_c", "adlar_building_ua", "adlar_building_tau", "adlar_building_g",
                              "adlar_building_pint", "adlar_building_emitter_delay")],
    ("defrost_active_power", 0), ("adaptive_control_diagnostics", "{}"), ("cop_optimizer_diagnostics", "{}"),
    ("building_insight_insulation", ""), ("building_insight_preheating", ""),
    ("building_insight_thermal_storage", ""), ("building_insight_profile", ""),
    ("building_insights_diagnostics", "{}"),
    ("adlar_external_wind_speed", None), ("adlar_external_solar_power", None),
    ("adlar_external_solar_radiation", None),
    ("adlar_defrost_count_24h", 0), ("adlar_defrost_minutes_24h", 0),
    *[(cap, None) for cap in ("adlar_openmeteo_last_fetch", "adlar_last_outdoor_temp_received",
                              "adlar_last_wind_received", "adlar_last_solar_power_received",
                              "adlar_last_solar_radiation_received", "adlar_last_indoor_temp_received")],
    ("adlar_performance_score", None), ("measure_power.internal", None),
]

CREDENTIAL_KEYS = ("device_id", "local_key", "ip_address", "protocol_version")


class AdlarTuyaDevice(TuyaCOPMixin, TuyaDpsMixin, HomeyDevice):
    coordinator: ServiceCoordinator | None = None

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._init_cop_state()
        self._init_dps_state()
        self.dashboard_state: TuyaDashboardDevice | None = None
        self._connection_status_interval: Any = None
        self._daily_connection_reset_timeout: Any = None
        self._force_reconnect_reset_timer: Any = None
        self._shutdown_task: asyncio.Future | None = None

    # ── Levensloop ─────────────────────────────────────────────────────────────

    async def on_init(self) -> None:
        try:
            self.log("Device initializing:", self.get_name())
            await self._migrate_forgetting_factor()
            await self._use_auto_price_thresholds_once()
            await self._migrate_capabilities()

            try:
                await self.handle_optional_capabilities()
            except Exception as err:  # noqa: BLE001
                self.error("Failed to sync optional capabilities with feature settings:", err)

            self._register_capability_listeners()
            # app.ts initFlowCards: in de vertaallaag heeft elk device een eigen homey.flow (app_cards.py)
            register_app_flow_cards(self)

            self._register_dashboard()

            device_id = js_str(self.get_store_value("device_id") or "").strip()
            local_key = js_str(self.get_store_value("local_key") or "").strip()
            ip = js_str(self.get_store_value("ip_address") or "").strip()
            version = js_str(self.get_store_value("protocol_version") or "3.3").strip()
            if not device_id or not local_key:
                self.error("Tuya credentials missing: device_id or local_key not set.")
                self.set_unavailable("Missing Tuya credentials")
                return

            await self._start_compressor_tracker()
            dashboard = self.dashboard_state
            self.coordinator = ServiceCoordinator(
                device=self, logger=self.log,
                on_dashboard_data=(lambda dps: dashboard.receive(dps)) if dashboard else None,
                on_dashboard_connection=(lambda connected: dashboard.connection(connected)) if dashboard else None,
                create_link=getattr(self, "create_link", None))
            result = await self.coordinator.initialize({"id": device_id, "key": local_key, "ip": ip,
                                                        "version": version})
            if not result.success or result.failedServices:
                self.error("Service initialization issues:", {
                    "failedServices": result.failedServices, "errors": [str(e) for e in result.errors]})

            await self._update_flow_cards()
            await self._initialize_connection_status_tracking()
            await self._initialize_cop()
            await self._initialize_rolling_cop()
            self._update_rolling_cop_capabilities()  # de bewaarde gemiddelden meteen tonen, trend in de huidige taal
            self._schedule_daily_connection_reset()
            self.log("✅ Device initialization completed")
        except Exception as err:
            self.error("❌ Critical error during device initialization:", err)
            self.set_unavailable(f"Initialization failed: {err}")
            raise

    async def _use_auto_price_thresholds_once(self) -> None:
        if self.get_store_value(PRICE_THRESHOLD_MIGRATION_FLAG):
            return
        try:
            await use_auto_thresholds_for_new_device(self)
            self.log("New device: automatic price thresholds")
        except Exception as err:  # noqa: BLE001
            self.warn("Failed to set automatic price thresholds:", err)

    async def _migrate_forgetting_factor(self) -> None:
        stored = self.get_setting("building_model_forgetting_factor")
        replacement = BuildingModelLearner.forgetting_factor_migration(stored)
        if replacement is None:
            return
        try:
            await self.set_settings({"building_model_forgetting_factor": replacement})
            self.log(f"Migration v3.6.2: forgetting factor {stored} set to {replacement}")
        except Exception as err:  # noqa: BLE001
            self.warn("Migration v3.6.2: failed to update the forgetting factor:", err)

    async def _add(self, capability: str, value: Any = None, set_value: bool = False) -> None:
        try:
            await self.add_capability(capability)
            if set_value:
                self.set_capability_value(capability, value)
            self.log(f"Migration: Added {capability} capability")
        except Exception as err:  # noqa: BLE001
            self.error(f"Failed to add {capability} capability:", err)

    async def _remove(self, capability: str) -> None:
        try:
            await self.remove_capability(capability)
            self.log(f"🗑️ Removed {capability} capability")
        except Exception as err:  # noqa: BLE001
            self.error(f"Failed to remove {capability} capability:", err)

    async def _migrate_capabilities(self) -> None:
        settings = self.get_settings()
        await self._toggle_group(CONNECTION_DIAGNOSTIC_CAPABILITIES, settings.get("show_disconnect_diagnostic") is True)
        await self._toggle_weather_forecast(settings.get("enable_weather_forecast") is True)

        price_enabled = bool(settings.get("price_optimizer_enabled"))
        optional = self._optional_groups(settings)
        removed_later = {cap for caps, enabled in optional if not enabled for cap in caps}
        for capability, value in MIGRATION_CAPABILITIES:
            if not self.has_capability(capability) and capability not in removed_later:
                await self._add(capability, value, value is not None)
        for capability in ("measure_temperature.indoor", "target_temperature.indoor"):
            if not self.has_capability(capability) and capability not in removed_later:
                if capability == "measure_temperature.indoor":
                    legacy = self.get_capability_value("adlar_external_indoor_temperature")
                    await self._add(capability, legacy, True)
                else:
                    await self._add(capability, 21.0, True)
        for capability in ENERGY_PRICE_CAPABILITIES:
            if price_enabled and not self.has_capability(capability) and capability in PRICE_DEFAULTS \
                    and capability != "adlar_energy_price_current":
                if capability in ("energy_prices_data", "adlar_cheapest_block_start", "adlar_price_forecast_24h",
                                  "adlar_price_forecast_4h", "adlar_price_savings_potential"):
                    await self._add(capability, PRICE_DEFAULTS[capability], True)
            elif not price_enabled and self.has_capability(capability):
                await self._remove(capability)

    async def _toggle_group(self, capabilities: list[str], enabled: bool) -> None:
        for capability in capabilities:
            if enabled and not self.has_capability(capability):
                await self._add(capability)
            elif not enabled and self.has_capability(capability):
                await self._remove(capability)

    async def _toggle_weather_forecast(self, enabled: bool) -> None:
        for capability, default in WEATHER_FORECAST_DEFAULTS.items():
            if enabled and not self.has_capability(capability):
                await self._add(capability, default, True)
            elif not enabled and self.has_capability(capability):
                await self._remove(capability)

    # ── Optionele capabilities ─────────────────────────────────────────────────

    def _optional_groups(self, new_settings: dict | None = None) -> list[tuple[list[str], bool]]:
        new_settings = new_settings or {}

        def setting(key: str) -> Any:
            value = new_settings.get(key)
            return value if isinstance(value, bool) else self.get_setting(key)

        def default(value: Any, fallback: bool) -> bool:
            return fallback if value is None else bool(value)

        adaptive = default(setting("adaptive_control_enabled"), False)
        building_model = default(setting("building_model_enabled"), False)
        insights = default(setting("building_insights_enabled"), False)
        indoor_state = {
            "adaptiveControl": adaptive, "buildingModel": building_model, "buildingInsights": insights,
            "indoorTemperatureReceived": is_received_indoor_temperature(
                self.get_store_value(STORE_KEY_EXTERNAL_INDOOR_TEMP)),
        }
        return [
            (POWER_CAPABILITIES, default(setting("enable_power_measurements"), True)),
            (SLIDER_CAPABILITIES, default(setting("enable_slider_controls"), True)),
            (COP_CAPABILITIES, setting("cop_calculation_enabled") is not False),
            (CURVE_PICKER_CAPABILITIES, default(setting("enable_curve_controls"), False)),
            (BUILDING_MODEL_CAPABILITIES, building_model),
            (BUILDING_INSIGHTS_CAPABILITIES, insights),
            (ADAPTIVE_CONTROL_CAPABILITIES, adaptive),
            (list(INDOOR_MEASUREMENT_CAPABILITIES), keep_indoor_measurement(indoor_state)),
            (list(INDOOR_TARGET_CAPABILITIES), keep_indoor_target(indoor_state)),
        ]

    async def handle_optional_capabilities(self, new_settings: dict | None = None) -> None:
        for capabilities, enabled in self._optional_groups(new_settings):
            for capability in capabilities:
                try:
                    if enabled:
                        if not self.has_capability(capability):
                            await self.add_capability(capability)
                            self.log(f"Added optional capability: {capability}")
                        await self._set_capability_options_if_changed(capability, {"insights": True})
                    elif self.has_capability(capability):
                        await self._set_capability_options_if_changed(capability, {"insights": False})
                        await self.remove_capability(capability)
                        self.log(f"Removed optional capability: {capability}")
                except Exception as err:  # noqa: BLE001
                    self.error(f"Failed to process optional capability {capability}:", err)
        # Aangezet in de instellingen: meteen bruikbaar, niet pas na een herstart
        if self._indoor_target_prepared:
            self._default_indoor_target()
            self._listen_to_indoor_target()

    async def _set_capability_options_if_changed(self, capability: str, patch: dict) -> bool:
        try:
            current = dict(self.get_capability_options(capability) or {})
        except Exception:  # noqa: BLE001
            current = {}
        if not any(current.get(key) != value for key, value in patch.items()):
            return False
        await self.set_capability_options(capability, {**current, **patch})
        return True

    # ── Bediening ──────────────────────────────────────────────────────────────

    def _listen_to_indoor_target(self) -> None:
        if self.has_capability("target_temperature.indoor"):
            async def indoor_target(value: Any) -> None:
                self.log(f"Desired indoor temperature set to: {js_str(value)}°C")
                if not isinstance(value, (int, float)) or isinstance(value, bool) or math.isnan(value):
                    raise ValueError(f"Invalid temperature value: {js_str(value)}")
                if value < 15 or value > 25:
                    raise ValueError(f"Temperature {js_str(value)}°C out of valid range (15-25°C)")
                self.set_capability_value("target_temperature.indoor", value)

            self.register_capability_listener("target_temperature.indoor", indoor_target)

    def _register_capability_listeners(self) -> None:
        self._listen_to_indoor_target()
        self._indoor_target_prepared = True
        for capability in SETTABLE_CAPABILITIES:
            if capability == "target_temperature.indoor":
                continue
            self.register_capability_listener(capability, self._capability_writer(capability))

    def _capability_writer(self, capability: str) -> Any:
        async def write(value: Any, opts: dict | None = None) -> None:
            self.log(f"{capability} set to", value)
            try:
                dps = ALL_CAPABILITIES.get(capability)
                dp = dps[0] if isinstance(dps, list) and dps else None
                if dp is None:
                    message = f"No Tuya DP mapping found for capability: {capability}"
                    self.error(message)
                    raise ValueError(message)
                validated = self.validate_capability_value(capability, value, opts)
                # Optimistisch: de waarde staat er meteen; het antwoord van het apparaat overschrijft haar
                self.set_capability_value(capability, validated)
                await self._send_tuya_command(dp, validated)
            except Exception as err:
                categorized = TuyaErrorCategorizer.categorize(err, f"Capability update: {capability}")
                self.error(TuyaErrorCategorizer.format_for_logging(categorized))
                raise RuntimeError(categorized.user_message) from err

        return write

    async def _send_tuya_command(self, dp: int, value: Any) -> None:
        if not self.coordinator:
            raise ConnectionError("Tuya device is not initialized")
        await self.coordinator.get_tuya_connection().send_command({dp: value})
        self.log(f"Successfully sent to Tuya via ServiceCoordinator: dp {dp} = {js_str(value)}")

    def validate_capability_value(self, capability: str, value: Any, opts: dict | None = None) -> Any:
        if value is None:
            raise ValueError(f"Value for capability {capability} cannot be null or undefined")
        constants = DEVICE_CONSTANTS
        if capability == "target_temperature":
            temp = _number(value)
            low, high = constants["MIN_TARGET_TEMPERATURE"], constants["MAX_TARGET_TEMPERATURE"]
            if math.isnan(temp) or temp < low or temp > high:
                raise ValueError(f"Temperature {js_str(temp)}°C is outside valid range ({low}-{high}°C)")
            if temp != js_round(temp):
                if ((opts or {}).get("decimal_handling") or "round") == "round":
                    rounded = js_round(temp)
                    self.warn(f"Target temperature {js_str(temp)}°C rounded to {rounded}°C")
                    return rounded
                raise ValueError(f"Temperature must be a whole number (received: {js_str(temp)}°C). Enable "
                                 "auto-rounding or use a whole number.")
            return int(temp) if temp.is_integer() else temp
        if capability == "onoff":
            return bool(value)
        if capability in ("adlar_enum_mode", "adlar_enum_countdown_set", "adlar_enum_work_mode"):
            if not isinstance(value, str):
                raise ValueError(f"Invalid enum value for {capability}: {js_str(value)}")
            return value
        if capability == "adlar_hotwater":
            temp = _number(value)
            low, high = constants["MIN_HOTWATER_TEMPERATURE"], constants["MAX_HOTWATER_TEMPERATURE"]
            if math.isnan(temp) or temp < low or temp > high:
                raise ValueError(f"Hot water temperature {js_str(temp)}°C is outside valid range ({low}-{high}°C)")
            return int(temp) if temp.is_integer() else temp
        return value

    # ── Instellingen ───────────────────────────────────────────────────────────

    def validate_settings(self, new_settings: dict[str, Any], changed_keys: list[str]) -> None:
        if "adaptive_min_setpoint" in changed_keys or "adaptive_max_setpoint" in changed_keys:
            minimum = new_settings.get("adaptive_min_setpoint")
            minimum = 18 if minimum is None else minimum
            maximum = resolve_max_setpoint(new_settings.get("adaptive_max_setpoint"),
                                           DEVICE_CONSTANTS["ADAPTIVE_MAX_SETPOINT"])
            if not is_setpoint_range_valid(minimum, maximum):
                tokens = {"gap": SETPOINT_RANGE_MIN_GAP}
                raise SettingsError("adaptive_setpoint_range",
                                    self.homey.__("errors.adaptive_setpoint_range", tokens), tokens)

    def _defer(self, fn: Any) -> None:
        """Homey bewaart de instellingen pas als onSettings klaar is."""
        self.homey.set_timeout(lambda: self.homey.spawn(fn()), DEVICE_CONSTANTS["SETTINGS_DEFER_DELAY_MS"])

    async def on_settings(self, old_settings: dict[str, Any], new_settings: dict[str, Any],  # noqa: C901, PLR0911, PLR0912, PLR0915
                          changed_keys: list[str]) -> None:
        self.log("MyDevice settings changed:", changed_keys)
        self.validate_settings(new_settings, changed_keys)

        if any(key in ("adaptive_control_enabled", "building_model_enabled", "building_insights_enabled")
               for key in changed_keys):
            await self.handle_optional_capabilities(new_settings)

        if self.coordinator:
            try:
                await self.coordinator.on_settings(old_settings, new_settings, changed_keys)
            except Exception as err:  # noqa: BLE001
                self.error("ServiceCoordinator settings handling failed:", err)

        if "reset_external_energy_total" in changed_keys and new_settings.get("reset_external_energy_total") is True:
            await self.reset_external_energy_total()
        if "reset_external_energy_daily" in changed_keys and new_settings.get("reset_external_energy_daily") is True:
            await self.reset_external_energy_daily()

        # Alle wijzigingen komen in één keer binnen: elke groep hieronder telt mee, niet alleen de eerste
        credential_keys = [key for key in changed_keys if key in CREDENTIAL_KEYS]
        force_reconnect = "force_reconnect" in changed_keys and new_settings.get("force_reconnect") is True
        if credential_keys:
            await self._apply_credentials(credential_keys, new_settings, force_reconnect)

        if "show_disconnect_diagnostic" in changed_keys:
            enabled = new_settings.get("show_disconnect_diagnostic") is True
            for capability in CONNECTION_DIAGNOSTIC_CAPABILITIES:
                if enabled and not self.has_capability(capability):
                    await self._add(capability)
                    if capability == "adlar_daily_disconnect_count" and self.coordinator:
                        self.set_capability_value(capability, self.get_store_value("daily_disconnect_count") or 0)
                elif not enabled and self.has_capability(capability):
                    await self._remove(capability)

        if "enable_weather_forecast" in changed_keys:
            await self._toggle_weather_forecast(new_settings.get("enable_weather_forecast") is True)

        if any(key.startswith("flow_") for key in changed_keys):
            self.log("Flow card settings updated. Changes will take effect immediately.")

        if force_reconnect and not credential_keys:
            try:
                if not self.coordinator:
                    raise ConnectionError("TuyaConnectionService not available")
                await self.coordinator.get_tuya_connection().force_reconnect()
                self.log("Tuya device reconnected.")
            except Exception as err:
                self.error("Failed to reconnect Tuya device:", err)
                raise RuntimeError(f"Failed to reconnect: {err}") from err
            finally:
                self._schedule_force_reconnect_reset()

        if "capability_diagnostics" in changed_keys and new_settings.get("capability_diagnostics") is True:
            diagnostics = self.coordinator.get_capability_health().generate_diagnostics_report() \
                if self.coordinator else {}
            self.log("Capability diagnostic report generated:", diagnostics)
            self._defer(lambda: self._set_settings_logged({"capability_diagnostics": False},
                                                          "Failed to reset diagnostics checkbox:"))

        if "enable_power_measurements" in changed_keys:
            enable = new_settings.get("enable_power_measurements")
            updates: dict[str, str] = {}
            alerts = ("flow_power_alerts", "flow_voltage_alerts", "flow_current_alerts")
            if not enable:
                updates = {key: "disabled" for key in alerts if old_settings.get(key) != "disabled"}
            elif old_settings.get("enable_power_measurements") is False:
                updates = {key: "auto" for key in alerts}
            if updates:
                async def apply() -> None:
                    await self._set_settings_logged(updates, "Failed to update power-related flow alert settings:")
                    await self._update_flow_cards()

                self._defer(apply)
            await self.handle_optional_capabilities(new_settings)
            self.log("Power measurement settings updated")

        if "price_optimizer_enabled" in changed_keys:
            if new_settings.get("price_optimizer_enabled"):
                for capability in ENERGY_PRICE_CAPABILITIES:
                    if not self.has_capability(capability):
                        await self.add_capability(capability)
                        self.set_capability_value(capability, PRICE_DEFAULTS.get(capability))
            else:
                for capability in ENERGY_PRICE_CAPABILITIES:
                    if self.has_capability(capability):
                        await self.remove_capability(capability)
            self.log("Energy price optimizer settings updated")

        if "enable_slider_controls" in changed_keys or "enable_curve_controls" in changed_keys:
            await self.handle_optional_capabilities(new_settings)

        if any(key.startswith(("cop_", "enable_cop", "external_")) for key in changed_keys):
            if "cop_calculation_enabled" in changed_keys and new_settings.get("cop_calculation_enabled") is False \
                    and (new_settings.get("cop_optimizer_enabled") is True
                         or old_settings.get("cop_optimizer_enabled") is True):
                self.log("⚠️ COP optimizer auto-disabled: requires cop_calculation_enabled")
                self._defer(lambda: self._set_settings_logged({"cop_optimizer_enabled": False},
                                                              "Failed to auto-disable cop_optimizer_enabled:"))
            self._load_cop_settings(new_settings)
            if "cop_calculation_enabled" in changed_keys:
                await self.handle_optional_capabilities(new_settings)
            self._stop_cop_calculation_interval()
            if self.cop_settings["enableCOP"] and self.has_capability("adlar_cop"):
                self._start_cop_calculation_interval()
                if self.has_capability("adlar_scop") and self.scop_calculator:
                    self._stop_scop_update_interval()
                    self._start_scop_update_interval()
            else:
                self._stop_scop_update_interval()

    async def _set_settings_logged(self, settings: dict, failure: str) -> None:
        try:
            await self.set_settings(settings)
        except Exception as err:  # noqa: BLE001
            self.error(failure, err)

    async def _apply_credentials(self, keys: list[str], new_settings: dict, force_reconnect: bool) -> None:
        try:
            self.log("Device connection settings changed:", keys)
            for key in keys:
                value = new_settings.get(key)
                if isinstance(value, str) and value:
                    await self.set_store_value(key, value)
            if not self.coordinator:
                self.log("Credentials updated in settings. Please restart the device to apply changes.")
                return
            config = {
                "id": js_str(new_settings.get("device_id") or "").strip(),
                "key": js_str(new_settings.get("local_key") or "").strip(),
                "ip": js_str(new_settings.get("ip_address") or "").strip(),
                "version": js_str(new_settings.get("protocol_version") or "3.3").strip(),
            }
            applied = await self.coordinator.get_tuya_connection().reinitialize(config)
            self.log(f"Tuya device reconnected using protocol {config['version']}." if applied
                     else "A newer connection setting is being applied.")
        except Exception as err:  # noqa: BLE001
            self.error("Failed to reconnect Tuya device:", err)
            if not self._stopping:
                self.set_unavailable(f"Repair failed: {err}")
        finally:
            if force_reconnect:
                self._schedule_force_reconnect_reset()

    def _schedule_force_reconnect_reset(self) -> None:
        if self._stopping:
            return
        if self._force_reconnect_reset_timer:
            self.homey.clear_timeout(self._force_reconnect_reset_timer)

        def reset() -> None:
            self._force_reconnect_reset_timer = None
            self.homey.spawn(self._set_settings_logged({"force_reconnect": False},
                                                       "Failed to reset force reconnect checkbox:"))

        self._force_reconnect_reset_timer = self.homey.set_timeout(reset, DEVICE_CONSTANTS["SETTINGS_DEFER_DELAY_MS"])

    # ── Dashboard, flowkaarten en verbindingsstatus ────────────────────────────

    def _register_dashboard(self) -> None:
        device = self

        class Adapter:
            def name(self) -> str:
                return device.get_name()

            def values(self) -> dict[str, Any]:
                return {cap: device.get_capability_value(cap) for cap in device.get_capabilities()}

            def options(self, capability: str) -> dict:
                return device.get_capability_options(capability)

            def connection_state(self) -> str:
                """`snapshot().status.connectionState` van de widget-state: de publieke verbindingsstatus."""
                connection = device.coordinator.get_tuya_connection() if device.coordinator else None
                connected = connection.get_public_connection_state() if connection else None
                if connected is None:
                    return "unknown"
                return "online" if connected else "offline"

            def adaptive_enabled(self) -> bool:
                return device.get_setting("adaptive_control_enabled") is True

            async def write(self, capability: str, value: Any) -> Any:
                return await device.trigger_capability_listener(capability, value)

        try:
            self.dashboard_state = TuyaDashboardDevice(Adapter(), CAPABILITIES, self.homey, self.error)
        except Exception as err:  # noqa: BLE001
            self.error("Tuya dashboard unavailable; device operation continues", err)

    async def _update_flow_cards(self) -> None:
        try:
            if self.coordinator:
                await self.coordinator.get_flow_card_manager().update_flow_cards()
        except Exception as err:  # noqa: BLE001
            self.error("Error updating flow cards:", err)

    async def _initialize_connection_status_tracking(self) -> None:
        if self._connection_status_interval:
            self.homey.clear_interval(self._connection_status_interval)
        self._update_connection_status()
        self._connection_status_interval = self.homey.set_interval(self._update_connection_status, 30000)

    def _update_connection_status(self) -> None:
        if not self.has_capability("adlar_connection_status") or not self.coordinator:
            return
        try:
            self.set_capability_value("adlar_connection_status",
                                      self.coordinator.get_tuya_connection().get_formatted_connection_status())
        except Exception as err:  # noqa: BLE001
            self.error("Failed to update connection status capability:", err)

    def _schedule_daily_connection_reset(self, start: Any = None) -> None:
        """Om middernacht lokale tijd de verbindingsstatistiek van de dag op nul; daarna opnieuw plannen."""
        if self._daily_connection_reset_timeout:
            self.homey.clear_timeout(self._daily_connection_reset_timeout)
            self._daily_connection_reset_timeout = None
        zone = resolve_homey_timezone(self.homey)
        start = start or datetime.fromtimestamp(node_compat.now_ms() / 1000, tz=UTC)
        midnight = next_local_midnight(start, zone)
        delay = max(0, midnight.timestamp() * 1000 - node_compat.now_ms())

        def reset() -> None:
            self._daily_connection_reset_timeout = None
            self.homey.spawn(self._reset_daily_connection_counter())
            self._schedule_daily_connection_reset(midnight)

        self._daily_connection_reset_timeout = self.homey.set_timeout(reset, delay)
        self.log(f"🕛 Daily energy reset scheduled in {js_round(delay / 60000)} minutes "
                 f"({format_hour_minute(midnight, zone)} {zone})")

    async def _reset_daily_connection_counter(self) -> None:
        try:
            if self.coordinator:
                await self.coordinator.get_tuya_connection().reset_daily_disconnect_counter()
            self.log("🔄 Daily disconnect counter reset to 0")
        except Exception as err:  # noqa: BLE001
            self.error("Error resetting daily energy:", err)

    # ── Voor de services ───────────────────────────────────────────────────────

    def get_outdoor_temperature_with_fallback(self) -> float | None:
        """Eerst de externe buitentemperatuur (flowkaart), anders de sensor van de warmtepomp."""
        temp = self.get_capability_value("adlar_external_ambient")
        if temp is None:
            temp = self.get_capability_value("measure_temperature.around_temp")
        return temp

    async def trigger_flow_card(self, card_id: str, tokens: dict, state: dict | None = None) -> None:
        try:
            self.log(f"🎯 triggerFlowCard: {card_id}, tokens:", tokens, "state:", state or {})
            await self.homey.flow.get_device_trigger_card(card_id).trigger(self, tokens, state or {})
        except Exception as err:  # noqa: BLE001
            self.log(f"❌ Flow card {card_id} not available or trigger failed:", err)

    def get_service_health(self) -> dict | None:
        return self.coordinator.get_service_health() if self.coordinator else None

    def get_service_diagnostics(self) -> dict | None:
        return self.coordinator.get_service_diagnostics() if self.coordinator else None

    # ── Opruimen ───────────────────────────────────────────────────────────────

    async def on_uninit(self) -> None:
        await self._shutdown_once()

    async def on_deleted(self) -> None:
        await self._shutdown_once()

    def _shutdown_once(self) -> asyncio.Future:
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.ensure_future(self._shutdown())
        return self._shutdown_task

    async def _shutdown(self) -> None:
        """device.ts shutdown (3.16.3): timers stoppen, de COP-gegevens wegschrijven, dan de services opruimen."""
        self._stopping = True
        self._stop_cop_timers()
        for attr in ("_force_reconnect_reset_timer", "_daily_connection_reset_timeout"):
            handle = getattr(self, attr)
            if handle:
                self.homey.clear_timeout(handle)
                setattr(self, attr, None)
        if self._connection_status_interval:
            self.homey.clear_interval(self._connection_status_interval)
            self._connection_status_interval = None

        await self._settle_cop_writes()
        await self.compressor_tracker.stop()

        if self.dashboard_state:
            self.dashboard_state.destroy()
            self.dashboard_state = None
        if self.coordinator:
            try:
                await self.coordinator.destroy()
                self.log("ServiceCoordinator destroyed successfully")
            except Exception as err:  # noqa: BLE001
                self.error("Error destroying ServiceCoordinator:", err)
            self.coordinator = None
        self._release_cop_calculators()


def _number(value: Any) -> float:
    """`Number(value)` voor de waarden die een capability krijgt."""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip() or 0)
    except ValueError:
        return math.nan
