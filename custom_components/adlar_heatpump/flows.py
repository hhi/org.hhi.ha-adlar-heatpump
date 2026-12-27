"""Gedeeld door apparaattriggers, apparaatvoorwaarden en acties: het flowregister per config entry en de velden van
de Homey-kaarten (flow_cards_data.py) als schema.

Een veld van het type ``range`` (een schuif in Homey, zonder token) houdt het bereik van de kaart aan; een ``number``
niet, zoals een Homey-kaart met een token (de run listener doet de controles van de hoofdrepo). Velden met een geheel
begin en een gehele stap worden een geheel getal, zoals Homey ze doorgeeft.
"""
from __future__ import annotations

import re
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import selector

from .const import DOMAIN
from .entity import device_identifier
from .homey.device import FlowRegistry

OUTCOME = "outcome"  # "is / is niet" van een voorwaarde
OUTCOME_IS = "is"
OUTCOME_IS_NOT = "is_not"


def flow_registry(hass: HomeAssistant, entry_id: str) -> FlowRegistry:
    """Het register van een config entry; bestaat ook als de entry (nog) niet geladen is."""
    registries: dict[str, FlowRegistry] = hass.data.setdefault(DOMAIN, {}).setdefault("flow_registries", {})
    if entry_id not in registries:
        registries[entry_id] = FlowRegistry()
    return registries[entry_id]


def entry_id_for_device(hass: HomeAssistant, device_id: str) -> str | None:
    """De koppeling van een warmtepomp, gezocht via de identificatie van het apparaat.

    `DeviceEntry.config_entries` verdwijnt in Home Assistant 2027.10 en `config_entry_id` bestaat nog niet in de oudste
    ondersteunde versie. Dat laatste noemt bij een oud apparaat-id dat ook van een helper was bovendien soms de helper.
    """
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        return None
    return next((entry.entry_id for entry in hass.config_entries.async_entries(DOMAIN)
                 if device_identifier(entry) in device.identifiers), None)


def loaded_device(hass: HomeAssistant, entry_id: str | None) -> Any:
    entry = hass.config_entries.async_get_entry(entry_id) if entry_id else None
    if entry is None or entry.state is not ConfigEntryState.LOADED:
        return None
    return entry.runtime_data.device


def _number(arg: dict) -> Any:
    def convert(value: Any) -> Any:
        number = vol.Coerce(float)(value)
        if arg["type"] == "range":
            number = vol.Range(min=arg.get("min"), max=arg.get("max"))(number)
        return int(number) if arg.get("integer") and number.is_integer() else number
    return convert


def option_key(value_id: str) -> str:
    """De sleutel van een keuze in services.yaml en de vertalingen: Home Assistant staat alleen kleine letters,
    cijfers, ``-`` en ``_`` toe (``H1`` wordt ``h1``). Dezelfde regel als in tools/generate_flow_cards.py."""
    return re.sub(r"[^a-z0-9]+", "_", value_id.lower()).strip("_") or "empty"


def _dropdown(arg: dict) -> Any:
    """Het id van de kaart (zoals in Homey) of de sleutel uit services.yaml; geeft altijd het id van de kaart."""
    ids = {value["id"]: value["id"] for value in arg["values"]}
    ids.update({option_key(value["id"]): value["id"] for value in arg["values"]})

    def convert(value: Any) -> str:
        if isinstance(value, str) and value in ids:
            return ids[value]
        raise vol.Invalid(f"kies uit {', '.join(v['id'] for v in arg['values'])}")
    return convert


def validator(arg: dict) -> Any:
    if arg["type"] in ("range", "number"):
        return _number(arg)
    if arg["type"] == "dropdown":
        return _dropdown(arg)
    return cv.string


def args_schema(card: dict) -> dict:
    return {vol.Required(arg["name"]): validator(arg) for arg in card["args"]}


def args_from(card: dict, data: dict) -> dict[str, Any]:
    return {arg["name"]: data[arg["name"]] for arg in card["args"] if arg["name"] in data}


def _label(texts: dict, language: str) -> str:
    return texts.get(language) or texts.get("en") or ""


def ui_field(arg: dict, language: str) -> Any:
    """Het veld in de automatiseringseditor; keuzes met de tekst van de kaart in de taal van Home Assistant."""
    if arg["type"] == "dropdown":
        return vol.In({value["id"]: _label(value["title"], language) for value in arg["values"]})
    if arg["type"] in ("range", "number"):
        config: dict[str, Any] = {"mode": selector.NumberSelectorMode.SLIDER if arg["type"] == "range"
                                  else selector.NumberSelectorMode.BOX}
        for key in ("min", "max", "step"):
            if key in arg:
                config[key] = arg[key]
        return selector.NumberSelector(selector.NumberSelectorConfig(**config))
    return selector.TextSelector()


def extra_fields(card: dict, language: str, outcome: list[dict] | None = None) -> vol.Schema:
    fields: dict[Any, Any] = {}
    if outcome:
        fields[vol.Required(OUTCOME, default=OUTCOME_IS)] = vol.In(
            {OUTCOME_IS: _label(outcome[0], language), OUTCOME_IS_NOT: _label(outcome[1], language)})
    for arg in card["args"]:
        fields[vol.Required(arg["name"])] = ui_field(arg, language)
    return vol.Schema(fields)
