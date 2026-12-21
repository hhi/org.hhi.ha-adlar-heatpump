"""Binaire sensoren: capabilities van het type boolean die alleen gelezen worden."""
from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import AdlarConfigEntry
from .entity import CapabilityEntity, setup_capability_platform


async def async_setup_entry(hass: HomeAssistant, entry: AdlarConfigEntry,
                            async_add_entities: AddEntitiesCallback) -> None:
    device = entry.runtime_data.device
    setup_capability_platform(hass, entry, device, "binary_sensor",
                              lambda cap: CapabilityBinarySensor(entry, device, cap), async_add_entities)


class CapabilityBinarySensor(CapabilityEntity, BinarySensorEntity):
    def __init__(self, entry: AdlarConfigEntry, device: object, capability: str) -> None:
        super().__init__(entry, device, capability, "binary_sensor")  # type: ignore[arg-type]

    @property
    def is_on(self) -> bool | None:
        value = self.capability_value
        return None if value is None else bool(value)
