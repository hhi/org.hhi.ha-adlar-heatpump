"""DPS-mapping en DeviceConstants van de Tuya-driver van de hoofdrepo als Python-modules.

Eerst:
  node --import ./tools/ts_register.mjs tools/dump_constants.ts > build/constants.json
  node --import ./tools/ts_register.mjs tools/dump_tuya.ts > build/tuya_mapping.json
Schrijft custom_components/adlar_heatpump/lib/tuya/constants_data.py en
custom_components/adlar_heatpump/lib/tuya/definitions/adlar_mapping_data.py.
"""
from __future__ import annotations

import json
import pprint
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TUYA = ROOT / "custom_components" / "adlar_heatpump" / "lib" / "tuya"


def _int_keys(data: dict) -> dict:
    # JSON kent alleen tekstsleutels; DPS-nummers zijn in de hoofdrepo getallen
    return {int(key): value for key, value in data.items()}


def dp_model_scales() -> dict[int, int]:
    """De "scale" per DP uit het Tuya-DP-model (docs/Heatpump specs/DPsettings2one.csv), alleen scale > 0.

    Zoals scalesFromSpec in test/unit/dps-scale.test.js van de hoofdrepo.
    """
    csv = (ROOT / "build" / "hoofdrepo" / "docs" / "Heatpump specs" / "DPsettings2one.csv").read_text("utf-8")
    scales: dict[int, int] = {}
    dp = None
    for line in csv.splitlines():
        if match := re.match(r"^(\d+);", line):
            dp = int(match[1])
        scale = re.search(r'"scale"+:\s*(\d+)', line)
        if scale and dp is not None and int(scale[1]) > 0:
            scales[dp] = int(scale[1])
    return scales


def main() -> None:
    commit = (ROOT / "tools" / "HOOFDREPO_VERSIE").read_text().strip()
    constants = json.loads((ROOT / "build" / "constants.json").read_text())["tuya"]
    mapping = json.loads((ROOT / "build" / "tuya_mapping.json").read_text())
    (TUYA / "definitions").mkdir(parents=True, exist_ok=True)

    (TUYA / "constants_data.py").write_text(
        f'"""Gegenereerd door tools/generate_tuya.py uit lib/tuya/constants.ts van de hoofdrepo ({commit}). '
        'Niet met de hand wijzigen."""\n'
        f"DEVICE_CONSTANTS = {pprint.pformat(constants, width=110, sort_dicts=False)}\n")

    fields = {
        "CAPABILITIES": mapping["capabilities"],
        "CUSTOM_CAPABILITIES": mapping["customCapabilities"],
        "ADLAR_CAPABILITIES": mapping["adlarCapabilities"],
        "ALL_CAPABILITIES": mapping["allCapabilities"],
        "ALL_ARRAYS_SWAPPED": _int_keys(mapping["allArraysSwapped"]),
        "DPS_TO_CAPABILITIES": _int_keys(mapping["dpsToCapabilities"]),
        "DPS_SCALES": _int_keys(mapping["dpsScales"]),
        "DPS": mapping["dps"],
        # Niet uit de mapping maar uit het DP-model, voor de test die beide vergelijkt
        "DP_MODEL_SCALES": dp_model_scales(),
    }
    body = "".join(f"{name} = {pprint.pformat(value, width=110, sort_dicts=False)}\n" for name, value in fields.items())
    (TUYA / "definitions" / "adlar_mapping_data.py").write_text(
        f'"""Gegenereerd door tools/generate_tuya.py uit lib/tuya/definitions/adlar-mapping.ts van de hoofdrepo '
        f'({commit}). Niet met de hand wijzigen."""\n{body}')
    print(f"{len(constants)} constanten, {len(mapping['allCapabilities'])} capabilities, {len(mapping['dps'])} DPS")


if __name__ == "__main__":
    main()
