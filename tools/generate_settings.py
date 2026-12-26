"""Schrijft de instellingen van de drivers van de hoofdrepo naar Python en de vertalingen van het instelscherm.

Bronnen (via tools/hoofdrepo.sh in build/hoofdrepo): drivers/<driver>/driver.settings.compose.json en locales.

- per driver een ``settings_data.py`` met de groepen en hun instellingen (id, soort, standaardwaarde, bereik, keuzes,
  vertaalsleutel van een keuzelijst), de standaardwaarden, de configuratie-entiteiten (besluit C) en hun
  vertaalsleutels: Modbus in custom_components/adlar_heatpump/settings_data.py, Tuya in
  drivers/intelligent_heat_pump/settings_data.py, Aurora III in drivers/intelligent_heatpump_aurora3/settings_data.py;
- translations/*.json: per groep een stap in de opties (titel, namen, toelichting), het menu per driver, de keuzes
  van de keuzelijsten, de foutteksten van onSettings, de namen van de configuratie-entiteiten en de schermen van
  het koppelen (keuze van de driver, verbinding via Modbus of Tuya);
- in diezelfde vertalingen wat alleen de koppeling heeft: own_settings.py (startwaarden) en p_parameters.py
  (de P-parameters, met namen en bereiken uit de registerkaart).

Home Assistant vertaalt stappen, keuzelijsten en entiteiten per sleutel voor de hele koppeling. De stappen van
Tuya krijgen daarom altijd ``tuya_`` ervoor (de groepen hebben in Homey geen id en verschillen van die van Modbus), die
van Aurora III ``aurora3_`` (zelfde id's als Modbus, andere instellingen); een keuzelijst of configuratie-entiteit
alleen als de tekst afwijkt van Modbus.

Na tools/generate_capabilities.py uitvoeren (dat schrijft het deel ``entity`` opnieuw), vanuit de repo-root:
    sh tools/hoofdrepo.sh
    python3 tools/generate_capabilities.py
    python3 tools/generate_settings.py
"""
import json
import pprint
import re
import sys
from pathlib import Path

import eigen_teksten

ROOT = Path(__file__).resolve().parent.parent
HOOFDREPO = ROOT / "build" / "hoofdrepo"
COMPONENT = ROOT / "custom_components" / "adlar_heatpump"
LANGUAGES = ("en", "nl", "de", "fr")

# Wat alleen de koppeling heeft; zonder het pakket zelf te laden (dat vraagt Home Assistant)
sys.path[:0] = [str(COMPONENT), str(COMPONENT / "lib" / "modbus" / "protocol")]
import own_settings  # noqa: E402
import p_parameters  # noqa: E402
from adlar_modbus_registers_data import P_PARAMETERS, P_PARAMETERS_EXTRA  # noqa: E402


def t(en, nl, de, fr):
    return {"en": en, "nl": nl, "de": de, "fr": fr}


