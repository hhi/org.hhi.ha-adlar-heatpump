"""Schrijft de flowkaarten van de Modbus- en de Tuya-driver (besluit D in docs/plan.md) naar de koppeling.

Bron (via tools/hoofdrepo.sh in build/hoofdrepo): .homeycompose/flow/{triggers,conditions,actions}/*.json. Een kaart
hoort bij een driver als het device-argument op die driver filtert (``driver_id=a|b|c``).

Schrijft:
- per driver een ``flow_cards_data.py`` met triggers, voorwaarden en acties met hun velden: Modbus in
  custom_components/adlar_heatpump/, Tuya in drivers/intelligent_heat_pump/, Aurora III in
  drivers/intelligent_heatpump_aurora3/ (de kaarten van Aurora III hebben ``_aurora3`` achter de naam);
- de vertalingen: ``device_automation`` (namen van triggers, voorwaarden en velden van beide drivers; de kaart-id's
  zijn in Homey uniek) en ``services`` (de acties);
- services.yaml: het blok met de acties. Een actie met dezelfde naam in beide drivers is één Home Assistant-actie
  (in de hoofdrepo heeft de Modbus-kaart ``_modbus`` achter de naam); het schema neemt het ruimste bereik, de actie
  controleert daarna met de kaart van de driver van het apparaat.

own_flow_cards.py van de koppeling heeft de kaarten die niet uit deze bron komen (alleen voor de vertalingen).

De invoeracties (receive_external_*, set_desired_indoor_temperature) schrijft tools/generate_actions.py; de
registeracties (modbus_read_register, modbus_write_register, set_diy_heating_curve) bestaan sinds fase 2 en 4.

Uitvoeren vanuit de repo-root:
    python3 tools/generate_flow_cards.py
"""
import copy
import json
import pprint
import re
import runpy
from pathlib import Path

import eigen_teksten

ROOT = Path(__file__).resolve().parent.parent
FLOW = ROOT / "build" / "hoofdrepo" / ".homeycompose" / "flow"
COMPONENT = ROOT / "custom_components" / "adlar_heatpump"
SERVICES_YAML = COMPONENT / "services.yaml"
LANGUAGES = ("en", "nl", "de", "fr")
DRIVERS = {
    "modbus": ("intelligent-heatpump-modbus", COMPONENT / "flow_cards_data.py"),
    "tuya": ("intelligent-heat-pump", COMPONENT / "drivers" / "intelligent_heat_pump" / "flow_cards_data.py"),
    "aurora3": ("intelligent-heatpump-aurora3",
                COMPONENT / "drivers" / "intelligent_heatpump_aurora3" / "flow_cards_data.py"),
}
NAMES = {"modbus": "Modbus", "tuya": "Tuya", "aurora3": "Aurora III"}

# Invoeracties (tools/generate_actions.py, de actienaam zonder _modbus) en de registeracties (fase 2 en 4)
INPUT_ACTIONS = {
    "receive_external_power_data", "receive_external_flow_data", "receive_external_ambient_data",
    "receive_external_indoor_temperature", "receive_external_energy_prices", "receive_external_wind_data",
    "receive_external_solar_power", "receive_external_solar_radiation", "set_desired_indoor_temperature",
}
OTHER_ACTIONS = {"modbus_read_register", "modbus_write_register", "set_diy_heating_curve"}
# Acties zonder tokens: alleen uitvoeren, geen antwoord
SETTERS = {
    "set_target_temperature", "set_setpoint_for_mode", "set_hotwater_temperature", "set_device_onoff",
    "set_heating_mode", "set_work_mode", "set_capacity", "set_heating_curve", "set_curve_for_mode",
    "set_volume", "set_water_mode",
}
OUTCOME = "outcome"  # het veld "is / is niet" van een voorwaarde
OUTCOME_TITLE = {"en": "Outcome", "nl": "Uitkomst", "de": "Ergebnis", "fr": "Résultat"}
TREND = "trend"  # de drie keuzes van cop_trend_analysis in Homey 3.16.1 (`!{{a|b|c}}`); 3.16.2 heeft er een veld voor
TREND_IDS = ("improving", "stable", "degrading")
TREND_TITLE = {"en": "Trend", "nl": "Trend", "de": "Trend", "fr": "Tendance"}
# Velden die kaarten met verschillende betekenis delen: een algemene naam
SHARED_FIELD_TITLES = {
    "threshold": {"en": "Threshold", "nl": "Drempel", "de": "Schwellenwert", "fr": "Seuil"},
    "mode": {"en": "Mode", "nl": "Modus", "de": "Modus", "fr": "Mode"},
}

