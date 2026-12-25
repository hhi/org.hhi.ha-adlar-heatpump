"""Teksten uit locales/*.json van de hoofdrepo, volledig per taal.

Schrijft custom_components/adlar_heatpump/lib/modbus/protocol/locales_data.py. Homey's ``homey.__`` ziet het
hele locale-bestand (cop_method, scop_status, trend_descriptions, errors, building_model, ...), dus de port
neemt alle secties over in plaats van een selectie, met de eigen teksten uit tools/eigen_teksten.py.
Draai na tools/hoofdrepo.sh.
"""
from __future__ import annotations

import json
from pathlib import Path

import eigen_teksten

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "build" / "hoofdrepo" / "locales"
TARGET = ROOT / "custom_components" / "adlar_heatpump" / "lib" / "modbus" / "protocol" / "locales_data.py"
LANGUAGES = ("en", "nl", "de", "fr")


def main() -> None:
    data = eigen_teksten.apply_to_locales(
        {lang: json.loads((SOURCE / f"{lang}.json").read_text()) for lang in LANGUAGES})
    commit = (ROOT / "tools" / "HOOFDREPO_VERSIE").read_text().strip()
    TARGET.write_text(
        f'"""Gegenereerd door tools/generate_locales.py uit locales/*.json van de hoofdrepo ({commit}). '
        'Niet met de hand wijzigen."""\n'
        f"LOCALES = {json.dumps(data, ensure_ascii=False, indent=4)}\n")
    print(f"{len(LANGUAGES)} talen, {len(data['en'])} secties")


if __name__ == "__main__":
    main()
