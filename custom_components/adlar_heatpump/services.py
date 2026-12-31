"""Acties van de koppeling.

- De lees- en schrijfroutes van het Homey-expertdashboard (zie register_actions.py). De controles en foutmeldingen zijn
  die van het dashboard. Een fout met status 400 of 403 (ongeldige invoer, alleen-lezen register) wordt een
  ServiceValidationError, andere fouten een HomeAssistantError.
- De routes van het Tuya-dashboard (``tuya_*``, lib/tuya/services/dashboard_device.py): capabilities, datapunten,
  wijzigingen, gebeurtenissen, stooklijn en een opdracht met zijn afloop. Een fout met een status onder 500 wordt een
  ServiceValidationError.
- De invoeracties van de Homey-flowkaarten (besluit D, zie external_data_actions.py). Een fout van de handler (zoals
  een windsnelheid buiten 0–200 km/h) wordt een ServiceValidationError.
- De overige actiekaarten (besluit D, flow_cards_data.py per driver): die de warmtepomp instellen en die iets
  berekenen of maken en de tokens van de kaart als antwoord geven. Ze roepen de run listener van de kaart aan; een
  fout daaruit (zoals een setpoint buiten het bereik) wordt een ServiceValidationError.

``get_p_parameters`` is geen route van de hoofdrepo: de P-waarden van Aurora I/II voor de dashboardkaart.

Een actie met dezelfde naam in meer drivers is één actie. Het schema neemt het ruimste bereik; daarna controleert
de kaart van de driver van het gekozen apparaat (zoals ``set_target_temperature``: Tuya 5–75 °C, Modbus 15–60 °C).
De registeracties bestaan voor beide Modbus-drivers; bij Aurora III zonder parameterbanken en DIY-stooklijn, en
met ``is_input`` voor de input registers (FC04).
"""
from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN, DRIVER_AURORA3, DRIVER_MODBUS, DRIVER_TUYA
from .driver_registry import DRIVERS
from .flows import args_schema
from .lib.aurora3.services.register_actions import Aurora3RegisterActions
from .lib.modbus.services.register_actions import RegisterActionError, RegisterActions
from .lib.tuya.services.dashboard_device import DashboardError
from .p_reading import p_parameter_overview, refresh_p_parameters

ATTR_CONFIG_ENTRY_ID = "config_entry_id"
# Vaste tekst in de beschrijving van een actie die geen vertaling is: Home Assistant leest accolades in een vertaling
# als placeholder, dus het JSON-voorbeeld staat hier (tools/generate_actions.py zet {prices_object} in de tekst).
DESCRIPTION_PLACEHOLDERS = {
    "receive_external_energy_prices": {"prices_object": '{"0":0.11,"1":0.10,...}'},
}
# De routes van het dashboard van Aurora III (lib/aurora3/services/register_actions.py)
AURORA3_REGISTER_ACTIONS = {"get_registers", "read_register", "write_register", "get_register_changelog",
                            "get_register_cache", "get_modbus_stats"}


def _address(value: Any) -> int:
    """Een adres als getal of als tekst, ook hexadecimaal (0x0811)."""
    if isinstance(value, str):
        try:
            return int(value.strip(), 0)
        except ValueError as err:
            raise vol.Invalid("address: een getal, bijv. 2065 of 0x0811") from err
    return vol.Coerce(int)(value)


def _merged_actions() -> dict[str, dict]:
    """De actiekaarten van alle drivers onder hun naam, met het ruimste bereik (tools/generate_flow_cards.py)."""
    merged: dict[str, dict] = {}
    for driver in DRIVERS.values():
        for name, card in driver.actions.items():
            if name not in merged:
                merged[name] = {**card, "args": [dict(arg) for arg in card["args"]]}
                continue
            for arg, other in zip(merged[name]["args"], card["args"], strict=True):
                if "min" in arg and "min" in other:
                    arg["min"] = min(arg["min"], other["min"])
                if "max" in arg and "max" in other:
                    arg["max"] = max(arg["max"], other["max"])
    return merged


