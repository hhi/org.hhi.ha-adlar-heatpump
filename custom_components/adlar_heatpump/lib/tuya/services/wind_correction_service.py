"""lib/tuya/services/wind-correction-service.ts is gelijk aan de Modbus-versie (tests/test_tuya_shared_sources.py)."""
from ...modbus.services.wind_correction_service import WindCorrectionService, wind_correction_for, wind_sensitivity_from

__all__ = ["WindCorrectionService", "wind_correction_for", "wind_sensitivity_from"]
