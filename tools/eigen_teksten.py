"""Teksten die in Home Assistant afwijken van de hoofdrepo; de generatoren in deze map passen ze toe.

- ``CAPABILITY_TITLES``: vervangt de naam van een capability;
- ``DRIVER_CAPABILITY_TITLES``: hetzelfde, maar alleen bij die driver;
- ``STATE_ATTRIBUTES``: naam en waarden van een attribuut dat sensor.py bij een capability zet;
- ``SETTING_VALUES``: vervangt de naam van een keuze;
- ``SETTING_HINTS``: vervangt de hele toelichting bij een instelling;
- ``SETTING_HINTS_REPLACE``: vervangt stukken van de toelichting bij een instelling;
- ``ACTION_HINTS_REPLACE``: vervangt een stuk van de toelichting bij een actie;
- ``TRIGGER_TEXTS_SWAP``: verwisselt twee woorden in de naam en de toelichting van een trigger;
- ``LOCALES_REPLACE``: vervangt een stuk van een melding;
- ``EXTRA_LOCALES``: meldingen die de hoofdrepo nog niet heeft.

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
    # De hoofdschakelaar; Homey noemt hem "Aangezet" en bij Tuya "Schakelaar"
    "onoff": t("Heat pump on/off", "Warmtepomp aan/uit", "Wärmepumpe ein/aus", "Pompe à chaleur marche/arrêt"),
}

# De warmtepomp meldt register 0x0074 (sensoraansluiting T10) ook als er geen sensor in een buffervat zit
DRIVER_CAPABILITY_TITLES = {
    "intelligent-heatpump-modbus": {
        "measure_temperature.buffer_tank": t("Buffer sensor (T10)", "Buffersensor (T10)", "Puffersensor (T10)",
                                             "Sonde tampon (T10)"),
    },
}

# Homey zet achter de naam of de vertraging geleerd is; Home Assistant toont het als attribuut
STATE_ATTRIBUTES = {
    "adlar_building_emitter_delay": {
        "source": {
            "name": t("Source", "Herkomst", "Herkunft", "Origine"),
            "state": {
                "start_value": t("Start value", "Startwaarde", "Startwert", "Valeur initiale"),
                "learned": t("Learned", "Geleerd", "Gelernt", "Valeur apprise"),
            },
        },
    },
}

SETTING_VALUES = {
    "price_calculation_mode": {
        "all_in": t("All-in price (spot + fee + tax + VAT)", "All-in prijs (spot + opslag + belasting + BTW)",
                    "All-in Preis (Spot + Gebühr + Steuer + MwSt)", "Prix all-in (spot + frais + taxe + TVA)"),
    },
}

# Vervangt de hele toelichting: de startwaarde gaat uit van een vat tussen de warmtepomp en de kamer. Beschrijft de weg
# van het water, omdat woorden als aanvoer en retour verwarren
SETTING_HINTS = {
    "building_model_buffer_volume": t(
        "Enter the volume in litres only if the warm water from the heat pump goes through the buffer tank first,"
        " and only then to the radiators or underfloor heating. With zone control this is often the case. Leave "
        "it at 0 if the water goes to the radiators or underfloor heating first, if you have no buffer tank, or "
        "if you do not know. With a tank in between, it takes longer for the heat to reach the room. The "
        "integration starts with 1 extra minute per litre. If 'Enable building model learning' is on, it then "
        "learns the actual time itself.",
        "Vul de inhoud in liters alleen in als het warme water vanaf de warmtepomp eerst door het buffervat gaat "
        "en daarna pas naar de radiatoren of vloerverwarming. Bij een zoneregeling is dat vaak zo. Laat 0 staan "
        "als het water eerst naar de radiatoren of vloerverwarming gaat, als je geen buffervat hebt of als je het"
        " niet weet. Met een vat ertussen duurt het langer voordat de warmte in de kamer is. De integratie rekent"
        " eerst met 1 minuut extra per liter. Staat 'Gebouwmodel leren inschakelen' aan, dan leert ze de "
        "werkelijke tijd daarna zelf.",
        "Tragen Sie den Inhalt in Litern nur ein, wenn das warme Wasser von der Wärmepumpe zuerst durch den "
        "Pufferspeicher fließt und erst danach zu den Heizkörpern oder zur Fußbodenheizung. Bei einer "
        "Zonenregelung ist das oft so. Lassen Sie 0 stehen, wenn das Wasser zuerst zu den Heizkörpern oder zur "
        "Fußbodenheizung fließt, wenn Sie keinen Pufferspeicher haben oder wenn Sie es nicht wissen. Mit einem "
        "Speicher dazwischen dauert es länger, bis die Wärme im Raum ist. Die Integration rechnet zunächst mit 1 "
        "Minute zusätzlich pro Liter. Ist „Gebäudemodell-Lernen aktivieren“ eingeschaltet, lernt sie die "
        "tatsächliche Zeit danach selbst.",
        "Saisissez le volume en litres uniquement si l'eau chaude de la pompe à chaleur passe d'abord par le "
        "ballon tampon, et seulement ensuite par les radiateurs ou le plancher chauffant. C'est souvent le cas "
        "avec une régulation par zones. Laissez 0 si l'eau va d'abord vers les radiateurs ou le plancher "
        "chauffant, si vous n'avez pas de ballon tampon ou si vous ne le savez pas. Avec un ballon entre les "
        "deux, la chaleur met plus de temps à arriver dans la pièce. L'intégration compte d'abord 1 minute de "
        "plus par litre. Si « Activer l'apprentissage du modèle de bâtiment » est activé, elle apprend ensuite "
        "elle-même le temps réel."),
}

# In Home Assistant is een flowkaart een actie en de app een integratie
SETTING_HINTS_REPLACE = {
    # Het leren staat standaard uit
    "building_model_emitter_type": t(
        (("The building model then learns the actual delay itself (after about 3 days).",
          "If 'Enable building model learning' is on, the building "
          "model then learns the actual delay itself (after about 3 days)."),),
        (("Het gebouwmodel leert de werkelijke vertraging daarna zelf (na ongeveer 3 dagen).",
          "Staat 'Gebouwmodel leren inschakelen' aan, dan leert het "
          "gebouwmodel de werkelijke vertraging daarna zelf (na ongeveer 3 dagen)."),),
        (("Das Gebäudemodell lernt die tatsächliche Verzögerung danach selbst (nach etwa 3 Tagen).",
          "Ist „Gebäudemodell-Lernen aktivieren“ eingeschaltet, lernt "
          "das Gebäudemodell die tatsächliche Verzögerung danach selbst (nach etwa 3 Tagen)."),),
        (("Le modèle du bâtiment apprend ensuite lui-même le retard réel (après environ 3 jours).",
          "Si « Activer l'apprentissage du modèle de bâtiment » est "
          "activé, le modèle du bâtiment apprend ensuite lui-même le retard réel (après environ 3 jours)."),)),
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


# De hoofdrepo verwisselt vóór 3.18.0 Vorlauf (aanvoer, outlet) en Rücklauf (retour, inlet)
TRIGGER_TEXTS_SWAP = {
    f"{side}_temperature_{suffix}": {"de": ("Vorlauf", "Rücklauf")}
    for side in ("inlet", "outlet")
    for suffix in ("changed", "changed_modbus", "changed_aurora3", "value_changed", "value_changed_aurora3")
}

# Het weeradvies stond in de hoofdrepo vóór 3.18.0 altijd in het Nederlands
EXTRA_LOCALES = {
    "forecast_advice": {
        "wait": t("Wait __hours__h, __percent__% more efficient at __temperature__°C",
                  "Wacht __hours__u, __percent__% zuiniger bij __temperature__°C",
                  "__hours__ Std. warten, __percent__ % effizienter bei __temperature__ °C",
                  "Attendre __hours__ h, __percent__ % plus efficace à __temperature__ °C"),
        "heat_now": t("Heat now, __percent__% less efficient in __hours__h",
                      "Verwarm nú, over __hours__u __percent__% minder rendement",
                      "Jetzt heizen, in __hours__ Std. __percent__ % weniger effizient",
                      "Chauffer maintenant, __percent__ % moins efficace dans __hours__ h"),
        "no_benefit": t("No benefit from the forecast", "Geen forecast-voordeel", "Kein Vorteil laut Prognose",
                        "Aucun avantage selon les prévisions"),
    },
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
    for setting_id, hint in SETTING_HINTS.items():
        children[setting_id]["hint"] = hint
    for setting_id, languages in SETTING_HINTS_REPLACE.items():
        hint = children[setting_id]["hint"]
        for lang, pairs in languages.items():
            for old, new in pairs:
                hint[lang] = replaced(hint[lang], old, new, f"{setting_id} ({lang})")
    return source


def apply_to_capabilities(capabilities: dict, driver: str) -> dict:
    """De capabilities van een driver (mapnaam in de hoofdrepo) met de eigen namen."""
    for cap_id, title in {**CAPABILITY_TITLES, **DRIVER_CAPABILITY_TITLES.get(driver, {})}.items():
        capabilities[cap_id]["title"] = title
    return capabilities


def apply_to_action(action: str, card: dict) -> dict:
    """Een actiekaart met de eigen toelichting."""
    for lang, (old, new) in ACTION_HINTS_REPLACE.get(action, {}).items():
        card["hint"][lang] = replaced(card["hint"][lang], old, new, f"{action} ({lang})")
    return card


def swapped(text: str, one: str, other: str, where: str) -> str:
    """De twee woorden verwisseld, ook in een samenstelling (Vorlauftemperatur)."""
    if one not in text and other not in text:
        raise ValueError(f"{where}: '{one}' en '{other}' staan niet meer in de tekst")
    return text.replace(one, "\0").replace(other, one).replace("\0", other)


def apply_to_trigger(card_id: str, card: dict) -> dict:
    """Een triggerkaart met de juiste woorden in naam en toelichting."""
    for lang, (one, other) in TRIGGER_TEXTS_SWAP.get(card_id, {}).items():
        for field in ("title", "hint"):
            card[field][lang] = swapped(card[field][lang], one, other, f"{card_id}.{field} ({lang})")
    return card


def apply_to_locales(locales: dict) -> dict:
    """De teksten uit locales/<taal>.json, per taal, met de eigen meldingen."""
    for (section, key), languages in LOCALES_REPLACE.items():
        for lang, (old, new) in languages.items():
            texts = locales[lang][section]
            texts[key] = replaced(texts[key], old, new, f"{section}.{key} ({lang})")
    for section, messages in EXTRA_LOCALES.items():
        for lang, texts in locales.items():
            if section in texts:
                raise ValueError(f"{section} staat nu ook in de hoofdrepo ({lang}): haal het hier weg")
            texts[section] = {key: text[lang] for key, text in messages.items()}
    return locales
