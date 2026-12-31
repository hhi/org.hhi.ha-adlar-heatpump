"""De P-parameters op de installateurspagina van de opties (alleen Aurora I/II via Modbus).

Een keuze uit de P-parameters van het Homey-expertdashboard (blok 4). Naam, eenheid, bereik en standaardwaarde komen
uit de registerkaart van de hoofdrepo; hier staan alleen de indeling en de betekenis van de keuzewaarden.
tools/generate_settings.py leest dit bestand voor de vertalingen; houd het daarom zonder imports uit de koppeling.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

P_START = 0x0100
MENU_STEP = "p_parameters"
CONFIRM_STEP = "p_confirm"

# Stap in de opties → de nummers van de P-parameters
P_GROUPS: dict[str, tuple[int, ...]] = {
    "p_pump": (3, 29, 99, 100, 134, 146, 163, 260, 261),
    "p_temperature": (23, 24, 25, 26, 48, 110, 111, 116, 151),
    "p_defrost": (30, 31, 32, 35, 36),
    "p_compressor_fan": (68, 70, 88, 89, 169),
    "p_limits": (5, 21, 22, 105, 106),
}


@dataclass(frozen=True)
class PParameter:
    label: str  # P26, zoals op het bedieningspaneel en in het expertdashboard
    address: int
    name: str
    unit: str | None
    min: int
    max: int
    default: int | None

    @property
    def field(self) -> str:
        return self.label.lower()

    @property
    def title(self) -> str:
        return f"{self.label} – {self.name}"

    def with_unit(self, value: int | str) -> str:
        if self.unit == "%":
            return f"{value}%"
        return f"{value} {self.unit}" if self.unit else str(value)


def p_parameters(numbers: tuple[int, ...], *register_maps: Mapping[str, Mapping[str, Any]]) -> list[PParameter]:
    """De parameters met deze nummers, uit P_PARAMETERS en P_PARAMETERS_EXTRA van de registerkaart."""
    by_address = {definition["address"]: (key, definition) for registers in register_maps
                  for key, definition in registers.items()}
    found = []
    for number in numbers:
        key, definition = by_address[P_START + number]
        found.append(PParameter(
            label=key.split("_", 1)[0], address=definition["address"], name=definition["name"],
            unit=definition.get("unit"), min=definition["min"], max=definition["max"],
            default=definition.get("default")))
    return found


def _t(en: str, nl: str, de: str, fr: str) -> dict[str, str]:
    return {"en": en, "nl": nl, "de": de, "fr": fr}


# Zonder "P-waarden" ervoor: in het menu staan de P-nummers van de groep eronder
P_GROUP_TITLES = {
    "p_pump": _t("Circulation pump and flow", "Circulatiepomp en debiet", "Umwälzpumpe und Durchfluss",
                 "Circulateur et débit"),
    "p_temperature": _t("Water temperature", "Watertemperatuur", "Wassertemperatur", "Température de l'eau"),
    "p_defrost": _t("Defrosting", "Ontdooien", "Abtauung", "Dégivrage"),
    "p_compressor_fan": _t("Compressor and fan", "Compressor en ventilator", "Kompressor und Ventilator",
                           "Compresseur et ventilateur"),
    "p_limits": _t("Outdoor limits and external release", "Buitengrenzen en externe vrijgave",
                   "Außengrenzen und externe Freigabe", "Limites extérieures et libération externe"),
}
MENU_TITLE = _t("P-parameters (installer)", "P-waarden (installateur)", "P-Parameter (Installateur)",
                "Paramètres P (installateur)")
MENU_DESCRIPTION = _t(
    "These are the installer settings of the heat pump itself. A wrong value can make it work badly, switch off a "
    "protection or damage it. Only change what you know, and write down the old value.",
    "Dit zijn de installateursinstellingen van de warmtepomp zelf. Een verkeerde waarde kan haar slecht laten werken, "
    "een beveiliging uitschakelen of schade geven. Wijzig alleen wat je kent, en noteer de oude waarde.",
    "Dies sind die Installateureinstellungen der Wärmepumpe selbst. Ein falscher Wert kann ihren Betrieb "
    "verschlechtern, einen Schutz abschalten oder Schäden verursachen. Ändern Sie nur, was Sie kennen, und notieren "
    "Sie den alten Wert.",
    "Ce sont les réglages installateur de la pompe à chaleur elle-même. Une valeur erronée peut nuire à son "
    "fonctionnement, désactiver une protection ou l'endommager. Ne modifiez que ce que vous connaissez et notez "
    "l'ancienne valeur.")
GROUP_DESCRIPTION = _t(
    "Just read from the heat pump. Nothing is written until you confirm on the next screen.",
    "Zojuist gelezen uit de warmtepomp. Er wordt pas iets geschreven als je dat op het volgende scherm bevestigt.",
    "Soeben aus der Wärmepumpe gelesen. Geschrieben wird erst, wenn Sie auf dem nächsten Bildschirm bestätigen.",
    "Lu à l'instant dans la pompe à chaleur. Rien n'est écrit avant votre confirmation sur l'écran suivant.")
P_READ_TITLE = _t("Reading P-parameters", "P-waarden lezen", "P-Parameter lesen", "Lecture des paramètres P")
P_READ_PROGRESS = {
    "p_reading": _t("Registers read: {read} of {total}.", "Gelezen: {read} van {total} registers.",
                    "Gelesen: {read} von {total} Registern.", "Registres lus : {read} sur {total}."),
    "p_reading_with_errors": _t(
        "Registers read: {read} of {total}. No value for {unread}.",
        "Gelezen: {read} van {total} registers. Geen waarde voor {unread}.",
        "Gelesen: {read} von {total} Registern. Kein Wert für {unread}.",
        "Registres lus : {read} sur {total}. Pas de valeur pour {unread}."),
}
CONFIRM_TITLE = _t("Write to the heat pump?", "Naar de warmtepomp schrijven?", "In die Wärmepumpe schreiben?",
                   "Écrire dans la pompe à chaleur ?")
CONFIRM_DESCRIPTION = _t("These values will change:\n\n{changes}", "Deze waarden veranderen:\n\n{changes}",
                         "Diese Werte ändern sich:\n\n{changes}", "Ces valeurs vont changer :\n\n{changes}")
CONFIRM_FIELD = _t("I have checked these values", "Ik heb deze waarden gecontroleerd",
                   "Ich habe diese Werte geprüft", "J'ai vérifié ces valeurs")

RANGE = _t("Range {range}", "Bereik {range}", "Bereich {range}", "Plage {range}")
DEFAULT = _t(", default {default}", ", standaard {default}", ", Standard {default}", ", par défaut {default}")

# De betekenis van keuzewaarden, uit de omschrijvingen in de registerkaart
P_HINTS: dict[int, dict[str, str]] = {
    3: _t("0 = enabled, 1 = disabled", "0 = ingeschakeld, 1 = uitgeschakeld", "0 = aktiviert, 1 = deaktiviert",
          "0 = activé, 1 = désactivé"),
    5: _t("0 = enabled, 1 = disabled, 2 = thermostatic, 3 = heating thermostat",
          "0 = ingeschakeld, 1 = uitgeschakeld, 2 = thermostatisch, 3 = verwarmingsthermostaat",
          "0 = aktiviert, 1 = deaktiviert, 2 = thermostatisch, 3 = Heizungsthermostat",
          "0 = activé, 1 = désactivé, 2 = thermostatique, 3 = thermostat de chauffage"),
    24: _t("Correction of sensor T6 (return)", "Correctie van sensor T6 (retour)", "Korrektur von Sensor T6 (Rücklauf)",
           "Correction du capteur T6 (retour)"),
    25: _t("Correction of sensor T7 (supply)", "Correctie van sensor T7 (aanvoer)",
           "Korrektur von Sensor T7 (Vorlauf)", "Correction du capteur T7 (départ)"),
    30: _t("0 = smart, 1 = timing, 2 = fast, 3 = dew point", "0 = slim, 1 = op tijd, 2 = snel, 3 = dauwpunt",
           "0 = intelligent, 1 = zeitgesteuert, 2 = schnell, 3 = Taupunkt",
           "0 = intelligent, 1 = minuté, 2 = rapide, 3 = point de rosée"),
    48: _t("0 = disabled, 1 = enabled", "0 = uitgeschakeld, 1 = ingeschakeld", "0 = deaktiviert, 1 = aktiviert",
           "0 = désactivé, 1 = activé"),
    116: _t("0 = on T6 (return), 1 = on T7 (supply)", "0 = op T6 (retour), 1 = op T7 (aanvoer)",
            "0 = nach T6 (Rücklauf), 1 = nach T7 (Vorlauf)", "0 = sur T6 (retour), 1 = sur T7 (départ)"),
    134: _t("0 = protection off", "0 = beveiliging uit", "0 = Schutz aus", "0 = protection désactivée"),
}

# Foutmeldingen in de opties, en de reden als de pagina niet opent
P_ERRORS = {
    # Alleen als de warmtepomp een waarde weigert te lezen; de andere velden blijven bruikbaar
    "p_unread": _t("The heat pump did not give a value for: {unread}", "De warmtepomp gaf geen waarde voor: {unread}",
                   "Die Wärmepumpe lieferte keinen Wert für: {unread}",
                   "La pompe à chaleur n'a pas donné de valeur pour : {unread}"),
    "p_unsupported": _t(
        "The heat pump rejected these register addresses: {unread}.",
        "De warmtepomp accepteert de registeradressen voor deze P-waarden niet: {unread}.",
        "Die Wärmepumpe hat die Registeradressen dieser P-Werte abgelehnt: {unread}.",
        "La pompe à chaleur a rejeté les adresses de registre de ces paramètres P : {unread}."),
    "p_whole_number": _t("Enter a whole number", "Vul een heel getal in", "Geben Sie eine ganze Zahl ein",
                         "Saisissez un nombre entier"),
    "p_out_of_range": _t("This value is outside the range", "Deze waarde valt buiten het bereik",
                         "Dieser Wert liegt außerhalb des Bereichs", "Cette valeur est hors de la plage"),
    "p_not_confirmed": _t("Turn on the switch to write the values", "Zet de schakelaar aan om de waarden te schrijven",
                          "Schalten Sie den Schalter ein, um die Werte zu schreiben",
                          "Activez l'interrupteur pour écrire les valeurs"),
    "p_not_written": _t(
        "The heat pump did not confirm the values above. Other changes have been written. Confirm again to retry, or "
        "close this window.",
        "De warmtepomp heeft de waarden hierboven niet bevestigd. Andere wijzigingen zijn wel geschreven. Bevestig nog "
        "een keer om het opnieuw te proberen, of sluit dit venster.",
        "Die Wärmepumpe hat die obigen Werte nicht bestätigt. Andere Änderungen wurden geschrieben. Bestätigen Sie "
        "erneut, um es noch einmal zu versuchen, oder schließen Sie dieses Fenster.",
        "La pompe à chaleur n'a pas confirmé les valeurs ci-dessus. Les autres modifications ont été écrites. "
        "Confirmez à nouveau pour réessayer, ou fermez cette fenêtre."),
}
P_ABORTS = {
    "p_not_read": _t(
        "The P-parameters could not be read. See the Home Assistant logs for the Modbus error.",
        "De P-waarden konden niet worden gelezen. In het logboek van Home Assistant staat de Modbus-fout.",
        "Die P-Parameter konnten nicht gelesen werden. Der Modbus-Fehler steht im Home-Assistant-Protokoll.",
        "Les paramètres P n’ont pas pu être lus. L’erreur Modbus figure dans les journaux de Home Assistant."),
}


def hint(number: int, parameter: PParameter, lang: str) -> str:
    """De toelichting onder een veld: de betekenis van de waarden, het bereik en de standaardwaarde."""
    span = parameter.with_unit(f"{parameter.min}–{parameter.max}")
    if parameter.min < 0:  # "-40–-10" leest slecht
        between = {"en": "to", "nl": "tot", "de": "bis", "fr": "à"}[lang]
        span = parameter.with_unit(f"{parameter.min} {between} {parameter.max}")
    text = RANGE[lang].format(range=span)
    if parameter.default is not None:
        text += DEFAULT[lang].format(default=parameter.with_unit(parameter.default))
    meaning = f"{P_HINTS[number][lang]}. " if number in P_HINTS else ""
    return f"{meaning}{text}."
