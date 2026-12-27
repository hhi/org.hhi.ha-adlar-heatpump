"""Triggers en voorwaarden die niet uit de hoofdrepo komen (tools/HOOFDREPO_VERSIE): de olieretour (Homey 3.19.0).

Zelfde id's, teksten en velden als de gegenereerde flow_cards_data.py. tools/generate_flow_cards.py leest dit bestand
voor de vertalingen; houd het daarom zonder imports uit de koppeling.
"""
from __future__ import annotations

from typing import Any


def _card(title: dict[str, str], hint: dict[str, str]) -> dict[str, Any]:
    return {"title": title, "hint": hint, "args": [], "tokens": []}


OWN_MODBUS_TRIGGERS: dict[str, dict[str, Any]] = {
    "oil_return_started": _card(
        {"en": "Oil return started", "nl": "Olieretour is gestart", "de": "Ölrückführung gestartet",
         "fr": "Le retour d’huile a commencé"},
        {"en": "Triggers when the heat pump starts returning oil to the compressor.",
         "nl": "Wordt geactiveerd wanneer de warmtepomp olie naar de compressor begint terug te voeren.",
         "de": "Wird ausgelöst, wenn die Wärmepumpe beginnt, Öl zum Kompressor zurückzuführen.",
         "fr": "Se déclenche lorsque la pompe à chaleur commence à ramener l’huile vers le compresseur."}),
    "oil_return_stopped": _card(
        {"en": "Oil return stopped", "nl": "Olieretour is gestopt", "de": "Ölrückführung beendet",
         "fr": "Le retour d’huile est terminé"},
        {"en": "Triggers when the heat pump has finished returning oil to the compressor.",
         "nl": "Wordt geactiveerd wanneer de warmtepomp klaar is met olie terugvoeren naar de compressor.",
         "de": "Wird ausgelöst, wenn die Wärmepumpe die Ölrückführung zum Kompressor beendet hat.",
         "fr": "Se déclenche lorsque la pompe à chaleur a fini de ramener l’huile vers le compresseur."}),
}


def _oil_return_active() -> dict[str, Any]:
    return {
        **_card(
            {"en": "Oil return is active", "nl": "Olieretour is bezig", "de": "Ölrückführung ist aktiv",
             "fr": "Le retour d’huile est en cours"},
            {"en": "Check if the heat pump is currently returning oil to the compressor",
             "nl": "Controleer of de warmtepomp nu olie terugvoert naar de compressor",
             "de": "Prüfen Sie, ob die Wärmepumpe gerade Öl zum Kompressor zurückführt",
             "fr": "Vérifier si la pompe à chaleur ramène actuellement l’huile vers le compresseur"}),
        "outcome": [{"en": "is", "nl": "wel", "de": "aktiv", "fr": "est"},
                    {"en": "is not", "nl": "niet", "de": "nicht aktiv", "fr": "n’est pas"}],
    }


# De voorwaarde heeft een run listener en daarom per driver een eigen id, zoals in de hoofdrepo
OWN_CONDITIONS: dict[str, dict[str, dict[str, Any]]] = {
    "modbus": {"oil_return_active_modbus": _oil_return_active()},
    "aurora3": {"oil_return_active_aurora3": _oil_return_active()},
}
