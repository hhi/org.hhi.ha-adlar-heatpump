"""DeviceConstants van de Modbus-driver van de hoofdrepo als Python-module.

Eerst: node --import ./tools/ts_register.mjs tools/dump_constants.ts > build/constants.json
Schrijft custom_components/adlar_heatpump/lib/modbus/constants_data.py en, uit lib/aurora3/constants.ts,
lib/aurora3/constants_data.py. De COP-calculator (lib/shared) importeert
in de hoofdrepo de constanten van de Tuya-driver, net als de ontdooileerder en de weerprognose; de gebruikte
waarden zijn gelijk aan die van Modbus, dat controleert dit script.
"""
from __future__ import annotations

import json
import pprint
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "custom_components" / "adlar_heatpump" / "lib"
TARGET = LIB / "modbus" / "constants_data.py"
TARGET_AURORA3 = LIB / "aurora3" / "constants_data.py"
COP_KEYS = ("WATER_SPECIFIC_HEAT_CAPACITY", "CELSIUS_TO_KELVIN", "CARNOT_EFFICIENCY", "COP_RANGES",
            "POWER_ESTIMATION", "MIN_VALID_COP", "MAX_VALID_COP", "FORECAST_DEFROST", "FORECAST_WIND_EVAPORATOR")
AURORA3_SHARED_KEYS = ("ENERGY_TRACKING_INTERVAL_MS", "EXTERNAL_DATA_TTL_MS")


def main() -> None:
    data = json.loads((ROOT / "build" / "constants.json").read_text())
    modbus, tuya = data["modbus"], data["tuya"]
    different = [key for key in COP_KEYS if modbus.get(key) != tuya.get(key)]
    if different:
        raise SystemExit(f"Gedeelde constanten verschillen tussen Tuya en Modbus: {different}")
    # lib/aurora3 verwijst voor energy-tracking en de COP-waarden naar de Modbus-port
    different = [key for key in (*COP_KEYS, *AURORA3_SHARED_KEYS) if modbus.get(key) != data["aurora3"].get(key)]
    if different:
        raise SystemExit(f"Gedeelde constanten verschillen tussen Aurora III en Modbus: {different}")
    commit = (ROOT / "tools" / "HOOFDREPO_VERSIE").read_text().strip()
    for target, source, values in ((TARGET, "lib/modbus/constants.ts", modbus),
                                   (TARGET_AURORA3, "lib/aurora3/constants.ts", data["aurora3"])):
        target.write_text(
            f'"""Gegenereerd door tools/generate_constants.py uit {source} van de hoofdrepo ({commit}). '
            'Niet met de hand wijzigen."""\n'
            f"DEVICE_CONSTANTS = {pprint.pformat(values, width=110, sort_dicts=False)}\n")
        print(f"{target.relative_to(ROOT)}: {len(values)} constanten")


if __name__ == "__main__":
    main()