MODBUS = {
    "key": "modbus",
    "homey": "intelligent-heatpump-modbus",
    "dst": COMPONENT / "settings_data.py",
    "prefix": "",
    # Groepen die niet in de opties komen: local_dashboards (geen Homey-dashboard in Home Assistant) en diagnostics
    # (log_level: Home Assistant regelt logging zelf)
    "skipped_groups": {"local_dashboards", "diagnostics"},
    "skipped_settings": set(),
}
TUYA = {
    "key": "tuya",
    "homey": "intelligent-heat-pump",
    "dst": COMPONENT / "drivers" / "intelligent_heat_pump" / "settings_data.py",
    "prefix": "tuya_",
    "skipped_groups": set(),
    # Niet in de opties: de poort en het adres van het Homey-dashboard, log_level (Home Assistant regelt logging
    # zelf) en de informatie over app, Homey en systeem (info_*: Homey vult die zelf in)
    "skipped_settings": {"dashboard_port", "live_monitoring_address", "log_level"},
    "skipped_prefixes": ("info_",),
    # De verbinding staat in Homey los bovenaan (geen groep); hier een eigen groep
    "connection": {"id": "connection", "label": t("Tuya connection", "Tuya-verbinding", "Tuya-Verbindung",
                                                 "Connexion Tuya")},
}
AURORA3 = {
    "key": "aurora3",
    "homey": "intelligent-heatpump-aurora3",
    "dst": COMPONENT / "drivers" / "intelligent_heatpump_aurora3" / "settings_data.py",
    # De groepen hebben de id's van Modbus, maar andere instellingen en toelichtingen: altijd een eigen stap
    "prefix": "aurora3_",
    # Zoals Modbus: geen Homey-dashboard en geen log_level
    "skipped_groups": {"local_dashboards", "diagnostics"},
    "skipped_settings": set(),
}
DRIVERS = (MODBUS, TUYA, AURORA3)
NAMES = {"modbus": "Modbus", "tuya": "Tuya", "aurora3": "Aurora III"}
# Tuya-groepen hebben in Homey geen id: dit id (naar de eerste instelling), anders dat van de Modbus-groep met de
# meeste dezelfde instellingen
TUYA_GROUP_IDS = {
    "flow_temperature_alerts": "flow_cards",
    "wind_correction_enabled": "wind_correction",
    "solar_panel_wp": "solar_radiation",
    "force_reconnect": "diagnostics",
    "reset_external_energy_total": "energy_management",
}

# Instellingen die ook een configuratie-entiteit zijn (besluit C): id → platform
CONFIG_ENTITIES = {"adaptive_control_enabled": "switch", "adaptive_control_mode": "select"}

# Foutteksten van onSettings (locales/<taal>.json, sectie errors)
SETTINGS_ERRORS = ("adaptive_setpoint_range", "diy_curve_not_read", "diy_curve_unusable")
SETPOINT_RANGE_MIN_GAP = 2  # lib/shared/adaptive/setpoint-range.ts

# Het koppelen: eerst de driver kiezen (in Homey: de driver bij "apparaat toevoegen")
PICK_DRIVER = t("Choose how the heat pump is connected.", "Kies hoe de warmtepomp is aangesloten.",
                "Wählen Sie, wie die Wärmepumpe angeschlossen ist.", "Choisissez comment la pompe à chaleur est "
                "connectée.")
# De koppelpagina van Homey (pair/enter_device_info.html) heeft deze foutmelding alleen in het Engels
CREDENTIALS_REQUIRED = t("Please enter Device ID, Local Key, and IP Address.",
                         "Vul apparaat-ID, lokale sleutel en IP-adres in.",
                         "Bitte Geräte-ID, lokalen Schlüssel und IP-Adresse eingeben.",
                         "Veuillez saisir l'ID de l'appareil, la clé locale et l'adresse IP.")


def localized(value, lang: str) -> str | None:
    """Tekst in een taal, zonder spaties aan begin en eind (hassfest weigert die)."""
    if value is None:
        return None
    text = value if isinstance(value, str) else value.get(lang) or value.get("en")
    return text.strip() if isinstance(text, str) else text


def option_key(value_id: str) -> str:
    """HA-sleutel voor een keuze: kleine letters, cijfers en underscores."""
    return re.sub(r"[^a-z0-9]+", "_", value_id.lower()).strip("_") or "empty"


def source_of(driver: dict) -> list[dict]:
    path = HOOFDREPO / "drivers" / driver["homey"] / "driver.settings.compose.json"
    return eigen_teksten.apply_to_settings(json.loads(path.read_text()))


def skipped(driver: dict, child: dict) -> bool:
    return (child["type"] == "label" or child["id"] in driver["skipped_settings"]
            or child["id"].startswith(driver.get("skipped_prefixes", ())))


