"""Aurora III: service-coördinator, snapshot-triggers, flowkaarten en adaptieve regeling (fase 8).

De coördinatortests volgen test/unit/aurora3/service-coordinator.test.js van de hoofdrepo; de rest controleert de
verschillen met de Modbus-port.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.adlar_heatpump.lib.aurora3.services import flow_card_manager_service as fcm3
from custom_components.adlar_heatpump.lib.aurora3.services.adaptive_control_service import AdaptiveControlService
from custom_components.adlar_heatpump.lib.aurora3.services.building_model_service import BuildingModelService
from custom_components.adlar_heatpump.lib.aurora3.services.flow_card_manager_service import FlowCardManagerService
from custom_components.adlar_heatpump.lib.aurora3.services.service_coordinator import ServiceCoordinator
from custom_components.adlar_heatpump.lib.aurora3.services.snapshot_trigger_service import SnapshotTriggerService

from .adaptive_helpers import TestDevice


# ── Service-coördinator (test/unit/aurora3/service-coordinator.test.js) ──

class _Homey:
    def __init__(self) -> None:
        self.timeouts: list[Any] = []
        self.clock = SimpleNamespace(get_timezone=lambda: "Europe/Amsterdam")

    def set_timeout(self, fn, _ms):
        self.timeouts.append(fn)
        return fn

    def clear_timeout(self, _handle) -> None:
        pass

    def spawn(self, awaitable) -> None:
        asyncio.ensure_future(awaitable)


class _Device:
    def __init__(self) -> None:
        self.homey = _Homey()
        self.capability_writes: list[tuple[str, Any]] = []
        self.unavailable: list[str] = []
        self.available = 0
        self.warnings: list[Any] = []
        self.applied: list[Any] = []

    def has_capability(self, _cap: str) -> bool:
        return True

    def get_capability_value(self, cap: str) -> Any:
        return 0 if cap == "adlar_daily_disconnect_count" else None

    def set_capability_value(self, cap: str, value: Any) -> None:
        self.capability_writes.append((cap, value))

    def set_warning(self, warning: Any) -> None:
        self.warnings.append(warning)

    def set_available(self) -> None:
        self.available += 1

    def set_unavailable(self, reason: str) -> None:
        self.unavailable.append(reason)

    def apply_modbus_snapshot(self, snapshot: Any) -> None:
        self.applied.append(snapshot)


def _coordinator(device: _Device, **attrs: Any) -> ServiceCoordinator:
    coordinator = ServiceCoordinator.__new__(ServiceCoordinator)
    coordinator.logger = lambda *args: None
    coordinator.device = device
    coordinator.on_snapshot = None
    coordinator._connection_quality = "online"
    coordinator._visible_connection_connected = True
    coordinator._degraded_since_timer = None
    coordinator._disconnect_status_timer = None
    coordinator._last_disconnect_count_ms = 0
    coordinator._consecutive_fast_poll_failures = 0
    coordinator._consecutive_superfast_poll_failures = 0
    coordinator._consecutive_non_fast_required_failures = 0
    coordinator._structurally_unsupported_fast = False
    coordinator._error_count_by_context = {}
    coordinator._last_successful_fast_poll_at = None
    coordinator._last_error_context = None
    coordinator._prev_defrosting = False
    coordinator._defrost_started_at = None
    coordinator._curve_polled = False
    coordinator._curve_heating_setpoint = None
    coordinator._heating_limits = None
    coordinator._integral_pause = None
    coordinator.service_health = {}
    coordinator.snapshot_trigger = SimpleNamespace(detect=lambda *args: None)
    coordinator.capability_health = SimpleNamespace(update_capability_health=lambda *args: None)
    coordinator.connection_states: list[bool] = []

    async def set_connection_state(connected: bool) -> None:
        coordinator.connection_states.append(connected)

    async def update_power() -> None:
        pass

    coordinator.energy_tracking = SimpleNamespace(set_connection_state=set_connection_state,
                                                  update_intelligent_power_measurement=update_power)
    coordinator.adaptive_control = SimpleNamespace(on_connection_restored=lambda: None)
    for key, value in attrs.items():
        setattr(coordinator, key, value)
    return coordinator


def _snapshot(group: str, **control: Any) -> SimpleNamespace:
    return SimpleNamespace(
        sourcePollGroup=group,
        sensors={"aanvoerTA": SimpleNamespace(value=30), "retourTE1": SimpleNamespace(value=27)},
        power=SimpleNamespace(derivedPowerKw=1.2, inputVoltageV=230),
        control=SimpleNamespace(**{"on": True, "heatingLimits": None, "curveHeatingSetpointC": None, **control}),
        status=SimpleNamespace(defrosting=False, dhwActive=False, activeFaults=[]),
        diagnostics=None,
    )


async def test_poll_timeout_marks_the_connection_visibly_offline_and_a_snapshot_restores_it():
    device = _Device()
    reconnects: list[str] = []

    async def force_reconnect(reason: str) -> None:
        reconnects.append(reason)

    coordinator = _coordinator(device, modbus_connection=SimpleNamespace(force_reconnect=force_reconnect))
    coordinator._set_connection_quality("degraded")
    assert len(device.homey.timeouts) == 1
    device.homey.timeouts[0]()
    await asyncio.sleep(0)

    assert coordinator._connection_quality == "offline"
    assert ("adlar_connection_active", False) in device.capability_writes
    assert any(cap == "adlar_connection_status" and "poll timeout" in value
               for cap, value in device.capability_writes)
    assert ("adlar_daily_disconnect_count", 1) in device.capability_writes
    assert device.unavailable == ["Modbus reageert niet op polling"]
    assert reconnects == ["poll timeout"]

    coordinator._handle_modbus_data(_snapshot("fast"))
    await asyncio.sleep(0)
    assert coordinator._connection_quality == "online"
    assert device.available >= 1
    assert None in device.warnings
    assert [v for c, v in device.capability_writes if c == "adlar_connection_active"][-1] is True
    assert any(cap == "adlar_connection_status" and value.startswith("Connected:")
               for cap, value in device.capability_writes)
    assert len(device.applied) == 1
    assert coordinator.connection_states == [True]


def test_tcp_reconnect_does_not_mark_the_connection_visibly_connected_before_a_snapshot():
    device = _Device()
    coordinator = _coordinator(device, _connection_quality="offline", _visible_connection_connected=False,
                               _consecutive_fast_poll_failures=3, _consecutive_superfast_poll_failures=2,
                               _consecutive_non_fast_required_failures=1,
                               _error_count_by_context={"poll:fast:block:0x0": 1})
    coordinator._handle_connected()
    assert coordinator._connection_quality == "offline"
    assert coordinator._visible_connection_connected is False
    assert device.capability_writes == [] and device.available == 0
    assert coordinator.connection_states == []
    assert (coordinator._consecutive_fast_poll_failures, coordinator._consecutive_superfast_poll_failures,
            coordinator._consecutive_non_fast_required_failures) == (0, 0, 0)
    assert coordinator._error_count_by_context == {}


def test_medium_snapshot_updates_capabilities_and_dashboard_without_touching_fast_poll_health():
    device = _Device()
    dashboard: list[Any] = []
    health: list[tuple] = []

    def no_energy() -> None:
        raise AssertionError("de energiemeting mag niet lopen op een medium-momentopname")

    coordinator = _coordinator(device, _connection_quality="degraded", _consecutive_fast_poll_failures=3,
                               _consecutive_superfast_poll_failures=2, _last_successful_fast_poll_at=1234,
                               on_snapshot=dashboard.append)
    coordinator.capability_health = SimpleNamespace(update_capability_health=lambda *a: health.append(a))
    coordinator.energy_tracking = SimpleNamespace(update_intelligent_power_measurement=no_energy)
    snapshot = _snapshot("medium")
    snapshot.control.on = False
    coordinator._handle_modbus_data(snapshot)
    assert len(device.applied) == 1 and len(dashboard) == 1
    assert health == [("onoff", False)]
    assert coordinator._connection_quality == "degraded"
    assert coordinator._consecutive_fast_poll_failures == 3
    assert coordinator._last_successful_fast_poll_at == 1234
    assert snapshot.diagnostics.connectionQuality == "degraded"


def test_heat_pump_curve_is_pending_until_the_slow_poll_group_has_been_read():
    coordinator = _coordinator(_Device())
    assert coordinator._resolve_heat_pump_curve() == "pending"
    coordinator._curve_polled = True
    coordinator._curve_heating_setpoint = 38
    assert coordinator._resolve_heat_pump_curve() == 38
    coordinator._curve_heating_setpoint = None
    assert coordinator._resolve_heat_pump_curve() is None


def test_the_slow_group_marks_the_curve_read_without_a_snapshot_of_its_own():
    """Port: Adlar3ModbusService maakt na de slow-groep geen momentopname."""
    coordinator = _coordinator(_Device(), _connection_quality="online")
    snapshot = _snapshot("manual", curveHeatingSetpointC=36.5)
    coordinator.modbus_connection = SimpleNamespace(get_snapshot=lambda: snapshot)
    coordinator._on_poll_group_succeeded("medium")
    assert coordinator._resolve_heat_pump_curve() == "pending"
    coordinator._on_poll_group_succeeded("slow")
    assert coordinator._resolve_heat_pump_curve() == 36.5


def test_adaptive_setpoint_is_always_4_2107_and_defrost_or_hot_water_pause_the_integral():
    coordinator = _coordinator(_Device())
    coordinator._handle_modbus_data(_snapshot("medium", heatingLimits={"min": 20, "max": 45}))
    setpoint = coordinator._resolve_adaptive_setpoint()
    assert setpoint["capability"] == "target_temperature"
    assert setpoint["label"] == "Aurora III heating setpoint 4-2107"
    assert setpoint["heatPumpLimits"] == {"min": 20, "max": 45}
    assert coordinator._integral_pause is None
    snapshot = _snapshot("medium")
    snapshot.status.dhwActive = True
    coordinator._handle_modbus_data(snapshot)
    assert coordinator._integral_pause == "dhw"
    snapshot.status.defrosting = True
    coordinator._handle_modbus_data(snapshot)
    assert coordinator._integral_pause == "defrost"


# ── Snapshot-triggers ──

def _trigger_snapshot(values: dict, mode: int = 2, faults: list[str] | None = None, flow_unit: str = "m³/h"):
    sensors = {key: SimpleNamespace(value=value, unit=flow_unit if key == "waterFlow" else "°C")
               for key, value in values.items()}
    return SimpleNamespace(sensors=sensors, control=SimpleNamespace(mode=mode),
                           status=SimpleNamespace(activeFaults=faults or []))


def _collect(service: SnapshotTriggerService, snap: Any) -> list[tuple[str, dict, dict]]:
    fired: list[tuple[str, dict, dict]] = []
    service.detect(snap, lambda card, tokens, state: fired.append((card, tokens, state)))
    return fired


SENSORS3 = ("ambientT4", "retourTE1", "aanvoerTA", "dhwTankTemp", "outerCoilT3", "suctionTH", "dischargeTP",
            "eevStep", "eviStep", "compRunningFreq", "fanSpeed")


def test_every_aurora3_threshold_card_carries_its_state_field():
    service = SnapshotTriggerService()
    _collect(service, _trigger_snapshot({**{k: 10 for k in SENSORS3}, "waterFlow": 0.6}))
    fired = _collect(service, _trigger_snapshot({**{k: 60 for k in SENSORS3}, "waterFlow": 1.2}))
    assert len(fcm3.THRESHOLD_TRIGGER_CARDS) == 12
    for entry in fcm3.THRESHOLD_TRIGGER_CARDS:
        hit = next((f for f in fired if f[0] == entry["cardId"]), None)
        assert hit, f"{entry['cardId']} ging niet af"
        assert hit[2]["condition"] == "above"
    flow = next(f for f in fired if f[0] == "water_flow_alert_aurora3")
    assert flow[2]["flow_rate"] == pytest.approx(20)  # 1,2 m³/h = 20 L/min
    assert flow[1]["current_flow_rate"] == 20
    assert {f[0] for f in fired} >= {"inlet_temperature_value_changed_aurora3",
                                     "outlet_temperature_value_changed_aurora3"}


def test_mode_names_and_faults_of_aurora3():
    service = SnapshotTriggerService()
    _collect(service, _trigger_snapshot({}, mode=2))
    fired = _collect(service, _trigger_snapshot({}, mode=4, faults=["E03"]))
    assert ("heating_mode_changed", {"mode": "Auto", "previous_mode": "Heating"}, {}) in fired
    assert ("fault_detected_aurora3", {"fault_code": "E03", "fault_description": "E03"},
            {"faultCode": "E03", "fault_description": "E03"}) in fired
    assert not any(card == "work_mode_changed" for card, *_ in fired)


# ── Flowkaarten ──

AURORA3_CAPS = ["onoff", "target_temperature", "target_temperature.dhw", "adlar_mode_aurora3", "adlar_silent_mode",
                "adlar_dhw_enabled", "adlar_backup_heater_forced", "adlar_dhw_active", "adlar_compressor_on",
                "measure_frequency.compressor_freq", "adlar_state_compressor_state"]


async def _manager() -> tuple[FlowCardManagerService, TestDevice]:
    device = TestDevice(capabilities=AURORA3_CAPS)
    service = FlowCardManagerService({"device": device, "buildingInsightsService": None})
    await service.initialize()
    return service, device


async def test_aurora3_cards_are_registered_and_modbus_only_cards_are_not():
    service, _device = await _manager()
    cards = set(service.get_registered_flow_cards())
    assert {"set_silent_mode", "set_dhw_function", "set_backup_heater", "silent_mode_is", "dhw_heating_active",
            "heating_mode_is_aurora3", "fault_detected_aurora3", "generate_performance_report_aurora3",
            "calculate_time_based_value_aurora3"} <= cards
    assert not [card for card in cards if card.endswith("_modbus")]
    assert not {"set_work_mode_aurora3", "set_curve_for_mode", "work_mode_is_aurora3",
                "calculate_linear_heating_curve_aurora3"} & cards
    service.destroy()


async def test_aurora3_actions_write_their_capabilities():
    service, device = await _manager()
    written: list[tuple[str, Any]] = []
    for cap in ("adlar_mode_aurora3", "adlar_silent_mode", "adlar_dhw_enabled", "adlar_backup_heater_forced"):
        async def listener(value, cap=cap):
            written.append((cap, value))
        device.register_capability_listener(cap, listener)
    flow = device.homey.flow
    await flow.get_action_card("set_heating_mode_aurora3").run({"device": device, "mode": "auto"})
    await flow.get_action_card("set_silent_mode").run({"device": device, "level": "2"})
    await flow.get_action_card("set_dhw_function").run({"device": device, "state": "off"})
    await flow.get_action_card("set_backup_heater").run({"device": device, "state": "on"})
    assert written == [("adlar_mode_aurora3", "4"), ("adlar_silent_mode", "2"), ("adlar_dhw_enabled", False),
                       ("adlar_backup_heater_forced", True)]
    with pytest.raises(ValueError, match="Unsupported silent mode level: 3"):
        await flow.get_action_card("set_silent_mode").run({"device": device, "level": "3"})
    with pytest.raises(ValueError, match="Unsupported heating mode: heating"):
        await flow.get_action_card("set_heating_mode_aurora3").run({"device": device, "mode": "heating"})
    service.destroy()


async def test_aurora3_conditions():
    service, device = await _manager()
    flow = device.homey.flow
    device.set_capability_value("adlar_mode_aurora3", "2")
    device.set_capability_value("adlar_silent_mode", "1")
    device.set_capability_value("adlar_dhw_active", True)
    device.set_capability_value("adlar_compressor_on", True)
    assert flow.get_condition_card("heating_mode_is_aurora3").run({"mode": "heat"}) is True
    assert flow.get_condition_card("heating_mode_is_aurora3").run({"mode": "cool"}) is False
    assert flow.get_condition_card("silent_mode_is").run({"level": "1"}) is True
    assert flow.get_condition_card("dhw_heating_active").run({}) is True
    assert flow.get_condition_card("compressor_running_aurora3").run({}) is True
    service.destroy()


async def test_aurora3_threshold_trigger_is_strict():
    service, device = await _manager()
    card = device.homey.flow.get_device_trigger_card("ambient_temperature_changed_aurora3")
    listener = card._run_listener
    assert await listener({"condition": "above", "temperature": 40}, {"temperature": 41}) is True
    assert await listener({"condition": "above", "temperature": 40}, {"temperature": 40}) is False  # Modbus: True
    assert await listener({"condition": "below", "temperature": 40}, {"temperature": 40}) is False
    service.destroy()


# ── Adaptieve regeling ──

def test_adaptive_control_uses_the_aurora3_building_model_and_has_no_fixed_curves():
    assert AdaptiveControlService.building_model_class is BuildingModelService
    assert AdaptiveControlService.setpoint_register_label == "Aurora III heating setpoint 4-2107"
    service = AdaptiveControlService.__new__(AdaptiveControlService)
    assert service._fixed_curve_from("diy") is None
    assert service._fixed_curve_from("radiator_70") is None
