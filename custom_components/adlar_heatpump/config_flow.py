"""Config flow: de pairing van een Homey-driver en de instellingen als opties, per Homey-groep.

Het koppelen begint, zoals "apparaat toevoegen" in Homey, met de keuze van de driver: Aurora I/II of Aurora III via
Modbus (beide enter_modbus_info) of Aurora I/II via Tuya (enter_device_info). De opties tonen de groepen van de driver
van de config entry.
"""
from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)

from .const import (
    CONF_DEVICE_ID,
    CONF_DRIVER,
    CONF_HOST,
    CONF_IP_ADDRESS,
    CONF_LOCAL_KEY,
    CONF_PORT,
    CONF_PROTOCOL_VERSION,
    CONF_UNIT_ID,
    CONNECTION_DEFAULTS,
    DOMAIN,
    DRIVER_AURORA3,
    DRIVER_MODBUS,
    DRIVER_TUYA,
    TUYA_PROTOCOL_VERSIONS,
    connection_id,
    modbus_title,
)
from .driver_registry import DRIVERS, driver_of
from .homey.device import SettingsError

# Velden die bij het koppelen niet leeg mogen zijn (de koppelpagina van Homey)
TUYA_REQUIRED = (CONF_DEVICE_ID, CONF_LOCAL_KEY, CONF_IP_ADDRESS)


def _connection_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, "")): str,
        vol.Required(CONF_PORT, default=defaults.get(CONF_PORT, 502)): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=65535)),
        vol.Required(CONF_UNIT_ID, default=defaults.get(CONF_UNIT_ID, 1)): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=247)),
    })


def _tuya_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_DEVICE_ID, default=defaults.get(CONF_DEVICE_ID, "")): str,
        vol.Required(CONF_LOCAL_KEY, default=defaults.get(CONF_LOCAL_KEY, "")): str,
        vol.Required(CONF_IP_ADDRESS, default=defaults.get(CONF_IP_ADDRESS, "")): str,
        vol.Required(CONF_PROTOCOL_VERSION, default=defaults.get(CONF_PROTOCOL_VERSION, "3.3")): SelectSelector(
            SelectSelectorConfig(options=TUYA_PROTOCOL_VERSIONS, mode=SelectSelectorMode.DROPDOWN)),
    })


class AdlarHeatpumpConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Welke driver: zoals in Homey bij het toevoegen van een apparaat."""
        return self.async_show_menu(step_id="user", menu_options=[DRIVER_MODBUS, DRIVER_AURORA3, DRIVER_TUYA])

    async def async_step_tuya(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """De koppelpagina van de Tuya-driver (enter_device_info) en list_devices van driver.ts."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {key: str(value).strip() for key, value in user_input.items()}
            if not all(data.get(key) for key in TUYA_REQUIRED):
                errors["base"] = "credentials_required"
            else:
                data[CONF_PROTOCOL_VERSION] = data.get(CONF_PROTOCOL_VERSION) or "3.3"
                # Zelfde id en naam als de Homey-driver bij het koppelen: het apparaat-ID en 'Intelligent Heat Pump'
                await self.async_set_unique_id(connection_id(DRIVER_TUYA, data))
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title="Intelligent Heat Pump", data={CONF_DRIVER: DRIVER_TUYA, **data})
        return self.async_show_form(step_id="tuya", data_schema=_tuya_schema(user_input or {}), errors=errors)

    async def async_step_modbus(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._async_step_modbus_driver(DRIVER_MODBUS, user_input)

    async def async_step_aurora3(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Het koppelscherm van Aurora III is dat van Modbus (pair/enter_modbus_info.html)."""
        return await self._async_step_modbus_driver(DRIVER_AURORA3, user_input)

    async def _async_step_modbus_driver(self, driver: str, user_input: dict[str, Any] | None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            if not host:
                errors[CONF_HOST] = "host_required"
            else:
                data = {CONF_DRIVER: driver, **CONNECTION_DEFAULTS, **user_input, CONF_HOST: host}
                # Zelfde id en naam als de Homey-driver bij het koppelen (list_devices); beide Modbus-drivers geven
                # hetzelfde id, dus één warmtepomp op een adres
                await self.async_set_unique_id(connection_id(driver, data))
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=modbus_title(driver, host), data=data)
        return self.async_show_form(step_id=driver, data_schema=_connection_schema(user_input or {}),
                                    errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return AdlarHeatpumpOptionsFlow()


class AdlarHeatpumpOptionsFlow(OptionsFlow):
    """De Homey-instellingen, per groep een stap (besluit C in docs/plan.md).

    Bewaren schrijft de opties; de koppeling geeft ze, zoals Homey bij het bewaren, via onSettings aan de services
    (zie __init__.py). De controles van onSettings draaien hier al, zodat een geweigerde waarde in het scherm blijft.
    """

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        groups = driver_of(self.config_entry).settings_groups
        return self.async_show_menu(step_id="init", menu_options=[group["id"] for group in groups])

    def __getattr__(self, name: str) -> Any:
        group_id = name.removeprefix("async_step_")
        group = GROUPS_BY_ID.get(group_id) if name.startswith("async_step_") else None
        if group is None:
            raise AttributeError(name)

        async def step(user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
            return await self._async_step_group(group, user_input)

        return step

    async def _async_step_group(self, group: dict, user_input: dict[str, Any] | None) -> ConfigFlowResult:
        entry = self.config_entry
        driver = driver_of(entry)
        current = {**driver.setting_defaults, **entry.data, **entry.options}
        errors: dict[str, str] = {}
        if user_input is not None:
            values = {item["id"]: _coerce(item, user_input.get(item["id"])) for item in group["settings"]}
            if CONF_HOST in values:
                values[CONF_HOST] = str(values[CONF_HOST] or "").strip()
                if not values[CONF_HOST]:
                    errors[CONF_HOST] = "host_required"
            if driver.key == DRIVER_TUYA and CONF_DEVICE_ID in values:
                for key in TUYA_REQUIRED:
                    values[key] = str(values[key] or "").strip()
                if not all(values[key] for key in TUYA_REQUIRED):
                    errors["base"] = "credentials_required"
            if not errors and self._used_by_another_heat_pump(current, {**current, **values}):
                errors["base"] = "already_configured"
            if not errors:
                errors = _validate(entry, {**current, **values},
                                   [key for key, value in values.items() if current.get(key) != value])
            if not errors:
                return self.async_create_entry(data={**entry.options, **values})
            current = {**current, **values}
        fields = {vol.Required(item["id"], default=current.get(item["id"])): _selector(item)
                  for item in group["settings"]}
        return self.async_show_form(step_id=group["id"], data_schema=vol.Schema(fields), errors=errors)

    def _used_by_another_heat_pump(self, current: dict[str, Any], new: dict[str, Any]) -> bool:
        """Een gewijzigde verbinding die al van een andere koppeling is, zoals bij het koppelen."""
        driver = driver_of(self.config_entry).key
        new_id = connection_id(driver, new)
        if new_id == connection_id(driver, current):
            return False
        other = self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, new_id)
        return other is not None and other.entry_id != self.config_entry.entry_id


MIN_SELECTOR_STEP = 0.001

GROUPS_BY_ID = {group["id"]: group for driver in DRIVERS.values() for group in driver.settings_groups}


def _is_integer(item: dict) -> bool:
    step = item.get("step", 1)
    return isinstance(item["default"], int) and not isinstance(item["default"], bool) and float(step).is_integer()


def _selector(item: dict) -> Any:
    kind = item["type"]
    if kind == "checkbox":
        return BooleanSelector()
    if kind == "dropdown":
        # Zonder vertaalsleutel (keuzes als "3.3") toont Home Assistant de waarde zelf
        extra = {"translation_key": item["translationKey"]} if item.get("translationKey") else {}
        return SelectSelector(SelectSelectorConfig(options=item["values"], mode=SelectSelectorMode.DROPDOWN, **extra))
    if kind == "number":
        # Home Assistant weigert een stap kleiner dan 0,001 (de groep opent dan niet); Homey kent kleinere stappen
        # (vergeetfactor 0,0005, energiebelasting 0,0001). "any" laat elke waarde tussen min en max toe.
        step = item.get("step", 1)
        return NumberSelector(NumberSelectorConfig(min=item["min"], max=item["max"],
                                                   step=step if step >= MIN_SELECTOR_STEP else "any",
                                                   mode=NumberSelectorMode.BOX))
    return TextSelector()


def _coerce(item: dict, value: Any) -> Any:
    """Getallen zoals Homey ze bewaart: hele getallen als int."""
    if item["type"] == "number" and value is not None and _is_integer(item):
        return int(value)
    return value


def _validate(entry: ConfigEntry, new_settings: dict[str, Any], changed_keys: list[str]) -> dict[str, str]:
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        return {}
    try:
        runtime.device.validate_settings(new_settings, changed_keys)
    except SettingsError as err:
        return {"base": err.key}
    return {}