def source_groups(driver: dict) -> list[dict]:
    """De groepen met een id en hun (niet overgeslagen) instellingen, in de volgorde van Homey."""
    source = source_of(driver)
    groups = []
    connection = driver.get("connection")
    if connection:
        children = [c for c in source if c.get("type") != "group" and not skipped(driver, c)]
        groups.append({"id": connection["id"], "label": connection["label"], "children": children})
    modbus = [(g["id"], {c["id"] for c in g.get("children", [])}) for g in source_of(MODBUS) if g.get("type") == "group"]
    for group in source:
        if group.get("type") != "group" or group.get("id") in driver["skipped_groups"]:
            continue
        children = [c for c in group.get("children", []) if not skipped(driver, c)]
        if not children:
            continue
        group_id = group.get("id") or TUYA_GROUP_IDS.get(group["children"][0]["id"])
        if not group_id:
            ids = {c["id"] for c in group["children"]}
            overlap, group_id = max((len(ids & other), other_id) for other_id, other in modbus)
            if not overlap:
                raise SystemExit(f"Geen id voor de groep {localized(group['label'], 'en')}: vul TUYA_GROUP_IDS aan")
        groups.append({"id": group_id, "label": group["label"], "children": children})
    return groups


def modbus_children() -> dict:
    return {c["id"]: c for g in source_groups(MODBUS) for c in g["children"]}


def same_texts(a: dict, b: dict) -> bool:
    """Gelijke naam en keuzes in alle talen."""
    def texts(child):
        return [(localized(child.get("label"), lang),
                 [(v["id"], localized(v["label"], lang)) for v in child.get("values", [])]) for lang in LANGUAGES]
    return texts(a) == texts(b)


def shared_key(driver: dict, child: dict, key: str) -> str:
    """De vertaalsleutel van Modbus als de tekst gelijk is, anders met het voorvoegsel van de driver."""
    other = modbus_children().get(child["id"])
    return key if other is not None and same_texts(other, child) else f"{driver['prefix']}{key}"


def setting_entry(driver: dict, child: dict) -> dict:
    kind = child["type"]
    attr = child.get("attr", {})
    entry: dict = {"id": child["id"], "type": kind, "default": child.get("value")}
    if kind == "number":
        for name in ("min", "max", "step"):
            value = child.get(name, attr.get(name))
            if value is not None:
                entry[name] = value
    if kind == "dropdown":
        entry["values"] = [v["id"] for v in child["values"]]
        if all(option_key(v["id"]) == v["id"] for v in child["values"]):
            entry["translationKey"] = shared_key(driver, child, f"setting_{child['id']}")
        # Anders (zoals de protocolversie 3.3) geen vertaling: Home Assistant kan alleen keuzes met kleine
        # letters, cijfers en _ vertalen, en toont de waarde zelf
    return entry


def build(driver: dict) -> list[dict]:
    return [{"id": f"{driver['prefix']}{group['id']}", "settings": [setting_entry(driver, c) for c in group["children"]]}
            for group in source_groups(driver)]


def entity_keys(driver: dict) -> dict:
    children = {c["id"]: c for g in source_groups(driver) for c in g["children"]}
    return {setting_id: shared_key(driver, children[setting_id], setting_id) for setting_id in CONFIG_ENTITIES}


def write_python(driver: dict, groups: list[dict]) -> None:
    commit = (ROOT / "tools" / "HOOFDREPO_VERSIE").read_text().strip()
    defaults = {s["id"]: s["default"] for g in groups for s in g["settings"]}
    name = NAMES[driver["key"]]
    driver["dst"].write_text("\n".join([
        f'"""Instellingen van de {name}-driver. GEGENEREERD door tools/generate_settings.py — niet met de hand wijzigen.',
        "",
        f"Bron: hoofdrepo {commit}, drivers/{driver['homey']}/driver.settings.compose.json.",
        '"""',
        "# ruff: noqa",
        "",
        f"SETTINGS_GROUPS = {pprint.pformat(groups, width=110, sort_dicts=False)}",
        "",
        f"SETTING_DEFAULTS = {pprint.pformat(defaults, width=110, sort_dicts=False)}",
        "",
        f"CONFIG_ENTITIES = {pprint.pformat(CONFIG_ENTITIES, width=110, sort_dicts=False)}",
        "",
        "# Vertaalsleutel van elke configuratie-entiteit",
        f"CONFIG_ENTITY_KEYS = {pprint.pformat(entity_keys(driver), width=110, sort_dicts=False)}",
        "",
    ]))


