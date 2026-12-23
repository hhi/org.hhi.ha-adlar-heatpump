"""De Aurora III-services die subklasse zijn van de Modbus-port of lib/shared: alleen hun verschillen."""
from __future__ import annotations

from custom_components.adlar_heatpump.lib.aurora3.constants_data import DEVICE_CONSTANTS as A3
from custom_components.adlar_heatpump.lib.aurora3.services.cop_calculator import COPCalculator
from custom_components.adlar_heatpump.lib.aurora3.services.performance_report_service import (
    CAPS,
    PerformanceReportService,
)
from custom_components.adlar_heatpump.lib.aurora3.services.scop_calculator import SCOPCalculator
from custom_components.adlar_heatpump.lib.modbus.constants_data import DEVICE_CONSTANTS as MB
from custom_components.adlar_heatpump.lib.modbus.services.scop_calculator import SCOPCalculator as ModbusSCOP
from custom_components.adlar_heatpump.lib.shared.services.cop_calculator import COPCalculator as SharedCOP

REFRIGERANT = {"highPressureTemperature": 45, "lowPressureTemperature": 2, "suctionTemperature": 5,
               "dischargeTemperature": 70, "compressorFrequency": 50, "ambientTemperature": 5,
               "outletTemperature": 35}


def test_constants_differ_only_in_scop_method_weights():
    assert {k for k in set(A3) | set(MB) if A3.get(k) != MB.get(k)} == {"SCOP_METHOD_WEIGHTS"}
    assert "refrigerant_circuit" not in A3["SCOP_METHOD_WEIGHTS"]
    assert "refrigerant_circuit" in MB["SCOP_METHOD_WEIGHTS"]


def test_cop_calculator_has_no_refrigerant_circuit_method():
    assert SharedCOP.calculate_cop(REFRIGERANT)["method"] == "refrigerant_circuit"
    assert COPCalculator.calculate_cop(REFRIGERANT)["method"] == "carnot_estimation"
    forced = COPCalculator.calculate_cop(REFRIGERANT, {"forceMethod": "refrigerant_circuit"})
    assert forced["method"] == "insufficient_data"
    assert forced["diagnosticInfo"]["troubleshootingHint"] == "Invalid COP calculation method: refrigerant_circuit"
    assert "no_refrigerant_circuit_data" not in COPCalculator.calculate_cop({})["diagnosticInfo"]["secondaryIssues"]
    assert "no_refrigerant_circuit_data" in SharedCOP.calculate_cop({})["diagnosticInfo"]["secondaryIssues"]
    assert COPCalculator.get_method_description("refrigerant_circuit") == "Unknown calculation method"
    assert COPCalculator.get_method_description("direct_thermal") == SharedCOP.get_method_description("direct_thermal")


def test_scop_calculator_quality_and_weights_without_refrigerant_circuit():
    daily = {"measurements": [{"cop": 4.0, "method": "refrigerant_circuit", "ambientTemperature": 5},
                              {"cop": 3.0, "method": "direct_thermal", "ambientTemperature": 5}], "totalHours": 2}
    SCOPCalculator._update_daily_summary(daily)
    assert daily["qualityScore"] == 0.5
    weights = A3["SCOP_METHOD_WEIGHTS"]
    assert daily["weightedCOP"] == (4.0 * 0.1 + 3.0 * weights["direct_thermal"]) / (0.1 + weights["direct_thermal"])
    modbus = {"measurements": [dict(m) for m in daily["measurements"]], "totalHours": 2}
    ModbusSCOP._update_daily_summary(modbus)
    assert modbus["qualityScore"] == 1.0


def test_performance_report_has_no_pressure_or_condenser_capabilities():
    assert (CAPS["highPressureSat"], CAPS["lowPressureSat"], CAPS["condenser"]) == (None, None, None)
    assert PerformanceReportService.caps is CAPS
    assert CAPS["outlet"] == "measure_temperature.outlet"


# ── COP-service, gebouwmodel, health en verbinding ─────────────────────────────────────────────────────────────

from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402

from custom_components.adlar_heatpump.lib.aurora3.services.building_model_service import (  # noqa: E402
    BuildingModelService,
)
from custom_components.adlar_heatpump.lib.aurora3.services.capability_health_service import (  # noqa: E402
    CapabilityHealthService,
)
from custom_components.adlar_heatpump.lib.aurora3.services.modbus_connection_service import (  # noqa: E402
    ModbusConnectionConfig,
    ModbusConnectionService,
)
from custom_components.adlar_heatpump.lib.aurora3.services.modbus_cop_service import ModbusCOPService  # noqa: E402


