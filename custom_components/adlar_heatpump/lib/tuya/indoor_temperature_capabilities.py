"""Port van lib/tuya/indoor-temperature-capabilities.ts: welke binnentemperatuur-capabilities het Tuya-device houdt.

De warmtepomp heeft geen eigen binnensensor. De binnentemperatuur komt van een externe sensor via de actie
`receive_external_indoor_temperature` en landt in `measure_temperature.indoor` (en het oude
`adlar_external_indoor_temperature`). Adaptieve regeling, gebouwmodel en gebouwinzichten lezen hem daar; de capability
mag dus alleen weg als geen van die functies aan staat en er nooit een waarde ontvangen is.
"""
from __future__ import annotations

import math
from typing import Any, TypedDict

INDOOR_MEASUREMENT_CAPABILITIES = ["measure_temperature.indoor", "adlar_external_indoor_temperature"]
INDOOR_TARGET_CAPABILITIES = ["target_temperature.indoor"]
STORE_KEY_EXTERNAL_INDOOR_TEMP = "external_indoor_temp"


class IndoorCapabilityState(TypedDict):
    adaptiveControl: bool
    buildingModel: bool
    buildingInsights: bool
    indoorTemperatureReceived: bool  # ooit een binnentemperatuur ontvangen via de actie


def keep_indoor_measurement(state: IndoorCapabilityState) -> bool:
    return bool(state["adaptiveControl"] or state["buildingModel"] or state["buildingInsights"]
                or state["indoorTemperatureReceived"])


def keep_indoor_target(state: IndoorCapabilityState) -> bool:
    return bool(state["adaptiveControl"] or state["buildingInsights"])


def is_received_indoor_temperature(stored: Any) -> bool:
    return isinstance(stored, (int, float)) and not isinstance(stored, bool) and math.isfinite(stored)
