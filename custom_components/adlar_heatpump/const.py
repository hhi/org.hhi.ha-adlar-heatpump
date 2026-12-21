"""Constanten van de koppeling."""
from __future__ import annotations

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

# Tuya: wat de koppelpagina van Homey vraagt; ook de instellingen en de store van het device
CONF_DEVICE_ID = "device_id"
CONF_LOCAL_KEY = "local_key"
CONF_IP_ADDRESS = "ip_address"
CONF_PROTOCOL_VERSION = "protocol_version"
TUYA_CREDENTIALS = (CONF_DEVICE_ID, CONF_LOCAL_KEY, CONF_IP_ADDRESS, CONF_PROTOCOL_VERSION)
TUYA_PROTOCOL_VERSIONS = ["3.3", "3.4", "3.5"]
