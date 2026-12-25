"""Bewaakt de Aurora III-modules die naar de Modbus-port of lib/shared verwijzen (docs/plan.md, fase 8).

In de hoofdrepo zijn deze bestanden van `lib/aurora3` gelijk aan hun tegenhanger, of ze verschillen op bekende
punten die de port als subklasse of instelling overneemt. Verandert een van beide na het bijwerken van de hoofdrepo
(`sh tools/hoofdrepo.sh`), dan faalt deze test: kijk dan opnieuw of de verwijzing nog klopt. Zonder `build/hoofdrepo`
wordt de test overgeslagen.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parent.parent / "build" / "hoofdrepo" / "lib"

# Letterlijk gelijk aan de Modbus-versie
EQUAL = ("services/building-insights-service.ts",)

# Bekende verschillen: Aurora III-bestand → (tegenhanger, eerste 16 tekens van de SHA-256 van tegenhanger en
# Aurora III-bestand, wat verschilt)
KNOWN = {
    "services/energy-tracking-service.ts": (
        "modbus/services/energy-tracking-service.ts", ("2a31c8aa5f77bbb9", "0b5d2900b786d892"),
        "importpad van de EnergyPriceOptimizer"),
    "services/performance-report-service.ts": (
        "modbus/services/performance-report-service.ts", ("4508d6098d1c5185", "4db469442d14c0eb"),
        "geen druk- en condensortemperaturen"),
    "services/scop-calculator.ts": (
        "modbus/services/scop-calculator.ts", ("6ba470e02a8e3424", "70804e3f88ac19f2"),
        "geen refrigerant_circuit"),
    "services/modbus-cop-service.ts": (
        "modbus/services/modbus-cop-service.ts", ("771d6843c61ecbfd", "18d1117e7eb0c3be"),
        "COP uitgeschakeld wist de capabilities, geen cop_max_threshold, databronnen van Aurora III (ventilator in RPM)"),
    "services/building-model-service.ts": (
        "modbus/services/building-model-service.ts", ("c62d022cd72f7847", "1ee859d7d8599cc4"),
        "moduscapability en -waarden, tapwaterpoort, afgiftevertraging zonder modus"),
    "services/capability-health-service.ts": (
        "modbus/services/capability-health-service.ts", ("91a2003b7b5f791f", "1741a86b8020d187"),
        "adlar_mode_aurora3 als bediening, categorieën zonder flow_*_alerts"),
    "services/modbus-connection-service.ts": (
        "modbus/services/modbus-connection-service.ts", ("77b962b943100732", "2c00e05268ed97fb"),
        "set_feature, FC04, geen parameterbanken en stooklijnen, timeoutMs, logregel"),
    "services/cop-calculator.ts": (
        "shared/services/cop-calculator.ts", ("b53ed5a6b7ed26af", "2ad6e6d0430868e0"),
        "geen methode refrigerant_circuit, hulpfunctie waterDeltaT, constanten van Aurora III"),
    "services/adaptive-control-service.ts": (
        "modbus/services/adaptive-control-service.ts", ("923fd9432ecb0328", "a62da25eeed120a7"),
        "gebouwmodel van Aurora III, geen vaste en DIY-stooklijnen, logregel 4-2107, geen schrijfherkomst"),
    "services/snapshot-trigger-service.ts": (
        "modbus/services/snapshot-trigger-service.ts", ("7a41931b4c8fb856", "80674cbac04024a8"),
        "kopie: _aurora3-kaarten, sensoren en modi van Aurora III, geen werkmodus, debiet in L/min"),
    "services/flow-card-manager-service.ts": (
        "modbus/services/flow-card-manager-service.ts", ("aae05986106aceb6", "22e2b9526b36f47d"),
        "kopie: _aurora3-kaarten, eigen acties en voorwaarden, strikte drempel, geen schrijfherkomst"),
    "services/service-coordinator.ts": (
        "modbus/services/service-coordinator.ts", ("b66e643bb53f33cc", "711756576b4823ad"),
        "services van Aurora III, medium-momentopname, setpoint 4-2107, Reg 67, geen DIY en ontdooitellers"),
}

pytestmark = pytest.mark.skipif(not LIB.is_dir(), reason="build/hoofdrepo ontbreekt (sh tools/hoofdrepo.sh)")


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


@pytest.mark.parametrize("name", EQUAL)
def test_equal_to_modbus(name: str) -> None:
    assert (LIB / "aurora3" / name).read_bytes() == (LIB / "modbus" / name).read_bytes(), \
        f"{name} verschilt nu tussen Aurora III en Modbus: lib/aurora3 verwijst naar de Modbus-port"


@pytest.mark.parametrize("name", sorted(KNOWN))
def test_known_differences_unchanged(name: str) -> None:
    counterpart, digests, what = KNOWN[name]
    assert (_digest(LIB / counterpart), _digest(LIB / "aurora3" / name)) == digests, \
        f"{name} of {counterpart} is veranderd (bekend verschil: {what}): controleer de Aurora III-verwijzing"