BEGIN = "# >>> flowacties: GEGENEREERD door tools/generate_flow_cards.py — niet met de hand wijzigen"
END = "# <<< flowacties"


def localized(value, lang: str) -> str:
    """Tekst in een taal, zonder spaties aan begin en eind (hassfest weigert die)."""
    if not value:
        return ""
    if isinstance(value, str):
        return value.strip()
    return (value.get(lang) or value.get("en") or "").strip()


def texts(value) -> dict:
    return {lang: localized(value, lang).strip() for lang in LANGUAGES}


def drivers_of(card: dict) -> set[str]:
    devices = [a for a in card.get("args", []) if a["type"] == "device"]
    match = re.match(r"driver_id=([^&]*)", devices[0].get("filter", "")) if devices else None
    return set(match.group(1).split("|")) if match else set()


def load(kind: str, homey_driver: str) -> list[dict]:
    cards = [json.loads(p.read_text()) for p in sorted((FLOW / kind).glob("*.json"))]
    return [c for c in cards if homey_driver in drivers_of(c)]


def is_integral(value) -> bool:
    return value is None or float(value).is_integer()


def arg_data(arg: dict) -> dict:
    data = {"name": arg["name"], "type": arg["type"], "title": texts(arg.get("title")) if arg.get("title")
            else {lang: arg["name"] for lang in LANGUAGES}}
    if arg["type"] in ("range", "number"):
        for key in ("min", "max", "step"):
            if key in arg:
                data[key] = arg[key]
        data["integer"] = all(is_integral(arg.get(k)) for k in ("min", "step")) and "step" in arg
    if arg["type"] == "dropdown":
        data["values"] = [{"id": v["id"], "title": texts(v.get("title") or v.get("label"))} for v in arg["values"]]
    if arg.get("placeholder"):
        data["placeholder"] = texts(arg["placeholder"])
    return data


def choices(card: dict) -> list[dict] | None:
    """De keuzes in ``!{{a|b}}`` per taal; None als de titel er geen heeft."""
    formatted = card.get("titleFormatted") or {}
    per_lang = {}
    for lang in LANGUAGES:
        match = re.search(r"!\{\{(.*?)\}\}", localized(formatted, lang))
        if not match:
            return None
        per_lang[lang] = match.group(1).split("|")
    return [{lang: per_lang[lang][i] for lang in LANGUAGES} for i in range(len(per_lang["en"]))]


def card_data(card: dict) -> dict:
    return {"title": texts(card.get("title")), "hint": texts(card.get("hint")),
            "args": [arg_data(a) for a in card.get("args", []) if a["type"] != "device"],
            "tokens": [t["name"] for t in card.get("tokens", [])]}


def condition_data(card: dict) -> dict:
    data = card_data(card)
    options = choices(card)
    if options and len(options) == 3:
        data["args"].append({"name": TREND, "type": "dropdown",
                             "title": dict(TREND_TITLE),
                             "values": [{"id": i, "title": t} for i, t in zip(TREND_IDS, options, strict=True)]})
        data["outcome"] = None
    else:
        data["outcome"] = options
    return data


def action_name(card_id: str) -> str:
    return card_id.removesuffix("_modbus").removesuffix("_aurora3")


