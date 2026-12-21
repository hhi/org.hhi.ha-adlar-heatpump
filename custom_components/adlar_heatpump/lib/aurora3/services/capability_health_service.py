"""Port van lib/aurora3/services/capability-health-service.ts: subklasse van de Modbus-port met de verschillen van de
hoofdrepo:
  - Bedieningscapabilities: `adlar_mode_aurora3` in plaats van alle `adlar_enum_*`.
  - Categorieën: spanning, stroom en vermogen volgen alleen `enable_power_measurements`, efficiëntie alleen
    `cop_calculation_enabled`; de instellingen `flow_*_alerts` bestaan bij Aurora III niet.
De constanten (CAPABILITY_TIMEOUTS, NULL_THRESHOLD, HEALTH_CHECK_INTERVAL_MS) zijn in beide drivers gelijk.
"""
from __future__ import annotations

from ...modbus.services.capability_health_service import CapabilityHealthService as _ModbusCapabilityHealthService
from ...modbus.services.capability_health_service import _timeout_ms


class CapabilityHealthService(_ModbusCapabilityHealthService):
    @staticmethod
    def _get_capability_timeout(capability: str) -> float:
        if (capability in ("onoff", "target_temperature", "dim", "adlar_mode_aurora3", "target_temperature.dhw")
                or capability.startswith("adlar_picker_")):
            return _timeout_ms("CONTROL")
        if (capability in ("adlar_connection_status", "adlar_connection_active", "adlar_fault")
                or capability.startswith("adlar_state_") or capability.startswith("adlar_sensor_")):
            return _timeout_ms("STATUS")
        return _timeout_ms("SENSOR")

    def _is_category_enabled(self, category: str) -> bool:
        get = self._device.get_setting
        enable_power = get("enable_power_measurements")
        enable_power = True if enable_power is None else enable_power
        if category in ("voltage", "current", "power"):
            return enable_power
        if category == "efficiency":
            return get("cop_calculation_enabled") is not False
        return True


__all__ = ["CapabilityHealthService"]
