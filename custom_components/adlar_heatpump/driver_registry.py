"""De drivers van de Homey-app die de koppeling kent, met per driver wat Home Assistant ervan nodig heeft.

Een config entry heeft de driver in zijn data (``driver``); ontbreekt die, dan is het Modbus, zodat installaties van
vóór fase 7 blijven werken. Per driver: het device, de capabilities, de instellingen en de flowkaarten, elk
gegenereerd uit de hoofdrepo (tools/generate_*.py), plus wat daar niet uit komt (own_capabilities.py, own_flow_cards.py en
own_settings.py).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.config_entries import ConfigEntry

from . import flow_cards_data as modbus_cards
from . import settings_data as modbus_settings
from .const import CONF_DRIVER, DRIVER_AURORA3, DRIVER_MODBUS, DRIVER_TUYA
from .drivers.intelligent_heat_pump import capabilities_data as tuya_capabilities
from .drivers.intelligent_heat_pump import flow_cards_data as tuya_cards
from .drivers.intelligent_heat_pump import settings_data as tuya_settings
from .drivers.intelligent_heat_pump.device import AdlarTuyaDevice
from .drivers.intelligent_heatpump_aurora3 import capabilities_data as aurora3_capabilities
from .drivers.intelligent_heatpump_aurora3 import flow_cards_data as aurora3_cards
from .drivers.intelligent_heatpump_aurora3 import settings_data as aurora3_settings
from .drivers.intelligent_heatpump_aurora3.device import AdlarAurora3Device
from .drivers.intelligent_heatpump_modbus.device import DRIVER_COMPOSE_CAPABILITIES, AdlarModbusDevice
from .homey import capabilities_data as modbus_capabilities
from .homey.own_capabilities import OWN_AURORA2_CAPABILITIES, OWN_CAPABILITIES, OWN_MODBUS_CAPABILITIES
from .own_flow_cards import OWN_CONDITIONS, OWN_MODBUS_TRIGGERS
from .own_settings import OWN_SETTING_DEFAULTS, OWN_SETTINGS_GROUPS


@dataclass(frozen=True)
class Driver:
    key: str  # waarde van ``driver`` in de data van de config entry
    homey_id: str  # id van de driver in de Homey-app
    model: str  # naam van de driver in de Homey-app
    device_class: type
    capabilities: dict[str, dict[str, Any]]
    # Capabilities van een nieuw gekoppeld device (driver.compose.json); de rest voegt het device zelf toe
    initial_capabilities: list[str]
    settings_groups: list[dict[str, Any]]
    setting_defaults: dict[str, Any]
    config_entities: dict[str, str]
    config_entity_keys: dict[str, str]
    triggers: dict[str, dict[str, Any]]
    conditions: dict[str, dict[str, Any]]
    actions: dict[str, dict[str, Any]]
    # Achtervoegsel van de invoerkaarten (receive_external_*, set_desired_indoor_temperature) in de hoofdrepo
    input_card_suffix: str

    def setting(self, setting_id: str) -> dict[str, Any]:
        return next(item for group in self.settings_groups for item in group["settings"] if item["id"] == setting_id)


DRIVERS: dict[str, Driver] = {
    DRIVER_MODBUS: Driver(
        key=DRIVER_MODBUS, homey_id="intelligent-heatpump-modbus", model="Aurora I/II via Modbus",
        device_class=AdlarModbusDevice,
        capabilities={**modbus_capabilities.CAPABILITIES, **OWN_CAPABILITIES, **OWN_MODBUS_CAPABILITIES,
                      **OWN_AURORA2_CAPABILITIES},
        initial_capabilities=DRIVER_COMPOSE_CAPABILITIES,
        settings_groups=[*modbus_settings.SETTINGS_GROUPS, *OWN_SETTINGS_GROUPS],
        setting_defaults={**modbus_settings.SETTING_DEFAULTS, **OWN_SETTING_DEFAULTS},
        config_entities=modbus_settings.CONFIG_ENTITIES, config_entity_keys=modbus_settings.CONFIG_ENTITY_KEYS,
        triggers={**modbus_cards.TRIGGERS, **OWN_MODBUS_TRIGGERS},
        conditions={**modbus_cards.CONDITIONS, **OWN_CONDITIONS["modbus"]}, actions=modbus_cards.ACTIONS,
        input_card_suffix="_modbus",
    ),
    DRIVER_TUYA: Driver(
        key=DRIVER_TUYA, homey_id="intelligent-heat-pump", model="Aurora I/II via Tuya",
        device_class=AdlarTuyaDevice, capabilities={**tuya_capabilities.CAPABILITIES, **OWN_CAPABILITIES},
        initial_capabilities=[cap for cap, entry in tuya_capabilities.CAPABILITIES.items() if not entry["dynamic"]],
        settings_groups=[*tuya_settings.SETTINGS_GROUPS, *OWN_SETTINGS_GROUPS],
        setting_defaults={**tuya_settings.SETTING_DEFAULTS, **OWN_SETTING_DEFAULTS},
        config_entities=tuya_settings.CONFIG_ENTITIES, config_entity_keys=tuya_settings.CONFIG_ENTITY_KEYS,
        triggers=tuya_cards.TRIGGERS, conditions=tuya_cards.CONDITIONS, actions=tuya_cards.ACTIONS,
        input_card_suffix="",
    ),
    DRIVER_AURORA3: Driver(
        key=DRIVER_AURORA3, homey_id="intelligent-heatpump-aurora3", model="Aurora III via Modbus",
        device_class=AdlarAurora3Device,
        capabilities={**aurora3_capabilities.CAPABILITIES, **OWN_CAPABILITIES, **OWN_MODBUS_CAPABILITIES},
        initial_capabilities=AdlarAurora3Device.driver_compose_capabilities,
        settings_groups=[*aurora3_settings.SETTINGS_GROUPS, *OWN_SETTINGS_GROUPS],
        setting_defaults={**aurora3_settings.SETTING_DEFAULTS, **OWN_SETTING_DEFAULTS},
        config_entities=aurora3_settings.CONFIG_ENTITIES, config_entity_keys=aurora3_settings.CONFIG_ENTITY_KEYS,
        triggers={**aurora3_cards.TRIGGERS, **OWN_MODBUS_TRIGGERS},
        conditions={**aurora3_cards.CONDITIONS, **OWN_CONDITIONS["aurora3"]}, actions=aurora3_cards.ACTIONS,
        input_card_suffix="_aurora3",
    ),
}

# Alle kaarten van alle drivers; de kaart-id's zijn in Homey uniek
ALL_TRIGGERS = {card_id: card for driver in DRIVERS.values() for card_id, card in driver.triggers.items()}
ALL_CONDITIONS = {card_id: card for driver in DRIVERS.values() for card_id, card in driver.conditions.items()}


def driver_of(entry: ConfigEntry) -> Driver:
    return DRIVERS[entry.data.get(CONF_DRIVER, DRIVER_MODBUS)]
