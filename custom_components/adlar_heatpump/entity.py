"""Entiteiten voor capabilities: één entiteit per Homey-capability (besluit B in docs/plan.md).

entity_id <platform>.adlar_heatpump_<driver>_<capability met _ voor .>, unique_id <entry_id>_<capability>.
De driver (tuya, modbus, aurora3) scheidt het apparaat van de integratie in de naam: Homey heeft één apparaat
per driver, dus zonder driver kregen twee koppelingen dezelfde naam en zette Home Assistant er _2 achter.
Een capability die de driver later toevoegt of weghaalt (addCapability/removeCapability) wordt hier
een entiteit erbij of eraf.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.const import EntityCategory
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, MANUFACTURER
from .driver_registry import driver_of
from .homey.device import HomeyDevice


def entity_key(capability: str) -> str:
    return capability.replace(".", "_")


def object_id(entry: ConfigEntry, key: str) -> str:
    """Het deel van de entity_id na het platform: integratie, driver (het apparaat), capability of instelling."""
    return f"{DOMAIN}_{driver_of(entry).key}_{entity_key(key)}"


# Instelbare capabilities (setable in Homey) worden bedienbaar: getal → number, keuze → select, aan/uit → switch.
SETABLE_PLATFORMS = {"number": "number", "enum": "select", "boolean": "switch"}


def platform_of(definition: dict[str, Any]) -> str:
    """Het platform van een capability-definitie van de driver."""
    if definition.get("setable") and definition["type"] in SETABLE_PLATFORMS:
        return SETABLE_PLATFORMS[definition["type"]]
    return "binary_sensor" if definition["type"] == "boolean" else "sensor"


class CapabilityEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, entry: ConfigEntry, device: HomeyDevice, capability: str, platform: str) -> None:
        self._device = device
        self._capability = capability
        self._definition: dict[str, Any] = driver_of(entry).capabilities[capability]
        # Vertaalsleutel per driver (tuya_… als de tekst van Tuya afwijkt, tools/generate_capabilities.py)
        self._attr_translation_key = self._definition["translationKey"]
        self._attr_unique_id = f"{entry.entry_id}_{capability}"
        self.entity_id = f"{platform}.{object_id(entry, capability)}"
        self._attr_device_info = device_info(entry)

    @property
    def available(self) -> bool:
        return self._device.available

    @property
    def capability_value(self) -> Any:
        return self._device.get_capability_value(self._capability)

    async def async_set_capability(self, value: Any) -> None:
        """Een wijziging uit Home Assistant: zoals een Homey-gebruiker die een capability zet."""
        try:
            await self._device.trigger_capability_listener(self._capability, value)
        except Exception as err:  # noqa: BLE001 — de listener gooit gewone fouten, zoals in Homey
            raise HomeAssistantError(str(err)) from err

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._device.add_value_listener(self._capability, self.async_write_ha_state))
        self.async_on_remove(self._device.add_availability_listener(self.async_write_ha_state))


def device_identifier(entry: ConfigEntry) -> tuple[str, str]:
    return (DOMAIN, entry.unique_id or entry.entry_id)


def device_info(entry: ConfigEntry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={device_identifier(entry)},
        name=entry.title,
        manufacturer=MANUFACTURER,
        model=driver_of(entry).model,
    )


_OLD_OBJECT_ID = re.compile(r"(?:_\d+)?")


def _rename_old_entity_id(registry: er.EntityRegistry, entry: ConfigEntry, reg: er.RegistryEntry) -> None:
    key = entity_key(reg.unique_id.removeprefix(f"{entry.entry_id}_"))
    old_base = f"{DOMAIN}_{key}"
    current = reg.entity_id.split(".", 1)[1]
    if not current.startswith(old_base) or not _OLD_OBJECT_ID.fullmatch(current[len(old_base):]):
        return
    new_entity_id = f"{reg.domain}.{object_id(entry, key)}"
    if new_entity_id != reg.entity_id and registry.async_get(new_entity_id) is None:
        registry.async_update_entity(reg.entity_id, new_entity_id=new_entity_id)


@callback
def async_migrate_entity_ids(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Oude namen zonder driver (adlar_heatpump_<sleutel>, ook met _2) worden adlar_heatpump_<driver>_<sleutel>.

    Home Assistant houdt een eenmaal gegeven entity_id vast, dus de nieuwe naamgeving geldt anders alleen voor
    nieuwe koppelingen. Een naam die de gebruiker zelf koos, blijft staan; de geschiedenis gaat mee.
    """
    registry = er.async_get(hass)
    prefix = f"{entry.entry_id}_"
    for reg in er.async_entries_for_config_entry(registry, entry.entry_id):
        if reg.platform == DOMAIN and reg.unique_id.startswith(prefix):
            _rename_old_entity_id(registry, entry, reg)


