"""Port van lib/modbus/services/building-model-service.ts: beheert de leerder van het gebouwmodel.

Verzamelt elke 5 minuten een meting (binnen, buiten, thermisch vermogen, zon), voedt de leerder, werkt de
capabilities van het gebouwmodel bij, bewaart de toestand en meldt de mijlpaal van 70 % zekerheid.
"""
from __future__ import annotations

import math
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

from ...shared import node_compat
from ...shared.adaptive.building_model_blocking import is_transient_blocking_key, should_show_blocked
from ...shared.adaptive.building_model_learner import BuildingModelLearner, get_p_int_multiplier
from ...shared.adaptive.emitter_delay_tracker import EMITTER_DELAY_SETTING_KEYS, EmitterDelayTracker
from ...shared.adaptive.heating_power_history import HeatingPowerHistory
from ...shared.adaptive.model_history import ModelHistory
from ...shared.js_compat import (
    js_is_number, js_json_stringify, js_or, js_round, js_str, js_to_fixed, js_to_fixed_str,
)
from ...shared.utils.clear_sky import limit_to_clear_sky
from ...shared.utils.time_format import get_solar_hour, get_zoned_hour, resolve_homey_timezone
from ..constants_data import DEVICE_CONSTANTS

_SHORT_MONTHS = {
    "en": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
    "nl": ["jan", "feb", "mrt", "apr", "mei", "jun", "jul", "aug", "sep", "okt", "nov", "dec"],
    "de": ["Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez"],
    "fr": ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."],
}
_MIN_SAMPLES = 288


def _fixed(value: float, digits: int) -> str:
    return js_to_fixed_str(value, digits)


def _nl_date_time(ms: float, time_zone: str) -> str:
    """``toLocaleString('nl-NL', {timeZone})``: d-m-jjjj, uu:mm:ss."""
    from zoneinfo import ZoneInfo

    d = datetime.fromtimestamp(ms / 1000, tz=ZoneInfo(time_zone))
    return f"{d.day}-{d.month}-{d.year}, {d.hour:02d}:{d.minute:02d}:{d.second:02d}"


