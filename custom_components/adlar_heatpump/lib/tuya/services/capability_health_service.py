"""Port van lib/tuya/services/capability-health-service.ts: hoe vers de waarden van de capabilities zijn.

Kopie van de Modbus-port met de verschillen van de hoofdrepo: `adlar_hotwater` (in plaats van
`target_temperature.dhw`) is bediening, en de categorieën temperatuur, toestanden en efficiëntie volgen ook hun
instelling `flow_*_alerts`. In de Tuya-driver werkt de coördinator de gezondheid bij voor elke ontvangen DPS.

`capability:health-degraded` komt bij de tiende lege waarde op rij, zoals de hoofdrepo sinds 3.16.2 (daarvoor kwam
die melding nooit).
"""
from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

from ...shared import node_compat
from ...shared.js_compat import js_round
from ..constants_data import DEVICE_CONSTANTS as DC

_EXCLUDED = {"calculated", "external", "monitoring", "building_model", "energy_pricing"}


def _timeout_ms(name: str) -> float:
    value = DC["CAPABILITY_TIMEOUTS"][name]
    return math.inf if value is None else value  # CONTROL: Infinity


class CapabilityHealthService:
    def __init__(self, options: dict[str, Any]) -> None:
        self._device = options["device"]
        self._logger: Callable[..., None] = options.get("logger") or (lambda *args: None)
        self._health: dict[str, dict] = {}
        self._health_check_interval: Any = None
        self._last_health_report: dict | None = None
        self._on_value_changed: Callable[[str, Any], None] | None = None

    def start(self) -> None:
        self._logger("CapabilityHealthService: Starting health monitoring")
        self._initialize_capability_health()
        self._start_health_check_interval()
        self._on_value_changed = self.update_capability_health
        self._device.on("capability_value_changed", self._on_value_changed)

    def stop(self) -> None:
        self._logger("CapabilityHealthService: Stopping health monitoring")
        if self._health_check_interval:
            self._device.homey.clear_interval(self._health_check_interval)
            self._health_check_interval = None
        if self._on_value_changed:
            self._device.off("capability_value_changed", self._on_value_changed)
            self._on_value_changed = None

    def _initialize_capability_health(self) -> None:
        capabilities = self._device.get_capabilities()
        now = node_compat.now_ms()
        for capability in capabilities:
            value = self._device.get_capability_value(capability)
            healthy = value is not None
            self._health[capability] = {"capability": capability, "isHealthy": healthy, "lastUpdated": now,
                                        "nullCount": 0 if healthy else 1, "lastValue": value,
                                        "category": self._get_capability_category(capability)}
        self._logger("CapabilityHealthService: Initialized health monitoring for capabilities", len(capabilities))

    def update_capability_health(self, capability: str, value: Any) -> None:
        now = node_compat.now_ms()
        healthy = value is not None
        data = self._health.get(capability)
        if data is None:
            data = {"capability": capability, "isHealthy": healthy, "lastUpdated": now,
                    "nullCount": 0 if healthy else 1, "lastValue": value,
                    "category": self._get_capability_category(capability)}
        else:
            data["isHealthy"] = healthy
            data["lastUpdated"] = now
            data["lastValue"] = value
            if not healthy:
                data["nullCount"] += 1
                # Bij het bereiken van de drempel (3.16.2)
                if data["nullCount"] == DC["NULL_THRESHOLD"]:
                    self._logger(f"CapabilityHealthService: Capability {capability} became unhealthy "
                                 f"({data['nullCount']} null values)")
                    self._device.emit("capability:health-degraded", {"capability": capability, "healthData": data})
            else:
                if data["nullCount"] > 0:
                    self._logger(f"CapabilityHealthService: Capability {capability} recovered "
                                 f"(was {data['nullCount']} null values)")
                    self._device.emit("capability:health-recovered", {"capability": capability, "healthData": data})
                data["nullCount"] = 0
        self._health[capability] = data

    @staticmethod
    def _get_capability_category(capability: str) -> str:
        if "cop" in capability or "scop" in capability:
            return "calculated"
        if capability.startswith("adlar_external_"):
            return "external"
        if capability.startswith("adlar_connection_") or capability == "adlar_daily_disconnect_count":
            return "monitoring"
        if capability.startswith("adlar_building_"):
            return "building_model"
        if capability.startswith("adlar_energy_"):
            return "energy_pricing"
        if capability.startswith("measure_temperature"):
            return "temperature"
        if capability.startswith("measure_voltage"):
            return "voltage"
        if capability.startswith("measure_current"):
            return "current"
        if "power" in capability or "energy" in capability:
            return "power"
        if "pulse_steps" in capability:
            return "pulseSteps"
        if capability.startswith("adlar_state"):
            return "states"
        return "other"

    def _start_health_check_interval(self) -> None:
        self._health_check_interval = self._device.homey.set_interval(self._perform_health_check,
                                                                      DC["HEALTH_CHECK_INTERVAL_MS"])
        self._logger("CapabilityHealthService: Started health check interval")

    def _perform_health_check(self) -> None:
        now = node_compat.now_ms()
        changes = 0
        for capability, data in self._health.items():
            if data["category"] in _EXCLUDED:
                continue
            since = now - data["lastUpdated"]
            was_healthy = data["isHealthy"]
            timeout = self._get_capability_timeout(capability)
            if since > timeout:
                if data["isHealthy"]:
                    data["isHealthy"] = False
                    changes += 1
                    self._logger(f"CapabilityHealthService: Capability {capability} marked as stale "
                                 f"({js_round(since / 1000)}s since update, timeout: {js_round(timeout / 1000)}s)")
                    self._device.emit("capability:health-stale",
                                      {"capability": capability, "healthData": data, "timeSinceUpdate": since})
            elif not was_healthy and data["lastValue"] is not None:
                data["isHealthy"] = True
                data["nullCount"] = 0
                changes += 1
                self._logger(f"CapabilityHealthService: Capability {capability} recovered from stale state")
                self._device.emit("capability:health-recovered", {"capability": capability, "healthData": data})
        if changes > 0:
            self.generate_health_report()

    @staticmethod
    def _get_capability_timeout(capability: str) -> float:
        if (capability in ("onoff", "target_temperature", "dim", "adlar_hotwater")
                or capability.startswith("adlar_enum_") or capability.startswith("adlar_picker_")):
            return _timeout_ms("CONTROL")
        if (capability in ("adlar_connection_status", "adlar_connection_active", "adlar_fault")
                or capability.startswith("adlar_state_") or capability.startswith("adlar_sensor_")):
            return _timeout_ms("STATUS")
        return _timeout_ms("SENSOR")

    def _is_category_enabled(self, category: str) -> bool:
        get = self._device.get_setting
        enable_power = get("enable_power_measurements")
        enable_power = True if enable_power is None else enable_power
        enable_cop = get("cop_calculation_enabled") is not False
        if category == "temperature":
            return (get("flow_temperature_alerts") or "auto") != "disabled"
        if category in ("voltage", "current", "power"):
            if not enable_power:
                return False
            key = {"voltage": "flow_voltage_alerts", "current": "flow_current_alerts", "power": "flow_power_alerts"}
            return (get(key[category]) or "auto") != "disabled"
        if category == "efficiency":
            if not enable_cop:
                return False
            return (get("flow_efficiency_alerts") or "auto") != "disabled"
        if category in ("calculated", "external"):
            return True
        if category == "pulseSteps":
            return (get("flow_pulse_steps_alerts") or "auto") != "disabled"
        if category == "states":
            return (get("flow_state_alerts") or "auto") != "disabled"
        return True

    def generate_health_report(self) -> dict:
        now = node_compat.now_ms()
        categories: dict[str, list[dict]] = {}
        total = healthy = unhealthy = null = 0
        for data in self._health.values():
            category = data["category"]
            if category in _EXCLUDED:
                continue
            if not self._is_category_enabled(category):
                self._logger(f"CapabilityHealthService: Excluding disabled category '{category}' from health report")
                continue
            total += 1
            if data["isHealthy"]:
                healthy += 1
            else:
                unhealthy += 1
                if data["nullCount"] > 0:
                    null += 1
            categories.setdefault(category, []).append(dict(data))
        share = healthy / total if total > 0 else 1
        overall = "healthy" if share >= 0.9 else ("degraded" if share >= 0.7 else "critical")
        report = {"timestamp": now, "totalCapabilities": total, "healthyCapabilities": healthy,
                  "unhealthyCapabilities": unhealthy, "nullCapabilities": null, "categories": categories,
                  "overall": overall}
        self._last_health_report = report
        self._logger("CapabilityHealthService: Health report generated (DPS-only, settings-aware)",
                     {"overall": overall, "healthy": healthy, "total": total,
                      "percentage": f"{js_round(share * 100)}%"})
        self._device.emit("capability:health-report", report)
        return report

    async def detect_capabilities_with_data(self) -> list[str]:
        now = node_compat.now_ms()
        result = []
        for capability, data in self._health.items():
            if data["category"] in _EXCLUDED or not self._is_category_enabled(data["category"]):
                continue
            recent = now - data["lastUpdated"] < self._get_capability_timeout(capability)
            if recent and data["lastValue"] is not None and data["nullCount"] < DC["NULL_THRESHOLD"]:
                result.append(capability)
        self._logger("CapabilityHealthService: Detected capabilities with healthy data (DPS-only, settings-aware)",
                     len(result))
        return result

    def get_capability_health(self, capability: str) -> dict | None:
        return self._health.get(capability)

    def get_last_health_report(self) -> dict | None:
        return self._last_health_report

    def is_capability_healthy(self, capability: str) -> bool:
        data = self._health.get(capability)
        return bool(data and data["isHealthy"])

    def get_critical_conditions(self) -> list[dict]:
        now = node_compat.now_ms()
        conditions = []
        for capability, data in self._health.items():
            since = now - data["lastUpdated"]
            timeout = self._get_capability_timeout(capability)
            if timeout == math.inf:
                continue
            if since > timeout * 2:
                conditions.append({"capability": capability, "condition": f"No data for {js_round(since / 60000)} minutes",
                                   "severity": "critical"})
            elif data["nullCount"] >= DC["NULL_THRESHOLD"]:
                conditions.append({"capability": capability,
                                   "condition": f"{data['nullCount']} consecutive null values", "severity": "warning"})
            elif since > timeout:
                conditions.append({"capability": capability, "condition": f"Stale data ({js_round(since / 1000)}s old)",
                                   "severity": "warning"})
        return conditions

    def generate_diagnostics_report(self) -> dict:
        report = self.generate_health_report()
        return {**report, "criticalConditions": self.get_critical_conditions(),
                "capabilityDetails": dict(self._health),
                "diagnosticInfo": {"healthCheckInterval": DC["HEALTH_CHECK_INTERVAL_MS"],
                                   "capabilityTimeouts": DC["CAPABILITY_TIMEOUTS"],
                                   "nullThreshold": DC["NULL_THRESHOLD"], "generatedAt": node_compat.iso_string()}}

    def destroy(self) -> None:
        self.stop()
        self._health.clear()
        self._last_health_report = None
        self._logger("CapabilityHealthService: Service destroyed")
