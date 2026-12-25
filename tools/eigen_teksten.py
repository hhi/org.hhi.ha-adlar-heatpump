"""Teksten die in Home Assistant afwijken van de hoofdrepo; de generatoren in deze map passen ze toe.

- ``CAPABILITY_TITLES``: vervangt de naam van een capability;
- ``SETTING_HINTS``: vervangt de toelichting bij een instelling;
- ``SETTING_HINTS_REPLACE``: vervangt een stuk van de toelichting, bij de drivers waar dat in staat;
- ``SETTING_HINTS_EXTRA`` en ``ACTION_HINTS_EXTRA``: komen achter de toelichting uit de hoofdrepo;
- ``SETTING_VALUES``: vervangt de naam van een keuze.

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

SETTING_HINTS = {
    "price_calculation_mode": t(
        "The prices you send count as bare market prices. The integration adds to them: Market: VAT. Market+: VAT and "
        "supplier fee. All-in: VAT, supplier fee and energy tax. Do you already send all-in prices? Then set VAT, "
        "supplier fee and energy tax to 0, otherwise they are counted twice.",
        "De prijzen die u doorgeeft, gelden als kale marktprijzen. De integratie telt daar zelf bij op: Marktprijs: "
        "BTW. Marktprijs+: BTW en inkoopvergoeding. All-in: BTW, inkoopvergoeding en energiebelasting. Geeft u al "
        "all-in prijzen door? Zet dan BTW, inkoopvergoeding en energiebelasting op 0, anders tellen ze dubbel.",
        "Die übermittelten Preise gelten als reine Marktpreise. Die Integration rechnet hinzu: Markt: MwSt. Markt+: "
        "MwSt und Lieferantengebühr. All-in: MwSt, Lieferantengebühr und Energiesteuer. Übermitteln Sie bereits "
        "All-in-Preise? Setzen Sie dann MwSt, Lieferantengebühr und Energiesteuer auf 0, sonst zählen sie doppelt.",
        "Les prix que vous envoyez sont considérés comme des prix de marché bruts. L'intégration y ajoute : Marché : "
        "TVA. Marché+ : TVA et frais fournisseur. All-in : TVA, frais fournisseur et taxe énergie. Vous envoyez déjà "
        "des prix all-in ? Mettez alors la TVA, les frais fournisseur et la taxe énergie à 0, sinon ils sont comptés "
        "deux fois."),
}

SETTING_HINTS_REPLACE = {
    "supplier_fee_inc_vat": ("waarde.De huidige waarde hier is die van Frank Energie",
                             "waarde. De standaardwaarde is die van Frank Energie."),
}

_ZERO = t("Set to 0 if you send all-in prices.", "Zet op 0 als u all-in prijzen doorgeeft.",
          "Auf 0 setzen, wenn Sie All-in-Preise übermitteln.", "Mettez à 0 si vous envoyez des prix all-in.")
SETTING_HINTS_EXTRA = {"supplier_fee_inc_vat": _ZERO, "electricity_tax_inc_vat": _ZERO, "vat_percentage": _ZERO}

SETTING_VALUES = {
    "price_calculation_mode": {
        "all_in": t("All-in price (spot + fee + tax + VAT)", "All-in prijs (spot + opslag + belasting + BTW)",
                    "All-in Preis (Spot + Gebühr + Steuer + MwSt)", "Prix all-in (spot + frais + taxe + TVA)"),
    },
}

ACTION_HINTS_EXTRA = {
    "receive_external_energy_prices": t(
        "Send one price per hour; average quarter-hourly prices per hour first. Use bare market prices, or set VAT, "
        "supplier fee and energy tax to 0 in the options.",
        "Geef één prijs per uur door; middel kwartierprijzen eerst per uur. Gebruik kale marktprijzen, of zet BTW, "
        "inkoopvergoeding en energiebelasting in de opties op 0.",
        "Übermitteln Sie einen Preis pro Stunde; mitteln Sie Viertelstundenpreise zuerst pro Stunde. Verwenden Sie "
        "reine Marktpreise, oder setzen Sie MwSt, Lieferantengebühr und Energiesteuer in den Optionen auf 0.",
        "Envoyez un prix par heure ; calculez d'abord la moyenne horaire des prix au quart d'heure. Utilisez des prix "
        "de marché bruts, ou mettez la TVA, les frais fournisseur et la taxe énergie à 0 dans les options."),
}


def append(text: dict, extra: dict) -> dict:
    """``extra`` als volgende zin achter ``text``, per taal."""
    result = {}
    for lang in LANGUAGES:
        first = (text.get(lang) or text["en"]).strip()
        result[lang] = f"{first}{'' if first.endswith('.') else '.'} {extra[lang]}"
    return result


def apply_to_settings(source: list[dict]) -> list[dict]:
    """De instellingen van een driver (driver.settings.compose.json) met de eigen teksten."""
    children = {c["id"]: c for g in source for c in g.get("children", [g]) if "id" in c}
    for setting_id, hint in SETTING_HINTS.items():
        children[setting_id]["hint"] = hint
    for setting_id, (old, new) in SETTING_HINTS_REPLACE.items():
        hint = children[setting_id]["hint"]
        children[setting_id]["hint"] = {lang: text.replace(old, new) for lang, text in hint.items()}
    for setting_id, extra in SETTING_HINTS_EXTRA.items():
        children[setting_id]["hint"] = append(children[setting_id]["hint"], extra)
    for setting_id, labels in SETTING_VALUES.items():
        values = {v["id"]: v for v in children[setting_id]["values"]}
        for value_id, label in labels.items():
            values[value_id]["label"] = label
    return source


def apply_to_capabilities(capabilities: dict) -> dict:
    """De capabilities van een driver met de eigen namen."""
    for cap_id, title in CAPABILITY_TITLES.items():
        capabilities[cap_id]["title"] = title
    return capabilities


def apply_to_action(action: str, card: dict) -> dict:
    """Een actiekaart met de eigen toelichting."""
    if action in ACTION_HINTS_EXTRA:
        card["hint"] = append(card["hint"], ACTION_HINTS_EXTRA[action])
    return card
