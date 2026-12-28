"""0 °C is een meting en een ontbrekende sensor niet: COP, SCOP en het ontdooileren gebruiken de gemeten
buitentemperatuur, nooit een verzonnen waarde. Zie test/unit/measured-zero-outdoor.test.js in de hoofdrepo."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.adlar_heatpump.drivers.intelligent_heat_pump.device import DRIVER_CAPABILITIES, AdlarTuyaDevice
from custom_components.adlar_heatpump.lib.aurora3.services.modbus_cop_service import ModbusCOPService as Aurora3COPService
from custom_components.adlar_heatpump.lib.aurora3.services.service_coordinator import ServiceCoordinator as Aurora3Coordinator
from custom_components.adlar_heatpump.lib.modbus.services.modbus_cop_service import ModbusCOPService
from custom_components.adlar_heatpump.lib.modbus.services.service_coordinator import ServiceCoordinator
from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.shared.services.cop_calculator import COPCalculator

RESULT = {"cop": 4, "method": "direct_thermal", "confidence": "high"}


def test_the_cop_from_the_temperature_difference_has_no_jump_at_zero():
    def calculate(outdoor: float | None) -> dict:
        return COPCalculator.calculate_cop({"inletTemperature": 30, "outletTemperature": 35, "compressorFrequency": 60,
                                            "ambientTemperature": outdoor}, {"forceMethod": "temperature_difference"})

    below, zero, above = (calculate(outdoor)["cop"] for outdoor in (-0.1, 0, 0.1))
    assert below <= zero <= above
    assert above - below < 0.05
    source = {outdoor: calculate(outdoor)["dataSources"]["ambientTemperature"] for outdoor in (0, -4, None)}
    assert source == {0: {"value": 0, "source": "device"}, -4: {"value": -4, "source": "device"},
                      None: {"value": 10, "source": "estimated"}}


def test_frost_is_not_reported_as_a_missing_outdoor_sensor():
    def issues(outdoor: float | None) -> list[str]:
        return COPCalculator.calculate_cop({"ambientTemperature": outdoor}, {})["diagnosticInfo"]["secondaryIssues"]

    for outdoor in (5, 0, -8):
        assert "no_ambient_temperature" not in issues(outdoor), outdoor
    assert "no_ambient_temperature" in issues(None)


def tuya_device() -> AdlarTuyaDevice:
    return AdlarTuyaDevice(name="Warmtepomp", settings={}, store={}, save_store=lambda _s: None,
                           get_timezone=lambda: "UTC", initial_capabilities=DRIVER_CAPABILITIES,
                           get_language=lambda: "nl")


async def test_the_scop_of_tuya_waits_for_a_measured_outdoor_temperature():
    device = tuya_device()
    stored: list[float] = []
    device.scop_calculator = SimpleNamespace(
        add_cop_measurement=lambda measurement: stored.append(measurement["ambientTemperature"]))
    for outdoor in ({}, {"ambientTemperature": None}, {"ambientTemperature": 0}, {"ambientTemperature": -3.5}):
        device._add_cop_measurement_to_scop(RESULT, outdoor)
    assert stored == [0, -3.5]
    device.scop_calculator = None
    await device.shutdown()


@pytest.mark.parametrize("service_class", [ModbusCOPService, Aurora3COPService])
def test_the_scop_of_modbus_waits_for_a_measured_outdoor_temperature(service_class):
    service = service_class.__new__(service_class)
    stored: list[float] = []
    service.scop_calc = SimpleNamespace(
        add_cop_measurement=lambda measurement: stored.append(measurement["ambientTemperature"]))
    service._last_scop_measurement_ms = 0
    snapshot = SimpleNamespace(sensors={})
    service._add_scop_measurement(RESULT, {}, snapshot)
    service._add_scop_measurement(RESULT, {"ambientTemperature": None}, snapshot)
    assert stored == []
    # Meteen erna: een poging zonder temperatuur telt niet als meting
    service._add_scop_measurement(RESULT, {"ambientTemperature": 0}, snapshot)
    service._last_scop_measurement_ms = 0
    service._add_scop_measurement(RESULT, {"ambientTemperature": -3.5}, snapshot)
    assert stored == [0, -3.5]


@pytest.mark.parametrize(("coordinator_class", "sensor"), [(ServiceCoordinator, "ambientT1"),
                                                            (Aurora3Coordinator, "ambientT4")])
async def test_a_defrost_is_learned_at_a_measured_outdoor_temperature_only(coordinator_class, sensor):
    external: dict[str, float | None] = {"value": None}
    device = MagicMock()
    device.get_outdoor_temperature_with_fallback = lambda: external["value"]
    learned: list[float] = []

    async def on_defrost_complete(outdoor: float, _seconds: float) -> None:
        learned.append(outdoor)

    coordinator = MagicMock()
    coordinator.device, coordinator.adaptive_control.on_defrost_complete = device, on_defrost_complete
    coordinator.energy_tracking.update_intelligent_power_measurement = AsyncMock()
    coordinator._prev_defrosting, coordinator._defrost_started_at = False, None
    coordinator._disconnect_status_timer = None
    coordinator._last_successful_fast_poll_at = node_compat.now_ms()

    async def defrost(outdoor: float | None, *, known: bool = True) -> None:
        for defrosting in (True, False):
            snapshot = MagicMock()
            snapshot.status.defrosting = defrosting
            snapshot.sensors = {sensor: SimpleNamespace(value=outdoor)} if known else {}
            coordinator_class._handle_modbus_data(coordinator, snapshot)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    await defrost(None)
    await defrost(None, known=False)
    assert learned == []
    await defrost(0)
    await defrost(-4)
    external["value"] = 2.5
    await defrost(None)
    assert learned == [0, -4, 2.5]
    if coordinator_class is ServiceCoordinator:
        assert coordinator._record_defrost24h.call_count == 5  # de teller telt elke ontdooiing
