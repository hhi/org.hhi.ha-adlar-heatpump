"""Schrijft de capability-definities van de drivers van de hoofdrepo naar Python en de vertalingen.

Bronnen (via tools/hoofdrepo.sh in build/hoofdrepo):
- drivers/<driver>/driver.compose.json: capabilities en capabilitiesOptions;
- drivers/intelligent-heatpump-modbus/device.ts en drivers/intelligent-heatpump-aurora3/device.ts:
  INTERNAL_POWER_CAPABILITIES (dynamisch toegevoegd);
- drivers/intelligent-heat-pump/device.ts: DiagnosticCapabilities.connection (dynamisch toegevoegd);
- .homeycompose/capabilities/*.json: eigen capabilities van de app;
- homey/own_capabilities.py van de koppeling: capabilities die niet uit deze bron komen (alleen voor de vertalingen).
Homey-systeemcapabilities staan niet in de app; hun type, eenheid en titel staan hieronder in SYSTEM_CAPABILITIES.

Uitvoeren vanuit de repo-root:
    sh tools/hoofdrepo.sh
    python3 tools/generate_capabilities.py
"""
import json
import pprint
import re
import runpy
from pathlib import Path

import eigen_teksten

ROOT = Path(__file__).resolve().parent.parent
HOOFDREPO = ROOT / "build" / "hoofdrepo"
DRIVER = HOOFDREPO / "drivers" / "intelligent-heatpump-modbus"
TUYA_DRIVER = HOOFDREPO / "drivers" / "intelligent-heat-pump"
AURORA3_DRIVER = HOOFDREPO / "drivers" / "intelligent-heatpump-aurora3"
COMPONENT = ROOT / "custom_components" / "adlar_heatpump"
DST = COMPONENT / "homey" / "capabilities_data.py"
TUYA_DST = COMPONENT / "drivers" / "intelligent_heat_pump" / "capabilities_data.py"
AURORA3_DST = COMPONENT / "drivers" / "intelligent_heatpump_aurora3" / "capabilities_data.py"
LANGUAGES = ("en", "nl", "de", "fr")


def t(en, nl, de, fr):
    return {"en": en, "nl": nl, "de": de, "fr": fr}


# Homey-systeemcapabilities die de Modbus-driver gebruikt (met de hand, naar de Homey-documentatie).
SYSTEM_CAPABILITIES = {
    "onoff": {"type": "boolean", "setable": True, "title": t("Turned on", "Aangezet", "Eingeschaltet", "Allumé")},
    "target_temperature": {"type": "number", "setable": True, "units": "°C", "decimals": 1, "min": 4, "max": 35,
                           "step": 0.5, "title": t("Target temperature", "Ingestelde temperatuur",
                                                   "Zieltemperatur", "Température cible")},
    "measure_temperature": {"type": "number", "units": "°C", "decimals": 1,
                            "title": t("Temperature", "Temperatuur", "Temperatur", "Température")},
    "measure_frequency": {"type": "number", "units": "Hz", "decimals": 0,
                          "title": t("Frequency", "Frequentie", "Frequenz", "Fréquence")},
    "measure_water": {"type": "number", "units": "L/min", "decimals": 1,
                      "title": t("Water flow", "Waterdoorstroming", "Wasserdurchfluss", "Débit d'eau")},
    "alarm_generic": {"type": "boolean", "title": t("Generic alarm", "Algemeen alarm", "Allgemeiner Alarm",
                                                    "Alarme générique")},
    "measure_power": {"type": "number", "units": "W", "decimals": 0,
                      "title": t("Power", "Vermogen", "Leistung", "Puissance")},
    "meter_power": {"type": "number", "units": "kWh", "decimals": 2,
                    "title": t("Energy", "Energie", "Energie", "Énergie")},
    "measure_voltage": {"type": "number", "units": "V", "decimals": 1,
                        "title": t("Voltage", "Spanning", "Spannung", "Tension")},
    "measure_current": {"type": "number", "units": "A", "decimals": 2,
                        "title": t("Current", "Stroom", "Strom", "Courant")},
}


def localized(value):
    """Homey-tekst (string of {taal: tekst}) als dict met alle talen; ontbrekende talen vallen terug op Engels."""
    if value is None:
        return None
    if isinstance(value, str):
        return {lang: value for lang in LANGUAGES}
    return {lang: value.get(lang) or value.get("en") for lang in LANGUAGES}


def units_text(value):
    if value is None:
        return None
    if isinstance(value, dict):
        value = value.get("en")
    return value or None