class _Device:
    def __init__(self, settings=None, caps=None):
        self.settings = settings or {}
        self.caps = caps or {}
        self.homey = SimpleNamespace(__=lambda key: key)

    def get_setting(self, key):
        return self.settings.get(key)

    def has_capability(self, cap):
        return cap in self.caps

    def get_capability_value(self, cap):
        return self.caps.get(cap)

    def get_store_value(self, _key):
        return None

    def log(self, *_args):
        pass


def _snapshot(sensors: dict, derived_kw: float = 1.0):
    return SimpleNamespace(
        sensors={k: SimpleNamespace(value=v, unit=u) for k, (v, u) in sensors.items()},
        power=SimpleNamespace(derivedPowerKw=derived_kw),
        status=SimpleNamespace(defrosting=False), control=SimpleNamespace(modeName="Heat"))


def test_cop_service_clears_capabilities_when_disabled():
    service = ModbusCOPService(device=_Device({"cop_calculation_enabled": False}))
    values: dict = {}
    service.process_snapshot(_snapshot({}), values.__setitem__)
    assert values["adlar_cop"] == 0 and values["adlar_cop_trend"] == "disabled"
    assert values["adlar_scop_quality"] == "disabled" and service.get_cop_diagnostic() is None
    assert type(service.scop_calc).__module__.endswith("aurora3.services.scop_calculator")


async def test_cop_service_data_sources_use_aurora3_sensors_and_flow_in_m3h():
    service = ModbusCOPService(device=_Device())
    data = service._gather_device_data_sources(_snapshot({
        "waterFlow": (1.2, "m³/h"), "retourTE1": (30.0, "°C"), "aanvoerTA": (35.0, "°C"), "ambientT4": (5.0, "°C"),
        "compRunningFreq": (42, "Hz"), "fanSpeed": (600, "rpm"), "suctionTH": (2.0, "°C"),
    }, derived_kw=1.035))
    assert data["waterFlowRate"] == pytest.approx(20.0)
    assert (data["inletTemperature"], data["outletTemperature"], data["ambientTemperature"]) == (30.0, 35.0, 5.0)
    assert data["fanMotorFrequency"] == 40 and data["electricalPower"] == pytest.approx(1035)
    assert "highPressureTemperature" not in data and data["suctionTemperature"] == 2.0
    values: dict = {}
    service.process_snapshot(_snapshot({
        "waterFlow": (1.2, "m³/h"), "retourTE1": (30.0, "°C"), "aanvoerTA": (35.0, "°C"),
        "compRunningFreq": (42, "Hz")}, derived_kw=1.035), values.__setitem__)
    assert values["adlar_cop"] == pytest.approx(6.74, abs=0.01)


def test_building_model_uses_aurora3_mode_and_dhw_gate():
    assert BuildingModelService.mode_capability == "adlar_mode_aurora3"
    assert BuildingModelService.non_heating_modes == ("0", "1")
    assert BuildingModelService.emitter_mode_capability is None


def test_capability_health_categories_and_control_timeout():
    health = CapabilityHealthService.__new__(CapabilityHealthService)
    health._device = _Device({"enable_power_measurements": False, "flow_voltage_alerts": "enabled"})
    assert health._is_category_enabled("voltage") is False
    health._device = _Device({"flow_voltage_alerts": "disabled", "flow_pulse_steps_alerts": "disabled"})
    assert health._is_category_enabled("voltage") is True and health._is_category_enabled("pulseSteps") is True
    assert CapabilityHealthService._get_capability_timeout("adlar_mode_aurora3") == float("inf")
    assert CapabilityHealthService._get_capability_timeout("adlar_enum_mode") != float("inf")


async def test_connection_service_feature_input_register_and_stats():
    calls: list = []

    class Service:
        async def set_feature(self, feature, value):
            calls.append(("feature", feature, value))

        async def read_input_register(self, addr):
            return addr + 1

        async def write_register(self, addr, value):
            calls.append(("write", addr, value))

    connection = ModbusConnectionService(device=_Device(), create_service=None, on_data=None, on_connected=None,
                                         on_disconnected=None, on_error=None)
    assert connection.get_response_stats() == {"mismatches": 0, "lastMismatch": None}
    with pytest.raises(ConnectionError):
        await connection.set_feature("dhw_enabled", 1)
    connection._service = Service()
    await connection.set_feature("silent_mode", 1)
    assert await connection.read_input_register(41) == 42
    await connection.write_raw(0x0200, 5, False)  # geen parameterbankblokkade
    assert calls == [("feature", "silent_mode", 1), ("write", 0x0200, 5)]
    with pytest.raises(AttributeError):
        await connection.set_heating_curve(3)
    assert ModbusConnectionConfig(host="h", timeoutMs=1500).timeoutMs == 1500