FLOW_ACTIONS = _merged_actions()
ENTRY = {vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string}
SCHEMAS: dict[str, vol.Schema] = {
    "get_registers": vol.Schema(ENTRY),
    "read_register": vol.Schema({
        **ENTRY, vol.Required("address"): _address, vol.Optional("is_coil", default=False): cv.boolean,
        vol.Optional("multiply"): vol.Coerce(float), vol.Optional("include_parameter_range", default=True): cv.boolean,
        vol.Optional("is_input", default=False): cv.boolean,
    }),
    "write_register": vol.Schema({
        **ENTRY, vol.Required("address"): _address, vol.Required("raw_value"): vol.Coerce(float),
        vol.Optional("is_coil", default=False): cv.boolean,
    }),
    "get_parameter_ranges": vol.Schema(ENTRY),
    "read_parameter_ranges": vol.Schema({
        **ENTRY, vol.Required("addresses"): vol.All(cv.ensure_list, [_address]),
        vol.Optional("refresh", default=False): cv.boolean,
    }),
    "read_parameter_bank_block": vol.Schema({
        **ENTRY, vol.Required("start"): _address, vol.Required("count"): vol.Coerce(int),
    }),
    "get_register_changelog": vol.Schema({**ENTRY, vol.Optional("mode", default="poll"): vol.In(["poll", "cache"])}),
    "get_register_cache": vol.Schema(ENTRY),
    "get_modbus_stats": vol.Schema(ENTRY),
    "get_p_parameters": vol.Schema({**ENTRY, vol.Optional("refresh", default=False): cv.boolean}),
    "set_diy_heating_curve": vol.Schema({
        **ENTRY, vol.Required("slope"): vol.Coerce(float), vol.Required("intercept"): vol.Coerce(float),
    }),
}
# Invoeracties: naam → (argument, schema van het argument). Getallen zonder bereik, zoals de Homey-kaart met een token;
# de handler doet de controles van de hoofdrepo.
INPUT_ACTIONS: dict[str, tuple[str, Any]] = {
    "receive_external_power_data": ("power_value", vol.Coerce(float)),
    "receive_external_flow_data": ("flow_value", vol.Coerce(float)),
    "receive_external_ambient_data": ("temperature_value", vol.Coerce(float)),
    "receive_external_indoor_temperature": ("temperature_value", vol.Any(int, float, str)),
    "receive_external_energy_prices": ("prices_json", cv.string),
    "receive_external_wind_data": ("wind_speed", vol.Coerce(float)),
    "receive_external_solar_power": ("power_value", vol.Coerce(float)),
    "receive_external_solar_radiation": ("radiation_value", vol.Coerce(float)),
    "set_desired_indoor_temperature": ("temperature", vol.Coerce(float)),
}
for _name, (_arg, _schema) in INPUT_ACTIONS.items():
    SCHEMAS[_name] = vol.Schema({**ENTRY, vol.Required(_arg): _schema})

for _name, _card in FLOW_ACTIONS.items():
    SCHEMAS[_name] = vol.Schema({**ENTRY, **args_schema(_card)})

# Routes van het Tuya-dashboard: actie → resource van /api/devices/<id>/<resource>
TUYA_READERS = {
    "tuya_get_capabilities": "capabilities", "tuya_get_datapoints": "datapoints", "tuya_get_changes": "change_overview",
    "tuya_get_events": "get_events", "tuya_get_heating_curve": "heating_curve",
}
for _name in TUYA_READERS:
    SCHEMAS[_name] = vol.Schema(ENTRY)
SCHEMAS["tuya_send_command"] = vol.Schema({
    **ENTRY, vol.Required("capability"): cv.string, vol.Required("value"): vol.Any(bool, int, float, str),
})
SCHEMAS["tuya_get_command"] = vol.Schema({**ENTRY, vol.Required("command_id"): cv.string})
TUYA_ACTIONS = {*TUYA_READERS, "tuya_send_command", "tuya_get_command"}

