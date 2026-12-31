"""De P-parameters van Aurora I/II lezen: voor de opties (config_flow.py) en voor het overzicht op het dashboard
(de actie ``get_p_parameters``). De waarde is het ruwe registerwoord met teken, zoals op het bedieningspaneel."""
from __future__ import annotations

import logging
from typing import Any

from .lib.modbus.protocol.adlar_modbus_registers import P_PARAMETERS, P_PARAMETERS_EXTRA
from .lib.modbus.protocol.modbus_tcp_service import ModbusErrorCode, classify_error
from .lib.modbus.services.register_actions import RegisterActionError, RegisterActions
from .p_parameters import P_GROUP_TITLES, P_GROUPS, P_HINTS, PParameter, p_parameters

_LOGGER = logging.getLogger(__name__)

# Een drukke warmtepomp slaat soms een verzoek over of geeft het antwoord van een ander verzoek: nog één keer proberen
P_RETRY_ERRORS: tuple[ModbusErrorCode, ...] = ("timeout", "mismatch")
# Zoveel registers na elkaar zonder antwoord: de rest niet meer proberen
P_MAX_SILENT_REGISTERS = 2
P_PARAMETERS_BY_STEP = {step: p_parameters(numbers, P_PARAMETERS, P_PARAMETERS_EXTRA)
                        for step, numbers in P_GROUPS.items()}


async def read_p_parameter(actions: RegisterActions, parameter: PParameter) -> int:
    return (await actions.read_register(parameter.address, include_parameter_range=False))["rawValue"]


def p_read_error(err: RegisterActionError) -> ModbusErrorCode:
    cause = err.__cause__ or err
    if isinstance(cause, OSError) and not isinstance(cause, TimeoutError):
        return "disconnect"  # ook "Niet verbonden" en "Connection refused or timeout"
    return classify_error(cause)


async def read_p_parameter_with_retry(actions: RegisterActions, parameter: PParameter, title: str) -> int:
    try:
        return await read_p_parameter(actions, parameter)
    except RegisterActionError as err:
        if p_read_error(err) not in P_RETRY_ERRORS:
            raise
        _LOGGER.info("%s: %s (holding register %d) read again after: %s",
                     title, parameter.label, parameter.address, err)
    return await read_p_parameter(actions, parameter)


async def refresh_p_parameters(actions: RegisterActions, title: str) -> list[str]:
    """Leest alle P-parameters opnieuw; de waarden komen in de registercache. Geeft de labels die niet gelezen zijn.

    Stopt als de verbinding weg is (fout) en na ``P_MAX_SILENT_REGISTERS`` registers zonder antwoord na elkaar."""
    parameters = [parameter for group in P_PARAMETERS_BY_STEP.values() for parameter in group]
    unread: list[str] = []
    silent = 0
    for index, parameter in enumerate(parameters, start=1):
        try:
            await read_p_parameter_with_retry(actions, parameter, title)
        except RegisterActionError as err:
            error = p_read_error(err)
            if error == "disconnect":
                raise
            _LOGGER.warning("%s: %s (holding register %d) not read: %s", title, parameter.label, parameter.address, err)
            unread.append(parameter.label)
            silent = silent + 1 if error == "timeout" else 0
            if silent == P_MAX_SILENT_REGISTERS:
                unread += [later.label for later in parameters[index:]]
                break
        else:
            silent = 0
    return unread


def p_parameter_overview(actions: RegisterActions, language: str) -> list[dict[str, Any]]:
    """Alle groepen met de laatst gelezen waarden. Leest niets uit de warmtepomp; onbekend is None."""
    lang = language.split("-")[0].lower()
    try:
        cache = actions.get_register_cache()
    except ConnectionError:  # de koppeling start nog
        cache = []
    known = {entry["address"]: entry["wireRawValue"] for entry in cache if not entry["isCoil"]}

    def text(texts: dict[str, str]) -> str:
        return texts.get(lang, texts["en"])

    def signed(word: int | None) -> int | None:
        return word - 0x10000 if word is not None and word > 0x7FFF else word

    return [{
        "id": step,
        "title": text(P_GROUP_TITLES[step]),
        "parameters": [{
            "label": parameter.label,
            "name": parameter.name,
            "value": signed(known.get(parameter.address)),
            "unit": parameter.unit,
            "min": parameter.min,
            "max": parameter.max,
            "default": parameter.default,
            "meaning": text(P_HINTS[number]) if number in P_HINTS else None,
        } for number, parameter in zip(P_GROUPS[step], parameters, strict=True)],
    } for step, parameters in P_PARAMETERS_BY_STEP.items()]
