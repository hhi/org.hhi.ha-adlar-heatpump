"""Bewaakt de Tuya-modules die naar de Modbus-port verwijzen (docs/plan.md, fase 7).

In de hoofdrepo zijn deze bestanden van `lib/tuya` gelijk aan die van `lib/modbus`, of ze verschillen alleen in
commentaar, typen of de opmaak van een logregel. Verandert een van beide na het bijwerken van de hoofdrepo
(`sh tools/hoofdrepo.sh`), dan faalt deze test: kijk dan opnieuw of de verwijzing nog klopt of dat Tuya een eigen
kopie nodig heeft. Zonder `build/hoofdrepo` wordt de test overgeslagen.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parent.parent / "build" / "hoofdrepo" / "lib"

# Letterlijk gelijk in beide drivers
EQUAL = ("adaptive/cop-optimizer.ts", "services/building-insights-service.ts", "services/wind-correction-service.ts")

# Alleen anders in commentaar, typen of logopmaak: (Modbus, Tuya), de eerste 16 tekens van de SHA-256
KNOWN = {
    "adaptive/heating-controller.ts": ("6e1cced16d25f4c7", "0387e93fa11701bd"),
    "adaptive/weighted-decision-maker.ts": ("187b652ec1e60f9c", "b201455bea6c1fae"),
    "adaptive/energy-price-optimizer.ts": ("091092383f95108f", "4fc45de3f72ee9ba"),
    "services/scop-calculator.ts": ("6ba470e02a8e3424", "86e9d9ef498bcf6e"),
}

pytestmark = pytest.mark.skipif(not LIB.is_dir(), reason="build/hoofdrepo ontbreekt (sh tools/hoofdrepo.sh)")


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


@pytest.mark.parametrize("name", EQUAL)
def test_equal_in_both_drivers(name: str) -> None:
    assert (LIB / "tuya" / name).read_bytes() == (LIB / "modbus" / name).read_bytes(), \
        f"{name} verschilt nu tussen Tuya en Modbus: lib/tuya verwijst naar de Modbus-port"


@pytest.mark.parametrize("name", sorted(KNOWN))
def test_known_differences_unchanged(name: str) -> None:
    assert (_digest(LIB / "modbus" / name), _digest(LIB / "tuya" / name)) == KNOWN[name], \
        f"{name} is veranderd: controleer of de Tuya-verwijzing naar de Modbus-port nog klopt"