def driver_name(driver: dict, lang: str) -> str:
    compose = json.loads((HOOFDREPO / "drivers" / driver["homey"] / "driver.compose.json").read_text())
    return localized(compose["name"], lang)


def options_steps(driver: dict, lang: str, steps: dict, selector: dict, entity: dict) -> list[str]:
    """Voegt de stappen, keuzelijsten en configuratie-entiteiten van een driver toe; geeft de menu-opties."""
    menu = []
    for group, built in zip(source_groups(driver), build(driver), strict=True):
        label = localized(group["label"], lang)
        step: dict = {"title": label, "data": {}, "data_description": {}}
        for child, setting in zip(group["children"], built["settings"], strict=True):
            step["data"][child["id"]] = localized(child.get("label"), lang)
            hint = localized(child.get("hint"), lang)
            if hint:
                step["data_description"][child["id"]] = hint
            if setting.get("translationKey"):
                selector.setdefault(setting["translationKey"], {"options": {
                    option_key(v["id"]): localized(v["label"], lang) for v in child["values"]}})
        if not step["data_description"]:
            del step["data_description"]
        steps[built["id"]] = step
        menu.append(built["id"])
    children = {c["id"]: c for g in source_groups(driver) for c in g["children"]}
    for setting_id, key in entity_keys(driver).items():
        child = children[setting_id]
        platform = CONFIG_ENTITIES[setting_id]
        item: dict = {"name": localized(child.get("label"), lang)}
        if platform == "select":
            item["state"] = {option_key(v["id"]): localized(v["label"], lang) for v in child["values"]}
        entity.setdefault(platform, {})[key] = item
    return menu


def config_section(data: dict, lang: str, locales: dict) -> dict:
    """Het koppelen: kiezen tussen de drivers, dan de verbinding (in Homey het koppelscherm van de driver). Aurora III
    heeft hetzelfde koppelscherm als Modbus (pair/enter_modbus_info.html)."""
    config = data["config"]
    step = config["step"]
    if "modbus" not in step:
        # Tot fase 7 was de Modbus-verbinding de eerste stap
        step["modbus"] = step.pop("user")
    tuya_children = {c["id"]: c for c in source_groups(TUYA)[0]["children"]}
    pair = locales.get("pair", {}).get("enter_device_info", {})
    step["user"] = {
        "title": {"en": "Adlar Castra Heatpump", "nl": "Adlar Castra Warmtepomp", "de": "Adlar Castra Wärmepumpe",
                  "fr": "Pompe à chaleur Adlar Castra"}[lang],
        "description": PICK_DRIVER[lang],
        "menu_options": {driver["key"]: driver_name(driver, lang) for driver in (MODBUS, AURORA3, TUYA)},
    }
    step["modbus"]["title"] = driver_name(MODBUS, lang)
    step["aurora3"] = {**step["modbus"], "title": driver_name(AURORA3, lang)}
    step["tuya"] = {
        "title": driver_name(TUYA, lang),
        "description": pair.get("description") or localized({"en": "Enter your Tuya device details"}, lang),
        "data": {key: localized(child.get("label"), lang) for key, child in tuya_children.items()},
        "data_description": {key: localized(child.get("hint"), lang) for key, child in tuya_children.items()
                             if child.get("hint")},
    }
    config["error"]["credentials_required"] = CREDENTIALS_REQUIRED[lang]
    return {"step": {k: step[k] for k in ("user", "modbus", "aurora3", "tuya")}, "error": config["error"],
            "abort": config["abort"]}


def own_steps(lang: str) -> dict:
    """De groepen van own_settings.py."""
    steps = {}
    for group in own_settings.OWN_SETTINGS_GROUPS:
        title, description = own_settings.OWN_GROUP_TEXTS[group["id"]]
        texts = {item["id"]: own_settings.OWN_SETTING_TEXTS[item["id"]] for item in group["settings"]}
        steps[group["id"]] = {
            "title": title[lang], "description": description[lang],
            "data": {key: name[lang] for key, (name, _hint) in texts.items()},
            "data_description": {key: hint[lang] for key, (_name, hint) in texts.items()},
        }
    return steps


