"""Port van updateCapabilitiesFromDps uit drivers/intelligent-heat-pump/device.ts: DPS-waarden naar capabilities,
met de triggers voor storingen, standen en temperatuursprongen.

Een mixin voor het Tuya-device. In Homey is setCapabilityValue een promise die in een batch wordt afgewacht; in de
vertaallaag is het synchroon. De vele herhaalde blokken voor de expertkaarten staan hier in een tabel.
"""
from __future__ import annotations

import math
from typing import Any

from ...lib.shared import node_compat
from ...lib.shared.js_compat import js_round, js_str, js_to_fixed_str
from ...lib.tuya.definitions.adlar_mapping import DPS_TO_CAPABILITIES, transform_dps_value

# DPS 15 (adlar_fault): beschrijving per storingscode, in de talen van de app
FAULT_CODE_DESCRIPTIONS: dict[int, dict[str, str]] = {
    0: {"en": "No fault", "nl": "Geen storing",
        "de": "Keine Störung", "fr": "Aucun défaut"},
    1: {"en": "High pressure protection", "nl": "Hogedrukbeveiliging",
        "de": "Hochdruckschutz", "fr": "Protection haute pression"},
    2: {"en": "Low pressure protection", "nl": "Lagedrukbeveiliging",
        "de": "Niederdruckschutz", "fr": "Protection basse pression"},
    3: {"en": "Compressor overheating", "nl": "Compressor oververhitting",
        "de": "Überhitzung des Kompressors", "fr": "Surchauffe du compresseur"},
    4: {"en": "Discharge temperature too high", "nl": "Uitlaattemperatuur te hoog",
        "de": "Heißgastemperatur zu hoch", "fr": "Température de refoulement trop élevée"},
    5: {"en": "Water flow sensor fault", "nl": "Waterdoorstroomsensor storing",
        "de": "Störung am Wasserdurchflusssensor", "fr": "Défaut du capteur de débit d'eau"},
    6: {"en": "Inlet temperature sensor fault", "nl": "Inlaattemperatuursensor storing",
        "de": "Störung am Eintrittstemperatursensor", "fr": "Défaut du capteur de température d'entrée"},
    7: {"en": "Outlet temperature sensor fault", "nl": "Uitlaattemperatuursensor storing",
        "de": "Störung am Austrittstemperatursensor", "fr": "Défaut du capteur de température de sortie"},
    8: {"en": "Ambient temperature sensor fault", "nl": "Omgevingstemperatuursensor storing",
        "de": "Störung am Außentemperatursensor", "fr": "Défaut du capteur de température extérieure"},
    9: {"en": "Coil temperature sensor fault", "nl": "Spoeltemperatuursensor storing",
        "de": "Störung am Verdampfertemperatursensor", "fr": "Défaut du capteur de température de la batterie"},
    10: {"en": "Low water flow protection", "nl": "Lage waterdoorstroom beveiliging",
        "de": "Schutz bei zu geringem Wasserdurchfluss", "fr": "Protection contre un débit d'eau trop faible"},
    11: {"en": "Antifreeze protection active", "nl": "Vorstbeveiliging actief",
        "de": "Frostschutz aktiv", "fr": "Protection antigel active"},
    12: {"en": "Phase loss or reverse phase", "nl": "Faseuitval of omkeerde fase",
        "de": "Phasenausfall oder falsche Phasenfolge", "fr": "Perte de phase ou inversion de phase"},
    13: {"en": "Communication error", "nl": "Communicatiefout",
        "de": "Kommunikationsfehler", "fr": "Erreur de communication"},
    14: {"en": "EEV valve fault", "nl": "EEV-klep storing",
        "de": "Störung am elektronischen Expansionsventil (EEV)", "fr": "Défaut du détendeur électronique (EEV)"},
    15: {"en": "System pressure abnormal", "nl": "Systeemdruk abnormaal",
        "de": "Systemdruck nicht normal", "fr": "Pression du système anormale"},
}
UNKNOWN_FAULT = {"en": "Unknown fault", "nl": "Onbekende storing", "de": "Unbekannte Störung", "fr": "Défaut inconnu"}


