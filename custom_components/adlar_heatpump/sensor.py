"""Sensoren: capabilities van het type number, enum en string die alleen gelezen worden."""
from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import AdlarConfigEntry
from .entity import CapabilityEntity, setup_capability_platform

# HA-state is maximaal 255 tekens
MAX_STATE_LENGTH = 255

EMITTER_DELAY = "adlar_building_emitter_delay"

# Homey-eenheid → (device class, state class)
UNIT_CLASSES: dict[str, tuple[SensorDeviceClass | None, SensorStateClass]] = {
    "°C": (SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT),
    "W": (SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT),
    "kW": (SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT),
    "kWh": (SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING),
    "V": (SensorDeviceClass.VOLTAGE, SensorStateClass.MEASUREMENT),
    "A": (SensorDeviceClass.CURRENT, SensorStateClass.MEASUREMENT),
    "Hz": (SensorDeviceClass.FREQUENCY, SensorStateClass.MEASUREMENT),
    "L/min": (SensorDeviceClass.VOLUME_FLOW_RATE, SensorStateClass.MEASUREMENT),
    "W/m²": (SensorDeviceClass.IRRADIANCE, SensorStateClass.MEASUREMENT),
    "km/h": (SensorDeviceClass.WIND_SPEED, SensorStateClass.MEASUREMENT),
}


async def async_setup_entry(hass: HomeAssistant, entry: AdlarConfigEntry,
                            async_add_entities: AddEntitiesCallback) -> None:
    device = entry.runtime_data.device
    setup_capability_platform(hass, entry, device, "sensor",
                              lambda cap: CapabilitySensor(entry, device, cap), async_add_entities)


class CapabilitySensor(CapabilityEntity, SensorEntity):
    def __init__(self, entry: AdlarConfigEntry, device: Any, capability: str) -> None:
        super().__init__(entry, device, capability, "sensor")
        definition = self._definition
        kind = definition["type"]
        self._option_by_id: dict[str, str] = {}
        if kind == "enum":
            self._attr_device_class = SensorDeviceClass.ENUM
            self._option_by_id = {v["id"]: v["option"] for v in definition["values"]}
            self._attr_options = list(self._option_by_id.values())
        elif kind == "number":
            unit = definition["units"]
            self._attr_native_unit_of_measurement = unit
            device_class, state_class = UNIT_CLASSES.get(unit or "", (None, SensorStateClass.MEASUREMENT))
            # Eigen capabilities (homey/own_capabilities.py) geven de klassen zelf op
            self._attr_device_class = definition.get("deviceClass", device_class)
            self._attr_state_class = definition.get("stateClass", state_class)
            if definition["decimals"] is not None:
                self._attr_suggested_display_precision = definition["decimals"]

    @property
    def native_value(self) -> Any:
        value = self.capability_value
        if value is None:
            return None
        kind = self._definition["type"]
        if kind == "enum":
            return self._option_by_id.get(str(value))
        if kind == "string":
            text = str(value)
            return text if len(text) <= MAX_STATE_LENGTH else text[:MAX_STATE_LENGTH - 1] + "…"
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        value = self.capability_value
        if self._definition["type"] == "string" and isinstance(value, str) and len(value) > MAX_STATE_LENGTH:
            return {"value": value}
        if self._capability == EMITTER_DELAY and self._device.has_capability(EMITTER_DELAY):
            # In Homey staat achter de naam of de vertraging geleerd is; hier is dat een attribuut
            if source := self._device.get_capability_options(EMITTER_DELAY).get("source"):
                return {"source": source}
        return None
