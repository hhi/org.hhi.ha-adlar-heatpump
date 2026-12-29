"""Port van lib/modbus/services/adaptive-control-service.ts: de regisseur van de adaptieve regeling.

Elke 5 minuten (de regelcyclus): binnentemperatuur, het actieve water-setpoint en de gewenste binnentemperatuur
lezen; de PI-regelaar (klassiek of positioneel op de stooklijn), de prijs- en COP-optimalisatie, het gebouwmodel,
de windcorrectie en het uitlopen (coast) combineren in de gewogen beslisser; het advies via triggerkaarten en
``adlar_simulated_target`` doorgeven. De app schrijft het setpoint niet zelf: de gebruiker voert het advies uit met
een flow (in Home Assistant een automatisering).
"""
from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from copy import deepcopy
from typing import Any, Literal

from ...shared import node_compat
from ...shared.adaptive.building_model_learner import BUILDING_PROFILES
from ...shared.adaptive.defrost_learner import DefrostLearner
from ...shared.adaptive.emitter_delay_tracker import EMITTER_DELAY_SETTING_KEYS
from ...shared.adaptive.indoor_staleness import INDOOR_UNCHANGED_STALE_HOURS, SKIP_REASON_INDOOR_UNCHANGED
from ...shared.adaptive.optimizer_settings import (
    resolve_cop_min_acceptable,
    resolve_cop_optimizer_settings,
    resolve_cop_strategy,
    resolve_cop_target,
    resolve_max_pre_heat_offset,
)
from ...shared.adaptive.pi_controller_settings import resolve_pi_controller_settings
from ...shared.adaptive.positional_pi_controller import (
    APP_CURVE_DEFAULTS,
    POSITIONAL_DEFAULTS,
    PositionalPIController,
    basis_feedforward,
    curve_preset_for,
    fixed_curve_for,
    limit_target_shift,
    resolve_basis,
    resolve_control_params,
    room_target_shift,
    round_recommendation,
)
from ...shared.adaptive.setpoint_range import resolve_effective_range, resolve_max_setpoint
from ...shared.energy_last_24h import EnergyLast24h
from ...shared.js_compat import (
    JS_UNDEFINED,
    js_is_finite_number,
    js_json_stringify,
    js_or,
    js_round,
    js_str,
    js_to_fixed,
    js_to_fixed_str,
    js_truthy,
)
from ...shared.services.weather_forecast_service import WeatherForecastService
from ...shared.utils.time_format import format_hour_minute, resolve_homey_timezone
from ..adaptive.cop_optimizer import COPOptimizer
from ..adaptive.energy_price_optimizer import EnergyPriceOptimizer
from ..adaptive.heating_controller import HeatingController
from ..adaptive.weighted_decision_maker import WeightedDecisionMaker
from ..constants_data import DEVICE_CONSTANTS
from ..protocol.write_origin import with_write_origin
from .building_model_service import BuildingModelService
from .external_temperature_service import ExternalTemperatureService
from .wind_correction_service import WindCorrectionService

_HOUR_MS = 3_600_000
_DEFAULT_PRIORITIES = {"comfort": 0.60, "efficiency": 0.25, "cost": 0.15, "thermal": 0.20}


def _fixed(value: float, digits: int) -> str:
    return js_to_fixed_str(value, digits)


def _default(value: Any, default: Any) -> Any:
    """`value ?? default`."""
    return default if value is None else value


def _signed(value: float, digits: int = 2) -> str:
    return f"{'+' if value >= 0 else ''}{_fixed(value, digits)}"


def _finite_number(value: Any) -> bool:
    """typeof value === 'number' && Number.isFinite(value)"""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


# Redenen van een overgeslagen cyclus die de gebruiker zelf kan oplossen, met de tekst die zegt hoe
MISSING_INPUT_MESSAGES = {
    "no_indoor_temperature": "adaptive_control.no_advice_no_indoor",
    "no_desired_indoor_temperature": "adaptive_control.no_advice_no_target",
}


