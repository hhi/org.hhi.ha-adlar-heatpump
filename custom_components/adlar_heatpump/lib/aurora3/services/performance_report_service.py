"""lib/aurora3/services/performance-report-service.ts: gelijk aan de Modbus-versie, maar de Aurora III heeft geen
verzadigingstemperaturen van hoge en lage druk en geen condensortemperatuur (die capabilities zijn null,
tests/test_aurora3_shared_sources.py)."""
from __future__ import annotations

from ...modbus.services.performance_report_service import CAPS as _MODBUS_CAPS
from ...modbus.services.performance_report_service import PerformanceReportService as _ModbusPerformanceReportService

CAPS: dict[str, str | None] = {**_MODBUS_CAPS, "highPressureSat": None, "lowPressureSat": None, "condenser": None}


class PerformanceReportService(_ModbusPerformanceReportService):
    caps = CAPS


__all__ = ["CAPS", "PerformanceReportService"]
