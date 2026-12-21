"""Port van lib/modbus/adaptive/heating-controller.ts: PI-regelaar (proportioneel + venstergemiddelde) voor de
binnentemperatuur van de klassieke regeling.

De I-term is een gemiddelde over hoogstens 24 fouten (2 uur), geen optellende integraal: dat geeft vanzelf
anti-windup, maar werkt een blijvende fout niet gegarandeerd weg. Fouten komen alleen buiten de dode zone in de
geschiedenis; daarbinnen bevriest het gemiddelde.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ...shared.js_compat import js_to_fixed_str as _fixed


class HeatingController:
    def __init__(self, config: dict[str, Any] | None = None) -> None:
        config = config or {}
        self._logger: Callable[..., None] = config.get("logger") or (lambda *args: None)
        self._kp = 5.0 if config.get("Kp") is None else config["Kp"]
        self._ki = 1.5 if config.get("Ki") is None else config["Ki"]
        self._deadband = 0.3 if config.get("deadband") is None else config["deadband"]
        self._error_history: list[float] = []
        self._max_history_size = 24  # 2 uur bij intervallen van 5 minuten
        self._thermal_inertia = 0.0  # τ in uren, tegen doorschieten
        self._dynamic_deadband_ua = 0.0  # UA voor een dode zone naar het gebouw
        self._logger("HeatingController: Initialized", {"Kp": self._kp, "Ki": self._ki, "deadband": self._deadband})

    async def calculate_action(self, data: dict) -> dict | None:
        """Temperatuuraanpassing met het PI-algoritme; None binnen de dode zone."""
        error = data["targetTemp"] - data["indoorTemp"]
        # Hogere UA (slechte isolatie) → grotere dode zone tegen slingeren
        effective_deadband = (max(0.3, min(0.8, self._dynamic_deadband_ua * 0.5 + 0.25))
                              if self._dynamic_deadband_ua > 0 else self._deadband)
        self._logger("HeatingController: Calculating action", {
            "targetTemp": data["targetTemp"], "indoorTemp": data["indoorTemp"], "error": _fixed(error, 2),
            "effectiveDeadband": _fixed(effective_deadband, 2)})

        # Tegen doorschieten: bij een traag gebouw dicht bij het doel eerder stoppen
        if self._thermal_inertia > 0 and 0 < error < 2.0:
            heating_rate = 0.3  # geschat °C/uur tijdens verwarmen
            effective_tau = min(self._thermal_inertia, 8)  # meer massa dempt doorschieten, versterkt het niet
            overshoot_margin = effective_tau * heating_rate * 0.2
            if error < overshoot_margin:
                self._logger("HeatingController: Overshoot prevention - stopping early", {
                    "error": _fixed(error, 2), "overshootMargin": _fixed(overshoot_margin, 2),
                    "thermalInertia": _fixed(self._thermal_inertia, 1)})
                return None

        if abs(error) < effective_deadband:
            self._logger("HeatingController: Within deadband, no action needed")
            return None

        self._error_history.append(error)
        if len(self._error_history) > self._max_history_size:
            self._error_history.pop(0)

        p_term = self._kp * error
        avg_error = self._average()
        i_term = self._ki * avg_error
        adjustment = p_term + i_term
        clamped = max(-3, min(3, adjustment))  # veiligheid: hoogstens ±3 °C per cyclus
        self._logger("HeatingController: PI calculation", {
            "pTerm": _fixed(p_term, 2), "iTerm": _fixed(i_term, 2), "adjustment": _fixed(adjustment, 2),
            "clamped": _fixed(clamped, 2), "historySize": len(self._error_history)})

        if abs(clamped) < 0.1:
            self._logger("HeatingController: Adjustment too small (<0.1°C), no action")
            return None

        priority = "medium"
        if abs(error) > 2.0:
            priority = "high"
        elif abs(error) < 0.5:
            priority = "low"
        return {
            "temperatureAdjustment": clamped,
            "reason": f"PI Control: Error={_fixed(error, 1)}°C, P={_fixed(p_term, 1)}°C, I={_fixed(i_term, 1)}°C",
            "priority": priority,
            "controller": "heating",
        }

    def _average(self) -> float:
        total = 0
        for e in self._error_history:
            total += e
        return total / len(self._error_history)

    def update_parameters(self, kp: float, ki: float, deadband: float) -> None:
        if kp < 0.1 or kp > 10.0:
            raise ValueError(f"Invalid Kp: {kp} (must be 0.1-10.0)")
        if ki < 0.1 or ki > 10.0:
            raise ValueError(f"Invalid Ki: {ki} (must be 0.1-10.0)")
        if deadband < 0.1 or deadband > 2.0:
            raise ValueError(f"Invalid deadband: {deadband} (must be 0.1-2.0)")
        self._kp, self._ki, self._deadband = kp, ki, deadband
        self._logger("HeatingController: Parameters updated", {"Kp": kp, "Ki": ki, "deadband": deadband})

    def set_thermal_inertia(self, tau: float) -> None:
        self._thermal_inertia = max(0, tau)
        if tau > 0:
            self._logger("HeatingController: Thermal inertia set", {"tau": _fixed(tau, 1)})

    def set_dynamic_deadband_ua(self, ua: float) -> None:
        self._dynamic_deadband_ua = max(0, ua)
        if ua > 0:
            effective = max(0.3, min(0.8, ua * 0.5 + 0.25))
            self._logger("HeatingController: Dynamic deadband set", {"UA": _fixed(ua, 3),
                                                                     "effectiveDeadband": _fixed(effective, 2)})

    def reset_history(self) -> None:
        self._error_history = []
        self._logger("HeatingController: Error history reset")

    def get_status(self) -> dict:
        return {
            "Kp": self._kp, "Ki": self._ki, "deadband": self._deadband, "historySize": len(self._error_history),
            "currentError": self._error_history[-1] if self._error_history else 0,
            "averageError": self._average() if self._error_history else 0,
            "maxHistorySize": self._max_history_size,
        }

    def get_error_history(self) -> list[float]:
        return list(self._error_history)

    def restore_history(self, history: Any) -> None:
        if not isinstance(history, list):
            self._logger("HeatingController: Invalid history format, ignoring")
            return
        self._error_history = history[-self._max_history_size:]
        self._logger("HeatingController: History restored", {"points": len(self._error_history)})

    def destroy(self) -> None:
        self._error_history = []
        self._logger("HeatingController: Destroyed")
