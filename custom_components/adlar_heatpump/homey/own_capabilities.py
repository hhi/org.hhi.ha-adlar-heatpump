"""Capabilities die niet uit de hoofdrepo komen (tools/HOOFDREPO_VERSIE).

- `OWN_CAPABILITIES`: elke driver krijgt ze (compressor_tracker.py en water_heat.py in lib/shared/services);
- `OWN_MODBUS_CAPABILITIES`: alleen Aurora I/II via Modbus en Aurora III (oil_return_tracker.py), want Tuya geeft de
  olieretour niet door;
- `OWN_AURORA2_CAPABILITIES`: alleen Aurora I/II via Modbus. P116 (register 0x0174) bepaalt op welke watertemperatuur de
  warmtepomp regelt. De id's zijn de registerwaarden.

Zelfde velden als de gegenereerde capabilities_data.py, plus `deviceClass` en `stateClass` van Home Assistant.
tools/generate_capabilities.py leest dit bestand voor de vertalingen; houd het daarom zonder imports uit de koppeling.
"""
from __future__ import annotations

from typing import Any


def _number(cap_id: str, units: str | None, decimals: int, device_class: str | None, state_class: str,
            en: str, nl: str, de: str, fr: str) -> dict[str, Any]:
    return {
        "id": cap_id, "type": "number", "title": {"en": en, "nl": nl, "de": de, "fr": fr},
        "units": units, "decimals": decimals, "min": None, "max": None, "step": None, "setable": False,
        "internalPower": False, "dynamic": True, "translationKey": cap_id,
        "deviceClass": device_class, "stateClass": state_class,
    }


OWN_CAPABILITIES: dict[str, dict[str, Any]] = {entry["id"]: entry for entry in (
    # Een startwaarde (own_settings.py) kan ook omlaag. Bij `total_increasing` ziet Home Assistant dat als een nieuwe
    # teller en telt het hele totaal er nog eens bij; daarom `total`
    _number("adlar_compressor_starts_total", "x", 0, None, "total",
            "Compressor starts (total)", "Compressorstarts (totaal)", "Kompressorstarts (gesamt)",
            "Démarrages du compresseur (total)"),
    _number("adlar_compressor_starts_24h", "x", 0, None, "measurement",
            "Compressor starts (24h)", "Compressorstarts (24u)", "Kompressorstarts (24h)",
            "Démarrages du compresseur (24h)"),
    _number("adlar_compressor_hours_total", "h", 1, "duration", "total",
            "Compressor running hours (total)", "Draaiuren compressor (totaal)", "Kompressor-Betriebsstunden (gesamt)",
            "Heures de marche du compresseur (total)"),
    _number("adlar_compressor_average_run_24h", "min", 0, "duration", "measurement",
            "Average run time (24h)", "Gemiddelde looptijd (24u)", "Mittlere Laufzeit (24h)",
            "Durée moyenne de marche (24h)"),
    # Ontdooien haalt warmte uit het water, dus de teller kan ook iets zakken: `total`, niet `total_increasing`
    _number("adlar_heat_total", "kWh", 1, "energy", "total",
            "Heat delivered (total)", "Geleverde warmte (totaal)", "Gelieferte Wärme (gesamt)",
            "Chaleur fournie (total)"),
    # Een verschil: met `temperature` zou Home Assistant van K naar °C omrekenen en er 273 aftrekken
    _number("adlar_water_delta_t", "K", 1, "temperature_delta", "measurement",
            "Supply/return difference (ΔT)", "Verschil aanvoer/retour (ΔT)", "Differenz Vorlauf/Rücklauf (ΔT)",
            "Écart départ/retour (ΔT)"),
    _number("adlar_thermal_power", "kW", 2, "power", "measurement",
            "Heat output", "Warmteafgifte", "Wärmeabgabe", "Puissance thermique"),
)}

OWN_MODBUS_CAPABILITIES: dict[str, dict[str, Any]] = {
    "adlar_state_oil_return": {
        "id": "adlar_state_oil_return", "type": "boolean",
        "title": {"en": "Oil return", "nl": "Olieretour", "de": "Ölrückführung", "fr": "Retour d’huile"},
        "units": None, "decimals": None, "min": None, "max": None, "step": None, "setable": False,
        "internalPower": False, "dynamic": True, "translationKey": "adlar_state_oil_return",
    },
}

OWN_AURORA2_CAPABILITIES: dict[str, dict[str, Any]] = {
    "adlar_water_control": {
        "id": "adlar_water_control", "type": "enum",
        "title": {"en": "Water control", "nl": "Waterregeling", "de": "Wasserregelung", "fr": "Régulation de l’eau"},
        "units": None, "decimals": None, "min": None, "max": None, "step": None, "setable": True,
        "internalPower": False, "dynamic": True,
        "values": [
            {"id": "0", "option": "inlet", "title": {
                "en": "Inlet (T6, return)", "nl": "Inlaat (T6, retour)", "de": "Einlass (T6, Rücklauf)",
                "fr": "Entrée (T6, retour)"}},
            {"id": "1", "option": "outlet", "title": {
                "en": "Outlet (T7, supply)", "nl": "Uitlaat (T7, aanvoer)", "de": "Auslass (T7, Vorlauf)",
                "fr": "Sortie (T7, départ)"}},
        ],
        "translationKey": "adlar_water_control",
    },
}
