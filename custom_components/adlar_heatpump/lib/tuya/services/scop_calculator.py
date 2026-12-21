"""lib/tuya/services/scop-calculator.ts: de code is gelijk aan de Modbus-versie (alleen het type van `method` mist
`power_estimation`, tests/test_tuya_shared_sources.py); de constanten zijn die van Tuya (in SCOP_METHOD_WEIGHTS
ontbreekt `power_estimation`)."""
from __future__ import annotations

from typing import Any

from ...modbus.services.scop_calculator import SCOPCalculator as _ModbusSCOPCalculator
from ..constants_data import DEVICE_CONSTANTS


class SCOPCalculator(_ModbusSCOPCalculator):
    constants: dict[str, Any] = DEVICE_CONSTANTS


__all__ = ["SCOPCalculator"]
