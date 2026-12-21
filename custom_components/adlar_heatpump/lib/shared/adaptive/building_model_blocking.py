"""Port van lib/shared/adaptive/building-model-blocking.ts: indeling van de blokkeerredenen van het gebouwmodel.

Sommige redenen horen bij normaal bedrijf en duren een cyclus of twee (compressorstart zonder stroming, ontdooien,
warm water, bijverwarming). Gebouwinzichten tonen die pas als ze aanhouden; redenen die een handeling van de
gebruiker vragen, worden meteen getoond.
"""
from __future__ import annotations

from typing import Any

TRANSIENT_BLOCKING_KEYS = frozenset({
    "building_model.blocked_no_cop",
    "building_model.blocked_defrost",
    "building_model.blocked_dhw_active",
    "building_model.blocked_dhw_mode",
    "building_model.blocked_aux_heating",
})

TRANSIENT_BLOCK_CYCLES = 6
"""Opeenvolgende geblokkeerde cycli (elk 5 min) voordat een kortdurende reden getoond wordt: 30 min."""


def is_transient_blocking_key(key: str | None) -> bool:
    return key is not None and key in TRANSIENT_BLOCKING_KEYS


def should_show_blocked(diagnostics: dict[str, Any]) -> bool:
    reason = diagnostics.get("blockingReason")
    if not reason:
        return False
    if reason == f"Collecting initial samples ({diagnostics['sampleCount']}/10)":
        return False
    if not is_transient_blocking_key(diagnostics.get("blockingReasonKey")):
        return True
    return diagnostics["blockingStreak"] >= TRANSIENT_BLOCK_CYCLES
