"""Instelbare getallen: de capabilities van het type number die in Homey setable zijn (doeltemperaturen)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import AdlarConfigEntry
from .entity import CapabilityEntity, setup_capability_platform


async def async_setup_entry(hass: HomeAssistant, entry: AdlarConfigEntry,
                            async_add_entities: AddEntitiesCallback) -> None:
    device = entry.runtime_data.device
    setup_capability_platform(hass, entry, device, "number",
                              lambda cap: CapabilityNumber(entry, device, cap), async_add_entities)


class CapabilityNumber(CapabilityEntity, NumberEntity):
    _attr_mode = NumberMode.AUTO

    def __init__(self, entry: AdlarConfigEntry, device: Any, capability: str) -> None:
        super().__init__(entry, device, capability, "number")
        definition = self._definition
        # min, max en step uit de capability-opties van de driver, zoals Homey ze in de app toont
        self._attr_native_min_value = definition["min"]
        self._attr_native_max_value = definition["max"]
        self._attr_native_step = definition["step"]
        self._attr_native_unit_of_measurement = definition["units"]
        if definition["units"] == "°C":
            self._attr_device_class = NumberDeviceClass.TEMPERATURE

    @property
    def native_value(self) -> float | None:
        return self.capability_value

    async def async_set_native_value(self, value: float) -> None:
        await self.async_set_capability(value)
