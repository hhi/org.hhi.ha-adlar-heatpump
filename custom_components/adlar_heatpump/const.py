"""Constanten van de koppeling."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.const import Platform

DOMAIN = "adlar_heatpump"
PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.NUMBER, Platform.SELECT, Platform.SWITCH]

MANUFACTURER = "Adlar"

# De driver van een config entry (driver_registry.py); ontbreekt hij, dan Modbus (installaties van vóór fase 7)
CONF_DRIVER = "driver"
DRIVER_MODBUS = "modbus"
DRIVER_TUYA = "tuya"
DRIVER_AURORA3 = "aurora3"

# Verbinding bij het koppelen (de data van de config entry). Alle instellingen met hun standaardwaarden en bereiken
# staan in settings_data.py (gegenereerd uit driver.settings.compose.json); gewijzigde staan in de opties.
CONF_HOST = "modbus_host"
CONF_PORT = "modbus_port"
CONF_UNIT_ID = "modbus_unit_id"

CONNECTION_DEFAULTS = {CONF_PORT: 502, CONF_UNIT_ID: 1}


def modbus_title(driver: str, host: str) -> str:
    """De naam die Homey bij het koppelen geeft (list_devices). Hij volgt later het IP-adres (__init__.py)."""
    return f"{'Aurora III' if driver == DRIVER_AURORA3 else 'Aurora I/II'} Modbus ({host})"


def connection_id(driver: str, settings: Mapping[str, Any]) -> str:
    """Het id dat Homey bij het koppelen geeft (list_devices): één warmtepomp per adres en Unit ID, of per apparaat-ID.

    Beide Modbus-drivers geven hetzelfde id. Het volgt later de verbinding (__init__.py).
    """
    if driver == DRIVER_TUYA:
        return f"tuya-{settings[CONF_DEVICE_ID]}"
    return f"modbus-{settings[CONF_HOST]}-{settings[CONF_UNIT_ID]}"


# Tuya: wat de koppelpagina van Homey vraagt; ook de instellingen en de store van het device
CONF_DEVICE_ID = "device_id"
CONF_LOCAL_KEY = "local_key"
CONF_IP_ADDRESS = "ip_address"
CONF_PROTOCOL_VERSION = "protocol_version"
TUYA_CREDENTIALS = (CONF_DEVICE_ID, CONF_LOCAL_KEY, CONF_IP_ADDRESS, CONF_PROTOCOL_VERSION)
TUYA_PROTOCOL_VERSIONS = ["3.3", "3.4", "3.5"]