class BuildingModelService:
    # Per driver (lib/aurora3/services/building_model_service.py zet die van Aurora III): de moduscapability en de
    # waarden die het gebouw niet verwarmen, en de moduscapability voor de afgiftevertraging (None: geen).
    mode_capability = "adlar_mode"
    non_heating_modes: tuple[str, ...] = ("0", "2", "4")
    emitter_mode_capability: str | None = "adlar_mode"

    async def _blocked_after_mode_gate(self) -> bool:
        """Extra poort na die van de modus (Aurora III: tapwater); True als de meting is overgeslagen."""
        return False

    UPDATE_INTERVAL_MS = 5 * 60 * 1000
    MILESTONE_STORE_KEY = "building_model_milestone_70"
    POWER_HISTORY_STORE_KEY = "preheat_power_history"
    MODEL_HISTORY_STORE_KEY = "preheat_model_history"

    def __init__(self, config: dict[str, Any]) -> None:
        self._device = config["device"]
        self._logger: Callable[..., None] = config.get("logger") or (lambda *args: None)
        self._update_interval: Any = None
        self._missing_logged: set[str] = set()
        self._weather_forecast: Any = None
        self._last_blocking_reason: str | None = None
        self._last_blocking_reason_key: str | None = None
        self._blocking_streak = 0
        self._last_confidence: float | None = None
        self._power_history = HeatingPowerHistory()
        self._model_history = ModelHistory()

        forgetting = config.get("forgettingFactor")
        if forgetting is None:
            forgetting = self._device.get_setting("building_model_forgetting_factor")
        if forgetting is None:
            forgetting = 0.999
        self._emitter_delay = EmitterDelayTracker(self._device, self.emitter_mode_capability, self._logger)
        dynamic = config.get("enableDynamicPInt")
        self._learner = BuildingModelLearner({
            "forgettingFactor": forgetting, "initialCovariance": 100, "minSamplesForConfidence": _MIN_SAMPLES,
            "buildingProfile": config.get("buildingProfile") or "average",
            "enableDynamicPInt": True if dynamic is None else dynamic,
            "timeZone": resolve_homey_timezone(self._device.homey),
            "emitterDelayMinutes": self._emitter_delay.get_delay_minutes(), "logger": self._logger,
        })

    # ── Hulp: de coördinator en de externe binnentemperatuur ──────────────────────

    def _external_temperature(self) -> Any:
        coordinator = getattr(self._device, "coordinator", None)
        return coordinator.get_adaptive_control().get_external_temperature_service()

    async def initialize(self) -> None:
        self._logger("BuildingModelService: Initializing...")
        stored = self._device.get_store_value("building_model_state")
        if stored:
            before = stored.get("sampleCount") or 0 if isinstance(stored, dict) else 0
            result = self._learner.restore_state(stored)
            if result["restored"]:
                model = self._learner.get_model()
                self._logger(
                    f"BuildingModelService: ✅ State RESTORED from store — {self._learner.get_state()['sampleCount']} "
                    f"samples, confidence {_fixed(model['confidence'], 0)}%, C={_fixed(model['C'], 1)} kWh/°C, "
                    f"UA={_fixed(model['UA'], 3)} kW/°C, τ={_fixed(model['tau'], 1)}h"
                    f"{' (P projected)' if result['covarianceProjected'] else ''}")
            else:
                self._logger(f"BuildingModelService: ⚠️ State REJECTED on restore (was {before} samples): "
                             f"{'; '.join(result['reasons'])} — learning restarts from profile defaults")
        else:
            self._logger("BuildingModelService: ℹ️ No persisted state found — fresh start from profile defaults")

        if self._power_history.restore_state(self._device.get_store_value(self.POWER_HISTORY_STORE_KEY)):
            self._logger(f"BuildingModelService: Power history restored — {self._power_history.get_hour_count()} hours")
        if self._model_history.restore_state(self._device.get_store_value(self.MODEL_HISTORY_STORE_KEY)):
            self._logger(f"BuildingModelService: Model history restored — {self._model_history.get_hour_count()} hours")

        await self._emitter_delay.restore()
        self._emitter_delay.refresh_start()
        await self._apply_emitter_delay()
        self._last_confidence = self._learner.get_model()["confidence"]
        await self._update_model_capabilities()
        await self._update_diagnostics_capability()

        homey = self._device.homey
        if self._update_interval:
            homey.clear_interval(self._update_interval)
        self._update_interval = homey.set_interval(lambda: homey.spawn(self._collect_logged()), self.UPDATE_INTERVAL_MS)
        self._logger("BuildingModelService: Initialized successfully - timer started "
                     f"(interval: {self.UPDATE_INTERVAL_MS // 1000}s)")

    async def _collect_logged(self) -> None:
        try:
            await self.collect_and_learn()
        except Exception as err:  # noqa: BLE001 - zoals .catch((err) => log)
            self._logger("Learning error:", err)

    async def _blocked(self, reason: str, key: str, message: str) -> None:
        self._last_blocking_reason = reason
        self._last_blocking_reason_key = key
        self._logger(message)
        await self._update_model_capabilities()

    async def collect_and_learn(self) -> None:
        """Eén meting verzamelen en de leerder bijwerken (elke 5 minuten)."""
        self._logger("BuildingModelService: Timer tick - collecting data...")
        accepted = False
        device = self._device
        try:
            if not device.get_setting("building_model_enabled"):
                await self._blocked("Learning disabled in settings", "building_model.blocked_disabled",
                                    "BuildingModelService: Learning disabled, skipping")
                return
            external = self._external_temperature()
            indoor = external.get_indoor_temperature()
            if indoor is None:
                await self._blocked("No indoor temperature (external sensor flow not running)",
                                    "building_model.blocked_no_indoor_temp",
                                    "BuildingModelService: ❌ EXIT - No indoor temp available, skipping")
                return
            self._logger(f"BuildingModelService: ✅ Indoor temp OK: {_fixed(indoor, 1)}°C")

            # Een waarde die 24 uur gelijk bleef, is geen meting van de kamer
            if external.get_indoor_staleness() == "stale":
                await self._blocked("Indoor temperature unchanged for 24 h (sensor or flow stopped)",
                                    "building_model.blocked_indoor_temp_unchanged",
                                    "BuildingModelService: ❌ EXIT - Indoor temp unchanged for 24 h, skipping")
                return

            outdoor = device.get_outdoor_temperature_with_fallback()
            if outdoor is None:
                await self._blocked("No outdoor temperature (ambient sensor not available)",
                                    "building_model.blocked_no_outdoor_temp",
                                    "BuildingModelService: ❌ EXIT - No outdoor temp available, skipping")
                return
            self._logger(f"BuildingModelService: ✅ Outdoor temp OK: {_fixed(outdoor, 1)}°C")

            # Alleen warm water of koelen verwarmt het gebouw niet (0x0304 Set Mode: 0, 2, 4)
            mode = device.get_capability_value(self.mode_capability)
            if mode is not None and mode in self.non_heating_modes:
                await self._blocked(f"Not in heating mode (current: {mode})", "building_model.blocked_dhw_mode",
                                    f"BuildingModelService: ⏭️ EXIT - Mode '{mode}' does not heat the building, "
                                    "skipping")
                return
            if await self._blocked_after_mode_gate():
                return
            # Tijdens ontdooien onttrekt de machine warmte; de meting zou omgekeerd zijn
            if device.get_capability_value("adlar_state_defrost_state") is True:
                await self._blocked("Defrost cycle active", "building_model.blocked_defrost",
                                    "BuildingModelService: ⏭️ EXIT - Defrost active, skipping sample")
                return

            coordinator = getattr(device, "coordinator", None)
            energy = coordinator.get_energy_tracking() if coordinator else None
            measurement = energy.get_current_power_measurement() if energy else None
            if not measurement or not js_is_number(measurement.get("value")):
                await self._blocked("No valid power measurement available", "building_model.blocked_no_power",
                                    "BuildingModelService: ❌ EXIT - No valid power measurement available - "
                                    "skipping cycle")
                return
            power_electric = measurement["value"]

            # COP-poort zonder terugval in het leerpad; compressor uit = thermisch vermogen 0, tenzij het elektrisch
            # vermogen op bijverwarming wijst
            cop = device.get_capability_value("adlar_cop")
            compressor_on = device.get_capability_value("adlar_state_compressor_state")
            if compressor_on is False:
                if power_electric > DEVICE_CONSTANTS["BUILDING_MODEL_AUX_HEATING_THRESHOLD_W"]:
                    watts = js_round(power_electric)
                    await self._blocked(f"Compressor off with {watts}W power (auxiliary heating)",
                                        "building_model.blocked_aux_heating",
                                        f"BuildingModelService: ⏭️ EXIT - Compressor off at {watts}W, auxiliary "
                                        "heating assumed, skipping sample")
                    return
                thermal = 0
                self._logger(f"BuildingModelService: Compressor off ({js_round(power_electric)}W) — learning with "
                             "thermal power 0")
            else:
                if cop is None or cop <= 0:
                    await self._blocked("No valid COP measurement (required for thermal power)",
                                        "building_model.blocked_no_cop",
                                        "BuildingModelService: ⏭️ EXIT - No valid COP, skipping sample (no fallback "
                                        "in learning path)")
                    return
                thermal = (power_electric / 1000) * cop

            solar = self.get_solar_radiation_with_priority()
            self._logger(f"BuildingModelService: Solar radiation {_fixed(solar['radiation'], 0)} W/m² "
                         f"(source: {solar['source']})")
            sample = {"timestamp": node_compat.now_ms(), "tIndoor": indoor, "tOutdoor": outdoor, "pHeating": thermal,
                      "solarRadiation": solar["radiation"], "solarSource": solar["source"], "deltaTPerHour": 0}
            self._learner.add_measurement(sample)
            accepted = True

            delay = await self._emitter_delay.add_sample(
                {**sample, "pIntMultiplier": self._learner.p_int_multiplier_at(sample["timestamp"])})
            if delay.get("delayChanged"):
                await self._apply_emitter_delay()

            heat_pump_power = HeatingPowerHistory.thermal_power_kw(power_electric,
                                                                    None if compressor_on is False else cop)
            if self._power_history.add_sample(sample["timestamp"], heat_pump_power):
                await self._persist_power_history()
            if self._model_history.add_sample(sample["timestamp"], self._learner.get_model()):
                await self._persist_model_history()

            self._last_blocking_reason = None
            self._last_blocking_reason_key = None
            state = self._learner.get_state()
            cop_text = "n/a (compressor off)" if compressor_on is False else _fixed(cop if cop is not None else 0, 1)
            self._logger(f"BuildingModelService: ✅ Sample #{state['sampleCount']} added "
                         f"(power: {_fixed(thermal, 2)}kW, COP: {cop_text})")
            try:
                await self._persist_state()
                self._logger(f"BuildingModelService: 💾 State persisted after accepted sample #{state['sampleCount']}")
            except Exception as err:  # noqa: BLE001
                self._logger("BuildingModelService: Failed to persist state after sample:", err)
            if state["sampleCount"] % 10 == 0:
                await self._update_model_capabilities()
                await self._update_diagnostics_capability()
                self._logger(f"BuildingModelService: 💾 Capabilities + diagnostics updated (sample "
                             f"{state['sampleCount']})")
        except Exception as err:  # noqa: BLE001
            self._logger("BuildingModelService: Error during learning:", err)
        finally:
            # Een monster dat de leerder niet bereikte, breekt het dT/dt-venster
            if not accepted:
                self._learner.interrupt_window()
                self._emitter_delay.interrupt()
            if accepted:
                self._blocking_streak = 0
            elif self._last_blocking_reason_key is not None:
                self._blocking_streak += 1

    async def _update_model_capabilities(self) -> None:
        model = self.get_display_model()
        state = self._learner.get_state()
        homey = self._device.homey
        confidence = _fixed(model["confidence"], 1)
        emoji = "🟢" if model["confidence"] >= 70 else ("🟡" if model["confidence"] >= 40 else "🔴")
        await self._update_capability_if_present("adlar_building_c", model["C"], {
            "title": f"{homey.__('building_model.thermal_mass_title')} {emoji} {confidence}%"})
        await self._update_capability_if_present("adlar_building_ua", model["UA"], {
            "title": homey.__("building_model.heat_loss_title")})

        tau_base = homey.__("building_model.time_constant_title")
        if self._last_blocking_reason_key:
            tau_title = f"{tau_base} ({homey.__('building_model.status_blocked')})"
        elif state["sampleCount"] >= _MIN_SAMPLES:
            tau_title = f"{tau_base} (#{state['sampleCount']})"
        else:
            tau_title = (f"{tau_base} ({homey.__('building_model.status_learned')}, "
                         f"#{state['sampleCount']}/{_MIN_SAMPLES})")
        await self._update_capability_if_present("adlar_building_tau", model["tau"], {"title": tau_title})

        learned = self._emitter_delay.get_diagnostics()["source"] == "learned"
        source = "building_model.emitter_delay_learned" if learned else "building_model.emitter_delay_start"
        # `source` is er alleen in deze port: Home Assistant toont geen dynamische titel (sensor.py)
        await self._update_capability_if_present("adlar_building_emitter_delay", self._emitter_delay.get_delay_minutes(), {
            "title": f"{homey.__('building_model.emitter_delay_title')} ({homey.__(source)})",
            "source": "learned" if learned else "start_value"})

        now = datetime.fromtimestamp(node_compat.now_ms() / 1000, tz=UTC)
        zone = resolve_homey_timezone(homey)
        hour = math.floor(get_zoned_hour(now, zone))
        from zoneinfo import ZoneInfo

        month = _SHORT_MONTHS.get(homey.get_language(), _SHORT_MONTHS["en"])[now.astimezone(ZoneInfo(zone)).month - 1]
        await self._update_capability_if_present("adlar_building_g", model["g"], {
            "title": f"{homey.__('building_model.solar_gain_title')} ({month})"})

        multiplier = get_p_int_multiplier(hour)
        period = ("building_model.period_night" if multiplier == 0.4
                  else "building_model.period_evening" if multiplier == 1.8 else "building_model.period_day")
        await self._update_capability_if_present("adlar_building_pint", model["pInt"], {
            "title": f"{homey.__('building_model.internal_gains_title')} ({homey.__(period)} ×{_fixed(multiplier, 1)})"})

        self._logger(f"BuildingModelService: Model updated - C={_fixed(model['C'], 1)} kWh/°C, "
                     f"UA={_fixed(model['UA'], 2)} kW/°C, τ={_fixed(model['tau'], 1)}h, g={_fixed(model['g'], 2)}, "
                     f"P_int={_fixed(model['pInt'], 2)} kW, confidence={_fixed(model['confidence'], 0)}%")

        # De mijlpaal van 70 % één keer melden; een (zachte) reset maakt hem weer vrij
        previous = self._last_confidence
        self._last_confidence = model["confidence"]
        if (previous is not None and previous < 70 <= model["confidence"]
                and not self._device.get_store_value(self.MILESTONE_STORE_KEY)):
            await self._device.set_store_value(self.MILESTONE_STORE_KEY, True)
            try:
                await homey.flow.get_device_trigger_card("learning_milestone_reached").trigger(self._device, {
                    "confidence": model["confidence"], "milestone": "70%", "thermal_mass": model["C"],
                    "time_constant": model["tau"]})
            except Exception as err:  # noqa: BLE001
                self._logger("Failed to trigger milestone card:", err)

    async def _update_diagnostics_capability(self) -> None:
        if not self._device.has_capability("building_model_diagnostics"):
            return
        try:
            diagnostics = await self.get_diagnostics()
            self._device.set_capability_value("building_model_diagnostics",
                                              js_json_stringify(diagnostics))
            self._logger("BuildingModelService: 📊 building_model_diagnostics capability updated")
        except Exception as err:  # noqa: BLE001
            self._logger("BuildingModelService: Failed to update building_model_diagnostics capability:", err)

    async def _update_capability_if_present(self, capability: str, value: float, options: dict | None = None) -> None:
        if not self._device.has_capability(capability):
            if capability not in self._missing_logged:
                self._logger(f"BuildingModelService: Skipping missing capability {capability}")
                self._missing_logged.add(capability)
            return
        try:
            self._device.set_capability_value(capability, value)
        except Exception as err:  # noqa: BLE001
            self._logger(f"BuildingModelService: Failed to set {capability} value:", err)
            return
        if options:
            try:
                await self._set_capability_options_if_changed(capability, options)
            except Exception as err:  # noqa: BLE001
                self._logger(f"BuildingModelService: Failed to set {capability} options:", err)

    async def _set_capability_options_if_changed(self, capability: str, patch: dict) -> None:
        """Opties alleen schrijven als ze echt verschillen; andere sleutels blijven staan."""
        try:
            current = self._device.get_capability_options(capability) or {}
        except Exception:  # noqa: BLE001
            current = {}
        if not any(current.get(key) != value for key, value in patch.items()):
            return
        await self._device.set_capability_options(capability, {**current, **patch})

    async def _clear_milestone(self) -> None:
        """Na een (zachte) reset meldt de mijlpaal van 70 % zich bij de volgende overschrijding opnieuw."""
        self._last_confidence = self._learner.get_model()["confidence"]
        await self._device.set_store_value(self.MILESTONE_STORE_KEY, False)

    async def apply_learning_settings(self, new_settings: dict, changed_keys: list[str]) -> None:
        """Gewijzigde leerinstellingen direct toepassen, met de waarden uit de nieuwe instellingen."""
        if any(key in changed_keys for key in EMITTER_DELAY_SETTING_KEYS):
            if self._emitter_delay.refresh_start(new_settings):
                await self._apply_emitter_delay(new_settings.get("building_profile") or None)
            await self._emitter_delay.persist()
            await self._update_model_capabilities()
        if "building_model_forgetting_factor" in changed_keys:
            value = new_settings.get("building_model_forgetting_factor")
            self._learner.set_forgetting_factor(0.999 if value is None else value)
        if "enable_dynamic_pint" in changed_keys:
            enabled = new_settings.get("enable_dynamic_pint")
            enabled = True if enabled is None else enabled
            profile = new_settings.get("building_profile")
            if profile is None:
                profile = self._device.get_setting("building_profile")
            profile = profile if profile is not None else "average"
            own_reset = "building_profile" not in changed_keys
            if self._learner.set_dynamic_p_int(enabled, profile, own_reset):
                self._logger(f"BuildingModelService: dynamic P_int {'on' if enabled else 'off'}"
                             f"{' — soft reset' if own_reset else ''}")
                if own_reset:
                    await self._clear_milestone()
                    await self._clear_model_history()
                await self._persist_state()
                await self._update_model_capabilities()

    async def _apply_emitter_delay(self, profile: str | None = None) -> None:
        """De actieve afgiftevertraging aan de leerder geven; een sprong of een vastgelopen oud model reset zacht."""
        if profile is None:
            profile = self._device.get_setting("building_profile")
        profile = profile if profile is not None else "average"
        restart = self._learner.apply_emitter_delay(self._emitter_delay.get_delay_minutes(), profile)
        if not restart:
            return
        reason = ("emitter delay changed by 60 min or more" if restart == "jump"
                  else "model from before 3.7.0 pinned at the bounds")
        self._logger(f"BuildingModelService: {reason} — soft reset to profile '{profile}'")
        await self._clear_milestone()
        await self._clear_model_history()
        await self._persist_state()
        await self._update_model_capabilities()

    async def _persist_state(self) -> None:
        await self._device.set_store_value("building_model_state", self._learner.get_state())

    async def _persist_power_history(self) -> None:
        try:
            await self._device.set_store_value(self.POWER_HISTORY_STORE_KEY, self._power_history.get_state())
        except Exception as err:  # noqa: BLE001
            self._logger("BuildingModelService: ⚠️ Failed to persist power history:", err)

    async def _persist_model_history(self) -> None:
        try:
            await self._device.set_store_value(self.MODEL_HISTORY_STORE_KEY, self._model_history.get_state())
        except Exception as err:  # noqa: BLE001
            self._logger("BuildingModelService: ⚠️ Failed to persist model history:", err)

    async def _clear_model_history(self) -> None:
        """Na een reset beschrijven de oude uren een ander model."""
        self._model_history.clear()
        await self._persist_model_history()

    def get_display_model(self) -> dict:
        """Het model dat de app toont: de mediaan over de afgelopen week.

        De momentane waarden van de leerder schommelen te sterk om te tonen. Zolang er minder dan een dag bekend is, het
        momentane model. Leren en regelen gebruiken de leerder zelf.
        """
        model = self._learner.get_model()
        median = self._model_history.get_median(node_compat.now_ms())
        if not median:
            return model
        g = median.get("g")
        return {**model, "C": median["C"], "UA": median["UA"], "g": model["g"] if g is None else g,
                "pInt": median["pInt"], "tau": median["C"] / median["UA"]}

    def get_pre_heat_model(self) -> dict:
        """Het model voor de voorverwarmschatting: het daggemiddelde, of het actuele model zolang de dag niet vol is."""
        mean = self._model_history.get_mean(node_compat.now_ms())
        if mean:
            return mean
        model = self._learner.get_model()
        return {"C": model["C"], "UA": model["UA"], "pInt": model["pInt"]}

    def get_pre_heat_conditions(self) -> dict | None:
        """Omstandigheden voor de fysische voorverwarmschatting; None zonder een dag vermogen of buitentemperatuur."""
        max_kw = self._power_history.get_max_hourly_mean_kw(node_compat.now_ms())
        if max_kw is None:
            return None
        outdoor = self._device.get_outdoor_temperature_with_fallback()
        if outdoor is None:
            return None
        model = self.get_pre_heat_model()
        return {"UA": model["UA"], "pInt": model["pInt"], "outdoorTemp": outdoor, "maxHeatingPowerKw": max_kw}

    def get_learner(self) -> BuildingModelLearner:
        return self._learner

    def calculate_thermal_adjustment(self, params: dict) -> dict:
        """Thermisch advies voor de gewogen beslisser: ver van het doel +0,5 °C, vlak bij het doel −0,3 °C.

        De tijdconstante wordt gecorrigeerd voor zon (g) en interne warmte (P_int naar het uur van de dag).
        """
        model = self._learner.get_model()
        if model["confidence"] < 50:
            return {"adjustment": 0, "reason": f"Thermal: confidence {_fixed(model['confidence'], 0)}% < 50% - disabled",
                    "priority": "low"}
        delta = params["targetIndoorTemp"] - params["indoorTemp"]
        if delta <= 0:
            return {"adjustment": 0, "reason": "Thermal: at or above target", "priority": "low"}
        now = datetime.fromtimestamp(node_compat.now_ms() / 1000, tz=UTC)
        hour = math.floor(get_zoned_hour(now, resolve_homey_timezone(self._device.homey)))
        multiplier = get_p_int_multiplier(hour)
        effective_p_int = model["pInt"] * multiplier
        radiation = self.get_solar_radiation_with_priority()["radiation"]
        solar_gain = model["g"] * (radiation / 1000)
        gains = solar_gain + effective_p_int
        base_tau = model["C"] / model["UA"]
        correction = gains / (model["UA"] * delta) if delta > 0.1 else 0
        effective_tau = base_tau / max(1.0, 1 + correction)
        predicted = effective_tau * math.log(delta / 0.3) if delta > 0.3 else 0
        self._logger("BuildingModelService: Thermal adjustment calculation", {
            "baseTau": _fixed(base_tau, 1), "effectiveTau": _fixed(effective_tau, 1), "tempDelta": _fixed(delta, 2),
            "predictedHours": _fixed(predicted, 1), "g": _fixed(model["g"], 3), "solarRadiation": _fixed(radiation, 0),
            "solarGain": _fixed(solar_gain, 3), "pInt": _fixed(model["pInt"], 3),
            "effectivePInt": _fixed(effective_p_int, 3), "totalGains": _fixed(gains, 3),
            "confidence": _fixed(model["confidence"], 0)})
        tau_text = _fixed(effective_tau, 0)
        if predicted > 2.0 and delta > 1.0:
            return {"adjustment": +0.5, "priority": "medium",
                    "reason": f"Thermal: τ={tau_text}h (corr.), {_fixed(predicted, 1)}h to target → +0.5°C boost"}
        if predicted < 0.5 and delta < 0.5:
            return {"adjustment": -0.3, "priority": "medium",
                    "reason": f"Thermal: τ={tau_text}h (corr.), approaching target → -0.3°C slowdown"}
        return {"adjustment": 0, "reason": f"Thermal: τ={tau_text}h (corr.), maintain", "priority": "low"}

    @staticmethod
    def _day_of_year(ms: float) -> int:
        """Dag van het jaar zoals de hoofdrepo hem in Homey (UTC) rekent: vanaf 0 januari 00:00."""
        year = datetime.fromtimestamp(ms / 1000, tz=UTC).year
        start = datetime(year - 1, 12, 31, tzinfo=UTC).timestamp() * 1000
        return math.floor((ms - start) / 86400000)

    @staticmethod
    def _compute_sunrise_sunset(lat: float, day_of_year: int) -> dict:
        """Zonsopkomst en -ondergang in decimale zonne-uren (declinatie en uurhoek); poolnacht en -dag apart."""
        lat_rad = (max(-89.9, min(89.9, lat)) * math.pi) / 180
        decl_rad = (23.45 * math.sin((2 * math.pi / 365) * (day_of_year - 81)) * math.pi) / 180
        cos_omega = -math.tan(lat_rad) * math.tan(decl_rad)
        if cos_omega > 1:
            return {"sunrise": 12, "sunset": 12}
        if cos_omega < -1:
            return {"sunrise": 0, "sunset": 24}
        half_day = (math.acos(cos_omega) * 180) / math.pi / 15
        return {"sunrise": 12 - half_day, "sunset": 12 + half_day}

    def _estimate_solar_radiation(self, hour: float, lat: float, day_of_year: int) -> float:
        """Zonnestraling uit de stand van de zon: 0 buiten zon op–onder, piek 200–800 W/m² naar het seizoen."""
        times = self._compute_sunrise_sunset(lat, day_of_year)
        length = times["sunset"] - times["sunrise"]
        if length <= 0 or hour < times["sunrise"] or hour > times["sunset"]:
            return 0
        decl_deg = 23.45 * math.sin((2 * math.pi / 365) * (day_of_year - 81))
        peak = 500 + (decl_deg / 23.45) * 300
        return max(0, peak * math.sin(((hour - times["sunrise"]) / length) * math.pi))

    def set_weather_forecast_service(self, service: Any) -> None:
        self._weather_forecast = service

    def _limit_to_clear_sky(self, radiation: float, surface: Literal["horizontal", "tilted"]) -> float:
        """Straling begrenzen tot wat nu bij heldere hemel kan; een Flow kan een verkeerde of oude waarde leveren."""
        now = datetime.fromtimestamp(node_compat.now_ms() / 1000, tz=UTC)
        limited = limit_to_clear_sky(radiation, surface, now,
                                     self._device.get_setting("forecast_location_lat"),
                                     self._device.get_setting("forecast_location_lon"))
        if limited < radiation:
            self._logger("Solar radiation above the clear sky maximum — limited",
                         {"received": _fixed(radiation, 0), "limitedTo": _fixed(limited, 0)})
        return limited

    def get_solar_radiation_with_priority(self) -> dict:
        """Zonnestraling: zonnepanelen (actie, 1 uur) > straling (actie, 1 uur) > Open-Meteo > schatting."""
        ttl = 1 * 60 * 60 * 1000
        now = node_compat.now_ms()
        device = self._device
        power_ts = device.get_store_value("external_solar_power_timestamp")
        if power_ts and (now - power_ts) < ttl:
            power = device.get_capability_value("adlar_external_solar_power")
            wp = js_or(device.get_setting("solar_panel_wp"), 0)
            eff = js_or(device.get_setting("solar_panel_efficiency"), 0.85)
            if power is not None and power > 0 and wp > 0:
                radiation = self._limit_to_clear_sky((power / (wp / 1000)) / eff, "tilted")
                self._logger("Solar radiation from panels", {"power": power, "wp": wp, "efficiency": eff,
                                                             "radiation": _fixed(radiation, 0)})
                return {"radiation": radiation, "source": "solar_panels"}
        knmi_ts = device.get_store_value("external_solar_radiation_timestamp")
        if knmi_ts and (now - knmi_ts) < ttl:
            radiation = device.get_capability_value("adlar_external_solar_radiation")
            if radiation is not None and radiation >= 0:
                self._logger("Solar radiation from flow card / KNMI", {"radiation": radiation})
                return {"radiation": self._limit_to_clear_sky(radiation, "horizontal"), "source": "knmi_radiation"}
        if self._weather_forecast:
            radiation = self._weather_forecast.get_current_solar_radiation()
            if radiation is not None and radiation >= 0:
                self._logger("Solar radiation from Open Meteo", {"radiation": _fixed(radiation, 0)})
                return {"radiation": self._limit_to_clear_sky(radiation, "horizontal"), "source": "open_meteo"}
        # Gemiddelde zonnetijd uit de lengtegraad (zonnemiddag ≈ 12:00)
        lon = device.get_setting("forecast_location_lon")
        lon = 4.90 if lon is None else lon
        hour = get_solar_hour(datetime.fromtimestamp(now / 1000, tz=UTC), lon)
        lat = device.get_setting("forecast_location_lat")
        lat = 52.37 if lat is None else lat
        day = self._day_of_year(now)
        radiation = self._estimate_solar_radiation(hour, lat, day)
        self._logger("Solar estimation (astronomical)", {"hour": _fixed(hour, 2), "lat": lat, "dayOfYear": day,
                                                         "radiation": _fixed(radiation, 0)})
        return {"radiation": radiation, "source": "estimation"}

    async def get_diagnostic_status(self) -> dict:
        return self.diagnostic_status()

    def diagnostic_status(self) -> dict:
        """``getDiagnosticStatus`` zonder wachten (er wordt niets opgehaald); voor voorwaarden, die HA synchroon controleert."""
        enabled = self._device.get_setting("building_model_enabled")
        indoor = None
        try:
            indoor = self._external_temperature().get_indoor_temperature()
        except Exception:  # noqa: BLE001 - service niet beschikbaar
            pass
        outdoor = self._device.get_outdoor_temperature_with_fallback()
        model = self.get_display_model()
        state = self._learner.get_state()
        reason, key = self._last_blocking_reason, self._last_blocking_reason_key
        if not enabled:
            reason, key = "Learning disabled in settings", "building_model.blocked_disabled"
        elif reason is None:
            if indoor is None:
                reason = "No indoor temperature (external sensor flow not running)"
                key = "building_model.blocked_no_indoor_temp"
            elif outdoor is None:
                reason = "No outdoor temperature (ambient sensor not available)"
                key = "building_model.blocked_no_outdoor_temp"
            elif state["sampleCount"] < 10:
                reason = f"Collecting initial samples ({state['sampleCount']}/10)"
        return {
            "enabled": enabled, "hasIndoorTemp": indoor is not None, "hasOutdoorTemp": outdoor is not None,
            "indoorTempValue": indoor, "outdoorTempValue": outdoor, "sampleCount": state["sampleCount"],
            "confidence": model["confidence"], "tau": model["tau"], "lastUpdateSamples": state["sampleCount"] % 10,
            "isDefault": abs(model["tau"] - 50) < 0.5 and state["sampleCount"] < 10,
            "blockingReason": reason, "blockingReasonKey": key,
            "predictionRmse24h": self._learner.get_prediction_rmse_24h(), "blockingStreak": self._blocking_streak,
            "blockingTransient": is_transient_blocking_key(key),
        }

    async def get_diagnostics(self) -> dict:
        status = await self.get_diagnostic_status()
        state = self._learner.get_state()
        model = self.get_display_model()
        min_confidence = self._device.get_setting("insights_min_confidence")
        min_confidence = 70 if min_confidence is None else min_confidence
        if not status["enabled"]:
            learning_status = "disabled"
        elif should_show_blocked(status):
            learning_status = "insufficient_data"
        elif status["isDefault"] or status["confidence"] < min_confidence:
            learning_status = "learning"
        else:
            learning_status = "converged"
        p_trace = 0
        for i, row in enumerate(state["P"]):
            p_trace += row[i]
        source = "default" if status["isDefault"] else "learned"

        recommendations: list[str] = []
        reason = status["blockingReason"]
        if reason:
            if "indoor temperature" in reason:
                recommendations.append("Configure indoor temperature sensor in device settings")
            if "outdoor temperature" in reason:
                recommendations.append("Check ambient temperature sensor availability")
            if "disabled" in reason:
                recommendations.append("Enable building model learning in advanced settings")
            if "initial samples" in reason:
                rest = 10 - status["sampleCount"]
                recommendations.append(f"Wait for {rest} more samples ({rest * 5} minutes)")

        warnings: list[str] = []
        if model["C"] <= 0 or model["C"] > 100:
            warnings.append(f"⚠️ Unrealistic thermal mass C={_fixed(model['C'], 1)} kWh/°C (expected 0-100)")
        if model["UA"] <= 0 or model["UA"] > 2:
            warnings.append(f"⚠️ Unrealistic heat loss UA={_fixed(model['UA'], 3)} kW/°C (expected 0-2)")
        if model["tau"] < 0:
            warnings.append(f"🚨 CRITICAL: Negative time constant τ={_fixed(model['tau'], 1)}h indicates RLS corruption")
        elif model["tau"] > 500:
            warnings.append(f"⚠️ Unrealistic time constant τ={_fixed(model['tau'], 1)}h (expected 0-500)")
        cov = BuildingModelLearner.RLS_COVARIANCE
        if p_trace > 4 * cov["INITIAL"] or p_trace <= 0:
            warnings.append(f"⚠️ P matrix trace={_fixed(p_trace, 1)} outside valid range (0, {4 * cov['INITIAL']}] - "
                            "possible RLS state corruption")
        elif state["sampleCount"] > 1 and p_trace > cov["TRACE_MAX"]:
            warnings.append(f"⚠️ P matrix trace={_fixed(p_trace, 1)} > {js_str(cov['TRACE_MAX'])} after updates - "
                            "state may predate covariance bounding")
        elif state["sampleCount"] > 1 and p_trace < cov["TRACE_HEALTHY_MIN"]:
            warnings.append("⚠️ P matrix trace at floor - algorithm may be over-confident")
        excitation = self._learner.get_excitation_diagnostics()
        if excitation["consecutiveReverts"] >= 10:
            warnings.append(f"⚠️ RLS parameters pinned against physical bounds ({excitation['consecutiveReverts']} "
                            "consecutive reverts) - model may not be learning effectively (poor excitation)")

        now = node_compat.now_ms()

        def parameter(value: float, digits: int, unit: str, description: str) -> dict:
            return {"value": js_to_fixed(value, digits), "unit": unit, "source": source, "description": description}

        rest = 10 - status["lastUpdateSamples"]
        return {
            "timestamp": now,
            "timestampReadable": _nl_date_time(now, resolve_homey_timezone(self._device.homey)),
            "enabled": status["enabled"], "status": learning_status,
            "dataAvailability": {"hasIndoorTemp": status["hasIndoorTemp"], "hasOutdoorTemp": status["hasOutdoorTemp"],
                                 "indoorTempValue": status["indoorTempValue"],
                                 "outdoorTempValue": status["outdoorTempValue"]},
            "learning": {"samplesCollected": status["sampleCount"], "confidence": status["confidence"],
                         "isDefault": status["isDefault"], "blockingReason": status["blockingReason"],
                         "blockingStreak": status["blockingStreak"], "blockingTransient": status["blockingTransient"],
                         "nextUpdateIn": {"samples": rest, "minutes": rest * 5}},
            "parameters": {
                "tau": parameter(model["tau"], 1, "hours", "Time constant (thermal inertia)"),
                "C": parameter(model["C"], 1, "kWh/°C", "Thermal mass (heat capacity)"),
                "UA": parameter(model["UA"], 3, "kW/°C", "Heat loss coefficient"),
                "g": parameter(model["g"], 3, "dimensionless", "Solar gain factor"),
                "pInt": parameter(model["pInt"], 2, "kW", "Internal heat gains"),
            },
            "rlsState": {
                "theta": [js_to_fixed(v, 6) for v in state["theta"]],
                "P_diag": [js_to_fixed(row[i], 3) for i, row in enumerate(state["P"])],
                "P_trace": js_to_fixed(p_trace, 1), "sampleCount": state["sampleCount"],
                **excitation,
            },
            "emitterDelay": self._emitter_delay.get_diagnostics(),
            "validation": {"parametersRealistic": not warnings, "warnings": warnings},
            "recommendations": recommendations,
        }

    async def log_diagnostic_status(self) -> None:
        status = await self.get_diagnostic_status()
        state = self._learner.get_state()
        model = self._learner.get_model()
        log = self._logger
        log("═══ Building Model Diagnostic Status ═══")
        log(f"Enabled: {'✅' if status['enabled'] else '❌'}")
        log(f"Indoor temp: {('✅ ' + js_str(status['indoorTempValue']) + '°C') if status['hasIndoorTemp'] else '❌ Not available'}")
        log(f"Outdoor temp: {('✅ ' + js_str(status['outdoorTempValue']) + '°C') if status['hasOutdoorTemp'] else '❌ Not available'}")
        log(f"Samples collected: {status['sampleCount']}")
        log(f"Confidence: {_fixed(status['confidence'], 0)}%")
        log(f"Current tau: {_fixed(status['tau'], 1)}h {'(DEFAULT)' if status['isDefault'] else '(LEARNED)'}")
        rest = 10 - status["lastUpdateSamples"]
        log(f"Next update in: {rest} samples ({rest * 5}min)")
        log(f"⚠️ BLOCKING REASON: {status['blockingReason']}" if status["blockingReason"]
            else "✅ Learning active, collecting data")
        log("")
        log("📊 RLS Algorithm Internal State:")
        cov = BuildingModelLearner.RLS_COVARIANCE
        p_trace = 0
        for i, row in enumerate(state["P"]):
            p_trace += row[i]
        trace_status = "✅ OK"
        if p_trace > 4 * cov["INITIAL"] or p_trace <= 0:
            trace_status = "⚠️ OUTSIDE VALID RANGE (corrupt?)"
        elif state["sampleCount"] > 1 and p_trace < cov["TRACE_HEALTHY_MIN"]:
            trace_status = "⚠️ AT FLOOR (over-confident?)"
        theta, p = state["theta"], state["P"]
        log(f"   P matrix trace: {_fixed(p_trace, 1)} {trace_status}")
        log(f"   P[0][0]: {_fixed(p[0][0], 3)} (1/C variance)")
        log(f"   P[1][1]: {_fixed(p[1][1], 3)} (UA/C variance)")
        log("")
        log("🔢 Theta Parameters (RLS):")
        log(f"   θ[0] (1/C):    {_fixed(theta[0], 6)} {'❌ NEGATIVE!' if theta[0] <= 0 else '✅'}")
        log(f"   θ[1] (UA/C):   {_fixed(theta[1], 6)} {'❌ NEGATIVE!' if theta[1] <= 0 else '✅'}")
        log(f"   θ[2] (g/C):    {_fixed(theta[2], 6)}")
        log(f"   θ[3] (P_int/C): {_fixed(theta[3], 6)}")
        log("")
        log("🏠 Learned Building Parameters (momentary):")
        c_status = "✅" if 0 < model["C"] < 100 else "⚠️ UNREALISTIC"
        ua_status = "✅" if 0 < model["UA"] < 2 else "⚠️ UNREALISTIC"
        tau_status = ("✅" if 0 < model["tau"] < 500 else "❌ NEGATIVE (IMPOSSIBLE!)" if model["tau"] < 0
                      else "⚠️ UNREALISTIC")
        log(f"   C (Thermal Mass):  {_fixed(model['C'], 1)} kWh/°C {c_status}")
        log(f"   UA (Heat Loss):    {_fixed(model['UA'], 3)} kW/°C {ua_status}")
        log(f"   τ (Time Constant): {_fixed(model['tau'], 1)}h {tau_status}")
        log(f"   g (Solar Gain):    {_fixed(model['g'], 3)}")
        log(f"   P_int (Internal):  {_fixed(model['pInt'], 2)} kW")
        size = len(js_json_stringify(state))
        valid = isinstance(p, list) and len(p) == 4 and all(isinstance(r, list) and len(r) == 4 for r in p)
        log("")
        log("💾 State Persistence Check:")
        log(f"   State JSON size: {_fixed(size / 1024, 2)} KB")
        log(f"   P matrix structure: {'✅ Valid 4×4' if valid else '❌ CORRUPT'}")
        log(f"   Sample count: {state['sampleCount']} {'✅' if state['sampleCount'] > 0 else '❌ Zero'}")
        if model["tau"] < 0 or model["C"] < 0 or model["UA"] < 0:
            log("")
            log("🚨 CRITICAL: Negative parameters detected!")
            log("   This indicates RLS state corruption.")
            log("   Recommendation: Reset building model via flow card action.")
        elif p_trace > 4 * cov["INITIAL"]:
            log("")
            log("⚠️ WARNING: High covariance matrix trace detected.")
            log("   This may indicate state restore failure after app restart.")
            log("   Recommendation: Reset building model if confidence remains 0%.")
        log("═══════════════════════════════════════")

    async def soft_reset(self, new_profile: str) -> None:
        """Zachte overgang naar een ander gebouwprofiel (bij een gewijzigde instelling building_profile)."""
        self._logger("BuildingModelService: Soft reset triggered for new profile:", new_profile)
        log = self._logger
        try:
            old_model, old_state = self._learner.get_model(), self._learner.get_state()
            log("═══════════════════════════════════════")
            log("📊 Before soft reset:")
            log(f"   C:          {_fixed(old_model['C'], 1)} kWh/°C")
            log(f"   τ:          {_fixed(old_model['tau'], 1)} hours")
            log(f"   Confidence: {_fixed(old_model['confidence'], 0)}%")
            log(f"   Samples:    {old_state['sampleCount']}")
            self._learner.soft_reset(new_profile)
            await self._clear_milestone()
            await self._clear_model_history()
            model, state = self._learner.get_model(), self._learner.get_state()
            log("📊 After soft reset:")
            log(f"   Profile:    {new_profile}")
            log(f"   C:          {_fixed(model['C'], 1)} kWh/°C")
            log(f"   τ:          {_fixed(model['tau'], 1)} hours")
            log(f"   Confidence: {_fixed(model['confidence'], 0)}%")
            log(f"   Samples:    {state['sampleCount']}")
            log("═══════════════════════════════════════")
            await self._update_model_capabilities()
            await self._persist_state()
            log(f"✅ BuildingModelService: Soft reset complete - profile '{new_profile}', confidence "
                f"{_fixed(model['confidence'], 0)}%")
            log("🔄 RLS learning will continue from halved sample count")
        except Exception as err:
            log("BuildingModelService: Failed to soft reset:", err)
            raise

    async def reset(self, overrides: dict | None = None) -> None:
        """Volledige reset naar de waarden van het gebouwprofiel; het leren begint opnieuw."""
        overrides = overrides or {}
        log = self._logger
        log("BuildingModelService: Resetting to building profile defaults...")
        try:
            old = self._learner.get_model()
            log("═══════════════════════════════════════")
            log("📊 Old Learned Values (being cleared):")
            log(f"   C (Thermal Mass):       {_fixed(old['C'], 1)} kWh/°C")
            log(f"   UA (Heat Loss):         {_fixed(old['UA'], 2)} kW/°C")
            log(f"   τ (Time Constant):      {_fixed(old['tau'], 1)} hours")
            log(f"   g (Solar Gain):         {_fixed(old['g'], 3)} kW/(W/m²)")
            log(f"   P_int (Internal Gains): {_fixed(old['pInt'], 2)} kW")
            log(f"   Confidence:             {_fixed(old['confidence'], 0)}%")
            log("═══════════════════════════════════════")

            def pick(key: str, setting: str, default: Any) -> Any:
                value = overrides.get(key)
                if value is None:
                    value = self._device.get_setting(setting)
                return default if value is None else value

            profile = pick("buildingProfile", "building_profile", "average")
            dynamic = pick("enableDynamicPInt", "enable_dynamic_pint", True)
            forgetting = pick("forgettingFactor", "building_model_forgetting_factor", 0.999)
            # De geleerde afgiftevertraging hoort bij het model dat gewist wordt
            await self._emitter_delay.reset()
            self._learner = BuildingModelLearner({
                "forgettingFactor": forgetting, "initialCovariance": 100, "minSamplesForConfidence": _MIN_SAMPLES,
                "buildingProfile": profile, "enableDynamicPInt": dynamic,
                "timeZone": resolve_homey_timezone(self._device.homey),
                "emitterDelayMinutes": self._emitter_delay.get_delay_minutes(), "logger": self._logger,
            })
            await self._clear_milestone()
            await self._clear_model_history()
            new = self._learner.get_model()
            log("📊 New Default Values (from building profile):")
            log(f"   Building Profile:       {profile}")
            log(f"   C (Thermal Mass):       {_fixed(new['C'], 1)} kWh/°C")
            log(f"   UA (Heat Loss):         {_fixed(new['UA'], 2)} kW/°C")
            log(f"   τ (Time Constant):      {_fixed(new['tau'], 1)} hours")
            log(f"   g (Solar Gain):         {_fixed(new['g'], 3)} kW/(W/m²)")
            log(f"   P_int (Internal Gains): {_fixed(new['pInt'], 2)} kW")
            log(f"   Forgetting Factor:      {js_str(forgetting)}")
            log("═══════════════════════════════════════")
            await self._update_model_capabilities()
            await self._persist_state()
            log(f"✅ BuildingModelService: Reset complete - using {profile} building profile")
            log("🔄 RLS learning will restart from scratch (sample count: 0)")
            log("⏱️  Expected timeline: T+50min first update → T+24h confidence builds")
        except Exception as err:
            log("BuildingModelService: Failed to reset:", err)
            raise

    async def destroy(self) -> None:
        try:
            await self._persist_state()
            self._logger("BuildingModelService: Final state persisted before destruction")
        except Exception as err:  # noqa: BLE001
            self._logger("BuildingModelService: Failed to persist final state:", err)
        await self._persist_power_history()
        await self._persist_model_history()
        await self._emitter_delay.persist()
        if self._update_interval:
            self._device.homey.clear_interval(self._update_interval)
            self._update_interval = None
            self._logger("BuildingModelService: ⚠️ Timer STOPPED (clearInterval called)")
        self._logger("BuildingModelService: Destroyed")
