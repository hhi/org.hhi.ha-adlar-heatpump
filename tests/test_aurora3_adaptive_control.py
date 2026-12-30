"""Port van test/unit/aurora3/adaptive-control-service.test.js.

De Aurora III-test van de hoofdrepo is een kopie van de Tuya-test (in deze port: test_adaptive_control_service.py),
zonder de gevallen voor de bovengrens, de vertrouwensdrempel en de app-stooklijn per preset, en met drie eigen
gevallen: de stooklijn van de warmtepomp als basis, wachten zolang die nog niet gelezen is, en de pauze van de
integrator. De gedeelde gevallen draaien hier met de Aurora III-service.
"""
from __future__ import annotations

import inspect

import pytest

from custom_components.adlar_heatpump.lib.aurora3.services.adaptive_control_service import AdaptiveControlService

from . import test_adaptive_control_service as shared
from .adaptive_helpers import TestDevice

SHARED_CASES = (
    "test_accumulates_fractional_advice_and_settles_applied_recommendations",
    "test_leaves_the_accumulator_untouched_on_manual_setpoint_changes",
    "test_coast_helpers_enforce_activation_step_limit_and_exits",
    "test_positional_advice_is_basis_plus_pi_output_without_the_accumulator",
    "test_switching_from_classic_to_positional_resets_the_accumulator",
    "test_both_presets_keep_coast_off_and_manual_follows_the_coast_switch",
    "test_the_app_heating_curve_as_basis",
    "test_price_shifts_the_room_target_the_basis_follows_and_the_thermal_component_stays_out",
    "test_classic_keeps_the_optimizers_on_the_recommendation_and_the_thermal_component",
    "test_the_cop_optimizer_gets_the_cop_of_the_day_not_the_cop_of_the_moment",
)


def make_aurora3_service(device: TestDevice | None = None, **config) -> AdaptiveControlService:
    device = device or TestDevice()
    logs = device.logs
    return AdaptiveControlService({"device": device, "logger": lambda *a: logs.append(" ".join(map(str, a))),
                                   **config})


@pytest.fixture
def aurora3(monkeypatch):
    monkeypatch.setattr(shared, "make_service", make_aurora3_service)


@pytest.mark.parametrize("name", SHARED_CASES)
async def test_shared_with_tuya_and_modbus(name: str, aurora3) -> None:  # noqa: ARG001
    result = getattr(shared, name)()
    if inspect.isawaitable(result):
        await result


async def test_the_heat_pump_curve_is_the_basis_when_plausible(aurora3) -> None:  # noqa: ARG001
    device = shared.create_device(adaptive_curve_source="auto")
    service = shared.create_positional_service(device, 20)
    assert isinstance(service, AdaptiveControlService)
    service._resolve_heat_pump_curve = lambda _outdoor: 33
    await service.execute_control_cycle()
    assert service._last_recommended_temp == 33
    assert service._last_basis["source"] == "heat_pump_curve"


async def test_a_pending_heat_pump_curve_skips_the_cycle_the_app_curve_does_not_wait(aurora3) -> None:  # noqa: ARG001
    device = shared.create_device(adaptive_curve_source="auto")
    service = shared.create_positional_service(device, 20)
    service._resolve_heat_pump_curve = lambda _outdoor: "pending"
    await service.execute_control_cycle()
    assert service._last_basis is None
    assert service._last_recommended_temp is None

    service._resolve_heat_pump_curve = lambda _outdoor: 33
    await service.execute_control_cycle()
    assert service._last_recommended_temp == 33
    assert service._last_basis["source"] == "heat_pump_curve"

    device._settings["adaptive_curve_source"] = "app"
    service._resolve_heat_pump_curve = lambda _outdoor: "pending"
    await service.execute_control_cycle()
    assert service._last_basis["source"] == "app_curve"


async def test_defrost_and_hot_water_pause_the_integral(aurora3) -> None:  # noqa: ARG001
    device = shared.create_device()
    service = shared.create_positional_service(device, 19.5)
    service._resolve_pause_reason = lambda: "dhw"
    await service.execute_control_cycle()
    assert service._last_positional_step["holdReason"] == "dhw"
    assert device.get_store_value("adaptive_positional_integral") == 0
