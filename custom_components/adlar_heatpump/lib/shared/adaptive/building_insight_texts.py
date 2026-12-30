"""Port van lib/shared/adaptive/building-insight-texts.ts: teksten van de gebouwinzichten in de vier talen van de app.

Elk inzicht heeft twee teksten: het inzicht zelf (wat er gevonden is, ook te zien bij het apparaat) en de aanbeveling
(wat de gebruiker ermee kan). Een flow kan ze naast elkaar tonen, dus ze mogen nooit gelijk zijn.
"""
from __future__ import annotations

from typing import Any

_TEXTS: dict[str, dict[str, Any]] = {
    "nl": {
        "learning": "⏳ Aan het leren ({percent}%)",
        "insulation": {
            "poor": "🔴 Hoog verlies • Dak/muren/ramen",
            "good": "✅ Goed geïsoleerd",
            "average": "✅ Binnen verwachting",
        },
        "pre_heat": {
            "very_fast_response": "Zeer snel (~2 uur voor 2°C)",
            "fast_response": "Snel (~4 uur voor 2°C)",
            "medium_response": "Normaal (~8 uur voor 2°C)",
            "slow_response": "Langzaam (~16 uur voor 2°C)",
            "very_slow_response": "Zeer langzaam (~24 uur voor 2°C)",
            "extremely_slow_response": "Extreem langzaam (~32 uur voor 2°C)",
        },
        "pre_heat_other": "~{hours} uur voor 2°C",
        "pre_heat_now": "Ongeveer {hours} uur voor 2°C, bij {outdoor}°C buiten en vol vermogen",
        "pre_heat_now_long": "2 dagen of langer voor 2°C, bij {outdoor}°C buiten en vol vermogen",
        "buffer": {
            "small": "Kleine buffer",
            "medium": "Gem. buffer",
            "large": "Grote buffer",
        },
        "loss": {
            "high": "Veel verlies",
            "medium": "Gem. verlies",
            "low": "Weinig verlies",
        },
        "add_dynamic_pricing": " • Voeg dynamische prijzen toe",
        "profile_verifying": "🔄 Profiel '{profile}' actief — wordt geverifieerd ({percent}%)",
        "profile_appropriate": "✅ Profiel '{profile}' is passend (τ wijkt {deviation}% af)",
        "profile_change": "🔄 Wijzig naar '{profile}' profiel",
        "profile_matches": "✅ Profiel '{profile}' past goed",
        "advice": {
            "nothing_to_do": "Je hoeft niets te doen.",
            "check_insulation": "Laat de isolatie van dak, muren en ramen controleren.",
            "start_pre_heating": "Begin ongeveer {hours} uur van tevoren met verwarmen voor 2 °C warmer.",
            "start_pre_heating_early": ("Begin ruim op tijd met verwarmen: 2 °C warmer duurt bij dit weer 2 dagen of "
                                        "langer."),
            "storage_useless": "Warmte vooraf opslaan heeft weinig zin.",
            "storage_limited": "Warmte vooraf opslaan levert weinig op.",
            "storage_use_cheap_hours": "Verwarm extra in goedkope uren.",
            "storage_after_prices": "Verwarm dan extra in goedkope uren.",
            "choose_profile": "Kies dit gebouwprofiel in de instellingen.",
            "start_pre_heating_one": "Begin ongeveer 1 uur van tevoren met verwarmen voor 2 °C warmer.",
            "start_pre_heating_full_power": ("Begin ongeveer {hours} uur van tevoren met verwarmen op vol vermogen voor "
                                             "2 °C warmer."),
            "start_pre_heating_full_power_one": ("Begin ongeveer 1 uur van tevoren met verwarmen op vol vermogen voor 2 °C "
                                                 "warmer."),
        },
    },
    "en": {
        "learning": "⏳ Learning ({percent}%)",
        "insulation": {
            "poor": "🔴 High loss • Roof/walls/windows",
            "good": "✅ Well insulated",
            "average": "✅ Within expectations",
        },
        "pre_heat": {
            "very_fast_response": "Very fast (~2 hours for 2°C)",
            "fast_response": "Fast (~4 hours for 2°C)",
            "medium_response": "Normal (~8 hours for 2°C)",
            "slow_response": "Slow (~16 hours for 2°C)",
            "very_slow_response": "Very slow (~24 hours for 2°C)",
            "extremely_slow_response": "Extremely slow (~32 hours for 2°C)",
        },
        "pre_heat_other": "~{hours} hours for 2°C",
        "pre_heat_now": "About {hours} hours for 2°C, at {outdoor}°C outside and full power",
        "pre_heat_now_one": "About 1 hour for 2°C, at {outdoor}°C outside and full power",
        "pre_heat_now_long": "2 days or more for 2°C, at {outdoor}°C outside and full power",
        "buffer": {
            "small": "Small buffer",
            "medium": "Med. buffer",
            "large": "Large buffer",
        },
        "loss": {
            "high": "High loss",
            "medium": "Med. loss",
            "low": "Low loss",
        },
        "add_dynamic_pricing": " • Add dynamic pricing",
        "profile_verifying": "🔄 Profile '{profile}' active — verifying ({percent}%)",
        "profile_appropriate": "✅ Profile '{profile}' is appropriate (τ deviates {deviation}%)",
        "profile_change": "🔄 Change to '{profile}' profile",
        "profile_matches": "✅ Profile '{profile}' matches well",
        "advice": {
            "nothing_to_do": "You do not need to do anything.",
            "check_insulation": "Have the insulation of the roof, walls and windows checked.",
            "start_pre_heating": "Start heating about {hours} hours ahead to get 2 °C warmer.",
            "start_pre_heating_early": ("Start heating well ahead: getting 2 °C warmer takes 2 days or more in this "
                                        "weather."),
            "storage_useless": "Storing heat in advance is of little use.",
            "storage_limited": "Storing heat in advance gains little.",
            "storage_use_cheap_hours": "Heat extra during cheap hours.",
            "storage_after_prices": "Then heat extra during cheap hours.",
            "choose_profile": "Choose this building profile in the settings.",
            "start_pre_heating_one": "Start heating about 1 hour ahead to get 2 °C warmer.",
            "start_pre_heating_full_power": "Start heating at full power about {hours} hours ahead to get 2 °C warmer.",
            "start_pre_heating_full_power_one": "Start heating at full power about 1 hour ahead to get 2 °C warmer.",
        },
    },
    "de": {
        "learning": "⏳ Lernt noch ({percent}%)",
        "insulation": {
            "poor": "🔴 Hoher Verlust • Dach/Wände/Fenster",
            "good": "✅ Gut gedämmt",
            "average": "✅ Im erwarteten Bereich",
        },
        "pre_heat": {
            "very_fast_response": "Sehr schnell (~2 Std. für 2°C)",
            "fast_response": "Schnell (~4 Std. für 2°C)",
            "medium_response": "Normal (~8 Std. für 2°C)",
            "slow_response": "Langsam (~16 Std. für 2°C)",
            "very_slow_response": "Sehr langsam (~24 Std. für 2°C)",
            "extremely_slow_response": "Extrem langsam (~32 Std. für 2°C)",
        },
        "pre_heat_other": "~{hours} Std. für 2°C",
        "pre_heat_now": "Etwa {hours} Std. für 2°C, bei {outdoor}°C außen und voller Leistung",
        "pre_heat_now_long": "2 Tage oder länger für 2°C, bei {outdoor}°C außen und voller Leistung",
        "buffer": {
            "small": "Kleiner Puffer",
            "medium": "Mittl. Puffer",
            "large": "Großer Puffer",
        },
        "loss": {
            "high": "Hoher Verlust",
            "medium": "Mittl. Verlust",
            "low": "Geringer Verlust",
        },
        "add_dynamic_pricing": " • Dynamische Preise hinzufügen",
        "profile_verifying": "🔄 Profil '{profile}' aktiv — wird überprüft ({percent}%)",
        "profile_appropriate": "✅ Profil '{profile}' ist passend (τ weicht {deviation}% ab)",
        "profile_change": "🔄 Zum Profil '{profile}' wechseln",
        "profile_matches": "✅ Profil '{profile}' passt gut",
        "advice": {
            "nothing_to_do": "Sie müssen nichts tun.",
            "check_insulation": "Lassen Sie die Dämmung von Dach, Wänden und Fenstern prüfen.",
            "start_pre_heating": "Beginnen Sie etwa {hours} Stunden vorher mit dem Heizen, um 2 °C wärmer zu werden.",
            "start_pre_heating_early": ("Beginnen Sie frühzeitig mit dem Heizen: 2 °C wärmer dauert bei diesem Wetter 2 Tage "
                                        "oder länger."),
            "storage_useless": "Wärme im Voraus zu speichern ist kaum sinnvoll.",
            "storage_limited": "Wärme im Voraus zu speichern bringt wenig.",
            "storage_use_cheap_hours": "Heizen Sie in günstigen Stunden zusätzlich.",
            "storage_after_prices": "Heizen Sie dann in günstigen Stunden zusätzlich.",
            "choose_profile": "Wählen Sie dieses Gebäudeprofil in den Einstellungen.",
            "start_pre_heating_one": "Beginnen Sie etwa 1 Stunde vorher mit dem Heizen, um 2 °C wärmer zu werden.",
            "start_pre_heating_full_power": ("Beginnen Sie etwa {hours} Stunden vorher, mit voller Leistung zu heizen, "
                                             "um 2 °C wärmer zu werden."),
            "start_pre_heating_full_power_one": ("Beginnen Sie etwa 1 Stunde vorher, mit voller Leistung zu heizen, um 2 °C "
                                                 "wärmer zu werden."),
        },
    },
    "fr": {
        "learning": "⏳ Apprentissage ({percent}%)",
        "insulation": {
            "poor": "🔴 Pertes élevées • Toit/murs/fenêtres",
            "good": "✅ Bien isolé",
            "average": "✅ Conforme aux attentes",
        },
        "pre_heat": {
            "very_fast_response": "Très rapide (~2 h pour 2°C)",
            "fast_response": "Rapide (~4 h pour 2°C)",
            "medium_response": "Normal (~8 h pour 2°C)",
            "slow_response": "Lent (~16 h pour 2°C)",
            "very_slow_response": "Très lent (~24 h pour 2°C)",
            "extremely_slow_response": "Extrêmement lent (~32 h pour 2°C)",
        },
        "pre_heat_other": "~{hours} h pour 2°C",
        "pre_heat_now": "Environ {hours} h pour 2°C, à {outdoor}°C dehors et à pleine puissance",
        "pre_heat_now_long": "2 jours ou plus pour 2°C, à {outdoor}°C dehors et à pleine puissance",
        "buffer": {
            "small": "Petit tampon",
            "medium": "Tampon moyen",
            "large": "Grand tampon",
        },
        "loss": {
            "high": "Pertes élevées",
            "medium": "Pertes moyennes",
            "low": "Pertes faibles",
        },
        "add_dynamic_pricing": " • Ajoutez des prix dynamiques",
        "profile_verifying": "🔄 Profil '{profile}' actif — vérification en cours ({percent}%)",
        "profile_appropriate": "✅ Profil '{profile}' adapté (τ s'écarte de {deviation}%)",
        "profile_change": "🔄 Passez au profil '{profile}'",
        "profile_matches": "✅ Profil '{profile}' bien adapté",
        "advice": {
            "nothing_to_do": "Vous n'avez rien à faire.",
            "check_insulation": "Faites contrôler l'isolation du toit, des murs et des fenêtres.",
            "start_pre_heating": "Commencez à chauffer environ {hours} heures à l'avance pour gagner 2 °C.",
            "start_pre_heating_early": ("Commencez à chauffer bien à l'avance : gagner 2 °C prend 2 jours ou plus par ce "
                                        "temps."),
            "storage_useless": "Stocker de la chaleur à l'avance n'est guère utile.",
            "storage_limited": "Stocker de la chaleur à l'avance rapporte peu.",
            "storage_use_cheap_hours": "Chauffez davantage pendant les heures bon marché.",
            "storage_after_prices": "Chauffez alors davantage pendant les heures bon marché.",
            "choose_profile": "Choisissez ce profil de bâtiment dans les paramètres.",
            "start_pre_heating_one": "Commencez à chauffer environ 1 heure à l'avance pour gagner 2 °C.",
            "start_pre_heating_full_power": ("Commencez à chauffer à pleine puissance environ {hours} heures à l'avance "
                                             "pour gagner 2 °C."),
            "start_pre_heating_full_power_one": ("Commencez à chauffer à pleine puissance environ 1 heure à l'avance pour "
                                                 "gagner 2 °C."),
        },
    },
}


def get_building_insight_texts(language: str) -> dict[str, Any]:
    """Teksten in de gekozen taal; Engels voor elke andere taal. Vul de plekken tussen accolades met ``str.format``."""
    return _TEXTS.get(language, _TEXTS["en"])


def pre_heat_now_text(texts: dict[str, Any], outdoor: float, hours: float) -> str:
    """De berekende tijd voor 2 °C; Engels heeft voor 1 uur een eigen vorm."""
    text = texts.get("pre_heat_now_one") if hours == 1 else None
    return (text or texts["pre_heat_now"]).format(outdoor=outdoor, hours=hours)


def start_pre_heating_advice(texts: dict[str, Any], hours: float, full_power: bool = False) -> str:
    """Aanbeveling om vooraf te gaan verwarmen; één uur staat in het enkelvoud. Een berekende tijd geldt bij vol vermogen."""
    key = f"start_pre_heating{'_full_power' if full_power else ''}{'_one' if hours == 1 else ''}"
    return texts["advice"][key].format(hours=hours)