READ_ONLY = {*TUYA_READERS, "tuya_get_command",
             "get_registers", "read_register", "get_parameter_ranges", "read_parameter_ranges",
             "read_parameter_bank_block", "get_register_changelog", "get_register_cache", "get_modbus_stats",
             "get_p_parameters"}


def _entry(hass: HomeAssistant, call: ServiceCall) -> Any:
    entries = [e for e in hass.config_entries.async_entries(DOMAIN) if e.state is ConfigEntryState.LOADED]
    entry_id = call.data.get(ATTR_CONFIG_ENTRY_ID)
    if entry_id:
        entries = [e for e in entries if e.entry_id == entry_id]
        if not entries:
            raise ServiceValidationError(f"Geen geladen warmtepomp met config_entry_id {entry_id}")
    elif len(entries) != 1:
        raise ServiceValidationError(
            "Geen geladen warmtepomp" if not entries else "Meerdere warmtepompen: geef config_entry_id op")
    return entries[0]


def _device(hass: HomeAssistant, call: ServiceCall) -> Any:
    return _entry(hass, call).runtime_data.device


def _actions(hass: HomeAssistant, call: ServiceCall) -> RegisterActions | Aurora3RegisterActions:
    runtime = _entry(hass, call).runtime_data
    if runtime.driver.key == DRIVER_AURORA3:
        if call.service not in AURORA3_REGISTER_ACTIONS:
            raise ServiceValidationError(f"De actie {call.service} bestaat niet bij Aurora III")
        return runtime.device.register_actions()
    if runtime.driver.key != DRIVER_MODBUS:
        raise ServiceValidationError(f"De actie {call.service} bestaat alleen voor de Modbus-drivers")
    if call.data.get("is_input"):
        raise ServiceValidationError("Input registers (FC04) bestaan alleen bij Aurora III")
    return runtime.device.register_actions()


async def _run_input_action(hass: HomeAssistant, call: ServiceCall) -> None:
    runtime = _entry(hass, call).runtime_data
    device = runtime.device
    coordinator = device.coordinator
    if coordinator is None:
        raise HomeAssistantError("De warmtepomp start nog; probeer het zo opnieuw")
    arg, _ = INPUT_ACTIONS[call.service]
    if runtime.driver.key != DRIVER_TUYA:
        # Modbus en Aurora III: dezelfde handlers (de coördinator van Aurora III gebruikt die van Modbus)
        handler = getattr(coordinator.external_data_actions, call.service)
    else:
        # Tuya: de run listener van de kaart (flow_card_manager_service.py en flow_helpers.py)
        card = device.homey.flow.get_action_card(f"{call.service}{runtime.driver.input_card_suffix}")

        async def handler(value: Any) -> None:
            await card.run({arg: value, "device": device})
    try:
        await handler(call.data[arg])
    except (ValueError, TypeError, PermissionError) as err:
        raise ServiceValidationError(str(err)) from err
    except Exception as err:  # noqa: BLE001 - zoals een fout uit de run listener van een Homey-kaart
        raise HomeAssistantError(str(err)) from err


