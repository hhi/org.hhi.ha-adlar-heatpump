"""Teksten die in Home Assistant afwijken van de hoofdrepo; de generatoren in deze map passen ze toe.

- ``CAPABILITY_TITLES``: vervangt de naam van een capability;
- ``SETTING_VALUES``: vervangt de naam van een keuze;
- ``SETTING_HINTS_REPLACE``: vervangt stukken van de toelichting bij een instelling;
- ``ACTION_HINTS_REPLACE``: vervangt een stuk van de toelichting bij een actie;
- ``LOCALES_REPLACE``: vervangt een stuk van een melding.

Een id dat niet (meer) in de hoofdrepo staat, geeft bij het genereren een fout.
"""
LANGUAGES = ("en", "nl", "de", "fr")


def t(en, nl, de, fr):
    return {"en": en, "nl": nl, "de": de, "fr": fr}


CAPABILITY_TITLES = {
    "adlar_energy_price_current": t("Energy Price (this hour)", "Energieprijs (dit uur)",
                                    "Energiepreis (diese Stunde)", "Prix de l'énergie (cette heure)"),
    "adlar_energy_price_next": t("Energy Price (next hour)", "Energieprijs (volgend uur)",
                                 "Energiepreis (nächste Stunde)", "Prix de l'énergie (heure suivante)"),
}

SETTING_VALUES = {
    "price_calculation_mode": {
        "all_in": t("All-in price (spot + fee + tax + VAT)", "All-in prijs (spot + opslag + belasting + BTW)",
                    "All-in Preis (Spot + Gebühr + Steuer + MwSt)", "Prix all-in (spot + frais + taxe + TVA)"),
    },
}

# In Home Assistant is een flowkaart een actie en de app een integratie
SETTING_HINTS_REPLACE = {
    "price_input_interval": t(
        (("with the flow card", "with the action"), ("the app averages", "the integration averages")),
        (("met de flowkaart", "met de actie"), ("de app middelt", "de integratie middelt")),
        (("mit der Flow-Karte", "mit der Aktion"), ("Die App mittelt", "Die Integration mittelt")),
        (("avec la carte flow", "avec l'action"), ("l'app calcule", "l'intégration calcule"))),
    "price_input_type": t(
        (("the app first takes off", "the integration first takes off"),),
        (("de app haalt", "de integratie haalt"),),
        (("die App zieht", "die Integration zieht"),),
        (("l'app déduit", "l'intégration déduit"),)),
    "price_calculation_mode": t(
        (("The price the app shows", "The price the integration shows"),),
        (("die de app toont en waarmee de app de kosten berekent",
          "die de integratie toont en waarmee ze de kosten berekent"),),
        (("den die App anzeigt", "den die Integration anzeigt"),),
        (("que l'app affiche", "que l'intégration affiche"),)),
}

LOCALES_REPLACE = {
    ("flow_notices", key): t(
        ("in the settings", "in the options"), ("in de instellingen", "in de opties"),
        ("in den Einstellungen", "in den Optionen"), ("dans les réglages", "dans les options"))
    for key in ("price_count_per_hour", "price_count_per_quarter")
}

ACTION_HINTS_REPLACE = {
    # In Home Assistant staan de instellingen van het apparaat bij de opties van de koppeling
    "receive_external_energy_prices": t(
        ("in the device settings", "in the options"), ("in de apparaatinstellingen", "in de opties"),
        ("in den Geräteeinstellungen", "in den Optionen"),
        ("dans les réglages de l'appareil", "dans les options")),
}


def replaced(text: str, old: str, new: str, where: str) -> str:
    if old not in text:
        raise ValueError(f"{where}: '{old}' staat niet meer in de tekst")
    return text.replace(old, new)


def apply_to_settings(source: list[dict]) -> list[dict]:
    """De instellingen van een driver (driver.settings.compose.json) met de eigen teksten."""
    children = {c["id"]: c for g in source for c in g.get("children", [g]) if "id" in c}
    for setting_id, labels in SETTING_VALUES.items():
        values = {v["id"]: v for v in children[setting_id]["values"]}
        for value_id, label in labels.items():
            values[value_id]["label"] = label
    for setting_id, languages in SETTING_HINTS_REPLACE.items():
        hint = children[setting_id]["hint"]
        for lang, pairs in languages.items():
            for old, new in pairs:
                hint[lang] = replaced(hint[lang], old, new, f"{setting_id} ({lang})")
    return source


def apply_to_capabilities(capabilities: dict) -> dict:
    """De capabilities van een driver met de eigen namen."""
    for cap_id, title in CAPABILITY_TITLES.items():
        capabilities[cap_id]["title"] = title
    return capabilities


def apply_to_action(action: str, card: dict) -> dict:
    """Een actiekaart met de eigen toelichting."""
    for lang, (old, new) in ACTION_HINTS_REPLACE.get(action, {}).items():
        card["hint"][lang] = replaced(card["hint"][lang], old, new, f"{action} ({lang})")
    return card


def apply_to_locales(locales: dict) -> dict:
    """De teksten uit locales/<taal>.json, per taal, met de eigen meldingen."""
    for (section, key), languages in LOCALES_REPLACE.items():
        for lang, (old, new) in languages.items():
            texts = locales[lang][section]
            texts[key] = replaced(texts[key], old, new, f"{section}.{key} ({lang})")
    return locales
