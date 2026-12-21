"""Schrijft de data van de registerkaart van de hoofdrepo naar Python.

Bron: lib/modbus/protocol/adlar-modbus-registers.ts en lib/aurora3/protocol/adlar3-modbus-registers.ts (via
tools/dump_registers.ts).
Uitvoeren vanuit de repo-root:
    sh tools/hoofdrepo.sh
    node tools/dump_registers.ts > build/registers.json
    node --import ./tools/ts_register.mjs tools/dump_registers.ts aurora3 > build/registers3.json
    python3 tools/generate_registers.py
"""
import json
import pprint
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAPS = [
    (ROOT / "build" / "registers.json", "lib/modbus/protocol/adlar-modbus-registers.ts",
     ROOT / "custom_components/adlar_heatpump/lib/modbus/protocol/adlar_modbus_registers_data.py"),
    (ROOT / "build" / "registers3.json", "lib/aurora3/protocol/adlar3-modbus-registers.ts",
     ROOT / "custom_components/adlar_heatpump/lib/aurora3/protocol/adlar3_modbus_registers_data.py"),
]


def convert(value):
    if isinstance(value, dict):
        if set(value) == {"__set__"}:
            return frozenset(value["__set__"])
        return {(int(k) if k.lstrip("-").isdigit() else k): convert(v) for k, v in value.items()}
    if isinstance(value, list):
        return [convert(v) for v in value]
    return value


def write(src: Path, source: str, dst: Path) -> None:
    data = json.loads(src.read_text())
    commit = (ROOT / "tools" / "HOOFDREPO_VERSIE").read_text().strip()
    lines = [
        '"""Data van de registerkaart. GEGENEREERD door tools/generate_registers.py — niet met de hand wijzigen.',
        "",
        f"Bron: hoofdrepo {commit}, {source}.",
        '"""',
        "# ruff: noqa",
        "",
    ]
    for name in sorted(data):
        lines.append(f"{name} = {pprint.pformat(convert(data[name]), width=110, sort_dicts=False)}")
        lines.append("")
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text("\n".join(lines))
    print(f"{len(data)} constanten → {dst.relative_to(ROOT)}")


def main() -> None:
    for src, source, dst in MAPS:
        write(src, source, dst)


if __name__ == "__main__":
    main()