def get_fault_description(fault_code: Any, language: str = "en") -> str:
    """De beschrijving in de taal van de gebruiker; Engels voor een taal die de app niet heeft."""
    if language not in UNKNOWN_FAULT:
        language = "en"
    description = FAULT_CODE_DESCRIPTIONS.get(fault_code) if isinstance(fault_code, int) else None
    return description[language] if description else f"{UNKNOWN_FAULT[language]} (code: {js_str(fault_code)})"


COMPRESSOR_FREQUENCY = "measure_frequency.compressor_strength"  # DPS 20
COMPRESSOR_STATE = "adlar_state_compressor_state"  # DPS 27

# Standen: (DPS, capability, trigger, logtekst)
MODE_TRIGGERS = (
    (2, "adlar_enum_mode", "heating_mode_changed", "Heating mode"),
    (5, "adlar_enum_work_mode", "work_mode_changed", "Work mode"),
    (10, "adlar_enum_water_mode", "water_mode_changed", "Water mode"),
)

# Temperatuursprong van 0,5 °C: (capability, trigger)
TEMPERATURE_TRIGGERS = (
    ("measure_temperature.temp_top", "inlet_temperature_changed"),
    ("measure_temperature.temp_bottom", "outlet_temperature_changed"),
    ("measure_temperature.around_temp", "ambient_temperature_changed"),
)

# Expertkaarten (flow_expert_mode): (capability, trigger, drempel, token van de huidige waarde, token van de drempel,
# state-sleutel, afronden op 0,1)
EXPERT_TRIGGERS = (
    ("measure_frequency.compressor_strength", "compressor_efficiency_alert", 5, "current_frequency",
     "threshold_frequency", "frequency", True),
    ("measure_frequency.fan_motor_frequency", "fan_motor_efficiency_alert", 5, "current_fan_frequency",
     "threshold_frequency", "frequency", True),
    ("measure_water", "water_flow_alert", 1, "current_flow_rate", "threshold_flow_rate", "flow_rate", True),
    ("measure_temperature.coiler_temp", "coiler_temperature_alert", 2, "current_temperature",
     "threshold_temperature", "temperature", True),
    ("measure_temperature.venting_temp", "discharge_temperature_alert", 2, "current_temperature",
     "threshold_temperature", "temperature", True),
    ("measure_temperature.coiler_temp_f", "suction_temperature_alert", 2, "current_temperature",
     "threshold_temperature", "temperature", True),
    ("measure_temperature.temp_current_f", "high_pressure_temperature_alert", 2, "current_temperature",
     "threshold_temperature", "temperature", True),
    ("measure_temperature.top_temp_f", "low_pressure_temperature_alert", 2, "current_temperature",
     "threshold_temperature", "temperature", True),
    ("measure_temperature.bottom_temp_f", "incoiler_temperature_alert", 2, "current_temperature",
     "threshold_temperature", "temperature", True),
    ("measure_temperature.around_temp_f", "tank_temperature_alert", 2, "current_temperature",
     "threshold_temperature", "temperature", True),
    ("measure_temperature.evlin", "economizer_inlet_temperature_alert", 2, "current_temperature",
     "threshold_temperature", "temperature", True),
    ("measure_temperature.eviout", "economizer_outlet_temperature_alert", 2, "current_temperature",
     "threshold_temperature", "temperature", True),
    ("adlar_measure_pulse_steps_temp_current", "eev_pulse_steps_alert", 20, "current_pulse_steps",
     "threshold_pulse_steps", "pulse_steps", False),
    ("adlar_measure_pulse_steps_effluent_temp", "evi_pulse_steps_alert", 20, "current_pulse_steps",
     "threshold_pulse_steps", "pulse_steps", False),
)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def format_firmware(value: Any) -> Any:
    """DPS 14: 433 → 'v4.3.3', 1234 → 'v12.3.4' (v2.7.0)."""
    if not _is_number(value) or not math.isfinite(value):
        return value
    number = math.floor(value)
    if not 0 < number < 10000:
        return value
    text = str(number)
    if len(text) == 3:
        return f"v{text[0]}.{text[1]}.{text[2]}"
    if len(text) == 4:
        return f"v{text[:2]}.{text[2]}.{text[3]}"
    return f"v{number}"