def option_key(value_id: str) -> str:
    """HA-sleutel voor een enumwaarde: kleine letters, cijfers en underscores."""
    return re.sub(r"[^a-z0-9]+", "_", value_id.lower()).strip("_") or "empty"


def internal_power_capabilities(driver: Path = DRIVER) -> list[str]:
    source = (driver / "device.ts").read_text()
    block = re.search(r"const INTERNAL_POWER_CAPABILITIES = \[(.*?)\]", source, re.S).group(1)
    return re.findall(r"'([^']+)'", block)


def tuya_diagnostic_capabilities() -> list[str]:
    source = (TUYA_DRIVER / "device.ts").read_text()
    block = re.search(r"const DiagnosticCapabilities = \{.*?connection: \[(.*?)\]", source, re.S).group(1)
    return re.findall(r"'([^']+)'", block)


def build(driver: Path = DRIVER, dynamic: list[str] | None = None, internal: list[str] | None = None) -> dict:
    """``dynamic``: capabilities die het device zelf toevoegt; ``internal``: de interne vermogens-capabilities."""
    dynamic = internal_power_capabilities() if dynamic is None else dynamic
    internal = internal_power_capabilities() if internal is None else internal
    compose = json.loads((driver / "driver.compose.json").read_text())
    options = compose.get("capabilitiesOptions", {})
    custom = {p.stem: json.loads(p.read_text()) for p in (HOOFDREPO / ".homeycompose" / "capabilities").glob("*.json")}
    capability_ids = list(compose["capabilities"]) + [c for c in dynamic if c not in compose["capabilities"]]
    result = {}
    for cap_id in capability_ids:
        base = cap_id.split(".")[0]
        if base in custom:
            src = dict(custom[base])
            src["title"] = localized(src.get("title"))
            src["units"] = units_text(src.get("units", src.get("unit")))
        elif base in SYSTEM_CAPABILITIES:
            src = dict(SYSTEM_CAPABILITIES[base])
            src.setdefault("setable", False)
        else:
            raise SystemExit(f"Onbekende capability {cap_id}: niet in de app en niet in SYSTEM_CAPABILITIES")
        opt = options.get(cap_id, {})
        merged = {**src, **{k: v for k, v in opt.items() if k in (
            "title", "units", "unit", "decimals", "min", "max", "step", "setable", "type")}}
        if "title" in opt:
            merged["title"] = localized(opt["title"])
        if "units" in opt or "unit" in opt:
            merged["units"] = units_text(opt.get("units", opt.get("unit")))
        entry = {
            "id": cap_id,
            "type": merged["type"],
            "title": merged["title"],
            "units": merged.get("units"),
            "decimals": merged.get("decimals"),
            "min": merged.get("min"),
            "max": merged.get("max"),
            "step": merged.get("step"),
            "setable": bool(merged.get("setable", False)),
            "internalPower": cap_id in internal,
            # Niet in driver.compose.json: het device voegt de capability zelf toe
            "dynamic": cap_id not in compose["capabilities"],
        }
        if merged["type"] == "enum":
            values = []
            for value in merged["values"]:
                values.append({"id": value["id"], "option": option_key(value["id"]),
                               "title": localized(value["title"])})
            keys = [v["option"] for v in values]
            if len(keys) != len(set(keys)):
                raise SystemExit(f"Enumwaarden van {cap_id} vallen samen na omzetten: {keys}")
            entry["values"] = values
        result[cap_id] = entry
    return eigen_teksten.apply_to_capabilities(result, driver.name)


def entity_key(cap_id: str) -> str:
    return cap_id.replace(".", "_")


# Instelbare capabilities worden bedienbaar: getal → number, keuze → select, aan/uit → switch.
# Moet gelijk blijven aan platform_of() in custom_components/adlar_heatpump/entity.py.
SETABLE_PLATFORMS = {"number": "number", "enum": "select", "boolean": "switch"}
PLATFORMS = ("sensor", "binary_sensor", "number", "select", "switch")


def platform(entry: dict) -> str:
    if entry.get("setable") and entry["type"] in SETABLE_PLATFORMS:
        return SETABLE_PLATFORMS[entry["type"]]
    return "binary_sensor" if entry["type"] == "boolean" else "sensor"


def translation_item(entry: dict, lang: str) -> dict:
    item = {"name": entry["title"][lang]}
    if entry["type"] == "enum":
        item["state"] = {v["option"]: v["title"][lang] for v in entry["values"]}
    if attributes := eigen_teksten.STATE_ATTRIBUTES.get(entry["id"]):
        item["state_attributes"] = {
            key: {"name": texts["name"][lang], "state": {value: title[lang] for value, title in texts["state"].items()}}
            for key, texts in attributes.items()}
    return item