class AdaptiveControlService:
    # Per driver (lib/aurora3/services/adaptive_control_service.py zet die van Aurora III): het gebouwmodel en de
    # naam van het setpointregister in de logregel van de regelcyclus.
    building_model_class: type = BuildingModelService
    setpoint_register_label = "setpoint-register 0x0301"
    TREND_WINDOW_SIZE = 3  # 3 metingen × 5 min = 15 min
    OUTLET_TREND_WINDOW_SIZE = 4  # 4 metingen × 5 min = 20 min
    COAST_MAX_CYCLES = 24  # bewaking: 24 × 5 min = 2 uur
    COAST_STEP_LIMIT = -1.5  # grootste uitloopstap per cyclus (°C)
    STALE_COAST_ADJ_THRESHOLD = 0.5  # zachte exit (°C)
    ACCUMULATOR_CLAMP = 2.0  # ±°C

    STORE_KEY_PI_HISTORY = "adaptive_pi_history"
    STORE_KEY_ENABLED = "adaptive_control_enabled"
    STORE_KEY_ACCUMULATED_ADJUSTMENT = "adaptive_accumulated_adjustment"
    STORE_KEY_POSITIONAL_INTEGRAL = "adaptive_positional_integral"
    STORE_KEY_FLAT_BASIS = "adaptive_positional_flat_basis"
    STORE_KEY_CONTROL_MODE = "adaptive_control_mode_last"  # herkent een standwissel over een herstart heen
    STORE_KEY_CURVE_USER_SET = "adaptive_curve_user_set"  # de gebruiker zette de app-stooklijn zelf
    STORE_KEY_INDOOR_STALENESS = "adaptive_indoor_staleness"
    STORE_KEY_MISSING_NOTIFIED = "adaptive_missing_input_notified"  # hierover is de gebruiker al ingelicht

    def __init__(self, config: dict[str, Any]) -> None:
        self._device = config["device"]
        self._logger: Callable[..., None] = config.get("logger") or (lambda *args: None)
        self._resolve_active_setpoint: Callable[[], dict | None] = config.get("resolveActiveSetpoint") or (
            lambda: {"capability": "target_temperature", "min": 15, "max": DEVICE_CONSTANTS["ADAPTIVE_MAX_SETPOINT"],
                     "label": "setpoint (target_temperature)"})
        self._resolve_heat_pump_curve: Callable[[float | None], Any] = (config.get("resolveHeatPumpCurve")
                                                                         or (lambda _outdoor: None))
        self._resolve_pause_reason: Callable[[], str | None] = config.get("resolvePauseReason") or (lambda: None)
        self._resolve_diy_app_curve: Callable[[], Any] = config.get("resolveDiyAppCurve") or (lambda: None)

        # Uitlopen (coast)
        self._coast_active = False
        self._cooldown_cycle_count = 0
        self._coast_cycle_count = 0
        self._consecutive_watchdog_exits = 0
        self._indoor_temp_history: list[float] = []
        self._outlet_temp_history: list[float] = []

        # Regelcyclus
        self._control_loop_interval: Any = None
        self._is_enabled = False
        self._simulated_target_temp: float | None = None
        self._last_control_cycle_time = 0
        self._control_interval_ms = 5 * 60 * 1000
        self._accumulated_adjustment = 0.0
        self._last_observed_setpoint: float | None = None
        self._last_skip_reason: str | None = None
        self._last_indoor_staleness: str | None = None
        self._last_recommended_temp: float | None = None
        self._active_setpoint: dict | None = None
        self._last_setpoint_capability: str | None = None
        self._last_forecast_advice_signature: str | None = None

        # Positionele PI op de stooklijn
        self._positional_pi = PositionalPIController(POSITIONAL_DEFAULTS)
        self._last_raw_recommendation: float | None = None
        self._last_positional_step: dict | None = None
        self._last_basis: dict | None = None
        self._last_target_shift = 0.0
        self._last_feedforward = 0.0
        self._flat_basis: float | None = None
        self._last_control_mode: str | None = None

        # Energieprijzen
        self._last_price_category: str | None = None
        self._last_cheapest_block_start = 0
        self._last_expensive_block_warning = 0
        self._last_price_trend: str | None = None

        device = self._device
        # Kp, Ki en de dode zone uit de instellingen, zodat ze een herstart overleven
        self._heating_controller = HeatingController({"logger": self._logger,
                                                      **resolve_pi_controller_settings(device.get_setting)})
        self._external_temperature = ExternalTemperatureService({"device": device, "logger": self._logger})
        self._building_model = self.building_model_class({
            "device": device, "buildingProfile": js_or(device.get_setting("building_profile"), "average"),
            "forgettingFactor": _default(device.get_setting("building_model_forgetting_factor"), 0.999),
            "enableDynamicPInt": _default(device.get_setting("enable_dynamic_pint"), True), "logger": self._logger,
        })
        # De drempels hier zijn standaardwaarden; _load_price_settings zet de ingestelde
        self._energy_optimizer = EnergyPriceOptimizer({
            "thresholds": {"veryLow": 0.04, "low": 0.06, "normal": 0.10, "high": 0.12},
            "maxPreHeatOffset": resolve_max_pre_heat_offset(device.get_setting("price_max_preheat_offset")),
            "maxReduceOffset": -1.0, "lookAheadHours": 4, "logger": self._logger,
        })

        async def on_cop_diagnostics(diagnostics_json: str) -> None:
            if device.has_capability("cop_optimizer_diagnostics"):
                device.set_capability_value("cop_optimizer_diagnostics", diagnostics_json)

        self._cop_optimizer = COPOptimizer({
            **resolve_cop_optimizer_settings(device.get_setting),
            "minSupplyTemp": self._get_min_setpoint(), "maxSupplyTemp": min(55, self._get_max_setpoint()),
            "historySize": 500, "logger": self._logger, "onDiagnosticsUpdate": on_cop_diagnostics,
        })
        self._energy_last_24h = EnergyLast24h()  # verbruik van de afgelopen dag, voor het besparingspotentieel
        self._decision_maker = WeightedDecisionMaker(dict(_DEFAULT_PRIORITIES))
        self._wind_correction = WindCorrectionService({"device": device, "logger": self._logger})
        self._defrost_learner = DefrostLearner({"logger": self._logger})
        self._learned_state_restored = False
        self._learned_state_lock = asyncio.Lock()
        self._weather_forecast = WeatherForecastService({"device": device, "logger": self._logger,
                                                         "defrostLearner": self._defrost_learner})
        # Open-Meteo als terugval voor zonnestraling en wind
        self._building_model.set_weather_forecast_service(self._weather_forecast)
        self._wind_correction.set_weather_forecast_service(self._weather_forecast)
        self._logger("AdaptiveControlService: Initialized with all 7 components")

    # ── Toegang voor andere onderdelen ────────────────────────────────────────

    def get_energy_optimizer(self) -> EnergyPriceOptimizer:
        return self._energy_optimizer

    get_energy_price_optimizer = get_energy_optimizer

    def get_cop_optimizer(self) -> COPOptimizer:
        return self._cop_optimizer

    def get_external_temperature_service(self) -> ExternalTemperatureService:
        return self._external_temperature

    def get_building_model_service(self) -> BuildingModelService:
        return self._building_model

    def get_wind_correction_service(self) -> WindCorrectionService:
        return self._wind_correction

    def has_dynamic_pricing(self) -> bool:
        if self._device.get_setting("price_optimizer_enabled") is False:
            return False
        return len(self._energy_optimizer.get_price_data()) > 0

    def is_adaptive_control_enabled(self) -> bool:
        return self._is_enabled

    def get_process_schema_readings(self) -> dict:
        return {
            "forecast6h": self._weather_forecast.get_temp_at(6) if self._weather_forecast.has_fresh_forecast() else None,
            "modelConfidence": (self._building_model.get_stable_model()["confidence"]
                                if self._device.get_setting("building_model_enabled") else None),
        }

    # ── Starten en stoppen ────────────────────────────────────────────────────

    async def initialize(self) -> None:
        self._logger("AdaptiveControlService: Starting initialization")
        device = self._device
        try:
            # Een bewaarde waarde is geen advies: leeg tot de eerste berekende regelcyclus
            self._clear_advice()

            saved_enabled = device.get_store_value(self.STORE_KEY_ENABLED)
            if isinstance(saved_enabled, bool):
                self._is_enabled = saved_enabled
                self._logger("AdaptiveControlService: Restored enabled state", {"enabled": self._is_enabled})
            elif device.get_setting("adaptive_control_enabled") is True:
                self._is_enabled = True
                self._logger("AdaptiveControlService: Enabled state synced from device setting (store was missing)",
                             {"enabled": True})

            # Eenmalige migratie: een oude opgeslagen accumulator gaf een blijvende afwijking
            if not device.get_store_value("adaptive_accumulator_v213_reset"):
                self._accumulated_adjustment = 0
                await device.set_store_value(self.STORE_KEY_ACCUMULATED_ADJUSTMENT, 0)
                await device.set_store_value("adaptive_accumulator_v213_reset", True)
                self._logger("AdaptiveControlService: Accumulator reset (one-time v2.13.0 migration, clears "
                             "pre-existing bias)")
            else:
                saved = device.get_store_value(self.STORE_KEY_ACCUMULATED_ADJUSTMENT)
                if isinstance(saved, (int, float)) and not isinstance(saved, bool):
                    self._accumulated_adjustment = saved
                    self._logger("AdaptiveControlService: Restored accumulated adjustment",
                                 {"accumulated": _fixed(saved, 2)})

            await self._restore_pi_history()
            await self._restore_positional_state()
            # Altijd: terugval voor wind, buitentemperatuur en zon, ook zonder de weersensoren
            self._weather_forecast.start_updates()
            await self._building_model.initialize()
            # Prijsinstellingen vóór het herstel van de optimalisator (de prijsmodus telt bij het verwerken)
            await self._load_price_settings()

            self._energy_last_24h.restore_state(device.get_store_value("energy_last_24h"))
            energy_state = device.get_store_value("energy_optimizer_state")
            if energy_state:
                self._energy_optimizer.restore_state(energy_state)
                try:
                    await self._update_energy_price_capabilities()
                except Exception as err:  # noqa: BLE001
                    self._logger("AdaptiveControlService: Price capabilities update failed (will retry when prices "
                                 "available)", {"error": str(err)})
                if device.has_capability("adlar_energy_cost_daily"):
                    daily = self._energy_optimizer.get_accumulated_daily_cost()
                    device.set_capability_value("adlar_energy_cost_daily", js_round(daily * 100) / 100)
                    self._logger("AdaptiveControlService: Restored daily cost capability",
                                 {"dailyCost": f"€{_fixed(daily, 2)}"})
                if device.has_capability("adlar_energy_cost_hourly"):
                    hourly = self._energy_optimizer.get_accumulated_hourly_cost()
                    device.set_capability_value("adlar_energy_cost_hourly", js_round(hourly * 100) / 100)
                    self._logger("AdaptiveControlService: Restored hourly cost capability",
                                 {"hourlyCost": f"€{_fixed(hourly, 2)}"})

            # De ruwe prijzen opnieuw inlezen (de optimalisatortoestand kan ontbreken of verouderd zijn)
            stored_prices = device.get_store_value("external_energy_prices")
            if stored_prices and isinstance(stored_prices, (dict, list)):
                try:
                    received_at = device.get_store_value("external_energy_prices_timestamp")
                    # De uuroffsets gelden vanaf het moment van ontvangst, niet vanaf deze herstart
                    if isinstance(received_at, (int, float)) and not isinstance(received_at, bool) \
                            and math.isfinite(received_at):
                        self._energy_optimizer.set_external_prices(stored_prices, received_at)
                    else:
                        self._logger("AdaptiveControlService: Stored energy prices have no receipt time - restoring "
                                     "relative to now")
                        self._energy_optimizer.set_external_prices(stored_prices)
                    await self._update_energy_price_capabilities()
                    self._logger(f"AdaptiveControlService: Restored {len(stored_prices)} external energy prices "
                                 "from store")
                except Exception as err:  # noqa: BLE001
                    self._logger("AdaptiveControlService: Failed to restore external energy prices",
                                 {"error": str(err)})

            cop_state = device.get_store_value("cop_optimizer_state")
            if cop_state:
                self._cop_optimizer.restore_state(deepcopy(cop_state))
            defrost_state = device.get_store_value("defrost_learning_state")
            if defrost_state:
                self._defrost_learner.restore_state(deepcopy(defrost_state))
            self._learned_state_restored = True

            await self._load_priority_settings()
            await self._external_temperature.initialize()
            if self._is_enabled:
                await self.start(after_restart=True)
            self._logger("AdaptiveControlService: Initialization complete (all 4 components ready)")
        except Exception as err:
            self._logger("AdaptiveControlService: Initialization error", {"error": str(err)})
            raise

    async def start(self, after_restart: bool = False) -> None:
        """De regelcycli starten. ``after_restart``: de gebruiker zette de regeling eerder aan. Dan zonder de controles:
        de cycli wachten op wat nog ontbreekt en melden dat (``_report_missing_input``)."""
        if self._control_loop_interval is not None:
            self._logger("AdaptiveControlService: Already running, skipping start")
            return
        device = self._device
        setpoint = self._resolve_active_setpoint()
        if not after_restart:
            if not self._external_temperature.is_configured():
                await self._notify_user("adaptive_control.not_started_no_indoor")
                raise RuntimeError("Cannot start adaptive control: no external indoor temperature configured. Please "
                                   "send temperature via flow card first.")
            if setpoint and device.get_capability_value(setpoint["capability"]) is None:
                await self._notify_user("adaptive_control.not_started_no_setpoint")
                raise RuntimeError(f"Cannot start adaptive control: {setpoint['capability']} ({setpoint['label']}) is "
                                   "not available. Device may not be connected.")
            await device.set_store_value(self.STORE_KEY_MISSING_NOTIFIED, None)
        if not setpoint:
            self._logger("AdaptiveControlService: No active heating setpoint in current mode — control cycles wait "
                         "for a heating mode")
        self._is_enabled = True
        await device.set_store_value(self.STORE_KEY_ENABLED, True)

        homey = device.homey
        self._control_loop_interval = homey.set_interval(lambda: homey.spawn(self.execute_control_cycle()),
                                                         self._control_interval_ms)

        # Eerste cyclus kort na de start, niet binnen deze aanroep (Homey: onSettings heeft een time-out van 10 s)
        def first_cycle() -> None:
            node_compat.spawn(self.execute_control_cycle(),
                              lambda err: device.error("AdaptiveControlService: Initial cycle failed:", err))

        homey.set_timeout(first_cycle, 1000)
        await self._trigger_status_change("simulate", "Adaptive control started in SIMULATION mode (implicit)")
        self._logger("AdaptiveControlService: Started", {"mode": "SIMULATE (implicit)",
                                                         "intervalMinutes": self._control_interval_ms / 60000})

    async def stop(self) -> None:
        device = self._device
        if self._control_loop_interval is not None:
            device.homey.clear_interval(self._control_loop_interval)
            self._control_loop_interval = None
        if self._simulated_target_temp is not None:
            setpoint = self._resolve_active_setpoint()
            actual = device.get_capability_value(setpoint["capability"]) if setpoint else None
            self._logger("AdaptiveControlService: Final simulated state", {
                "simulatedTemp": _fixed(self._simulated_target_temp, 1),
                "actualTemp": "unknown" if actual is None else _fixed(actual, 1),
                "delta": _fixed(self._simulated_target_temp - js_or(actual, 0), 1),
            })
        self._clear_advice()
        self._last_recommended_temp = None
        self._active_setpoint = None
        self._last_setpoint_capability = None
        # Geen uitlooptoestand meenemen naar een volgende sessie
        self._coast_active = False
        self._cooldown_cycle_count = 0
        self._coast_cycle_count = 0
        self._consecutive_watchdog_exits = 0
        self._indoor_temp_history = []
        self._outlet_temp_history = []
        self._logger("AdaptiveControlService: Coast-state gereset bij stop (incl. ADR-047b watchdog-teller)")
        self._is_enabled = False
        await device.set_store_value(self.STORE_KEY_ENABLED, False)
        # Een latere start begint met een lege PI-geschiedenis: de opgeslagen fouten zijn van vóór deze pauze
        self._heating_controller.reset_history()
        await device.set_store_value(self.STORE_KEY_PI_HISTORY, None)
        await self._trigger_status_change("disabled", "Adaptive temperature control disabled")
        self._logger("AdaptiveControlService: Stopped")

    # ── Bereik en regelparameters ─────────────────────────────────────────────

    def _get_min_setpoint(self) -> float:
        return _default(self._device.get_setting("adaptive_min_setpoint"), 18)

    def _get_max_setpoint(self) -> float:
        """De ingestelde hoogste watertemperatuur, nooit boven ADAPTIVE_MAX_SETPOINT."""
        return resolve_max_setpoint(self._device.get_setting("adaptive_max_setpoint"),
                                    DEVICE_CONSTANTS["ADAPTIVE_MAX_SETPOINT"])

    def _effective_range(self) -> dict:
        """Bereik van het advies: het actieve setpoint, de stookgrenzen van de pomp en de instellingen."""
        active = self._active_setpoint or {}
        return resolve_effective_range(
            {"min": _default(active.get("min"), -math.inf), "max": _default(active.get("max"), math.inf)},
            active.get("heatPumpLimits"),
            {"min": self._get_min_setpoint(), "max": self._get_max_setpoint()},
        )

    def _clamp_recommendation(self, value: float) -> float:
        rng = self._effective_range()
        return max(rng["min"], min(rng["max"], value))

    def _get_control_params(self) -> dict:
        get = self._device.get_setting
        return resolve_control_params({
            "adaptive_control_mode": get("adaptive_control_mode"), "adaptive_pos_kp": get("adaptive_pos_kp"),
            "adaptive_pos_ti": get("adaptive_pos_ti"), "adaptive_coast_enabled": get("adaptive_coast_enabled"),
        })

    async def _restore_positional_state(self) -> None:
        integral = self._device.get_store_value(self.STORE_KEY_POSITIONAL_INTEGRAL)
        if isinstance(integral, (int, float)) and not isinstance(integral, bool):
            self._positional_pi.restore_integral(integral)
        flat = self._device.get_store_value(self.STORE_KEY_FLAT_BASIS)
        self._flat_basis = flat if isinstance(flat, (int, float)) and not isinstance(flat, bool) else None
        mode = self._device.get_store_value(self.STORE_KEY_CONTROL_MODE)
        self._last_control_mode = mode if mode in ("positional", "classic") else None

    async def _handle_control_mode(self, mode: str, current_setpoint: float) -> None:
        """Een wissel tussen klassiek en positioneel begint schoon; positioneel bewaart het setpoint als vlakke basis."""
        device = self._device
        if mode == "positional" and self._flat_basis is None:
            self._flat_basis = current_setpoint
            await device.set_store_value(self.STORE_KEY_FLAT_BASIS, current_setpoint)
        if self._last_control_mode == mode:
            return
        if self._last_control_mode is not None:
            self._accumulated_adjustment = 0
            await device.set_store_value(self.STORE_KEY_ACCUMULATED_ADJUSTMENT, 0)
            self._positional_pi.reset()
            await device.set_store_value(self.STORE_KEY_POSITIONAL_INTEGRAL, 0)
            self._last_raw_recommendation = None
            self._last_recommended_temp = None
            if mode == "positional":
                self._flat_basis = current_setpoint
                await device.set_store_value(self.STORE_KEY_FLAT_BASIS, current_setpoint)
            self._logger(f"AdaptiveControlService: control mode {self._last_control_mode} → {mode} — accumulator and "
                         "integral reset")
        self._last_control_mode = mode
        await device.set_store_value(self.STORE_KEY_CONTROL_MODE, mode)

    def _fixed_curve_from(self, curve_id: Any) -> dict | None:
        """App-stooklijn uit de lijst vaste lijnen, of uit de DIY-lijn van de warmtepomp."""
        if curve_id != "diy":
            return fixed_curve_for(curve_id)
        diy = self._resolve_diy_app_curve()
        return None if diy == "pending" else diy

    async def _resolve_positional_basis(self, current_setpoint: float) -> dict | None:
        """Basis van het positionele advies; None zolang de gekozen pompstooklijn nog niet gelezen is."""
        outdoor = await self._get_effective_outdoor_temp()
        source = "auto" if self._device.get_setting("adaptive_curve_source") == "auto" else "app"
        heat_pump_curve = self._resolve_heat_pump_curve(outdoor) if source == "auto" else None
        if heat_pump_curve == "pending":
            return None
        basis = resolve_basis({"curveSource": source, "heatPumpCurve": heat_pump_curve, "appCurve": self._app_curve(),
                               "outdoorTemp": outdoor, "flatBasis": self._flat_basis}) or {
            "value": current_setpoint, "source": "flat"}
        self._last_basis = basis
        return basis

    async def _positional_heating_action(self, error: float, current_setpoint: float) -> dict:
        """Eén positionele PI-stap; gedeeld door het comfortanker, zodat het comfortaandeel de PI-uitgang is."""
        pause = "coast" if self._coast_active else self._resolve_pause_reason()
        step = self._positional_pi.step({
            "error": error, "currentSetpoint": current_setpoint, "lastRecommendation": self._last_recommended_temp,
            "lastRawRecommendation": self._last_raw_recommendation, "range": self._effective_range(), "pause": pause,
        })
        self._last_positional_step = step
        await self._device.set_store_value(self.STORE_KEY_POSITIONAL_INTEGRAL, step["i"])
        hold = f" (integral held: {step['holdReason']})" if step["holdReason"] else ""
        return {"temperatureAdjustment": step["u"] / self._decision_maker.get_comfort_anchor(),
                "reason": f"Positional PI: P {_fixed(step['p'], 2)} + I {_fixed(step['i'], 2)} = "
                          f"{_fixed(step['u'], 2)}°C{hold}",
                "priority": "medium", "controller": "heating"}

    def _app_curve(self) -> dict:
        get = self._device.get_setting
        return {"atMinus15": _default(get("adaptive_curve_at_minus15"), APP_CURVE_DEFAULTS["atMinus15"]),
                "atPlus15": _default(get("adaptive_curve_at_plus15"), APP_CURVE_DEFAULTS["atPlus15"])}

    def _positional_recommendation(self, basis: dict, correction: float) -> float:
        """Basis + correctie, afgerond met hysterese tegen het vorige advies en begrensd tot het bereik."""
        self._last_raw_recommendation = basis["value"] + correction
        return self._clamp_recommendation(round_recommendation(self._last_raw_recommendation,
                                                               self._last_recommended_temp))

    def _get_control_diagnostics(self) -> dict:
        control = self._get_control_params()
        step = self._last_positional_step
        result = {"mode": control["mode"], "emitter": control["emitter"], "source": control["source"],
                  "coastEnabled": control["coastEnabled"]}
        if control["mode"] == "positional":
            basis = self._last_basis
            result.update({
                "kp": control["kp"], "tiHours": control["tiHours"],
                "basis": {"value": js_to_fixed(basis["value"], 1), "source": basis["source"]} if basis else None,
                "p": js_to_fixed(step["p"], 2) if step else None,
                "i": js_to_fixed(step["i"], 2) if step else None,
                "u": js_to_fixed(step["u"], 2) if step else None,
                "integralHold": step.get("holdReason") if step else None,
                "targetShift": js_to_fixed(self._last_target_shift, 2),
                "feedforward": js_to_fixed(self._last_feedforward, 2),
            })
        return result

    # ── Uitlopen (coast) ──────────────────────────────────────────────────────

    def _get_effective_hysteresis(self) -> float:
        return _default(self._device.get_setting("adaptive_cooldown_hysteresis"), 0.3)

    def _record_indoor_temp(self, indoor: float) -> None:
        self._indoor_temp_history.append(indoor)
        if len(self._indoor_temp_history) > self.TREND_WINDOW_SIZE:
            self._indoor_temp_history.pop(0)

    def _is_temperature_rising(self) -> bool:
        """Stijgend of gelijk over het venster; te weinig metingen telt als stijgend (eerder uitlopen is veilig)."""
        if len(self._indoor_temp_history) < self.TREND_WINDOW_SIZE:
            return True
        return self._indoor_temp_history[-1] >= self._indoor_temp_history[0]

    def _is_cooldown_confirmed(self, indoor: float, target: float) -> bool:
        """Grootte, duur (2 cycli) en trend; houdt de duurteller bij."""
        if indoor > target + self._get_effective_hysteresis() and self._is_temperature_rising():
            self._cooldown_cycle_count += 1
        else:
            self._cooldown_cycle_count = 0
        return self._cooldown_cycle_count >= 2

    def _is_cooldown_exit_condition(self, indoor: float, target: float) -> bool:
        return indoor < target + self._get_effective_hysteresis() / 2

    def _record_outlet_temp(self, outlet: float) -> None:
        self._outlet_temp_history.append(outlet)
        if len(self._outlet_temp_history) > self.OUTLET_TREND_WINDOW_SIZE:
            self._outlet_temp_history.pop(0)

    def _calculate_outlet_drop_rate(self) -> float:
        if len(self._outlet_temp_history) < self.OUTLET_TREND_WINDOW_SIZE:
            return 0
        return (self._outlet_temp_history[-1] - self._outlet_temp_history[0]) / self.OUTLET_TREND_WINDOW_SIZE

    def _compute_coast_adjustment(self, reference: float, apply_step_limit: bool = True) -> dict:
        """Uitloopaanpassing vóór de exit-controles; zonder aanvoertemperatuur 0."""
        outlet = self._device.get_capability_value("measure_temperature.outlet")
        if outlet is None:
            self._logger("AdaptiveControlService: Geen uitlaattemperatuur — coastAdj = 0 (null-contract ADR-047b)")
            return {"adj": 0, "outletTemp": None, "dropRate": 0, "dropRateMultiplier": 1.0}
        self._record_outlet_temp(outlet)
        offset = _default(self._device.get_setting("adaptive_cooldown_offset"), 1.0)
        base = min(0, (outlet - offset) - reference)
        # De positionele stand is absoluut: daar geen staplimiet
        clamped = max(self.COAST_STEP_LIMIT, base) if apply_step_limit else base
        # Snel dalende aanvoer: de installatie reageert al, minder uitloopdruk
        drop_rate = self._calculate_outlet_drop_rate()
        multiplier = max(0.3, 1.0 + drop_rate * 0.5) if drop_rate < 0 else 1.0
        return {"adj": clamped * multiplier, "outletTemp": outlet, "dropRate": drop_rate,
                "dropRateMultiplier": multiplier}

    def _is_stale_coast(self, coast_adj: float) -> bool:
        """Zachte exit: de kamer daalt én de uitloopaanpassing is verwaarloosbaar."""
        history = self._indoor_temp_history
        falling = len(history) >= self.TREND_WINDOW_SIZE and history[-1] < history[0]
        return falling and abs(coast_adj) < self.STALE_COAST_ADJ_THRESHOLD

    def _build_coast_action(self, coast_adj: float, outlet: float, drop_rate: float, multiplier: float) -> dict:
        offset = _default(self._device.get_setting("adaptive_cooldown_offset"), 1.0)
        strength = _default(self._device.get_setting("adaptive_cooldown_strength"), 0.80)
        return {
            "adjustment": coast_adj,
            "reason": f"Coast: uitlaattemp {_fixed(outlet, 1)}°C − offset {js_str(offset)}°C → delta "
                      f"{_fixed(coast_adj, 1)}°C (dropRate: {_fixed(drop_rate, 2)}°C/cyclus, multiplier: "
                      f"{_fixed(multiplier, 2)}, staplimiet: {js_str(self.COAST_STEP_LIMIT)}°C)",
            "priority": "high", "strength": strength,
        }

    def _get_effective_target_temp(self) -> float | None:
        """Het actieve water-setpoint van de pomp (per stand): de basis van elke aanpassing."""
        setpoint = self._resolve_active_setpoint()
        self._active_setpoint = setpoint
        if not setpoint:
            self._logger("AdaptiveControlService: No active heating setpoint in current mode")
            return None
        # Een ander setpoint (bijv. verwarming ↔ vloerverwarming) verschuift de absolute basis: de
        # wijzigingsdetectie begint opnieuw; de accumulator is relatief en blijft geldig
        if self._last_setpoint_capability is not None and self._last_setpoint_capability != setpoint["capability"]:
            self._last_observed_setpoint = None
            self._last_recommended_temp = None
            self._logger(f"AdaptiveControlService: Active setpoint switched to {setpoint['label']} — change "
                         "detection restarted", {"from": self._last_setpoint_capability, "to": setpoint["capability"]})
        self._last_setpoint_capability = setpoint["capability"]
        if not self._device.has_capability(setpoint["capability"]):
            self._logger(f"AdaptiveControlService: {setpoint['capability']} capability not available")
            return None
        current = self._device.get_capability_value(setpoint["capability"])
        if current is None:
            self._logger(f"AdaptiveControlService: No current {setpoint['label']} available")
            return None
        return current

    # ── De regelcyclus ────────────────────────────────────────────────────────

    async def execute_control_cycle(self) -> None:
        """Schrijfacties van de regelcyclus hebben herkomst 'adaptive', ook als de lus vanuit de instellingen start."""
        await with_write_origin("adaptive", self._run_control_cycle)

    async def _run_control_cycle(self) -> None:  # noqa: C901, PLR0912, PLR0915 - één doorlopende cyclus, zoals de hoofdrepo
        if not self._is_enabled:
            return
        self._logger("=== Adaptive Control Cycle (All Components) ===")
        device = self._device
        try:
            indoor = self._external_temperature.get_indoor_temperature()
            if indoor is None:
                self._logger("AdaptiveControlService: No external temperature available, skipping cycle")
                await self._skip_cycle("no_indoor_temperature")
                return
            current_setpoint = self._get_effective_target_temp()
            if current_setpoint is None:
                self._logger("AdaptiveControlService: No warmtepomp setpoint available, skipping cycle")
                await self._skip_cycle("no_heat_pump_setpoint")
                return
            desired = device.get_capability_value("target_temperature.indoor")
            if desired is None:
                self._logger("AdaptiveControlService: No desired indoor temperature set, skipping cycle")
                await self._skip_cycle("no_desired_indoor_temperature")
                return
            if device.get_store_value(self.STORE_KEY_MISSING_NOTIFIED):
                await device.set_store_value(self.STORE_KEY_MISSING_NOTIFIED, None)

            control = self._get_control_params()
            positional = control["mode"] == "positional"
            await self._handle_control_mode(control["mode"], current_setpoint)
            self._positional_pi.set_params({"kp": control["kp"], "tiHours": control["tiHours"]})
            basis = await self._resolve_positional_basis(current_setpoint) if positional else None
            if positional and basis is None:
                self._logger("AdaptiveControlService: heat pump curve not read yet after start, skipping cycle")
                await self._skip_cycle("heat_pump_curve_not_read")
                return

            # Een binnentemperatuur die steeds gelijk blijft: na 12 uur een melding, na 24 uur niet meer op corrigeren
            staleness = self._external_temperature.get_indoor_staleness()
            await self._track_indoor_staleness(staleness)
            if staleness == "stale":
                self._logger("AdaptiveControlService: Indoor temperature unchanged for 24 h, not correcting on it")
                await self._indoor_unchanged_fallback(basis, current_setpoint)
                return

            # Verrekenen bij waarneming: ging het setpoint naar het vorige advies (binnen 1 °C), dan heeft de flow
            # het toegepast en gaat die stap van de accumulator af; andere wijzigingen zijn handmatig
            if (not positional and self._last_observed_setpoint is not None
                    and current_setpoint != self._last_observed_setpoint):
                applied = current_setpoint - self._last_observed_setpoint
                if self._last_recommended_temp is not None and abs(current_setpoint - self._last_recommended_temp) <= 1.0:
                    self._accumulated_adjustment -= applied
                    await device.set_store_value(self.STORE_KEY_ACCUMULATED_ADJUSTMENT, self._accumulated_adjustment)
                    self._logger("AdaptiveControlService: Recommendation applied — accumulator settled",
                                 {"appliedDelta": applied, "remainingAccumulated": _fixed(self._accumulated_adjustment, 2)})
                else:
                    self._logger("AdaptiveControlService: Manual setpoint change detected — accumulator untouched",
                                 {"from": self._last_observed_setpoint, "to": current_setpoint})
            self._last_observed_setpoint = current_setpoint

            self._record_indoor_temp(indoor)
            # Uitloopaanpassing vóór de exits; positioneel ten opzichte van basis + PI-uitgang, zonder staplimiet
            coast_reference = (basis["value"] + self._last_feedforward
                               + self._positional_pi.output(desired + self._last_target_shift - indoor)
                               if basis else current_setpoint)
            coast = self._compute_coast_adjustment(coast_reference, not positional)
            coast_adj = coast["adj"]

            if not control["coastEnabled"] and self._coast_active:
                self._coast_active = False
                self._cooldown_cycle_count = 0
                self._coast_cycle_count = 0
                self._logger("AdaptiveControl: coast disabled for this control setting — coast ended")
            # Harde exit
            if self._coast_active and self._is_cooldown_exit_condition(indoor, desired):
                self._end_coast()
                self._consecutive_watchdog_exits = 0
                self._logger(f"AdaptiveControl: 🌡️ EXIT-hard — Tist {_fixed(indoor, 1)}°C onder drempel, "
                             "PI-integraalterm gereset")
            # Zachte exit
            if self._coast_active and self._is_stale_coast(coast_adj):
                self._end_coast()
                self._consecutive_watchdog_exits = 0
                self._logger(f"AdaptiveControl: 🌿 EXIT-zacht — kamer daalt, coastAdj={_fixed(coast_adj, 2)}°C "
                             "verwaarloosbaar, PI hervat")
            # Bewaking
            max_cycles = _default(device.get_setting("adaptive_cooldown_max_cycles"), self.COAST_MAX_CYCLES)
            if self._coast_active and self._coast_cycle_count >= max_cycles:
                self._end_coast()
                self._consecutive_watchdog_exits += 1
                self._logger(f"AdaptiveControl: ⏱️ EXIT-watchdog — coast actief voor {js_str(max_cycles)} cycli "
                             f"({js_str(max_cycles * 5)} min), PI hervat")
                # Herhaald: uitlopen kan de warmte niet kwijt, waarschijnlijk een externe warmtebron
                if self._consecutive_watchdog_exits >= 2:
                    self._logger(f"AdaptiveControl: ⚠️ WARN — {self._consecutive_watchdog_exits} opeenvolgende "
                                 "watchdog-exits; vermoedelijk externe warmtebron (zon/houtkachel), coast kan dit "
                                 "niet compenseren")
            # Activeren pas na alle exits
            if not self._coast_active and control["coastEnabled"]:
                self._coast_active = self._is_cooldown_confirmed(indoor, desired)
                if self._coast_active:
                    self._coast_cycle_count = 0
                    self._logger(f"AdaptiveControl: 🌊 afkoelmodus geactiveerd (cycle {self._cooldown_cycle_count}) — "
                                 f"Tist {_fixed(indoor, 1)}°C > Tsoll {_fixed(desired, 1)}°C")
            if self._coast_active:
                self._coast_cycle_count += 1

            self._logger(f"Indoor: {_fixed(indoor, 1)}°C, Desired: {_fixed(desired, 1)}°C, Setpoint: "
                         f"{_fixed(current_setpoint, 1)}°C [{self.setpoint_register_label}]"
                         f"{' 🌊 COAST' if self._coast_active else ''}")

            # Positioneel vervangt de PI-stap de klassieke PI en draait pas na de optimalisatoren (die het kamerdoel
            # verschuiven)
            sensor_data = {"indoorTemp": indoor, "targetTemp": desired, "timestamp": node_compat.now_ms()}
            heating_action = None if positional else await self._heating_controller.calculate_action(sensor_data)
            # Homey kan de app stoppen zonder onUninit: de fouten van elke klassieke ronde bewaren, met het tijdstip
            if not positional:
                await self._save_pi_history()

            price_action = None
            if device.get_setting("price_optimizer_enabled"):
                try:
                    price_action = self._energy_optimizer.calculate_action(indoor, desired)
                    await self._update_energy_price_capabilities()
                    await self._check_price_threshold_crossed()
                    await self._detect_price_blocks()
                except Exception as err:  # noqa: BLE001
                    device.error("Energy optimizer failed:", err)

            cop_action = None
            cop_enabled = device.get_setting("cop_optimizer_enabled")
            cop_calculation = device.get_setting("cop_calculation_enabled") is not False
            if cop_enabled and cop_calculation:
                try:
                    current_cop = js_or(device.get_capability_value("adlar_cop"), 0)
                    daily_cop = js_or(device.get_capability_value("adlar_cop_daily"), 0)
                    outdoor = await self._get_effective_outdoor_temp()
                    # Stilstand sluit de run af waarvan de optimizer leert
                    frequency = device.get_capability_value("measure_frequency.compressor_freq")
                    if frequency == 0 and self._cop_optimizer.compressor_stopped(node_compat.now_ms()):
                        await self._save_learned_state("cop_optimizer_state")
                    # Zonder buitentemperatuur de COP-stap overslaan, niet rekenen met 0 °C
                    if outdoor is None:
                        self._logger("AdaptiveControlService: No outdoor temperature available — skipping COP "
                                     "optimizer this cycle")
                    else:
                        # COP 0 = geen geldige meting; een onbekende dag-COP valt terug op de huidige
                        if current_cop > 0:
                            cop_action = self._cop_optimizer.calculate_action(
                                current_cop, daily_cop if daily_cop > 0 else current_cop, outdoor, current_setpoint)
                        else:
                            self._logger("AdaptiveControlService: No valid COP measurement — skipping COP optimizer "
                                         "this cycle")
                        # Leren op de ingestelde temperatuur: die verandert het advies
                        if current_cop > 0 and frequency is not None and frequency > 0:
                            if self._cop_optimizer.add_measurement({
                                    "timestamp": node_compat.now_ms(), "outdoorTemp": outdoor, "setpoint": current_setpoint,
                                    "supplyTemp": device.get_capability_value("measure_temperature.outlet"),
                                    "cop": current_cop, "electricPower": device.get_capability_value("measure_power")}):
                                await self._save_learned_state("cop_optimizer_state")
                except Exception as err:  # noqa: BLE001
                    device.error("COP optimizer failed:", err)
            elif cop_enabled and not cop_calculation:
                self._logger("⚠️ COP optimizer skipped: cop_calculation_enabled is off (required dependency)")

            # Gebouwmodel, thermisch advies en wind; een fout laat de cyclus met veilige waarden doorgaan
            metrics = {"copConfidence": self._calculate_cop_confidence(), "buildingModelConfidence": 0,
                       "priceDataAvailable": len(self._energy_optimizer.get_price_data()) > 0}
            thermal_action = {"adjustment": 0, "reason": "Building model unavailable", "priority": "low"}
            wind_value = 0
            try:
                building = await self._building_model.get_diagnostic_status()
                metrics["buildingModelConfidence"] = building["confidence"] / 100
                self._logger(f"📊 Confidence: COP={_fixed(metrics['copConfidence'] * 100, 0)}%, "
                             f"Building={_fixed(metrics['buildingModelConfidence'] * 100, 0)}%, "
                             f"Price={'Yes' if metrics['priceDataAvailable'] else 'No'}")
                # De geleerde waarden pas vanaf 50 % zekerheid, daaronder die van het profiel
                learned = self._building_model.get_stable_model()
                profile_key = js_or(device.get_setting("building_profile"), "average")
                model = learned if building["confidence"] >= 50 else BUILDING_PROFILES.get(
                    profile_key, BUILDING_PROFILES["average"])
                tau = model["C"] / model["UA"] if model["UA"] > 0 else 0
                self._heating_controller.set_thermal_inertia(tau)
                # Met het gebouwmodel uit telt de ingestelde dode zone; anders bepaalt UA haar
                self._heating_controller.set_dynamic_deadband_ua(model["UA"] if building["enabled"] else 0)
                self._energy_optimizer.set_thermal_capacity(model["C"])

                outdoor_thermal = await self._get_effective_outdoor_temp()
                if outdoor_thermal is None:
                    self._logger("AdaptiveControlService: No outdoor temperature available — skipping "
                                 "thermal/wind/forecast step this cycle")
                else:
                    await self._update_weather_forecast_advice(outdoor_thermal)
                    thermal_action = self._building_model.calculate_thermal_adjustment(
                        {"indoorTemp": indoor, "targetIndoorTemp": desired, "outdoorTemp": outdoor_thermal})
                    # Windcorrectie: alleen positioneel, als eigen term na de weging
                    if device.get_setting("wind_correction_enabled"):
                        wind = self._wind_correction.calculate_correction({
                            "roomTarget": desired, "outdoorTemp": outdoor_thermal, "basis": basis,
                            "appCurve": self._app_curve()})
                        wind_value = wind["correction"]
                        if wind_value != 0:
                            speed = wind["windSpeed"]
                            self._logger(
                                f"💨 Wind correction: {_signed(wind_value)}°C (wind: "
                                f"{_fixed(speed, 1) if speed is not None else 'undefined'} km/h, reference: "
                                f"{_fixed(wind['referenceWind'], 1)} km/h [{wind['referenceSource']}], β: "
                                f"{js_str(wind['beta'])} [{wind['sensitivity']}], effective outdoor "
                                f"{_fixed(-wind['outdoorShift'], 2)} K{', CAPPED' if wind['capped'] else ''})")
            except Exception as err:  # noqa: BLE001
                self._logger("AdaptiveControlService: Building model/thermal step failed, using defaults",
                             {"error": str(err)})

            coast_action = (self._build_coast_action(coast_adj, coast["outletTemp"], coast["dropRate"],
                                                     coast["dropRateMultiplier"])
                            if self._coast_active and coast["outletTemp"] is not None else None)
            if coast_action:
                self._logger(f"🌊 Coast: {_fixed(coast_action['adjustment'], 2)}°C (sterkte: "
                             f"{_fixed(coast_action['strength'] * 100, 0)}%, watchdog: {self._coast_cycle_count}/"
                             f"{self.COAST_MAX_CYCLES})")

            # Positioneel verschuiven prijs en COP het kamerdoel in plaats van het advies (de integraal werkt ze
            # anders weg) en volgt de basis die verschuiving; de thermische component doet dan niet mee
            decision_metrics = {**metrics, "thermalExcluded": True} if positional else metrics
            if positional and basis:
                optimizers = self._decision_maker.combine_actions_with_thermal(
                    None, cop_action, price_action, None, decision_metrics, coast_action)
                # De verschuiving beweegt hooguit 0,24 °C per uur
                self._last_target_shift = limit_target_shift(room_target_shift(optimizers["breakdown"]),
                                                             self._last_target_shift, self._control_interval_ms)
                self._last_feedforward = basis_feedforward(self._last_target_shift, basis, self._app_curve())
                heating_action = await self._positional_heating_action(
                    desired + self._last_target_shift - indoor, current_setpoint)
            combined = self._decision_maker.combine_actions_with_thermal(
                heating_action, cop_action, price_action, None if positional else thermal_action, decision_metrics,
                coast_action)
            if positional:
                # De optimalisatoren werken via het kamerdoel: hun aandeel wordt de meekoppeling van de basis
                combined["finalAdjustment"] += (self._last_feedforward - combined["breakdown"]["efficiency"]
                                                - combined["breakdown"]["cost"])
                combined["reasoning"].append(f"Room target shift (price/COP): {_fixed(self._last_target_shift, 2)}°C, "
                                             f"basis follows {_fixed(self._last_feedforward, 2)}°C")
            # Wind als ongewogen optelterm, los van de zekerheid van het gebouwmodel
            if wind_value != 0:
                combined["finalAdjustment"] += wind_value
                combined["breakdown"]["wind"] = wind_value
                combined["reasoning"].append(f"Wind (additive): {_signed(wind_value)}°C relative to the average wind")

            weights = combined.get("effectiveWeights")
            if weights:
                self._logger(f"⚖️ Effective Weights: Comfort={_fixed(weights['comfort'] * 100, 1)}%, "
                             f"Efficiency={_fixed(weights['efficiency'] * 100, 1)}%, "
                             f"Cost={_fixed(weights['cost'] * 100, 1)}%, "
                             f"Thermal={_fixed(js_or(weights.get('thermal'), 0) * 100, 1)}%, "
                             f"Coast={_fixed(js_or(weights.get('coast'), 0) * 100, 1)}%")
            breakdown = combined["breakdown"]
            self._logger(f"Breakdown: Comfort={_fixed(breakdown['comfort'], 2)}°C, "
                         f"Efficiency={_fixed(breakdown['efficiency'], 2)}°C, Cost={_fixed(breakdown['cost'], 2)}°C, "
                         f"Thermal={_fixed(js_or(breakdown.get('thermal'), 0), 2)}°C, "
                         f"Coast={_fixed(js_or(breakdown.get('coast'), 0), 2)}°C, "
                         f"Wind={_fixed(js_or(breakdown.get('wind'), 0), 2)}°C")
            self._logger(f"Final Adjustment: {_fixed(combined['finalAdjustment'], 2)}°C ({combined['priority']} "
                         "priority)")
            for reason in combined["reasoning"]:
                self._logger(f"  - {reason}")

            # Klassiek: kleine bijdragen tellen over cycli op in de (begrensde) accumulator; positioneel niet
            if not positional:
                clamp = self.ACCUMULATOR_CLAMP
                self._accumulated_adjustment = max(-clamp, min(clamp, self._accumulated_adjustment
                                                               + combined["finalAdjustment"]))
                await device.set_store_value(self.STORE_KEY_ACCUMULATED_ADJUSTMENT, self._accumulated_adjustment)
                self._logger("AdaptiveControlService: Accumulator updated", {
                    "cycleAdjustment": _fixed(combined["finalAdjustment"], 2),
                    "accumulated": _fixed(self._accumulated_adjustment, 2)})

            # Advies: klassiek setpoint + afgeronde accumulator; positioneel basis + correctie
            recommended = (self._positional_recommendation(basis, combined["finalAdjustment"]) if basis
                           else self._clamp_recommendation(current_setpoint + js_round(self._accumulated_adjustment)))
            await self._update_diagnostics_capability(combined)
            await self._trigger_simulation_update(current_setpoint, recommended, combined, metrics)

            # Wijzigingsdetectie; de eerste keer vanaf het huidige setpoint, zodat alleen een echte afwijking telt
            if self._last_recommended_temp is None:
                self._last_recommended_temp = current_setpoint
            changed = recommended != self._last_recommended_temp
            # Positioneel is het advies een stand: alleen opnieuw melden als die verandert
            significant = not positional and heating_action is not None
            self._logger(f"AdaptiveControlService: Recommendation check — changed: {js_str(changed)} (prev: "
                         f"{js_str(self._last_recommended_temp)}°C, new: {js_str(recommended)}°C), significant: "
                         f"{js_str(significant)}")
            if not changed and not significant:
                self._logger("AdaptiveControlService: No significant action needed and recommendation unchanged")
                self._simulated_target_temp = recommended if positional else current_setpoint
                if device.has_capability("adlar_simulated_target"):
                    device.set_capability_value("adlar_simulated_target", self._simulated_target_temp)
                self._last_control_cycle_time = node_compat.now_ms()
                return

            self._last_recommended_temp = recommended
            self._logger("⚙️ FLOW-ASSISTED MODE: Triggering recommendation for user flow execution")
            await self._trigger_temperature_recommendation(current_setpoint, recommended, combined,
                                                           metrics["buildingModelConfidence"],
                                                           "cooldown" if self._coast_active else "heating")
            self._simulated_target_temp = recommended
            if device.has_capability("adlar_simulated_target"):
                device.set_capability_value("adlar_simulated_target", recommended)
            self._last_control_cycle_time = node_compat.now_ms()
        except Exception as err:  # noqa: BLE001
            self._logger("AdaptiveControlService: Control cycle error", {"error": str(err)})
            self._clear_advice()

    def _end_coast(self) -> None:
        """Uitlopen beëindigen; de PI-integraal begint opnieuw."""
        self._heating_controller.reset_history()
        self._coast_active = False
        self._cooldown_cycle_count = 0
        self._coast_cycle_count = 0

    # ── PI-geschiedenis ───────────────────────────────────────────────────────

    async def _save_pi_history(self) -> None:
        """De foutgeschiedenis met het tijdstip van deze regelronde."""
        try:
            await self._device.set_store_value(self.STORE_KEY_PI_HISTORY, {
                "errors": self._heating_controller.get_error_history(), "savedAt": node_compat.now_ms()})
        except Exception as err:  # noqa: BLE001
            self._logger("AdaptiveControlService: Failed to save PI history", {"error": str(err)})

    async def _restore_pi_history(self) -> None:
        """Alleen een geschiedenis van hoogstens 24 regelrondes (2 uur) oud: na een langere stilstand zeggen de fouten
        niets meer over de kamer. Een kale lijst zonder tijdstip (oudere versies, bij het uitzetten) ook niet."""
        try:
            stored = self._device.get_store_value(self.STORE_KEY_PI_HISTORY)
            if not isinstance(stored, dict):
                if isinstance(stored, list) and stored:
                    self._logger("AdaptiveControlService: PI history without a time — not restored")
                return
            errors, saved_at = stored.get("errors"), stored.get("savedAt")
            if (not isinstance(errors, list) or not all(_finite_number(e) for e in errors)
                    or not _finite_number(saved_at)):
                self._logger("AdaptiveControlService: Invalid PI history — not restored")
                return
            age_ms = node_compat.now_ms() - saved_at
            if age_ms > DEVICE_CONSTANTS["ADAPTIVE_PI_HISTORY_SIZE"] * self._control_interval_ms:
                self._logger("AdaptiveControlService: PI history older than 2 hours — not restored",
                             {"ageMinutes": js_round(age_ms / 60000)})
                return
            if errors:
                self._heating_controller.restore_history(errors)
                self._logger("AdaptiveControlService: PI history restored", {"historySize": len(errors)})
        except Exception as err:  # noqa: BLE001
            self._logger("AdaptiveControlService: Failed to restore PI history", {"error": str(err)})

    # ── Triggerkaarten ────────────────────────────────────────────────────────

    async def _trigger(self, card_id: str, tokens: dict, state: dict | None = None) -> None:
        await self._device.homey.flow.get_device_trigger_card(card_id).trigger(self._device, tokens, state)

    async def _trigger_status_change(self, status: str, reason: str) -> None:
        try:
            await self._trigger("adaptive_status_change", {"status": status, "reason": reason})
            self._logger("AdaptiveControlService: Triggered adaptive_status_change flow card")
        except Exception as err:  # noqa: BLE001
            self._logger("AdaptiveControlService: Failed to trigger adaptive_status_change", {"error": str(err)})

    async def _trigger_temperature_recommendation(self, current: float, recommended: float, combined: dict,
                                                  building_confidence: float = 0,
                                                  control_mode: str = "heating") -> None:
        try:
            await self._trigger("temperature_adjustment_recommended", {
                "current_temperature": current, "recommended_temperature": recommended,
                "adjustment": combined["finalAdjustment"], "reason": "; ".join(combined["reasoning"]),
                "controller": "weighted", "building_model_confidence": js_round(building_confidence * 100),
                "control_mode": control_mode})
            self._logger("AdaptiveControlService: Triggered temperature_adjustment_recommended flow card",
                         {"confidence": f"{js_round(building_confidence * 100)}%"})
        except Exception as err:  # noqa: BLE001
            self._logger("AdaptiveControlService: Failed to trigger temperature_adjustment_recommended",
                         {"error": str(err)})

    async def _trigger_simulation_update(self, current: float, simulated: float, combined: dict,
                                         metrics: dict) -> None:
        """Elke cyclus, met de volledige verdeling, voor bewaking."""
        try:
            delta = simulated - current
            breakdown = combined["breakdown"]
            await self._trigger("adaptive_simulation_update", {
                "simulated_target": simulated, "actual_target": current, "delta": delta,
                "adjustment": combined["finalAdjustment"], "comfort_component": breakdown["comfort"],
                "efficiency_component": breakdown["efficiency"], "cost_component": breakdown["cost"],
                "coast_component": _default(breakdown.get("coast"), 0),
                "building_model_confidence": js_round(metrics["buildingModelConfidence"] * 100),
                "cop_confidence": js_round(metrics["copConfidence"] * 100),
                "reasoning": "; ".join(combined["reasoning"])})
            self._logger("AdaptiveControlService: Triggered adaptive_simulation_update flow card", {
                "simulated": f"{js_str(simulated)}°C", "delta": f"{js_str(delta)}°C",
                "confidence": f"{js_round(metrics['buildingModelConfidence'] * 100)}%"})
        except Exception as err:  # noqa: BLE001
            self._logger("AdaptiveControlService: Failed to trigger adaptive_simulation_update", {"error": str(err)})

    # ── Buitentemperatuur en weersverwachting ─────────────────────────────────

    async def _get_effective_outdoor_temp(self) -> float | None:
        """Actie (binnen 1 uur) > Open-Meteo > sensor van de pomp; zonder ingestelde locatie gaat de sensor vóór
        Open-Meteo (de verwachting is dan voor de standaardlocatie). None zonder enige bron."""
        device = self._device
        ttl = 1 * 60 * 60 * 1000
        now = node_compat.now_ms()
        stored_ts = device.get_store_value("external_outdoor_temp_timestamp")
        if isinstance(stored_ts, (int, float)) and not isinstance(stored_ts, bool) and (now - stored_ts) < ttl:
            flow_temp = device.get_capability_value("adlar_external_ambient")
            if flow_temp is not None and -50 < flow_temp < 60:
                self._logger("AdaptiveControlService: Using flow card outdoor temp",
                             {"temp": _fixed(flow_temp, 1), "ageMin": js_round((now - stored_ts) / 60000)})
                return flow_temp
        if self._weather_forecast and not self._weather_forecast.is_location_user_set():
            sensor = device.get_outdoor_temperature_with_fallback()
            if sensor is not None:
                self._logger("AdaptiveControlService: Using heat pump outdoor temp (forecast location not set)",
                             {"temp": _fixed(sensor, 1)})
                return sensor
        if self._weather_forecast:
            forecast = self._weather_forecast.get_temp_at(0)
            if forecast is not None:
                self._logger("AdaptiveControlService: Using Open-Meteo outdoor temp (flow card stale/absent)",
                             {"temp": _fixed(forecast, 1)})
                return forecast
        return device.get_outdoor_temperature_with_fallback()

    async def _update_weather_forecast_advice(self, current_outdoor: float) -> None:
        device = self._device
        if device.get_setting("enable_weather_forecast") is not True:
            return
        try:
            if not self._weather_forecast.has_fresh_forecast():
                await self._weather_forecast.update_forecast()
            advice = self._weather_forecast.calculate_advice(current_outdoor, 6)
            if not advice:
                return
            if device.has_capability("adlar_forecast_advice"):
                device.set_capability_value("adlar_forecast_advice", advice["adviceText"])
            if device.has_capability("adlar_optimal_delay"):
                device.set_capability_value("adlar_optimal_delay", advice["delayHours"])
            correction = self._weather_forecast.get_current_cop_correction_pct()
            if correction is not None and device.has_capability("adlar_forecast_cop_correction"):
                device.set_capability_value("adlar_forecast_cop_correction", correction)
            # De triggerkaart alleen bij een betekenisvol ander advies
            signature = (f"{js_str(advice['delayHours'])}|{_fixed(advice['currentCop'], 2)}|"
                         f"{_fixed(advice['expectedCop'], 2)}")
            if signature != self._last_forecast_advice_signature:
                self._last_forecast_advice_signature = signature
                await self._trigger_forecast_heating_advice(advice)
        except Exception as err:  # noqa: BLE001
            self._logger("AdaptiveControlService: Weather forecast advice update failed", {"error": str(err)})

    async def _trigger_forecast_heating_advice(self, advice: dict) -> None:
        try:
            await self._trigger("forecast_heating_advice", {
                "delay_hours": advice["delayHours"], "expected_cop": advice["expectedCop"],
                "current_cop": advice["currentCop"], "advice_text": advice["adviceText"]})
            self._logger("AdaptiveControlService: Triggered forecast_heating_advice flow card", {
                "delayHours": advice["delayHours"], "currentCop": _fixed(advice["currentCop"], 2),
                "expectedCop": _fixed(advice["expectedCop"], 2)})
        except Exception as err:  # noqa: BLE001
            self._logger("AdaptiveControlService: Failed to trigger forecast_heating_advice", {"error": str(err)})

    async def on_defrost_complete(self, outdoor_temp: float, duration_sec: float) -> None:
        """Een afgeronde ontdooiing voor de ontdooileerder (bit 8 van register 0x0000 van aan naar uit)."""
        humidity = None
        forecast = self._weather_forecast.get_forecast()
        if forecast and forecast["hourly"]:
            humidity = forecast["hourly"][0].get("humidity")
        self._defrost_learner.record_event(outdoor_temp, duration_sec, humidity)
        await self._save_learned_state("defrost_learning_state")
        self._logger("AdaptiveControlService: Defrost event recorded", {
            "outdoorTemp": f"{_fixed(outdoor_temp, 1)}°C", "durationSec": f"{_fixed(duration_sec, 0)}s",
            "humidity": f"{js_str(humidity)}%" if humidity is not None else "unknown",
            "totalEvents": self._defrost_learner.get_event_count()})

    async def receive_external_temperature(self, temperature: float) -> None:
        await self._external_temperature.receive_external_temperature(temperature)

    # ── Instellingen ──────────────────────────────────────────────────────────

    async def _load_priority_settings(self, get: Callable[[str], Any] | None = None) -> None:
        """``get`` geeft de nieuwe instellingen tijdens on_settings; Homey bewaart ze pas daarna."""
        get = get or self._device.get_setting
        try:
            comfort = _default(get("priority_comfort"), 60)
            efficiency = _default(get("priority_efficiency"), 25)
            cost = _default(get("priority_cost"), 15)
            thermal = _default(get("priority_thermal"), 20)
            if comfort == 0 and efficiency == 0 and cost == 0 and thermal == 0:
                self._logger("AdaptiveControlService: All priorities are 0%, using defaults (60/25/15/20)")
                self._decision_maker.set_priorities(dict(_DEFAULT_PRIORITIES))
                return
            # De beslisser normaliseert zelf naar een som van 1
            self._decision_maker.set_priorities({"comfort": comfort / 100, "efficiency": efficiency / 100,
                                                 "cost": cost / 100, "thermal": thermal / 100})
            self._logger("AdaptiveControlService: Priorities loaded from settings", {
                "comfort": f"{js_str(comfort)}%", "efficiency": f"{js_str(efficiency)}%", "cost": f"{js_str(cost)}%",
                "thermal": f"{js_str(thermal)}%", "normalized": self._decision_maker.get_priorities()})
        except Exception as err:  # noqa: BLE001
            self._logger("AdaptiveControlService: Failed to load priority settings, using defaults",
                         {"error": str(err)})
            self._decision_maker.set_priorities(dict(_DEFAULT_PRIORITIES))

    async def _load_price_settings(self) -> None:
        get = self._device.get_setting
        optimizer = self._energy_optimizer
        try:
            price_mode = _default(get("price_calculation_mode"), "all_in")
            supplier_fee = _default(get("supplier_fee_inc_vat"), 0.0182)
            energy_tax = _default(get("electricity_tax_inc_vat"), 0.11085)
            vat = _default(get("vat_percentage"), 21)
            very_low = _default(get("price_threshold_very_low"), 0.04)
            low = _default(get("price_threshold_low"), 0.06)
            normal = _default(get("price_threshold_normal"), 0.10)
            high = _default(get("price_threshold_high"), 0.12)
            optimizer.set_price_mode(price_mode)
            # Automatische of vaste drempels (bestaande installaties zijn naar 'fixed' gemigreerd)
            threshold_mode = "auto" if get("price_threshold_mode") == "auto" else "fixed"
            optimizer.set_threshold_mode(threshold_mode)
            optimizer.set_financial_components({"storageFee": supplier_fee, "energyTax": energy_tax,
                                                "vatPercentage": vat})
            optimizer.set_thresholds({"veryLow": very_low, "low": low, "normal": normal, "high": high})
            self._logger("AdaptiveControlService: Price settings loaded from device settings", {
                "priceMode": price_mode, "thresholdMode": threshold_mode,
                "supplierFee": f"€{_fixed(supplier_fee, 4)}/kWh", "energyTax": f"€{_fixed(energy_tax, 5)}/kWh",
                "vatPercentage": f"{js_str(vat)}%",
                "thresholds": {"veryLow": f"€{_fixed(very_low, 4)}/kWh", "low": f"€{_fixed(low, 4)}/kWh",
                               "normal": f"€{_fixed(normal, 4)}/kWh", "high": f"€{_fixed(high, 4)}/kWh"}})
        except Exception as err:  # noqa: BLE001
            self._logger("AdaptiveControlService: Failed to load price settings, using defaults", {"error": str(err)})
            optimizer.set_price_mode("all_in")
            optimizer.set_threshold_mode("fixed")
            optimizer.set_financial_components({"storageFee": 0.0182, "energyTax": 0.11085, "vatPercentage": 21})
            optimizer.set_thresholds({"veryLow": 0.04, "low": 0.06, "normal": 0.10, "high": 0.12})

    def on_connection_restored(self) -> None:
        """Na herverbinden meteen een cyclus (na 3 s, zodat het verversen van de registers eerst klaar is)."""
        if not self._is_enabled or self._control_loop_interval is None:
            return
        self._logger("AdaptiveControlService: Connection restored — scheduling immediate cycle")

        def cycle() -> None:
            node_compat.spawn(self.execute_control_cycle(), lambda err: self._device.error(
                "AdaptiveControlService: Post-reconnect cycle failed:", err))

        self._device.homey.set_timeout(cycle, 3000)

    def update_pi_parameters(self, kp: float, ki: float, deadband: float) -> None:
        self._heating_controller.update_parameters(kp, ki, deadband)
        self._logger("AdaptiveControlService: PI parameters updated", {"Kp": kp, "Ki": ki, "deadband": deadband})

    async def reset_pi_history(self) -> None:
        """PI-geschiedenis, accumulator en positionele integraal op 0 (bijv. na een standwissel)."""
        device = self._device
        self._heating_controller.reset_history()
        await device.set_store_value(self.STORE_KEY_PI_HISTORY, [])
        self._accumulated_adjustment = 0
        await device.set_store_value(self.STORE_KEY_ACCUMULATED_ADJUSTMENT, 0)
        self._positional_pi.reset()
        await device.set_store_value(self.STORE_KEY_POSITIONAL_INTEGRAL, 0)
        self._logger("AdaptiveControlService: PI history and accumulator reset")

    def get_status(self) -> dict:
        setpoint = self._resolve_active_setpoint()
        return {
            "enabled": self._is_enabled,
            "lastControlCycle": self._last_control_cycle_time if self._last_control_cycle_time > 0 else None,
            "controlIntervalMinutes": self._control_interval_ms / 60000,
            "hasExternalTemperature": self._external_temperature.is_configured(),
            "currentIndoorTemp": self._external_temperature.get_indoor_temperature(),
            "currentTargetTemp": self._device.get_capability_value(setpoint["capability"]) if setpoint else None,
            "piControllerStatus": self._heating_controller.get_status(),
        }

    def _defer_set_settings(self, settings: dict, done: str, failed: str) -> None:
        """setSettings uitstellen tot na de lopende instellingenwijziging (zoals de hoofdrepo met setTimeout)."""
        device = self._device

        async def write() -> None:
            try:
                await device.set_settings(settings)
                self._logger(done)
            except Exception as err:  # noqa: BLE001
                device.error(failed, err)

        device.homey.set_timeout(lambda: device.homey.spawn(write()), DEVICE_CONSTANTS["SETTINGS_DEFER_DELAY_MS"])

    async def on_settings(self, old_settings: dict, new_settings: dict, changed_keys: list[str]) -> None:  # noqa: ARG002, C901, PLR0912
        """Gewijzigde instellingen direct toepassen (door de ServiceCoordinator aangeroepen)."""
        self._logger("AdaptiveControlService: Settings changed", {"changedKeys": changed_keys})
        device = self._device
        changed = set(changed_keys)

        if "adaptive_control_enabled" in changed:
            enabled = new_settings.get("adaptive_control_enabled")
            if enabled and not self._is_enabled:
                try:
                    await self.start()
                except Exception as err:  # noqa: BLE001
                    # Bijvoorbeeld aangezet vóórdat er een binnentemperatuur binnenkwam: de instelling weer uit
                    self._logger("AdaptiveControlService: Failed to start - resetting setting", {"error": str(err)})

                    async def reset() -> None:
                        try:
                            await device.set_settings({"adaptive_control_enabled": False})
                            self._logger("AdaptiveControlService: adaptive_control_enabled reset to false")
                        except Exception as settings_err:  # noqa: BLE001
                            self._logger("AdaptiveControlService: Failed to reset adaptive_control_enabled setting:",
                                         settings_err)

                    device.homey.set_timeout(lambda: device.homey.spawn(reset()), 100)
            elif not enabled and self._is_enabled:
                await self.stop()

        # De API loopt altijd; deze schakelaar regelt alleen de uitvoersensoren
        if "enable_weather_forecast" in changed:
            enabled = new_settings.get("enable_weather_forecast")
            if not enabled:
                self._last_forecast_advice_signature = None
            self._logger(f"AdaptiveControlService: Weather forecast sensors {'enabled' if enabled else 'disabled'}")
        if "forecast_location_lat" in changed or "forecast_location_lon" in changed:
            await self._weather_forecast.update_forecast(new_settings)
            self._logger("AdaptiveControlService: Weather forecast location updated and forecast refreshed")

        if changed & {"priority_comfort", "priority_efficiency", "priority_cost", "priority_thermal"}:
            await self._load_priority_settings(new_settings.get)
            p = self._decision_maker.get_priorities()
            self._logger("AdaptiveControlService: Priority weights updated", {
                "comfort": f"{js_round(p['comfort'] * 100)}%", "efficiency": f"{js_round(p['efficiency'] * 100)}%",
                "cost": f"{js_round(p['cost'] * 100)}%",
                "thermal": f"{js_round(p['thermal'] * 100)}%" if js_truthy(p.get("thermal")) else "N/A"})

        if changed & {"adaptive_pi_kp", "adaptive_pi_ki", "adaptive_pi_deadband"}:
            pi = resolve_pi_controller_settings(new_settings.get)
            self.update_pi_parameters(pi["Kp"], pi["Ki"], pi["deadband"])

        if "adaptive_min_setpoint" in changed:
            new_min = _default(new_settings.get("adaptive_min_setpoint"), 18)
            self._logger("AdaptiveControlService: Min setpoint changed", {"newValue": f"{js_str(new_min)}°C"})
            self._cop_optimizer.update_min_supply_temp(new_min)
        # De controle tegen het minimum gebeurt in het device
        if "adaptive_max_setpoint" in changed:
            new_max = resolve_max_setpoint(new_settings.get("adaptive_max_setpoint"),
                                           DEVICE_CONSTANTS["ADAPTIVE_MAX_SETPOINT"])
            self._logger("AdaptiveControlService: Max setpoint changed", {"newValue": f"{js_str(new_max)}°C"})
            self._cop_optimizer.update_max_supply_temp(min(55, new_max))

        if "price_calculation_mode" in changed:
            self._energy_optimizer.set_price_mode(new_settings.get("price_calculation_mode"))
        if "price_threshold_mode" in changed:
            self._energy_optimizer.set_threshold_mode("auto" if new_settings.get("price_threshold_mode") == "auto"
                                                      else "fixed")
        if changed & {"supplier_fee_inc_vat", "electricity_tax_inc_vat", "vat_percentage"}:
            self._energy_optimizer.set_financial_components({
                "storageFee": new_settings.get("supplier_fee_inc_vat"),
                "energyTax": new_settings.get("electricity_tax_inc_vat"),
                "vatPercentage": new_settings.get("vat_percentage")})
        threshold_keys = ("price_threshold_very_low", "price_threshold_low", "price_threshold_normal",
                          "price_threshold_high")
        if changed & set(threshold_keys):
            defaults = (0.04, 0.06, 0.10, 0.12)
            values = [_default(new_settings.get(k), d) for k, d in zip(threshold_keys, defaults, strict=True)]
            self._energy_optimizer.set_thresholds(dict(zip(("veryLow", "low", "normal", "high"), values, strict=True)))

            def shown(key: str, fallback: str) -> str:
                value = new_settings.get(key)
                return fallback if value is None else _fixed(value, 2)

            self._logger("AdaptiveControlService: Price thresholds updated from settings", {
                "veryLow": f"€{shown('price_threshold_very_low', '0.04')}/kWh",
                "low": f"€{shown('price_threshold_low', '0.06')}/kWh",
                "normal": f"€{shown('price_threshold_normal', '0.10')}/kWh",
                "high": f"€{shown('price_threshold_high', '0.12')}/kWh"})

        if "cop_min_acceptable" in changed:
            self._cop_optimizer.update_min_acceptable_cop(resolve_cop_min_acceptable(
                new_settings.get("cop_min_acceptable")))
        if "cop_target" in changed:
            self._cop_optimizer.update_target_cop(resolve_cop_target(new_settings.get("cop_target")))
        if "cop_strategy" in changed:
            self._cop_optimizer.update_strategy(resolve_cop_strategy(new_settings.get("cop_strategy")))
        if "price_max_preheat_offset" in changed:
            self._energy_optimizer.set_max_pre_heat_offset(resolve_max_pre_heat_offset(
                new_settings.get("price_max_preheat_offset")))

        # De app-stooklijn: een gekozen vaste lijn (of de DIY-lijn van de pomp) vult beide velden één keer; anders
        # vult een gekozen positionele stand de startwaarden in, tenzij de gebruiker de lijn zelf zette
        fixed_curve = (self._fixed_curve_from(new_settings.get("adaptive_curve_fixed"))
                       if "adaptive_curve_fixed" in changed else None)
        if fixed_curve:
            await device.set_store_value(self.STORE_KEY_CURVE_USER_SET, True)
            self._defer_set_settings(
                {"adaptive_curve_at_minus15": fixed_curve["atMinus15"],
                 "adaptive_curve_at_plus15": fixed_curve["atPlus15"], "adaptive_curve_fixed": "none"},
                f"AdaptiveControlService: app curve set from fixed curve {js_str(new_settings.get('adaptive_curve_fixed'))}"
                f" ({js_str(fixed_curve['atMinus15'])} / {js_str(fixed_curve['atPlus15'])} °C)",
                "Failed to set the app curve from a fixed curve:")
        elif "adaptive_curve_at_minus15" in changed or "adaptive_curve_at_plus15" in changed:
            await device.set_store_value(self.STORE_KEY_CURVE_USER_SET, True)
        elif "adaptive_control_mode" in changed and not device.get_store_value(self.STORE_KEY_CURVE_USER_SET):
            preset = curve_preset_for(new_settings.get("adaptive_control_mode"))
            if preset:
                self._defer_set_settings(
                    {"adaptive_curve_at_minus15": preset["atMinus15"], "adaptive_curve_at_plus15": preset["atPlus15"]},
                    f"AdaptiveControlService: app curve prefilled ({js_str(preset['atMinus15'])} / "
                    f"{js_str(preset['atPlus15'])} °C)",
                    "Failed to prefill the app curve:")

        # Leerinstellingen werken direct (waarden uit de nieuwe instellingen)
        if ("building_model_forgetting_factor" in changed or "enable_dynamic_pint" in changed
                or any(key in changed for key in EMITTER_DELAY_SETTING_KEYS)):
            await self._building_model.apply_learning_settings(new_settings, changed_keys)

        if "reset_building_model" in changed and new_settings.get("reset_building_model"):
            self._logger("AdaptiveControlService: Building model reset requested via settings")
            try:
                await self._building_model.reset({
                    "buildingProfile": new_settings.get("building_profile"),
                    "enableDynamicPInt": new_settings.get("enable_dynamic_pint"),
                    "forgettingFactor": new_settings.get("building_model_forgetting_factor")})
                self._logger("✅ Building model reset complete")
            except Exception as err:  # noqa: BLE001
                device.error("❌ Building model reset failed:", err)
            finally:
                self._defer_set_settings({"reset_building_model": False},
                                         "🔄 Building model reset toggle automatically disabled",
                                         "Failed to reset building_model toggle:")

    # ── Diagnose ──────────────────────────────────────────────────────────────

    def _clear_advice(self) -> None:
        """Geen advies: ``adlar_simulated_target`` leeg (in Home Assistant *onbekend*), niet een oud setpoint."""
        self._simulated_target_temp = None
        if self._device.has_capability("adlar_simulated_target"):
            self._device.set_capability_value("adlar_simulated_target", None)

    async def _notify_user(self, key: str) -> None:
        device = self._device
        try:
            await device.homey.notifications.create_notification(
                {"excerpt": f"{device.get_name()}: {device.homey.__(key)}"})
        except Exception as err:  # noqa: BLE001
            self._logger("AdaptiveControlService: Failed to send notification", {"key": key, "error": str(err)})

    async def _report_missing_input(self, reason: str) -> None:
        """De gebruiker één keer melden wat er ontbreekt; pas opnieuw als het er tussendoor was of als de regeling
        opnieuw is aangezet."""
        key = MISSING_INPUT_MESSAGES.get(reason)
        if key is None:
            return
        # Na een herstart moet de sensor soms nog zijn eerste waarde sturen: één cyclus afwachten
        if reason == "no_indoor_temperature" and self._last_skip_reason != reason:
            return
        if self._device.get_store_value(self.STORE_KEY_MISSING_NOTIFIED) == reason:
            return
        await self._device.set_store_value(self.STORE_KEY_MISSING_NOTIFIED, reason)
        await self._notify_user(key)

    async def _skip_cycle(self, reason: str) -> None:
        """Een cyclus zonder berekening: het vorige advies vervalt."""
        self._clear_advice()
        await self._report_missing_input(reason)
        await self._report_skipped_cycle(reason)

    async def _report_skipped_cycle(self, reason: str) -> None:
        """Een overgeslagen cyclus zichtbaar in adaptive_control_diagnostics, één keer per nieuwe reden."""
        if reason == self._last_skip_reason:
            return
        self._last_skip_reason = reason
        try:
            if not self._device.has_capability("adaptive_control_diagnostics"):
                return
            self._device.set_capability_value("adaptive_control_diagnostics", js_json_stringify(
                {"timestamp": node_compat.iso_string(), "cycleSkipped": reason}))
        except Exception as err:  # noqa: BLE001
            self._device.error("⚠️ Failed to report skipped control cycle:", err)

    async def _track_indoor_staleness(self, staleness: str) -> None:
        """Eén melding per overgang: na 12 uur, na 24 uur (de regeling stopt met corrigeren) en bij herstel."""
        device = self._device
        if self._last_indoor_staleness is None:
            stored = device.get_store_value(self.STORE_KEY_INDOOR_STALENESS)
            self._last_indoor_staleness = stored if stored in ("warn", "stale") else "fresh"
        if staleness == self._last_indoor_staleness:
            return
        previous = self._last_indoor_staleness
        self._last_indoor_staleness = staleness
        await device.set_store_value(self.STORE_KEY_INDOOR_STALENESS, staleness)
        self._logger(f"AdaptiveControlService: indoor temperature staleness {previous} → {staleness}")
        key = None
        if staleness == "stale":
            key = "adaptive_control.indoor_unchanged_stale"
        elif staleness == "warn" and previous == "fresh":
            key = "adaptive_control.indoor_unchanged_warn"
        elif staleness == "fresh" and previous == "stale":
            key = "adaptive_control.indoor_changed_again"
        if key is not None:
            await self._notify_user(key)

    async def _indoor_unchanged_fallback(self, basis: dict | None, current_setpoint: float) -> None:
        """Binnentemperatuur 24 uur gelijk: positioneel de kale stooklijn (geen PI, geen verschuiving), klassiek
        geen advies. Stopt vanzelf bij de eerste afwijkende meting."""
        if basis is None:
            await self._skip_cycle(SKIP_REASON_INDOOR_UNCHANGED)
            return
        await self._report_skipped_cycle(SKIP_REASON_INDOOR_UNCHANGED)
        device = self._device
        self._positional_pi.reset()
        await device.set_store_value(self.STORE_KEY_POSITIONAL_INTEGRAL, 0)
        self._last_target_shift = 0
        recommended = self._positional_recommendation(basis, 0)
        self._simulated_target_temp = recommended
        if device.has_capability("adlar_simulated_target"):
            device.set_capability_value("adlar_simulated_target", recommended)
        if self._last_recommended_temp is None:
            self._last_recommended_temp = current_setpoint
        if recommended != self._last_recommended_temp:
            self._last_recommended_temp = recommended
            await self._trigger_temperature_recommendation(current_setpoint, recommended, {
                "finalAdjustment": 0,
                "reasoning": [f"Indoor temperature unchanged for {INDOOR_UNCHANGED_STALE_HOURS} h: following the "
                              "heating curve"],
                "priority": "medium"}, 0, "heating")
        self._last_control_cycle_time = node_compat.now_ms()

    async def _update_diagnostics_capability(self, combined: dict) -> None:
        """adaptive_control_diagnostics: verdeling, gewichten, redenen, PI-toestand, COP-leren, bereik en model."""
        self._last_skip_reason = None
        device = self._device
        try:
            if not device.has_capability("adaptive_control_diagnostics"):
                return
            p = self._decision_maker.get_priorities()
            pi = self._heating_controller.get_status()
            cop = self._cop_optimizer.get_diagnostics()
            breakdown = combined["breakdown"]
            weights = combined.get("effectiveWeights")

            def count(level: str) -> int:
                return len([b for b in cop["bucketDetails"] if b["confidence"] == level])

            diagnostics = {
                "timestamp": node_compat.iso_string(),
                "finalAdjustment": js_to_fixed(combined["finalAdjustment"], 2),
                "breakdown": {"comfort": js_to_fixed(breakdown["comfort"], 2),
                              "efficiency": js_to_fixed(breakdown["efficiency"], 2),
                              "cost": js_to_fixed(breakdown["cost"], 2),
                              "coast": js_to_fixed(_default(breakdown.get("coast"), 0), 2)},
                "priorities": {"comfort": js_to_fixed(p["comfort"], 2), "efficiency": js_to_fixed(p["efficiency"], 2),
                               "cost": js_to_fixed(p["cost"], 2),
                               "thermal": js_to_fixed(_default(p.get("thermal"), 0), 2)},
                "effectiveWeights": {
                    "comfort": js_to_fixed(weights["comfort"], 2), "efficiency": js_to_fixed(weights["efficiency"], 2),
                    "cost": js_to_fixed(weights["cost"], 2),
                    "thermal": js_to_fixed(_default(weights.get("thermal"), 0), 2),
                    "coast": js_to_fixed(_default(weights.get("coast"), 0), 2)} if weights else JS_UNDEFINED,
                "reasoning": combined["reasoning"], "priority": combined["priority"],
                "piController": {
                    "currentError": js_to_fixed(pi["currentError"], 2),
                    "averageError": js_to_fixed(pi["averageError"], 2), "historySize": pi["historySize"],
                    "maxHistorySize": pi["maxHistorySize"],
                    "parameters": {"Kp": pi["Kp"], "Ki": pi["Ki"], "deadband": pi["deadband"]}},
                "copOptimizer": {
                    "samplesCollected": cop["samplesCollected"], "historyCapacity": cop["historyCapacity"],
                    "fillPercentage": cop["fillPercentage"], "bucketsLearned": cop["bucketsLearned"],
                    "confidenceLevels": {"low": count("low"), "medium": count("medium"), "high": count("high")},
                    "configuration": cop["configuration"]},
                "setpointRange": self._get_setpoint_range_diagnostics(),
                "control": self._get_control_diagnostics(),
                "buildingModel": await self._get_building_model_diagnostics(),
            }
            device.set_capability_value("adaptive_control_diagnostics", js_json_stringify(diagnostics))
            self._logger("📊 Diagnostic capability updated", {"adjustment": diagnostics["finalAdjustment"],
                                                              "priority": diagnostics["priority"]})
        except Exception as err:  # noqa: BLE001
            device.error("⚠️ Failed to update diagnostic capability:", err)

    def _get_setpoint_range_diagnostics(self) -> dict:
        return {**self._effective_range(), "heatPump": (self._active_setpoint or {}).get("heatPumpLimits")}

    async def _get_building_model_diagnostics(self) -> dict | None:
        try:
            status = await self._building_model.get_diagnostic_status()
            model = self._building_model.get_stable_model()
            return {"enabled": status["enabled"], "tau": js_to_fixed(status["tau"], 1),
                    "confidence": js_to_fixed(status["confidence"], 1), "sampleCount": status["sampleCount"],
                    "thermalMass": js_to_fixed(model["C"], 2) if model else 0,
                    "heatLoss": js_to_fixed(model["UA"], 3) if model else 0}
        except Exception as err:  # noqa: BLE001
            self._device.error("⚠️ Failed to get building model diagnostics:", err)
            return None

    def _calculate_cop_confidence(self) -> float:
        """Zekerheid van het COP-leren: hoog (20+ runs) telt 1, middel (10–19) 0,5, laag 0; het gemiddelde."""
        details = self._cop_optimizer.get_diagnostics()
        if details["bucketsLearned"] == 0:
            return 0.0
        weights = {"high": 1.0, "medium": 0.5}
        buckets = details["bucketDetails"]
        if not buckets:
            return 0.0
        total = 0.0
        for bucket in buckets:
            total += weights.get(bucket["confidence"], 0.0)
        return total / len(buckets)

    # ── Opruimen en energieprijzen ────────────────────────────────────────────

    async def _save_learned_state(self, key: Literal["cop_optimizer_state", "defrost_learning_state"]) -> None:
        """Bewaar nieuwe metingen ook als Home Assistant zonder afsluiten stopt."""
        async with self._learned_state_lock:
            if not self._learned_state_restored:
                return
            learner = self._cop_optimizer if key == "cop_optimizer_state" else self._defrost_learner
            try:
                await self._device.set_store_value(key, deepcopy(learner.get_state()))
            except Exception as err:  # noqa: BLE001
                self._device.error(f"AdaptiveControlService: Failed to store {key}:", err)

    async def destroy(self) -> None:
        self._logger("AdaptiveControlService: Destroying service (all components)")
        device = self._device
        if self._control_loop_interval is not None:
            device.homey.clear_interval(self._control_loop_interval)
            self._control_loop_interval = None
        # De toestand van de optimalisatoren vóór het opruimen bewaren (kosten over een herstart heen)
        try:
            await device.set_store_value("energy_optimizer_state", self._energy_optimizer.get_state())
        except Exception as err:  # noqa: BLE001
            device.error("AdaptiveControlService: Error saving energy optimizer state during destroy:", err)
        await self._save_learned_state("cop_optimizer_state")
        await self._save_learned_state("defrost_learning_state")
        self._learned_state_restored = False
        self._heating_controller.destroy()
        self._external_temperature.destroy()
        await self._building_model.destroy()
        self._cop_optimizer.destroy()
        self._energy_optimizer.destroy()
        self._decision_maker.destroy()
        await self._wind_correction.destroy()
        self._weather_forecast.destroy()
        self._defrost_learner.destroy()
        self._logger("AdaptiveControlService: Destroyed (all 9 components cleaned up)")

    async def save_energy_optimizer_state(self) -> None:
        await self._device.set_store_value("energy_optimizer_state", self._energy_optimizer.get_state())

    def update_priorities(self, priorities: dict) -> None:
        self._decision_maker.set_priorities(priorities)
        self._logger("AdaptiveControlService: Updated priorities", priorities)

    def set_external_energy_prices(self, prices: Any) -> None:
        """Uurprijzen uit de actie (sleutel = uuroffset, 0 = het huidige uur; €/kWh)."""
        try:
            self._energy_optimizer.set_external_prices(prices)
            self._logger("AdaptiveControlService: External energy prices received", f"({len(prices)} hours)")
        except Exception as err:
            self._device.error("AdaptiveControlService: Failed to set external energy prices:", err)
            raise

    async def receive_external_prices_data(self, prices: Any) -> None:
        """De prijzen bewaren (over een herstart heen) en de capabilities meteen bijwerken."""
        try:
            await self._device.set_store_value("external_energy_prices", prices)
            await self._device.set_store_value("external_energy_prices_timestamp", node_compat.now_ms())
            self._logger(f"AdaptiveControlService: Stored {len(prices)} hourly prices for persistence")
            await self._update_energy_price_capabilities()
        except Exception as err:
            self._device.error("AdaptiveControlService: Error receiving external prices data:", err)
            raise

    async def _update_energy_price_capabilities(self) -> None:
        device = self._device
        optimizer = self._energy_optimizer
        try:
            now = node_compat.now_ms()
            current = optimizer.get_current_price(now)
            if not current:
                return
            effective_now = optimizer.get_effective_price(now)
            effective_next = optimizer.get_effective_price(now + _HOUR_MS)
            device.set_capability_value("adlar_energy_price_current", js_round(effective_now * 10000) / 10000)
            # De categorie hoort bij de kale marktprijs (voor de drempels)
            device.set_capability_value("adlar_energy_price_category", current["category"])
            # Geen geldige prijs: niet schrijven in plaats van null
            if effective_next > 0:
                device.set_capability_value("adlar_energy_price_next", js_round(effective_next * 10000) / 10000)
            if device.has_capability("adlar_price_forecast_4h"):
                forecast = optimizer.get_average_price(now, 4)
                if forecast:
                    device.set_capability_value("adlar_price_forecast_4h", js_round(forecast["price"] * 10000) / 10000)
            if device.has_capability("adlar_price_forecast_24h"):
                forecast = optimizer.get_average_price(now, 24)
                if forecast:
                    device.set_capability_value("adlar_price_forecast_24h", js_round(forecast["price"] * 10000) / 10000)
            if device.has_capability("adlar_cheapest_block_start"):
                hours = js_or(device.get_setting("adaptive_price_block_hours"), 4)
                block = optimizer.find_cheapest_block(hours)
                if block:
                    zone = resolve_homey_timezone(device.homey)
                    device.set_capability_value(
                        "adlar_cheapest_block_start",
                        f"{format_hour_minute(block['startTime'], zone)}-{format_hour_minute(block['endTime'], zone)}")
                else:
                    device.set_capability_value("adlar_cheapest_block_start", "N/A")
            if device.has_capability("adlar_price_savings_potential"):
                device.set_capability_value("adlar_price_savings_potential",
                                            js_round(await self._calculate_daily_savings_potential() * 100) / 100)
            next_text = _fixed(effective_next, 4) if effective_next > 0 else "N/A"
            self._logger(f"Energy prices updated: Current €{_fixed(effective_now, 4)}/kWh ({current['category']}), "
                         f"Next €{next_text}/kWh, Mode: {optimizer.get_price_mode()}")
        except Exception as err:  # noqa: BLE001
            device.error("Failed to update energy price capabilities:", err)

    async def _check_price_threshold_crossed(self) -> None:
        """De triggerkaart alleen als de prijscategorie verandert."""
        try:
            now = node_compat.now_ms()
            current = self._energy_optimizer.get_current_price(now)
            if not current:
                return
            if self._last_price_category is not None and self._last_price_category != current["category"]:
                next_hour = self._energy_optimizer.get_current_price(now + _HOUR_MS)
                self._logger(f"Price threshold crossed: {self._last_price_category} → {current['category']} "
                             f"(€{_fixed(current['price'], 4)}/kWh)")
                try:
                    await self._trigger("price_threshold_crossed", {
                        "category": current["category"], "price": current["price"],
                        "next_hour_price": js_or(next_hour["price"] if next_hour else None, 0)})
                except Exception as err:  # noqa: BLE001
                    self._logger("Failed to trigger price_threshold_crossed:", err)
            self._last_price_category = current["category"]
        except Exception as err:  # noqa: BLE001
            self._logger("Failed to check price threshold:", err)

    async def _calculate_daily_savings_potential(self) -> float:
        """Besparing per dag als een vijfde van de stroom in het goedkoopste blok valt in plaats van verspreid.

        20 % van het verbruik van de afgelopen 24 uur × (gemiddelde prijs − prijs van het goedkoopste blok).
        """
        try:
            kwh = await self._get_energy_last_24h()
            stats = self._energy_optimizer.get_price_statistics()
            if not stats or stats["sampleSize"] < 6:
                self._logger("EnergyPriceOptimizer: Insufficient price data for savings calculation")
                return 0
            cheapest = self._energy_optimizer.find_cheapest_block(
                js_or(self._device.get_setting("adaptive_price_block_hours"), 4))
            if not cheapest:
                return 0
            savings = max(0, kwh * 0.20 * (stats["avg"] - cheapest["avgPrice"]))
            self._logger(f"EnergyPriceOptimizer: Daily savings potential: €{_fixed(savings, 2)} ({_fixed(kwh, 1)} kWh "
                         f"× 20% × (€{_fixed(stats['avg'], 3)} − €{_fixed(cheapest['avgPrice'], 3)}))")
            return savings
        except Exception as err:  # noqa: BLE001
            self._device.error("EnergyPriceOptimizer: Error calculating savings potential:", err)
            return 0

    async def _get_energy_last_24h(self) -> float:
        """Stroom van de afgelopen 24 uur (kWh); de teller van vandaag alleen zolang er minder dan zes uur bekend is."""
        now = node_compat.now_ms()
        total = self._device.get_capability_value("adlar_external_energy_total")
        if js_is_finite_number(total):
            if self._energy_last_24h.add(now, total):
                await self._device.set_store_value("energy_last_24h", self._energy_last_24h.get_state())
            kwh = self._energy_last_24h.get_kwh(now, total)
            if kwh is not None:
                return kwh
        return js_or(self._device.get_capability_value("adlar_external_energy_daily"), 0)

    async def _detect_price_blocks(self) -> None:
        """Begin van het goedkoopste blok, waarschuwing vóór het duurste blok en een andere prijstrend."""
        device = self._device
        optimizer = self._energy_optimizer
        try:
            now = node_compat.now_ms()
            hours = js_or(device.get_setting("adaptive_price_block_hours"), 4)
            warning_hours = js_or(device.get_setting("adaptive_price_warning_hours"), 2)
            trend_hours = js_or(device.get_setting("adaptive_price_trend_hours"), 6)
            zone = resolve_homey_timezone(device.homey)

            cheapest = optimizer.find_cheapest_block(hours)
            if cheapest:
                start = cheapest["startTime"].timestamp() * 1000
                end = cheapest["endTime"].timestamp() * 1000
                if start <= now < end and self._last_cheapest_block_start != start:
                    begin_text = format_hour_minute(cheapest["startTime"], zone)
                    end_text = format_hour_minute(cheapest["endTime"], zone)
                    self._logger(f"💰 Cheapest {js_str(hours)}-hour block started: {begin_text} - {end_text} "
                                 f"(avg €{_fixed(cheapest['avgPrice'], 4)}/kWh)")
                    try:
                        await self._trigger("cheapest_block_started", {"block_start": begin_text, "block_end": end_text,
                                                                       "avg_price": cheapest["avgPrice"],
                                                                       "hours": hours})
                    except Exception as err:  # noqa: BLE001
                        self._logger("Failed to trigger cheapest_block_started:", err)
                    self._last_cheapest_block_start = start

            expensive = optimizer.find_most_expensive_block(hours)
            if expensive:
                start = expensive["startTime"].timestamp() * 1000
                warning = start - (warning_hours * _HOUR_MS)
                if warning <= now < start and self._last_expensive_block_warning != start:
                    begin_text = format_hour_minute(expensive["startTime"], zone)
                    self._logger(f"⚠️ Expensive period approaching: starts at {begin_text} "
                                 f"(avg €{_fixed(expensive['avgPrice'], 4)}/kWh)")
                    try:
                        await self._trigger("expensive_block_approaching", {
                            "starts_at": begin_text, "avg_price": expensive["avgPrice"], "duration": hours})
                    except Exception as err:  # noqa: BLE001
                        self._logger("Failed to trigger expensive_block_approaching:", err)
                    self._last_expensive_block_warning = start

            trend = optimizer.calculate_price_trend(trend_hours)
            if trend and trend["confidence"] > 0.5:
                current = trend["trend"]
                if self._last_price_trend is not None and self._last_price_trend != current:
                    self._logger(f"📈 Price trend changed: {self._last_price_trend} → {current} (confidence: "
                                 f"{_fixed(trend['confidence'] * 100, 0)}%, slope: {_fixed(trend['slope'], 6)})")
                    try:
                        await self._trigger("price_trend_changed", {"old_trend": self._last_price_trend,
                                                                    "new_trend": current,
                                                                    "hours_analyzed": trend_hours})
                    except Exception as err:  # noqa: BLE001
                        self._logger("Failed to trigger price_trend_changed:", err)
                self._last_price_trend = current
        except Exception as err:  # noqa: BLE001
            device.error("AdaptiveControlService: Error detecting price blocks:", err)

