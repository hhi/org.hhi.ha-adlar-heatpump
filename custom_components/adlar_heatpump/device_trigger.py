"""Apparaattriggers: de triggerkaarten van de driver van het apparaat (besluit D, docs/plan.md).

Elke automatisering is een flow met de velden van de kaart. Als de app de kaart triggert, start de automatisering
als de run listener van de kaart met die velden true geeft (zoals in Homey; zonder run listener altijd). De tokens
van de kaart staan in ``trigger.tokens``.
"""
from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components.device_automation import DEVICE_TRIGGER_BASE_SCHEMA
from homeassistant.components.device_automation.exceptions import InvalidDeviceAutomationConfig
from homeassistant.const import CONF_DEVICE_ID, CONF_DOMAIN, CONF_PLATFORM, CONF_TYPE
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant
from homeassistant.helpers.trigger import TriggerActionType, TriggerInfo
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .driver_registry import ALL_TRIGGERS, driver_of
from .flows import args_from, args_schema, entry_id_for_device, extra_fields, flow_registry
from .homey.device import Flow

TRIGGER_SCHEMA = DEVICE_TRIGGER_BASE_SCHEMA.extend({vol.Required(CONF_TYPE): vol.In(ALL_TRIGGERS)},
                                                   extra=vol.ALLOW_EXTRA)


async def async_validate_trigger_config(hass: HomeAssistant, config: ConfigType) -> ConfigType:
    config = TRIGGER_SCHEMA(config)
    card = ALL_TRIGGERS[config[CONF_TYPE]]
    return {**config, **vol.Schema(args_schema(card), extra=vol.ALLOW_EXTRA)(config)}


async def async_get_triggers(hass: HomeAssistant, device_id: str) -> list[dict[str, Any]]:
    entry_id = entry_id_for_device(hass, device_id)
    entry = hass.config_entries.async_get_entry(entry_id) if entry_id else None
    if entry is None:
        return []
    return [{CONF_PLATFORM: "device", CONF_DOMAIN: DOMAIN, CONF_DEVICE_ID: device_id, CONF_TYPE: card_id}
            for card_id in driver_of(entry).triggers]


async def async_get_trigger_capabilities(hass: HomeAssistant, config: ConfigType) -> dict[str, vol.Schema]:
    card = ALL_TRIGGERS.get(config.get(CONF_TYPE))
    if not card or not card["args"]:
        return {}
    return {"extra_fields": extra_fields(card, hass.config.language)}


async def async_attach_trigger(hass: HomeAssistant, config: ConfigType, action: TriggerActionType,
                               trigger_info: TriggerInfo) -> CALLBACK_TYPE:
    device_id, card_id = config[CONF_DEVICE_ID], config[CONF_TYPE]
    entry_id = entry_id_for_device(hass, device_id)
    if entry_id is None:
        raise InvalidDeviceAutomationConfig(f"Geen warmtepomp met device_id {device_id}")
    card = ALL_TRIGGERS[card_id]
    job = HassJob(action, f"{DOMAIN} trigger {card_id}")
    trigger_data = trigger_info["trigger_data"]
    description = card["title"].get(hass.config.language) or card["title"]["en"]

    def run(tokens: dict) -> None:
        hass.async_run_hass_job(job, {"trigger": {
            **trigger_data, CONF_PLATFORM: "device", CONF_DOMAIN: DOMAIN, CONF_DEVICE_ID: device_id,
            CONF_TYPE: card_id, "tokens": tokens, "description": description,
        }})

    return flow_registry(hass, entry_id).add(card_id, Flow(args_from(card, config), run))