@callback
def _restore_entity_id(hass: HomeAssistant, entry: ConfigEntry, platform: str, capability: str) -> None:
    """Een terugkerende entiteit krijgt meteen de naam met driver.

    Home Assistant onthoudt de entity_id van een verwijderde entiteit en geeft die terug als ze terugkomt, dus ook een
    oude naam zonder driver. Daarom hier eerst terugzetten in het register en hernoemen, vóór het toevoegen.
    """
    registry = er.async_get(hass)
    unique_id = f"{entry.entry_id}_{capability}"
    if (platform, DOMAIN, unique_id) in registry.deleted_entities:
        _rename_old_entity_id(registry, entry,
                              registry.async_get_or_create(platform, DOMAIN, unique_id, config_entry=entry,
                                                           suggested_object_id=object_id(entry, capability)))


class SettingEntity(Entity):
    """Een Homey-instelling die ook een configuratie-entiteit is (besluit C in docs/plan.md).

    entity_id <platform>.adlar_heatpump_<driver>_<instelling>, unique_id <entry_id>_<instelling>. Een wijziging gaat via de
    opties van de config entry, en daarmee via dezelfde weg als het optiescherm naar onSettings.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, device: HomeyDevice, setting: str,
                 platform: str) -> None:
        self._hass = hass
        self._entry = entry
        self._device = device
        self._setting = setting
        self._attr_translation_key = driver_of(entry).config_entity_keys[setting]
        self._attr_unique_id = f"{entry.entry_id}_{setting}"
        self.entity_id = f"{platform}.{object_id(entry, setting)}"
        self._attr_device_info = device_info(entry)

    @property
    def setting_value(self) -> Any:
        return self._device.get_setting(self._setting)

    async def async_set_setting(self, value: Any) -> None:
        self._hass.config_entries.async_update_entry(self._entry, options={**self._entry.options, self._setting: value})

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._device.add_settings_listener(self.async_write_ha_state))


def setup_capability_platform(
    hass: HomeAssistant,
    entry: ConfigEntry,
    device: HomeyDevice,
    platform: str,
    factory: Callable[[str], CapabilityEntity],
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Entiteiten voor de huidige capabilities van dit platform, en later toegevoegde of verwijderde."""
    capabilities = driver_of(entry).capabilities

    def on_platform(capability: str) -> bool:
        return capability in capabilities and platform_of(capabilities[capability]) == platform

    def create(capability: str) -> CapabilityEntity:
        _restore_entity_id(hass, entry, platform, capability)
        return factory(capability)

    async_add_entities([create(cap) for cap in device.get_capabilities() if on_platform(cap)])

    @callback
    def on_added(capability: str) -> None:
        if on_platform(capability):
            async_add_entities([create(capability)])

    @callback
    def on_removed(capability: str) -> None:
        if not on_platform(capability):
            return
        registry = er.async_get(hass)
        entity_id = registry.async_get_entity_id(platform, DOMAIN, f"{entry.entry_id}_{capability}")
        if entity_id:
            registry.async_remove(entity_id)

    entry.async_on_unload(device.add_capability_listeners(on_added, on_removed))
