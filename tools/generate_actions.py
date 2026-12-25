"""Schrijft de invoeracties (besluit D in docs/plan.md) naar services.yaml en de vertalingen.

Bron (via tools/hoofdrepo.sh in build/hoofdrepo): .homeycompose/flow/actions/<id>_modbus.json. De naam van de actie
is het id van de kaart zonder ``_modbus``; titel, toelichting en argumenten komen uit de kaart.

Uitvoeren vanuit de repo-root:
    python3 tools/generate_actions.py
"""
import json
import re
from pathlib import Path

import eigen_teksten

ROOT = Path(__file__).resolve().parent.parent
CARDS = ROOT / "build" / "hoofdrepo" / ".homeycompose" / "flow" / "actions"
COMPONENT = ROOT / "custom_components" / "adlar_heatpump"
SERVICES_YAML = COMPONENT / "services.yaml"
LANGUAGES = ("en", "nl", "de", "fr")

ACTIONS = (
    "receive_external_power_data",
    "receive_external_flow_data",
    "receive_external_ambient_data",
    "receive_external_indoor_temperature",
    "receive_external_energy_prices",
    "receive_external_wind_data",
    "receive_external_solar_power",
    "receive_external_solar_radiation",
    "set_desired_indoor_temperature",
)

# Vaste tekst die Home Assistant als placeholder zou lezen (accolades); services.DESCRIPTION_PLACEHOLDERS vult hem in.
PLACEHOLDERS = {'{"0":0.11,"1":0.10,...}': "{prices_object}"}

BEGIN = "# >>> invoeracties: GEGENEREERD door tools/generate_actions.py — niet met de hand wijzigen"
END = "# <<< invoeracties"


def localized(value, lang: str) -> str:
    """Tekst in een taal zonder spaties aan begin en eind, met de vaste JSON-voorbeelden als placeholder."""
    if not value:
        return ""
    text = (value if isinstance(value, str) else value.get(lang) or value.get("en") or "").strip()
    for literal, placeholder in PLACEHOLDERS.items():
        text = text.replace(literal, placeholder)
    return text


def card(action: str) -> dict:
    return eigen_teksten.apply_to_action(action, json.loads((CARDS / f"{action}_modbus.json").read_text()))


def args(definition: dict) -> list[dict]:
    return [a for a in definition.get("args", []) if a["type"] != "device"]


def yaml_number(value) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def write_yaml() -> None:
    lines = [BEGIN]
    for action in ACTIONS:
        lines += [f"{action}:", "  fields:", "    config_entry_id: *entry"]
        for arg in args(card(action)):
            lines += [f"    {arg['name']}:", "      required: true", "      selector:"]
            if arg["type"] in ("number", "range"):
                lines += ["        number:", f"          min: {yaml_number(arg['min'])}",
                          f"          max: {yaml_number(arg['max'])}",
                          f"          step: {yaml_number(arg.get('step', 1))}", "          mode: box"]
            else:
                multiline = "true" if arg["name"] == "prices_json" else "false"
                lines += ["        text:", f"          multiline: {multiline}"]
    lines.append(END)
    block = "\n".join(lines)
    text = SERVICES_YAML.read_text()
    if BEGIN in text:
        text = re.sub(re.escape(BEGIN) + r".*?" + re.escape(END), lambda _: block, text, flags=re.S)
    else:
        text = text.rstrip("\n") + "\n\n" + block
    SERVICES_YAML.write_text(text.rstrip("\n") + "\n")


def write_translations() -> None:
    for lang in LANGUAGES:
        path = COMPONENT / "translations" / f"{lang}.json"
        data = json.loads(path.read_text())
        services = data.setdefault("services", {})
        entry_field = services["set_diy_heating_curve"]["fields"]["config_entry_id"]
        for action in ACTIONS:
            definition = card(action)
            fields = {"config_entry_id": entry_field}
            for arg in args(definition):
                fields[arg["name"]] = {"name": localized(arg.get("title"), lang) or arg["name"],
                                       "description": localized(arg.get("placeholder"), lang)}
            services[action] = {"name": localized(definition.get("title"), lang),
                                "description": localized(definition.get("hint"), lang), "fields": fields}
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def main() -> None:
    write_yaml()
    write_translations()
    print(f"{len(ACTIONS)} acties")


if __name__ == "__main__":
    main()
