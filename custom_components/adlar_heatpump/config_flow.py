"""Config flow: de pairing van een Homey-driver en de instellingen als opties, per Homey-groep.

Het koppelen begint, zoals "apparaat toevoegen" in Homey, met de keuze van de driver: Aurora I/II of Aurora III via
Modbus (beide enter_modbus_info) of Aurora I/II via Tuya (enter_device_info). De opties tonen de groepen van de driver
van de config entry. Aurora I/II via Modbus heeft daar ook de P-parameters (p_parameters.py): die staan in de warmtepomp
zelf, niet in de opties.
"""
from __future__ import annotations

import asyncio
import logging
from time import perf_counter
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigEntryState, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.data_entry_flow import UnknownFlow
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
from .lib.modbus.protocol.adlar_modbus_registers import P_PARAMETERS, P_PARAMETERS_EXTRA
from .lib.modbus.protocol.modbus_tcp_service import ModbusErrorCode, classify_error
from .lib.modbus.services.register_actions import RegisterActionError, RegisterActions
from .p_parameters import CONFIRM_STEP, MENU_STEP, P_GROUPS, PParameter, p_parameters

_LOGGER = logging.getLogger(__name__)

# Velden die bij het koppelen niet leeg mogen zijn (de koppelpagina van Homey)
TUYA_REQUIRED = (CONF_DEVICE_ID, CONF_LOCAL_KEY, CONF_IP_ADDRESS)
CONF_CONFIRM = "confirm"
# Wachttijd tussen schrijven en teruglezen, zoals het expertdashboard van de Homey-app
P_READ_BACK_DELAY_S = 1.5
# Een drukke warmtepomp slaat soms een verzoek over of geeft het antwoord van een ander verzoek: nog één keer proberen
P_RETRY_ERRORS: tuple[ModbusErrorCode, ...] = ("timeout", "mismatch")
# Zoveel registers na elkaar zonder antwoord: de rest van de groep niet meer proberen
P_MAX_SILENT_REGISTERS = 2
P_PARAMETERS_BY_STEP = {step: p_parameters(numbers, P_PARAMETERS, P_PARAMETERS_EXTRA)
                        for step, numbers in P_GROUPS.items()}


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

    De P-parameters gaan een eigen weg: een stap leest ze uit de warmtepomp, en na een bevestiging gaan alleen de
    gewijzigde waarden erheen. De opties blijven daarbij zoals ze zijn. Home Assistant laat alleen beheerders de opties
    openen.
    """

    _p_values: dict[PParameter, int]  # zoals gelezen bij het openen van de stap
    _p_unread: dict[PParameter, ModbusErrorCode]
    _p_read_step: str | None = None
    _p_read_task: asyncio.Task[bool] | None = None
    _p_changes: dict[PParameter, int]  # nog te schrijven

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        driver = driver_of(self.config_entry)
        options = [group["id"] for group in driver.settings_groups]
        if driver.key == DRIVER_MODBUS:
            options.append(MENU_STEP)
        return self.async_show_menu(step_id="init", menu_options=options)

    def __getattr__(self, name: str) -> Any:
        group_id = name.removeprefix("async_step_")
        group = GROUPS_BY_ID.get(group_id) if name.startswith("async_step_") else None
        if group is None and name.startswith("async_step_") and group_id in P_PARAMETERS_BY_STEP:
            async def p_step(user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
                return await self._async_step_p_group(group_id, user_input)

            return p_step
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

    # ── P-parameters ───────────────────────────────────────────────────────────

    async def async_step_p_parameters(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id=MENU_STEP, menu_options=list(P_PARAMETERS_BY_STEP))

    async def _async_step_p_group(self, step_id: str, user_input: dict[str, Any] | None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is None:
            if self._p_read_task is None or self._p_read_step != step_id:
                self._p_read_step = step_id
                self._p_values, self._p_unread = {}, {}
                self._p_read_task = self.hass.async_create_task(
                    self._read_p_parameters(P_PARAMETERS_BY_STEP[step_id]),
                    "adlar_heatpump: read P-parameters", eager_start=False)
                return await self.async_step_p_read()
            if not self._p_read_task.result():
                return self.async_abort(reason="p_not_read")
            shown: dict[str, Any] = {parameter.field: value for parameter, value in self._p_values.items()}
        else:
            shown = user_input
            changes: dict[PParameter, int] = {}
            for parameter, current in self._p_values.items():
                value = user_input[parameter.field]
                if value == current:
                    continue  # ook een waarde buiten het bereik mag blijven staan
                if not float(value).is_integer():
                    errors[parameter.field] = "p_whole_number"
                elif not parameter.min <= value <= parameter.max:
                    errors[parameter.field] = "p_out_of_range"
                else:
                    changes[parameter] = int(value)
            if not errors:
                if not changes:
                    return self._close_unchanged()
                self._p_changes = changes
                return await self.async_step_p_confirm()
        fields = {vol.Required(parameter.field, default=shown[parameter.field]): _p_selector(parameter, current)
                  for parameter, current in self._p_values.items()}
        placeholders = None
        if self._p_unread:
            errors["base"] = "p_unsupported" if set(self._p_unread.values()) == {"unsupported"} else "p_unread"
            placeholders = {"unread": ", ".join(parameter.label for parameter in self._p_unread)}
        return self.async_show_form(step_id=step_id, data_schema=vol.Schema(fields), errors=errors,
                                    description_placeholders=placeholders)

    async def async_step_p_read(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        task, step_id = self._p_read_task, self._p_read_step
        assert task is not None and step_id is not None
        if task.done():
            return self.async_show_progress_done(next_step_id=step_id)
        placeholders = {"read": str(len(self._p_values)), "total": str(len(P_PARAMETERS_BY_STEP[step_id]))}
        action = "p_reading"
        if self._p_unread:
            placeholders["unread"] = str(len(self._p_unread))
            action = "p_reading_with_errors"
        return self.async_show_progress(step_id="p_read", progress_action=action, progress_task=task,
                                        description_placeholders=placeholders)

    async def async_step_p_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if not user_input[CONF_CONFIRM]:
                errors[CONF_CONFIRM] = "p_not_confirmed"
            else:
                await self._write_p_parameters()
                if not self._p_changes:
                    return self._close_unchanged()
                errors["base"] = "p_not_written"
        changes = "\n".join(
            f"- **{parameter.title}**: {parameter.with_unit(self._p_values[parameter])} → {parameter.with_unit(value)}"
            for parameter, value in self._p_changes.items())
        return self.async_show_form(
            step_id=CONFIRM_STEP,
            data_schema=vol.Schema({vol.Required(CONF_CONFIRM, default=False): BooleanSelector()}),
            errors=errors, description_placeholders={"changes": changes})

    def _close_unchanged(self) -> ConfigFlowResult:
        """Klaar, met dezelfde opties: Home Assistant ziet geen wijziging en de instellingen worden niet toegepast."""
        return self.async_create_entry(data=dict(self.config_entry.options))

    def _register_actions(self) -> RegisterActions:
        runtime = getattr(self.config_entry, "runtime_data", None)
        if runtime is None or self.config_entry.state is not ConfigEntryState.LOADED:
            raise ConnectionError("integration not loaded")
        return runtime.device.register_actions()

    async def _read_p_parameters(self, parameters: list[PParameter]) -> bool:
        """Leest de waarden één voor één. Meldt na elk register de stand van de leesteller aan de opties-flow.

        Een register zonder antwoord wordt overgeslagen. Het lezen stopt als de verbinding weg is, en na
        ``P_MAX_SILENT_REGISTERS`` registers zonder antwoord na elkaar; de rest geldt dan ook als niet gelezen."""
        title = self.config_entry.title
        try:
            actions = self._register_actions()
        except ConnectionError as err:
            _LOGGER.warning("%s: P-parameters not read: %s", title, err)
            return False

        silent = 0
        for index, parameter in enumerate(parameters, start=1):
            started = perf_counter()
            try:
                self._p_values[parameter] = await _read_p_parameter_with_retry(actions, parameter, title)
            except RegisterActionError as err:
                _LOGGER.warning("%s: %s (holding register %d) not read after %.2f s: %s",
                                title, parameter.label, parameter.address, perf_counter() - started, err)
                error = _p_read_error(err)
                if error == "disconnect":
                    return False
                self._p_unread[parameter] = error
                silent = silent + 1 if error == "timeout" else 0
                if silent == P_MAX_SILENT_REGISTERS:
                    _LOGGER.warning("%s: reading P-parameters stopped: no response to %d registers in a row",
                                    title, silent)
                    self._p_unread.update(dict.fromkeys(parameters[index:], error))
                    break
            else:
                silent = 0
                _LOGGER.debug("%s: %s read in %.2f s", title, parameter.label, perf_counter() - started)

            if index < len(parameters):
                # De flowmanager meldt gewijzigde placeholders aan het scherm. Bij de laatste lezing doet
                # de automatische overgang van de voortgangsstap naar het formulier dit.
                try:
                    await self.hass.config_entries.options.async_configure(self.flow_id)
                except UnknownFlow:
                    return False  # het venster is gesloten
        return bool(self._p_values)

    async def _write_p_parameters(self) -> None:
        """Schrijft de wijzigingen en leest ze terug; wat niet bevestigd is, blijft in ``_p_changes`` staan."""
        title = self.config_entry.title
        try:
            actions = self._register_actions()
            for parameter, value in self._p_changes.items():
                await actions.write_register(parameter.address, value)
        except (ConnectionError, RegisterActionError) as err:
            _LOGGER.warning("%s: writing P-parameters stopped: %s", title, err)
        await asyncio.sleep(P_READ_BACK_DELAY_S)
        for parameter, value in list(self._p_changes.items()):
            try:
                read = await _read_p_parameter_with_retry(self._register_actions(), parameter, title)
            except (ConnectionError, RegisterActionError) as err:
                _LOGGER.warning("%s: %s not read back: %s", title, parameter.label, err)
                if isinstance(err, ConnectionError) or isinstance(err.__cause__, OSError):
                    return
                continue
            if read == value:
                _LOGGER.info("%s: %s changed from %s to %s", title, parameter.label, self._p_values[parameter], value)
                del self._p_changes[parameter]
            else:
                _LOGGER.warning("%s: %s is %s after writing %s", title, parameter.label, read, value)
            self._p_values[parameter] = read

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


async def _read_p_parameter(actions: RegisterActions, parameter: PParameter) -> int:
    return (await actions.read_register(parameter.address, include_parameter_range=False))["rawValue"]


def _p_read_error(err: RegisterActionError) -> ModbusErrorCode:
    cause = err.__cause__ or err
    if isinstance(cause, OSError) and not isinstance(cause, TimeoutError):
        return "disconnect"  # ook "Niet verbonden" en "Connection refused or timeout"
    return classify_error(cause)


async def _read_p_parameter_with_retry(actions: RegisterActions, parameter: PParameter, title: str) -> int:
    try:
        return await _read_p_parameter(actions, parameter)
    except RegisterActionError as err:
        if _p_read_error(err) not in P_RETRY_ERRORS:
            raise
        _LOGGER.info("%s: %s (holding register %d) read again after: %s",
                     title, parameter.label, parameter.address, err)
    return await _read_p_parameter(actions, parameter)


def _p_selector(parameter: PParameter, current: int) -> NumberSelector:
    """Het bereik van de parameter, zo nodig verruimd tot de huidige waarde: anders weigert Home Assistant het hele
    scherm om een waarde die niemand aanraakte. Een gewijzigde waarde controleert de stap zelf."""
    config = NumberSelectorConfig(min=min(parameter.min, current), max=max(parameter.max, current), step=1,
                                  mode=NumberSelectorMode.BOX)
    if parameter.unit:
        config["unit_of_measurement"] = parameter.unit
    return NumberSelector(config)


def _validate(entry: ConfigEntry, new_settings: dict[str, Any], changed_keys: list[str]) -> dict[str, str]:
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        return {}
    try:
        runtime.device.validate_settings(new_settings, changed_keys)
    except SettingsError as err:
        return {"base": err.key}
    return {}
