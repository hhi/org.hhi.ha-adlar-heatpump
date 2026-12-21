"""Apparaatvoorwaarden: de voorwaardekaarten van de driver van het apparaat (besluit D, docs/plan.md).

De voorwaarde roept de run listener van de kaart aan met de velden; het veld ``outcome`` is de keuze "is / is niet"
uit de kaarttitel (``!{{…}}``). Gooit de run listener een fout, of is de warmtepomp (nog) niet geladen, dan is de
voorwaarde onwaar, zoals een Homey-flow dan stopt. ``cop_trend_analysis`` heeft in plaats van ``outcome`` een veld
``trend`` met drie keuzes, zoals de hoofdrepo sinds 3.16.2.
"""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.components.device_automation.exceptions import InvalidDeviceAutomationConfig
from homeassistant.const import CONF_CONDITION, CONF_DEVICE_ID, CONF_DOMAIN, CONF_TYPE
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.condition import ConditionCheckerType
from homeassistant.helpers.typing import ConfigType, TemplateVarsType

from .const import DOMAIN
from .driver_registry import ALL_CONDITIONS, driver_of
from .flows import (
    OUTCOME,
    OUTCOME_IS,
    OUTCOME_IS_NOT,
    args_from,
    args_schema,
    entry_id_for_device,
    extra_fields,
    loaded_device,
)

_LOGGER = logging.getLogger(__name__)

CONDITION_SCHEMA = cv.DEVICE_CONDITION_BASE_SCHEMA.extend({
    vol.Required(CONF_TYPE): vol.In(ALL_CONDITIONS),
    vol.Optional(OUTCOME, default=OUTCOME_IS): vol.In([OUTCOME_IS, OUTCOME_IS_NOT]),
}, extra=vol.ALLOW_EXTRA)


async def async_validate_condition_config(hass: HomeAssistant, config: ConfigType) -> ConfigType:
    config = CONDITION_SCHEMA(config)
    card = ALL_CONDITIONS[config[CONF_TYPE]]
    return {**config, **vol.Schema(args_schema(card), extra=vol.ALLOW_EXTRA)(config)}


async def async_get_conditions(hass: HomeAssistant, device_id: str) -> list[dict[str, Any]]:
    entry_id = entry_id_for_device(hass, device_id)
    entry = hass.config_entries.async_get_entry(entry_id) if entry_id else None
    if entry is None:
        return []
    return [{CONF_CONDITION: "device", CONF_DOMAIN: DOMAIN, CONF_DEVICE_ID: device_id, CONF_TYPE: card_id}
            for card_id in driver_of(entry).conditions]


async def async_get_condition_capabilities(hass: HomeAssistant, config: ConfigType) -> dict[str, vol.Schema]:
    card = ALL_CONDITIONS.get(config.get(CONF_TYPE))
    if not card:
        return {}
    schema = extra_fields(card, hass.config.language, card["outcome"])
    return {"extra_fields": schema} if schema.schema else {}


@callback
def async_condition_from_config(hass: HomeAssistant, config: ConfigType) -> ConditionCheckerType:
    device_id, card_id = config[CONF_DEVICE_ID], config[CONF_TYPE]
    entry_id = entry_id_for_device(hass, device_id)
    if entry_id is None:
        raise InvalidDeviceAutomationConfig(f"Geen warmtepomp met device_id {device_id}")
    card = ALL_CONDITIONS[card_id]
    args = args_from(card, config)
    invert = card["outcome"] is not None and config.get(OUTCOME) == OUTCOME_IS_NOT

    @callback
    def check(hass: HomeAssistant, variables: TemplateVarsType = None) -> bool:
        device = loaded_device(hass, entry_id)
        if device is None:
            return False
        try:
            result = device.homey.flow.get_condition_card(card_id).run({**args, "device": device})
        except Exception as err:  # noqa: BLE001 - een fout stopt in Homey de flow
            _LOGGER.debug("Voorwaarde %s mislukt: %s", card_id, err)
            return False
        return result != invert

    return check