def build(homey_driver: str) -> tuple[dict, dict, dict]:
    triggers = {c["id"]: eigen_teksten.apply_to_trigger(c["id"], card_data(c)) for c in load("triggers", homey_driver)}
    conditions = {c["id"]: condition_data(c) for c in load("conditions", homey_driver)}
    actions = {}
    for card in load("actions", homey_driver):
        if action_name(card["id"]) in OTHER_ACTIONS or action_name(card["id"]) in INPUT_ACTIONS:
            continue
        data = card_data(card)
        data["card"] = card["id"]
        data["response"] = action_name(card["id"]) not in SETTERS
        actions[action_name(card["id"])] = data
    return triggers, conditions, actions


def write_data(path: Path, name: str, triggers: dict, conditions: dict, actions: dict) -> None:
    def block(name: str, value: dict) -> str:
        return f"{name} = " + pprint.pformat(value, width=118, sort_dicts=False) + "\n"

    path.write_text(
        f'"""Flowkaarten van de {name}-driver. GEGENEREERD door tools/generate_flow_cards.py — niet met de hand '
        'wijzigen."""\n\n' + block("TRIGGERS", triggers) + "\n" + block("CONDITIONS", conditions) + "\n"
        + block("ACTIONS", actions))


def shape(card: dict) -> list:
    return [(a["name"], a["type"], [v["id"] for v in a.get("values", [])]) for a in card["args"]]


def own_names(table: dict, *others: dict) -> dict:
    """Een actie met dezelfde naam maar andere velden dan in een eerdere driver houdt de kaart-id van de hoofdrepo
    (zoals ``set_heating_mode_aurora3``: andere modi dan Modbus)."""
    result = {}
    for name, card in table.items():
        clash = any(name in other and shape(other[name]) != shape(card) for other in others)
        result[card["card"] if clash else name] = card
    return result


def merge_actions(*tables: dict) -> dict:
    """De acties van alle drivers onder hun Home Assistant-naam. Een gedeelde actie moet in elke driver dezelfde
    velden hebben (op het bereik na); het bereik wordt het ruimste."""
    merged: dict = {}
    for table in tables:
        for name, card in table.items():
            if name not in merged:
                merged[name] = copy.deepcopy(card)
                continue
            known = merged[name]
            if shape(known) != shape(card):
                raise SystemExit(f"Actie {name} heeft andere velden per driver: geef ze een eigen naam")
            for arg, other in zip(known["args"], card["args"], strict=True):
                if "min" in arg and "min" in other:
                    arg["min"] = min(arg["min"], other["min"])
                if "max" in arg and "max" in other:
                    arg["max"] = max(arg["max"], other["max"])
    return merged


def yaml_number(value) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def selector_key(action: str, arg: str) -> str:
    return f"{action}_{arg}"


def option_key(value_id: str) -> str:
    """Sleutel van een keuze zoals hassfest eist ([a-z0-9-_]); zelfde regel als flows.option_key, dat ook het id van
    de kaart aanneemt en de sleutel weer naar dat id vertaalt."""
    return re.sub(r"[^a-z0-9]+", "_", value_id.lower()).strip("_") or "empty"


def option_keys(arg: dict) -> list[str]:
    keys = [option_key(v["id"]) for v in arg["values"]]
    if len(set(keys)) != len(keys):
        raise SystemExit(f"Keuzes van {arg['name']} vallen samen als sleutel: {keys}")
    return keys


