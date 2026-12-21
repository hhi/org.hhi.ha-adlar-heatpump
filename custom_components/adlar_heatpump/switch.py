"""Schakelaars: de capabilities van het type boolean die in Homey setable zijn (onoff), en de instelling
*Adaptieve regeling aan* (configuratie-entiteit)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import AdlarConfigEntry
from .entity import CapabilityEntity, SettingEntity, setup_capability_platform


async def async_setup_entry(hass: HomeAssistant, entry: AdlarConfigEntry,
                            async_add_entities: AddEntitiesCallback) -> None:
    device = entry.runtime_data.device
    setup_capability_platform(hass, entry, device, "switch",
                              lambda cap: CapabilitySwitch(entry, device, cap), async_add_entities)
    async_add_entities(SettingSwitch(hass, entry, device, setting, "switch")
                       for setting, platform in entry.runtime_data.driver.config_entities.items()
                       if platform == "switch")


class CapabilitySwitch(CapabilityEntity, SwitchEntity):
    def __init__(self, entry: AdlarConfigEntry, device: Any, capability: str) -> None:
        super().__init__(entry, device, capability, "switch")

    @property
    def is_on(self) -> bool | None:
        value = self.capability_value
        return None if value is None else bool(value)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.async_set_capability(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.async_set_capability(False)


class SettingSwitch(SettingEntity, SwitchEntity):
    @property
    def is_on(self) -> bool:
        return bool(self.setting_value)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.async_set_setting(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.async_set_setting(False)
