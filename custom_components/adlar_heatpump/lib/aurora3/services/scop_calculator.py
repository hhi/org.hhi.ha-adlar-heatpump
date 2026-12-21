"""lib/aurora3/services/scop-calculator.ts: gelijk aan de Modbus-versie, zonder de methode `refrigerant_circuit`
(in het type van `method` en in de methoden van hoge kwaliteit, tests/test_aurora3_shared_sources.py). De constanten
zijn die van Aurora III (in SCOP_METHOD_WEIGHTS ontbreekt `refrigerant_circuit`)."""
from __future__ import annotations

from typing import Any

from ...modbus.services.scop_calculator import SCOPCalculator as _ModbusSCOPCalculator
from ..constants_data import DEVICE_CONSTANTS


class SCOPCalculator(_ModbusSCOPCalculator):
    constants: dict[str, Any] = DEVICE_CONSTANTS
    high_quality_methods: tuple[str, ...] = ("direct_thermal", "power_module", "carnot_estimation")


__all__ = ["SCOPCalculator"]
