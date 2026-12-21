"""Energiedrempels per automatisering, volgens Homey 3.16.2."""
from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

CARD_ARGUMENTS = {
    "daily_consumption_threshold": "threshold",
    "daily_cost_threshold": "threshold",
    "total_consumption_milestone": "milestone",
}


def _threshold(args: dict, argument: str) -> float | None:
    value = args.get(argument)
    if type(value) in (int, float) and math.isfinite(value) and value > 0:
        return value
    return None


def register_energy_flow_thresholds(flow: Any) -> None:
    for card_id, argument in CARD_ARGUMENTS.items():
        async def matches(args: dict, state: dict | None, argument: str = argument) -> bool:
            threshold = _threshold(args, argument)
            return threshold is not None and threshold == (state or {}).get("threshold")

        flow.get_device_trigger_card(card_id).register_run_listener(matches)


class EnergyFlowThresholds:
    """De meetlus roept check serieel aan. De opslag hoort bij het apparaat."""

    def __init__(self, device: Any, logger: Callable[..., None]) -> None:
        self._device = device
        self._logger = logger
        self._retry_from: dict[str, tuple[str, float]] = {}

    async def check(self, card_id: str, previous: float, current: float, period: str,
                    tokens: Callable[[float], dict]) -> None:
        retry = self._retry_from.get(card_id)
        if retry and retry[0] == period:
            previous = min(previous, retry[1])
        elif retry:
            self._retry_from.pop(card_id)
        if current <= previous:
            return

        lifetime = card_id == "total_consumption_milestone"
        key = "triggered_energy_milestones" if lifetime else f"{card_id}_history"
        try:
            card = self._device.homey.flow.get_device_trigger_card(card_id)
            argument = CARD_ARGUMENTS[card_id]
            thresholds = {threshold for args in await card.get_argument_values(self._device)
                          if (threshold := _threshold(args, argument)) is not None}
            history = self._device.get_store_value(key)
            saved = history if lifetime else (
                history.get("thresholds") if isinstance(history, dict) and history.get("period") == period else None
            )
            fired = set(saved) if isinstance(saved, list) else set()
            for threshold in sorted(thresholds):
                crossed = (previous <= threshold < current if card_id == "daily_cost_threshold"
                           else previous < threshold <= current)
                if not crossed or threshold in fired:
                    continue

                # Bewaar vóór het uitsturen. Bij een fout kan de meetlus dezelfde overschrijding opnieuw proberen.
                reservation = sorted(fired | {threshold})
                await self._device.set_store_value(key, reservation if lifetime else {
                    "period": period, "thresholds": reservation})
                try:
                    await card.trigger(self._device, tokens(threshold), {"threshold": threshold})
                except Exception:
                    await self._device.set_store_value(key, sorted(fired) if lifetime else {
                        "period": period, "thresholds": sorted(fired)})
                    raise
                fired.add(threshold)
            self._retry_from.pop(card_id, None)
        except Exception as err:  # noqa: BLE001
            self._retry_from[card_id] = (period, previous)
            self._logger(f"EnergyTrackingService: Could not process {card_id}:", err)
