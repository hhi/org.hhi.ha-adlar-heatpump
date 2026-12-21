"""Port van lib/modbus/protocol/parameter-descriptions.ts: namen en omschrijvingen voor het expertoverzicht."""
from __future__ import annotations

from .locales_data import LOCALES
from .parameter_bank_texts import pick_language

DESCRIPTION_KEYS = {
    0x0106: "fan_type",
    0x0309: "heat_pump_clock_description",
    0x0803: "sterilization_start_hour",
}

SLOPE_PARTNERS = {0x081A: "L38", 0x082D: "L57", 0x0830: "L60"}
CONSTANT_PARTNERS = {0x081B: "L37", 0x082E: "L56", 0x0831: "L59"}


def _localized_descriptions(accept_language: str | None) -> dict[str, str]:
    return LOCALES[pick_language(accept_language)]["modbusRegisterDescriptions"]


def parameter_description(address: int, accept_language: str | None = "en") -> str | None:
    key = DESCRIPTION_KEYS.get(address)
    return _localized_descriptions(accept_language)[key] if key else None


def parameter_name(address: int, accept_language: str | None = "en") -> str | None:
    return _localized_descriptions(accept_language)["heat_pump_clock"] if address == 0x0309 else None


def unknown_control_register(accept_language: str | None = "en") -> dict[str, str]:
    texts = _localized_descriptions(accept_language)
    return {"name": texts["unknown_control_register"], "desc": texts["unknown_control_register_description"]}


def suspected_curve_point(address: int, accept_language: str | None = "en") -> dict[str, str] | None:
    """Alleen een diagnostische hypothese: rol en buitentemperatuurpunten zijn niet bevestigd."""
    if not isinstance(address, int) or address < 0x081F or address > 0x0828:
        return None
    texts = _localized_descriptions(accept_language)
    point = str(address - 0x081F)
    return {
        "name": texts["suspected_custom_curve_point"].replace("{point}", point, 1),
        "desc": texts["suspected_custom_curve_point_description"].replace("{point}", point, 1),
    }


def suspected_l_parameter(address: int, accept_language: str | None = "en") -> dict[str, str] | None:
    """Annotaties op patroon; nooit een schaal, formule, curvenummer of schakelrichting."""
    point = suspected_curve_point(address, accept_language)
    if point:
        return point
    texts = _localized_descriptions(accept_language)
    slope_partner = SLOPE_PARTNERS.get(address)
    if slope_partner:
        return {"name": texts["suspected_curve_slope"],
                "desc": texts["suspected_curve_slope_description"].replace("{partner}", slope_partner, 1)}
    constant_partner = CONSTANT_PARTNERS.get(address)
    if constant_partner:
        return {"name": texts["suspected_curve_constant"],
                "desc": texts["suspected_curve_constant_description"].replace("{partner}", constant_partner, 1)}
    if address in (0x081C, 0x081D):
        return {"name": texts["suspected_hour_setting"].replace("{index}", str(address - 0x081B), 1),
                "desc": texts["suspected_hour_setting_description"]}
    if address in (0x081E, 0x082F):
        return {"name": texts["binary_parameter"], "desc": texts["binary_parameter_description"]}
    return None
