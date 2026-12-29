"""Port van lib/shared/adaptive/emitter-delay-tracker.ts: de EmitterDelayEstimator aan de kant van het apparaat.

Startwaarde uit de instellingen en de stand van de warmtepomp, opslag in de store van het apparaat, en de
instellingen die de startwaarde veranderen.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .emitter_delay import EmitterDelayEstimator, _num, emitter_delay_start_minutes, resolve_emitter_type

EMITTER_DELAY_SETTING_KEYS = ("building_model_emitter_type", "building_model_buffer_volume", "adaptive_control_mode")
"""Instellingen die de startwaarde veranderen."""


class EmitterDelayTracker:
    STORE_KEY = "building_model_emitter_delay"

    def __init__(self, device: Any, mode_capability: str | None, logger: Callable[..., None] | None = None) -> None:
        self._device = device
        self._mode_capability = mode_capability
        self._logger = logger or (lambda *args: None)
        self._emitter_type: str | None = None
        start = self._resolve_start()
        self._emitter_type = start["type"]
        self._estimator = EmitterDelayEstimator(start["minutes"], self._logger)

    def _resolve_start(self, overrides: dict[str, Any] | None = None) -> dict:
        """Startwaarde uit de instellingen; waarden van een lopende opslag gaan voor."""
        overrides = overrides or {}

        def setting(key: str) -> Any:
            return overrides[key] if key in overrides else self._device.get_setting(key)

        heat_pump_mode = None
        if self._mode_capability and self._device.has_capability(self._mode_capability):
            heat_pump_mode = self._device.get_capability_value(self._mode_capability)
        emitter_type = resolve_emitter_type(setting("building_model_emitter_type"), setting("adaptive_control_mode"),
                                            heat_pump_mode)
        # Een stand zonder verwarmingscircuit (alleen warm water, koelen) of een ontbrekende waarde zegt niets over
        # de afgifte: houd het eerder gevonden type, zodat een geleerde vertraging niet vervalt.
        if emitter_type == "unknown" and self._emitter_type is not None and self._emitter_type != "unknown":
            emitter_type = self._emitter_type
        return {"type": emitter_type,
                "minutes": emitter_delay_start_minutes(emitter_type, setting("building_model_buffer_volume"))}

    async def restore(self) -> None:
        try:
            if self._estimator.restore_state(self._device.get_store_value(self.STORE_KEY)):
                diag = self._estimator.get_diagnostics()
                self._logger(f"EmitterDelayTracker: restored — {_num(diag['delayMinutes'])} min ({diag['source']}), "
                             f"{diag['usableHours']} hours")
        except Exception as error:  # noqa: BLE001
            self._logger("EmitterDelayTracker: restore failed, fresh start:", error)

    async def persist(self) -> None:
        try:
            await self._device.set_store_value(self.STORE_KEY, self._estimator.get_state())
        except Exception as error:  # noqa: BLE001
            self._logger("EmitterDelayTracker: ⚠️ Failed to persist:", error)

    def refresh_start(self, overrides: dict[str, Any] | None = None) -> bool:
        """Startwaarde opnieuw bepalen (instellingen of stand gewijzigd). True als de actieve vertraging veranderde."""
        start = self._resolve_start(overrides)
        if start["type"] == self._emitter_type and start["minutes"] == self._estimator.get_diagnostics()["startMinutes"]:
            return False
        self._logger(f"EmitterDelayTracker: start value {self._emitter_type} → {start['type']}, "
                     f"{_num(start['minutes'])} min")
        self._emitter_type = start["type"]
        return self._estimator.set_start_minutes(start["minutes"])

    async def reset(self) -> None:
        """Reset van het gebouwmodel: ook de geleerde vertraging en haar uren vervallen."""
        self._estimator = EmitterDelayEstimator(self._estimator.get_diagnostics()["startMinutes"], self._logger)
        await self.persist()

    async def add_sample(self, sample: dict) -> dict:
        """Eén geaccepteerd monster (gemeten vermogen); slaat op na een volledig uur."""
        result = self._estimator.add_sample(sample)
        if result["rowAdded"]:
            if self.refresh_start():
                result["delayChanged"] = True
            await self.persist()
        return result

    def interrupt(self) -> None:
        self._estimator.interrupt()

    def get_delay_minutes(self) -> float:
        return self._estimator.get_delay_minutes()

    def get_diagnostics(self) -> dict:
        return {**self._estimator.get_diagnostics(), "emitterType": self._emitter_type or "unknown"}