def add_translation_keys(modbus: dict, **others: dict) -> None:
    """Vertaalsleutel per capability. Home Assistant vertaalt entiteiten per sleutel voor de hele koppeling; heeft een
    capability van een andere driver een andere tekst dan dezelfde capability van Modbus, dan krijgt ze de naam van
    die driver ervoor (``tuya_``, ``aurora3_``)."""
    for entry in modbus.values():
        entry["translationKey"] = entity_key(entry["id"])
    for prefix, table in others.items():
        for cap_id, entry in table.items():
            other = modbus.get(cap_id)
            same = other is None or (platform(other) == platform(entry) and all(
                translation_item(other, lang) == translation_item(entry, lang) for lang in LANGUAGES))
            entry["translationKey"] = entity_key(cap_id) if same else f"{prefix}_{entity_key(cap_id)}"


def write_translations(*tables: dict) -> None:
    for lang in LANGUAGES:
        path = COMPONENT / "translations" / f"{lang}.json"
        data = json.loads(path.read_text()) if path.exists() else {}
        entity: dict = {name: {} for name in PLATFORMS}
        for capabilities in tables:
            for entry in capabilities.values():
                entity[platform(entry)].setdefault(entry["translationKey"], translation_item(entry, lang))
        data["entity"] = entity
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def main() -> None:
    capabilities = build()
    tuya = build(TUYA_DRIVER, dynamic=tuya_diagnostic_capabilities(), internal=[])
    aurora3_internal = internal_power_capabilities(AURORA3_DRIVER)
    aurora3 = build(AURORA3_DRIVER, dynamic=aurora3_internal, internal=aurora3_internal)
    add_translation_keys(capabilities, tuya=tuya, aurora3=aurora3)
    commit = (ROOT / "tools" / "HOOFDREPO_VERSIE").read_text().strip()
    DST.parent.mkdir(parents=True, exist_ok=True)
    DST.write_text("\n".join([
        '"""Capability-definities van de Modbus-driver. GEGENEREERD door tools/generate_capabilities.py — niet met de hand wijzigen.',
        "",
        f"Bron: hoofdrepo {commit}, drivers/intelligent-heatpump-modbus en .homeycompose/capabilities.",
        '"""',
        "# ruff: noqa",
        "",
        f"CAPABILITIES = {pprint.pformat(capabilities, width=110, sort_dicts=False)}",
        "",
    ]))
    own_source = runpy.run_path(str(COMPONENT / "homey" / "own_capabilities.py"))
    own = {**own_source["OWN_CAPABILITIES"], **own_source["OWN_MODBUS_CAPABILITIES"],
           **own_source["OWN_AURORA2_CAPABILITIES"]}
    if double := own.keys() & (capabilities.keys() | tuya.keys() | aurora3.keys()):
        raise SystemExit(f"Deze eigen capabilities bestaan nu ook in de app: {sorted(double)}")
    write_translations(capabilities, tuya, aurora3, own)
    print(f"{len(capabilities)} capabilities")

    TUYA_DST.write_text("\n".join([
        '"""Capability-definities van de Tuya-driver. GEGENEREERD door tools/generate_capabilities.py — niet met de hand wijzigen.',
        "",
        f"Bron: hoofdrepo {commit}, drivers/intelligent-heat-pump en .homeycompose/capabilities.",
        '"""',
        "# ruff: noqa",
        "",
        f"CAPABILITIES = {pprint.pformat(tuya, width=110, sort_dicts=False)}",
        "",
    ]))
    print(f"{len(tuya)} Tuya-capabilities, waarvan "
          f"{sum(e['translationKey'].startswith('tuya_') for e in tuya.values())} met een eigen vertaalsleutel")

    AURORA3_DST.parent.mkdir(parents=True, exist_ok=True)
    AURORA3_DST.write_text("\n".join([
        '"""Capability-definities van de Aurora III-driver. GEGENEREERD door tools/generate_capabilities.py — niet met de hand '
        'wijzigen.',
        "",
        f"Bron: hoofdrepo {commit}, drivers/intelligent-heatpump-aurora3 en .homeycompose/capabilities.",
        '"""',
        "# ruff: noqa",
        "",
        f"CAPABILITIES = {pprint.pformat(aurora3, width=110, sort_dicts=False)}",
        "",
    ]))
    print(f"{len(aurora3)} Aurora III-capabilities, waarvan "
          f"{sum(e['translationKey'].startswith('aurora3_') for e in aurora3.values())} met een eigen vertaalsleutel")


if __name__ == "__main__":
    main()
