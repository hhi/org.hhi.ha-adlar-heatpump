"""Keuzes: de capabilities van het type enum die in Homey setable zijn (modus, stooklijn, werkmodus, warmwatercurve),
en de instelling *Regelmodus* (configuratie-entiteit)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import AdlarConfigEntry
from .driver_registry import driver_of
from .entity import CapabilityEntity, SettingEntity, setup_capability_platform


async def async_setup_entry(hass: HomeAssistant, entry: AdlarConfigEntry,
                            async_add_entities: AddEntitiesCallback) -> None:
    device = entry.runtime_data.device
    setup_capability_platform(hass, entry, device, "select",
                              lambda cap: CapabilitySelect(entry, device, cap), async_add_entities)
    async_add_entities(SettingSelect(hass, entry, device, setting, "select")
                       for setting, platform in entry.runtime_data.driver.config_entities.items()
                       if platform == "select")


class CapabilitySelect(CapabilityEntity, SelectEntity):
    def __init__(self, entry: AdlarConfigEntry, device: Any, capability: str) -> None:
        super().__init__(entry, device, capability, "select")
        # Home Assistant-opties zijn kleine letters (vertaalsleutels); Homey werkt met de id's van de enum
        self._option_by_id = {v["id"]: v["option"] for v in self._definition["values"]}
        self._id_by_option = {option: enum_id for enum_id, option in self._option_by_id.items()}
        self._attr_options = list(self._option_by_id.values())

    @property
    def current_option(self) -> str | None:
        value = self.capability_value
        return None if value is None else self._option_by_id.get(str(value))

    async def async_select_option(self, option: str) -> None:
        await self.async_set_capability(self._id_by_option[option])


class SettingSelect(SettingEntity, SelectEntity):
    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self._attr_options = list(driver_of(self._entry).setting(self._setting)["values"])

    @property
    def current_option(self) -> str | None:
        value = self.setting_value
        return value if value in self._attr_options else None

    async def async_select_option(self, option: str) -> None:
        await self.async_set_setting(option)