async def _run_flow_action(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    runtime = _entry(hass, call).runtime_data
    device = runtime.device
    definition = runtime.driver.actions.get(call.service)
    if definition is None:
        raise ServiceValidationError(f"De actie {call.service} bestaat niet voor de driver {runtime.driver.model}")
    if device.coordinator is None:
        raise HomeAssistantError("De warmtepomp start nog; probeer het zo opnieuw")
    try:
        # De velden met de kaart van deze driver (het schema van de actie nam het ruimste bereik)
        checked = vol.Schema(args_schema(definition), extra=vol.ALLOW_EXTRA)(dict(call.data))
    except vol.Invalid as err:
        raise ServiceValidationError(str(err)) from err
    args = {arg["name"]: checked[arg["name"]] for arg in definition["args"]}
    try:
        result = await device.homey.flow.get_action_card(definition["card"]).run({**args, "device": device})
    except (ValueError, TypeError, KeyError, PermissionError) as err:
        raise ServiceValidationError(str(err)) from err
    except Exception as err:  # noqa: BLE001 - zoals een fout uit de run listener van een Homey-kaart
        raise HomeAssistantError(str(err)) from err
    return result if definition["response"] else None


def _run_tuya_dashboard(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    runtime = _entry(hass, call).runtime_data
    dashboard = getattr(runtime.device, "dashboard_state", None) if runtime.driver.key == DRIVER_TUYA else None
    if dashboard is None:
        raise ServiceValidationError(f"De actie {call.service} bestaat alleen voor de Tuya-driver")
    try:
        if call.service in TUYA_READERS:
            rows = getattr(dashboard, TUYA_READERS[call.service])()
            return {"items": rows} if isinstance(rows, list) else rows
        if call.service == "tuya_get_command":
            command = dashboard.get_command(call.data["command_id"])
            if command is None:
                raise DashboardError(404, "not_found")
            return dict(command)
        return dict(dashboard.command(call.data["capability"], call.data["value"]))
    except DashboardError as err:
        if err.status < 500:
            raise ServiceValidationError(f"{call.service}: {err} ({err.status})") from err
        raise HomeAssistantError(f"{call.service}: {err} ({err.status})") from err


async def _run(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    if call.service in TUYA_ACTIONS:
        return _run_tuya_dashboard(hass, call)
    if call.service in INPUT_ACTIONS:
        await _run_input_action(hass, call)
        return None
    if call.service in FLOW_ACTIONS:
        return await _run_flow_action(hass, call)
    actions = _actions(hass, call)
    data = call.data
    language = hass.config.language
    try:
        match call.service:
            case "get_registers":
                return {"blocks": actions.get_registers(language)}
            case "read_register" if isinstance(actions, Aurora3RegisterActions):
                return await actions.read_register(data["address"], data["is_coil"], data["is_input"])
            case "read_register":
                return await actions.read_register(data["address"], data["is_coil"], data.get("multiply"),
                                                   data["include_parameter_range"])
            case "write_register" if isinstance(actions, Aurora3RegisterActions):
                return await actions.write_register(data["address"], data["raw_value"], data["is_coil"])
            case "write_register":
                return await actions.write_register(data["address"], data["raw_value"], data["is_coil"], language)
            case "get_parameter_ranges":
                return actions.get_parameter_ranges(language)
            case "read_parameter_ranges":
                return await actions.read_parameter_ranges(data["addresses"], data["refresh"], language)
            case "read_parameter_bank_block":
                return await actions.read_parameter_bank_block(data["start"], data["count"], language)
            case "get_register_changelog":
                return {"registers": actions.get_register_changelog(data["mode"])}
            case "get_register_cache":
                return {"registers": actions.get_register_cache()}
            case "get_modbus_stats":
                return actions.get_modbus_stats()
            case "get_p_parameters":
                unread = await refresh_p_parameters(actions, _entry(hass, call).title) if data["refresh"] else []
                return {"groups": p_parameter_overview(actions, language), "unread": unread}
            case "set_diy_heating_curve":
                return await actions.set_diy_curve(data["slope"], data["intercept"])
    except RegisterActionError as err:
        if err.status in (400, 403):
            raise ServiceValidationError(str(err)) from err
        raise HomeAssistantError(str(err)) from err
    raise HomeAssistantError(f"Onbekende actie {call.service}")


def async_setup_services(hass: HomeAssistant) -> None:
    async def handler(call: ServiceCall) -> ServiceResponse:
        response = await _run(hass, call)
        return response if call.return_response else None

    for name, schema in SCHEMAS.items():
        if name in READ_ONLY:
            supports = SupportsResponse.ONLY
        elif name in FLOW_ACTIONS and not FLOW_ACTIONS[name]["response"]:
            supports = SupportsResponse.NONE
        else:
            supports = SupportsResponse.OPTIONAL
        extra = {"description_placeholders": DESCRIPTION_PLACEHOLDERS[name]} if name in DESCRIPTION_PLACEHOLDERS else {}
        hass.services.async_register(DOMAIN, name, handler, schema=schema, supports_response=supports, **extra)
