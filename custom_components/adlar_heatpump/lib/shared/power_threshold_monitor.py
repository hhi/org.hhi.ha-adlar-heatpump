"""Port van lib/shared/power-threshold-monitor.ts: flowtrigger 'vermogen boven drempel' met 5% hysterese.

De drempels komen uit de argumenten van de flows met deze trigger (`getArgumentValues`). Zolang de flowkaarten
nog niet geport zijn (fase 6), geeft de vertaallaag geen argumenten en vuurt deze bewaking dus niet.
"""
from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any
from weakref import WeakKeyDictionary

from .js_compat import js_round

HYSTERESIS = 0.05
COOLDOWN_MS = 5 * 60 * 1000


class _RegisteredTrigger:
    def __init__(self, card: Any) -> None:
        self.card = card
        self.revision = 0


_triggers: WeakKeyDictionary[Any, _RegisteredTrigger] = WeakKeyDictionary()


def _read_threshold(args: dict | None) -> float | None:
    value = (args or {}).get("threshold")
    if isinstance(value, str):
        try:
            value = float(value) if value.strip() else 0.0
        except ValueError:
            return None
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
        return value
    return None


def register_power_threshold_trigger(flow: Any) -> None:
    card = flow.get_device_trigger_card("power_threshold_exceeded")
    trigger = _RegisteredTrigger(card)

    def on_update(*_args: Any) -> None:
        trigger.revision += 1

    async def run_listener(args: dict, state: dict | None = None) -> bool:
        threshold = _read_threshold(args)
        return threshold is not None and threshold == (state or {}).get("threshold")

    card.on("update", on_update)
    card.register_run_listener(run_listener)
    _triggers[flow] = trigger


class PowerThresholdMonitor:
    def __init__(self, device: Any, logger: Callable[..., None]) -> None:
        self._device = device
        self._logger = logger
        self._thresholds: dict[float, dict] = {}
        self._revision = -1
        self._generation = 0

    async def check(self, power: float, now: float) -> None:
        trigger = _triggers.get(self._device.homey.flow)
        if trigger is None:
            return
        generation, revision = self._generation, trigger.revision
        if self._revision != revision:
            try:
                arguments_per_flow = await trigger.card.get_argument_values(self._device)
                if self._generation != generation or trigger.revision != revision:
                    return
                active: dict[float, dict] = {}
                for args in arguments_per_flow:
                    threshold = _read_threshold(args)
                    if threshold is not None:
                        active[threshold] = self._thresholds.get(threshold) or {"above": False,
                                                                                  "lastTriggeredAt": None}
                self._thresholds = active
                self._revision = revision
            except Exception as err:  # noqa: BLE001
                self._logger("PowerThresholdMonitor: Could not read Flow thresholds:", err)
                return
        for threshold, state in list(self._thresholds.items()):
            if self._generation != generation or trigger.revision != revision:
                return
            if power < threshold * (1 - HYSTERESIS):
                state["above"] = False
            elif power > threshold and not state["above"]:
                if state["lastTriggeredAt"] is not None and now - state["lastTriggeredAt"] < COOLDOWN_MS:
                    state["above"] = True
                    continue
                try:
                    await trigger.card.trigger(self._device, {
                        "current_power": js_round(power),
                        "threshold_power": threshold,
                    }, {"threshold": threshold})
                    state["above"] = True
                    state["lastTriggeredAt"] = now
                except Exception as err:  # noqa: BLE001
                    self._logger("PowerThresholdMonitor: Could not trigger Flow:", err)

    def reset(self) -> None:
        self._generation += 1
        self._revision = -1
        self._thresholds.clear()
