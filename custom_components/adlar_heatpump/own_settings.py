"""Instellingen die de Homey-app niet heeft; elke driver krijgt ze als laatste groep in de opties.

Zelfde velden als de gegenereerde settings_data.py. De teksten staan er los onder: tools/generate_settings.py leest dit
bestand voor de vertalingen; houd het daarom zonder imports uit de koppeling.
"""
from __future__ import annotations

from typing import Any

COMPRESSOR_STARTS_BEFORE = "compressor_starts_before"
COMPRESSOR_HOURS_BEFORE = "compressor_hours_before"

OWN_SETTINGS_GROUPS: list[dict[str, Any]] = [
    {"id": "compressor_counters", "settings": [
        {"id": COMPRESSOR_STARTS_BEFORE, "type": "number", "default": 0, "min": 0, "max": 1_000_000, "step": 1},
        {"id": COMPRESSOR_HOURS_BEFORE, "type": "number", "default": 0.0, "min": 0, "max": 1_000_000, "step": 0.1},
    ]},
]
OWN_SETTING_DEFAULTS: dict[str, Any] = {
    item["id"]: item["default"] for group in OWN_SETTINGS_GROUPS for item in group["settings"]}


def _t(en: str, nl: str, de: str, fr: str) -> dict[str, str]:
    return {"en": en, "nl": nl, "de": de, "fr": fr}


# Per groep de titel en toelichting, per instelling (naam, toelichting)
OWN_GROUP_TEXTS: dict[str, tuple[dict[str, str], dict[str, str]]] = {
    "compressor_counters": (
        _t("Compressor counters: starting values", "Compressortellers: startwaarden",
           "Kompressorzähler: Startwerte", "Compteurs du compresseur : valeurs de départ"),
        _t("The integration counts from the day it was installed. Enter here what the heat pump had done before that; "
           "the sensors Compressor starts (total) and Compressor running hours (total) add it to their own count. You "
           "can correct it at any time. Home Assistant shows the added amount as a one-time jump in the statistics of "
           "that day.",
           "De integratie telt vanaf de dag dat ze is geïnstalleerd. Vul hier in wat de warmtepomp daarvoor al had "
           "gedaan; de sensoren Compressorstarts (totaal) en Draaiuren compressor (totaal) tellen dat bij hun eigen "
           "telling op. Je kunt het altijd nog corrigeren. Home Assistant toont het verschil als een eenmalige sprong "
           "in de statistiek van die dag.",
           "Die Integration zählt ab dem Tag ihrer Installation. Tragen Sie hier ein, was die Wärmepumpe davor schon "
           "geleistet hatte; die Sensoren Kompressorstarts (gesamt) und Kompressor-Betriebsstunden (gesamt) addieren "
           "es zu ihrer eigenen Zählung. Sie können es jederzeit korrigieren. Home Assistant zeigt den Unterschied als "
           "einmaligen Sprung in der Statistik dieses Tages.",
           "L'intégration compte à partir du jour de son installation. Indiquez ici ce que la pompe à chaleur avait "
           "déjà fait auparavant ; les capteurs Démarrages du compresseur (total) et Heures de marche du compresseur "
           "(total) l'ajoutent à leur propre compte. Vous pouvez le corriger à tout moment. Home Assistant montre la "
           "différence comme un saut unique dans les statistiques de ce jour.")),
}
OWN_SETTING_TEXTS: dict[str, tuple[dict[str, str], dict[str, str]]] = {
    COMPRESSOR_STARTS_BEFORE: (
        _t("Compressor starts before this integration", "Compressorstarts vóór deze integratie",
           "Kompressorstarts vor dieser Integration", "Démarrages du compresseur avant cette intégration"),
        _t("Do you know today's total? Then enter that total minus what the integration has counted itself.",
           "Weet je het totaal van nu? Vul dan dat totaal in min wat de integratie zelf al heeft geteld.",
           "Kennen Sie die heutige Gesamtzahl? Dann tragen Sie diese abzüglich der eigenen Zählung der "
           "Integration ein.",
           "Vous connaissez le total actuel ? Indiquez ce total moins ce que l'intégration a déjà compté elle-même.")),
    COMPRESSOR_HOURS_BEFORE: (
        _t("Compressor running hours before this integration", "Draaiuren compressor vóór deze integratie",
           "Kompressor-Betriebsstunden vor dieser Integration",
           "Heures de marche du compresseur avant cette intégration"),
        _t("In hours, with at most one decimal.", "In uren, met hooguit één decimaal.",
           "In Stunden, mit höchstens einer Dezimalstelle.", "En heures, avec une décimale au maximum.")),
}