class TuyaDpsMixin:
    """Verwacht HomeyDevice, `coordinator`, `trigger_flow_card`, `update_defrost_active_power`,
    `observe_compressor` en `_record_defrost_event`."""

    def _init_dps_state(self) -> None:
        self._last_fault_code: Any = 0
        self._last_states: dict[str, bool | None] = {}
        self._defrost_start_time: int | None = None
        self._last_modes: dict[str, str | None] = {}
        self._last_numbers: dict[str, float | None] = {}

    def _fire(self, card_id: str, tokens: dict, state: dict | None = None) -> None:
        node_compat.spawn(self.trigger_flow_card(card_id, tokens, state or {}),
                          lambda err: self.error(f"Failed to trigger {card_id}:", err))

    def update_capabilities_from_dps(self, dps: Any) -> None:
        try:
            if not isinstance(dps, dict):
                self.error("updateCapabilitiesFromDps called with invalid dps parameter:", dps)
                return
            self.log("Device: Processing DPS update with keys:", ", ".join(str(key) for key in dps))
            entries: list[tuple[int, Any]] = []
            for dps_key, value in dps.items():
                try:
                    entries.append((int(dps_key), value))
                except (TypeError, ValueError):
                    continue
            # Object.entries: sleutels die gehele getallen zijn, komen oplopend
            for dps_id, value in sorted(entries, key=lambda entry: entry[0]):
                for capability in DPS_TO_CAPABILITIES.get(dps_id) or []:
                    if not self.has_capability(capability):
                        continue
                    try:
                        self._process_dps_capability(dps_id, capability, value)
                    except Exception as err:  # noqa: BLE001
                        self.error(f"Error processing DPS {dps_id} -> {capability}:", err)
            if any(dps_id in (20, 27) for dps_id, _value in entries):
                self._compressor_reported = True
            self.observe_compressor()
        except Exception as err:  # noqa: BLE001
            self.error("❌ Critical error in updateCapabilitiesFromDps:", err)

    def _process_dps_capability(self, dps_id: int, capability: str, raw: Any) -> None:  # noqa: C901, PLR0912
        value = transform_dps_value(dps_id, raw)
        if dps_id == 14 and capability == "adlar_firmware_mcu":
            value = format_firmware(value)
        # Anders dan device.ts: op een echte warmtepomp was DPS 27 `true` terwijl de compressor stilstond, en werd hij
        # nooit `false`. De frequentie (DPS 20) bepaalt de status, zoals in de Modbus-driver; DPS 27 telt alleen
        # zolang er geen frequentie is.
        if dps_id == 27 and capability == COMPRESSOR_STATE:
            frequency = self.get_capability_value(COMPRESSOR_FREQUENCY)
            if _is_number(frequency):
                value = frequency > 0

        self._apply_capability(dps_id, capability, value)

        if dps_id == 20 and capability == COMPRESSOR_FREQUENCY and _is_number(value) \
                and self.has_capability(COMPRESSOR_STATE):
            self._apply_capability(dps_id, COMPRESSOR_STATE, value > 0)
            self._track_compressor(value > 0)

        if dps_id == 15 and capability == "adlar_fault":
            self._handle_fault(value)

        if dps_id == 27 and capability == COMPRESSOR_STATE:
            self._track_compressor(value)

        if dps_id == 33 and capability == "adlar_state_defrost_state":
            self._handle_defrost_state(value)

        if dps_id == 31 and capability == "adlar_state_backwater":
            self._track_state("backwater", value, "💧 Backwater state changed to:", "flowing", "blocked")

        for mode_dps, mode_capability, trigger, label in MODE_TRIGGERS:
            if dps_id == mode_dps and capability == mode_capability:
                current = value if isinstance(value, str) else "unknown"
                previous = self._last_modes.get(mode_capability)
                if previous is not None and current != previous:
                    self._fire(trigger, {"mode": current, "previous_mode": previous})
                    self.log(f"{label} changed from {previous} to {current}")
                self._last_modes[mode_capability] = current

        if _is_number(value):
            for temp_capability, trigger in TEMPERATURE_TRIGGERS:
                if capability == temp_capability:
                    self._numeric_change(capability, value, 0.5, trigger, "current_temperature", None,
                                         "temperature", True)

        if self.get_settings().get("flow_expert_mode") is True and _is_number(value) and math.isfinite(value):
            for (expert_capability, trigger, threshold, current_token, threshold_token, state_key,
                 rounded) in EXPERT_TRIGGERS:
                if capability == expert_capability:
                    self._numeric_change(capability, value, threshold, trigger, current_token, threshold_token,
                                         state_key, rounded)

    def _apply_capability(self, dps_id: int, capability: str, value: Any) -> None:
        try:
            self.set_capability_value(capability, value)
        except Exception as err:  # noqa: BLE001
            self.error(f"Failed to update capability {capability} with value {js_str(value)} (DPS {dps_id}):", err)

        coordinator = getattr(self, "coordinator", None)
        if coordinator is not None:
            coordinator.get_capability_health().update_capability_health(capability, value)

    def _numeric_change(self, capability: str, value: float, threshold: float, trigger: str, current_token: str,
                        threshold_token: str | None, state_key: str, rounded: bool) -> None:
        previous = self._last_numbers.get(capability)
        if previous is not None and abs(value - previous) >= threshold:
            delta = value - previous
            condition = "above" if delta > 0 else "below"
            self.log(f"{trigger} TRIGGER: {js_str(previous)} → {js_str(value)} "
                     f"(delta: {'+' if delta > 0 else ''}{js_to_fixed_str(delta, 1)}, condition: {condition})")
            current = js_round(value * 10) / 10 if rounded else value
            if math.isfinite(current):
                tokens = {current_token: current}
                if threshold_token:
                    tokens[threshold_token] = value
                self._fire(trigger, tokens, {"condition": condition, state_key: value})
        self._last_numbers[capability] = value

    def _handle_fault(self, value: Any) -> None:
        fault_code = value if _is_number(value) else 0
        if fault_code > 0 and fault_code != self._last_fault_code:
            self._fire("fault_detected", {
                "fault_code": fault_code,
                "fault_description": get_fault_description(fault_code, self.homey.get_language()),
            })
            self.log(f"🚨 Fault detected: Code {js_str(fault_code)} - {get_fault_description(fault_code, 'en')}")
            self._last_fault_code = fault_code
        elif fault_code == 0 and self._last_fault_code != 0:
            self.log(f"✅ Fault cleared: Previous code {js_str(self._last_fault_code)} resolved")
            self._last_fault_code = 0

    def _track_state(self, key: str, value: Any, label: str, on_text: str, off_text: str) -> bool:
        current = value if isinstance(value, bool) else False
        previous = self._last_states.get(key)
        changed = previous is not None and current != previous
        if changed:
            self.log(label, on_text if current else off_text)
        self._last_states[key] = current
        return changed

    def _track_compressor(self, value: Any) -> None:
        self._track_state("compressor", value, "⚙️ Compressor state changed to:", "running", "stopped")

    def _handle_defrost_state(self, value: Any) -> None:
        current = value if isinstance(value, bool) else False
        if self._track_state("defrost", value, "🧊 Defrost state changed to:", "active", "inactive"):
            if current:
                self._defrost_start_time = node_compat.now_ms()
            elif self._defrost_start_time:
                duration_sec = (node_compat.now_ms() - self._defrost_start_time) / 1000
                # De eigen sensor van de pomp, zoals bij Modbus; zonder meting valt er niets te leren
                outdoor = self.get_capability_value("measure_temperature.around_temp")
                if outdoor is None:
                    outdoor = self.get_outdoor_temperature_with_fallback()
                coordinator = getattr(self, "coordinator", None)
                if coordinator is not None and outdoor is not None:
                    coordinator.on_defrost_complete(outdoor, duration_sec)
                self._defrost_start_time = None
                self._record_defrost_event(duration_sec)
        try:
            self.update_defrost_active_power()
        except Exception as err:  # noqa: BLE001
            self.error("Failed to update defrost active power after state change:", err)