def p_steps(lang: str) -> dict:
    """Het menu, de stappen en de bevestiging van de P-parameters."""
    groups = {step: p_parameters.p_parameters(numbers, P_PARAMETERS, P_PARAMETERS_EXTRA)
              for step, numbers in p_parameters.P_GROUPS.items()}
    steps: dict = {p_parameters.MENU_STEP: {
        "title": p_parameters.MENU_TITLE[lang], "description": p_parameters.MENU_DESCRIPTION[lang],
        "menu_options": {step: p_parameters.P_GROUP_TITLES[step][lang] for step in groups},
        "menu_option_descriptions": {step: ", ".join(parameter.label for parameter in parameters)
                                     for step, parameters in groups.items()}}}
    for step, parameters in groups.items():
        steps[step] = {
            "title": p_parameters.P_GROUP_TITLES[step][lang], "description": p_parameters.GROUP_DESCRIPTION[lang],
            "data": {parameter.field: parameter.title for parameter in parameters},
            "data_description": {
                parameter.field: p_parameters.hint(number, parameter, lang)
                for number, parameter in zip(p_parameters.P_GROUPS[step], parameters, strict=True)},
        }
    steps["p_read"] = {"title": p_parameters.P_READ_TITLE[lang]}
    steps[p_parameters.CONFIRM_STEP] = {
        "title": p_parameters.CONFIRM_TITLE[lang], "description": p_parameters.CONFIRM_DESCRIPTION[lang],
        "data": {"confirm": p_parameters.CONFIRM_FIELD[lang]}}
    return steps


def write_translations() -> None:
    for lang in LANGUAGES:
        path = COMPONENT / "translations" / f"{lang}.json"
        data = json.loads(path.read_text())
        locales = json.loads((HOOFDREPO / "locales" / f"{lang}.json").read_text())
        english = json.loads((HOOFDREPO / "locales" / "en.json").read_text())

        steps: dict = {"init": {"title": {"en": "Settings", "nl": "Instellingen", "de": "Einstellungen",
                                          "fr": "Paramètres"}[lang], "menu_options": {}}}
        # Het menu toont de groepen van de driver van het apparaat (config_flow.py); de teksten staan samen hier
        selector = {k: v for k, v in data.get("selector", {}).items()
                    if not k.startswith(("setting_", "tuya_setting_"))}
        entity = data.setdefault("entity", {})
        for driver in DRIVERS:
            for group_id in options_steps(driver, lang, steps, selector, entity):
                steps["init"]["menu_options"][group_id] = steps[group_id]["title"]
        for group_id, step in own_steps(lang).items():
            steps[group_id] = step
            steps["init"]["menu_options"][group_id] = step["title"]
        steps.update(p_steps(lang))
        steps["init"]["menu_options"][p_parameters.MENU_STEP] = p_parameters.MENU_TITLE[lang]

        errors = {key: (locales.get("errors", {}).get(key) or english["errors"][key])
                  .replace("__gap__", str(SETPOINT_RANGE_MIN_GAP)) for key in SETTINGS_ERRORS}
        # Lege verbindingsgegevens in de verbindingsstap: dezelfde tekst als bij het koppelen
        data["config"] = config_section(data, lang, locales)
        errors["host_required"] = data["config"]["error"]["host_required"]
        errors["credentials_required"] = data["config"]["error"]["credentials_required"]
        # Een gewijzigde verbinding die al van een andere koppeling is
        errors["already_configured"] = data["config"]["abort"]["already_configured"]
        errors.update({key: text[lang] for key, text in p_parameters.P_ERRORS.items()})
        data["options"] = {"step": steps, "error": errors,
                           "progress": {key: text[lang] for key, text in p_parameters.P_READ_PROGRESS.items()},
                           "abort": {key: text[lang] for key, text in p_parameters.P_ABORTS.items()}}
        data["selector"] = selector
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def main() -> None:
    for driver in DRIVERS:
        groups = build(driver)
        write_python(driver, groups)
        print(f"{driver['key']}: {len(groups)} groepen, {sum(len(g['settings']) for g in groups)} instellingen")
    write_translations()


if __name__ == "__main__":
    main()