def write_yaml(actions: dict) -> None:
    lines = [BEGIN]
    for action, data in actions.items():
        lines += [f"{action}:", "  fields:", "    config_entry_id: *entry"]
        for arg in data["args"]:
            lines += [f"    {arg['name']}:", "      required: true", "      selector:"]
            if arg["type"] in ("number", "range"):
                lines += ["        number:"]
                for key in ("min", "max", "step"):
                    if key in arg:
                        lines += [f"          {key}: {yaml_number(arg[key])}"]
                lines += [f"          mode: {'slider' if arg['type'] == 'range' else 'box'}"]
            elif arg["type"] == "dropdown":
                lines += ["        select:", f"          translation_key: {selector_key(action, arg['name'])}",
                          "          options:"]
                lines += [f'            - "{key}"' for key in option_keys(arg)]
            else:
                multiline = "true" if arg["name"] in ("curve", "schedule") else "false"
                lines += ["        text:", f"          multiline: {multiline}"]
    lines.append(END)
    text = SERVICES_YAML.read_text()
    block = "\n".join(lines)
    if BEGIN in text:
        text = re.sub(re.escape(BEGIN) + r".*?" + re.escape(END), lambda _: block, text, flags=re.S)
    else:
        text = text.rstrip("\n") + "\n\n" + block
    SERVICES_YAML.write_text(text.rstrip("\n") + "\n")


def field_titles(cards: list[dict], lang: str) -> dict[str, str]:
    """Eén naam per veld (HA vertaalt velden per naam, niet per kaart): de eerste titel die voorkomt."""
    result: dict[str, str] = {}
    for data in cards:
        for arg in data["args"]:
            result.setdefault(arg["name"], arg["title"][lang])
    return result


def write_translations(triggers: dict, conditions: dict, actions: dict) -> None:
    for lang in LANGUAGES:
        path = COMPONENT / "translations" / f"{lang}.json"
        data = json.loads(path.read_text())
        extra = field_titles([*triggers.values(), *conditions.values()], lang)
        extra[OUTCOME] = OUTCOME_TITLE[lang]
        extra.update({name: title[lang] for name, title in SHARED_FIELD_TITLES.items()})
        data["device_automation"] = {
            "trigger_type": {card_id: card["title"][lang] for card_id, card in triggers.items()},
            "condition_type": {card_id: card["title"][lang] for card_id, card in conditions.items()},
            "extra_fields": dict(sorted(extra.items())),
        }
        services = data.setdefault("services", {})
        selectors = data.setdefault("selector", {})
        entry_field = services["set_diy_heating_curve"]["fields"]["config_entry_id"]
        for action, card in actions.items():
            fields = {"config_entry_id": entry_field}
            for arg in card["args"]:
                fields[arg["name"]] = {"name": arg["title"][lang] or arg["name"],
                                       "description": arg.get("placeholder", {}).get(lang, "")}
                if arg["type"] == "dropdown":
                    selectors[selector_key(action, arg["name"])] = {
                        "options": {key: v["title"][lang].strip()
                                    for key, v in zip(option_keys(arg), arg["values"], strict=True)}}
            services[action] = {"name": card["title"][lang], "description": card["hint"][lang], "fields": fields}
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def main() -> None:
    built = {key: build(homey_driver) for key, (homey_driver, _) in DRIVERS.items()}
    triggers, conditions, actions = built["aurora3"]
    built["aurora3"] = (triggers, conditions, own_names(actions, built["modbus"][2], built["tuya"][2]))
    for key, (_, path) in DRIVERS.items():
        write_data(path, NAMES[key], *built[key])
        triggers, conditions, actions = built[key]
        print(f"{key}: {len(triggers)} triggers, {len(conditions)} voorwaarden, {len(actions)} acties")
    triggers = {k: v for value in built.values() for k, v in value[0].items()}
    conditions = {k: v for value in built.values() for k, v in value[1].items()}
    own = runpy.run_path(str(COMPONENT / "own_flow_cards.py"))
    own_conditions = {k: v for table in own["OWN_CONDITIONS"].values() for k, v in table.items()}
    if double := (own["OWN_MODBUS_TRIGGERS"].keys() & triggers.keys()) | (own_conditions.keys() & conditions.keys()):
        raise SystemExit(f"Deze eigen kaarten bestaan nu ook in de app: {sorted(double)}")
    triggers.update(own["OWN_MODBUS_TRIGGERS"])
    conditions.update(own_conditions)
    actions = merge_actions(*(value[2] for value in built.values()))
    write_yaml(actions)
    write_translations(triggers, conditions, actions)


if __name__ == "__main__":
    main()
