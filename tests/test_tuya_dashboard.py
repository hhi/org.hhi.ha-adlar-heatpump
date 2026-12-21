"""Port van test/unit/tuya-dashboard.test.js: het geheugen van het Tuya-dashboard (lib/tuya/services/dashboard_device.py).

Niet geport: de tests van de HTTP-server (`dashboard-service`; in Home Assistant zijn de routes acties, getest in
tests/test_tuya_integration.py), het scheiden van meerdere devices (Homey kent één device per driver) en de delen
van `snapshot()` (de live-weergave zit in Home Assistant zelf).
"""
from __future__ import annotations

import asyncio
import math

import pytest

from custom_components.adlar_heatpump.drivers.intelligent_heat_pump.capabilities_data import CAPABILITIES
from custom_components.adlar_heatpump.lib.tuya.services.dashboard_device import DashboardError, TuyaDashboardDevice


class Timers:
    """`homey.setTimeout` op de event loop; ``expire()`` laat de laatst geplande meteen aflopen."""

    def __init__(self) -> None:
        self.last = None

    def set_timeout(self, fn, ms):
        self.last = fn
        return asyncio.get_running_loop().call_later(ms / 1000, fn)

    def clear_timeout(self, handle) -> None:
        handle.cancel()

    def expire(self) -> None:
        self.last()


class Adapter:
    def __init__(self) -> None:
        self.values_ = {
            "onoff": True, "target_temperature": 35, "adlar_hotwater": 45, "adlar_enum_mode": "heating",
            "adlar_picker_countdown_set": "H1", "adlar_enum_countdown_set": "H1", "adlar_enum_capacity_set": "H1",
            "adlar_sensor_capacity_set": "H1", "measure_power.internal": 1500, "measure_power": 1500,
            "adlar_state_compressor_state": True, "adlar_state_defrost_state": False,
        }
        self.writes: list[dict] = []
        self.state = "online"
        self.write_impl = None

    def name(self) -> str:
        return "Tuya A"

    def values(self) -> dict:
        return self.values_

    def options(self, _capability: str) -> dict:
        return {}

    def connection_state(self) -> str:
        return self.state

    def adaptive_enabled(self) -> bool:
        return False

    async def write(self, capability: str, value) -> None:
        if self.write_impl is not None:
            await self.write_impl(capability, value)
            return
        self.writes.append({"id": capability, "value": value})
        self.values_[capability] = value


async def flush() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.fixture
def setup():
    adapter, timers = Adapter(), Timers()
    state = TuyaDashboardDevice(adapter, CAPABILITIES, timers)
    yield adapter, timers, state
    state.destroy()


async def test_partial_dps_updates_preserve_reception_age_scaling_and_all_capability_mappings(setup):
    _adapter, _timers, state = setup
    state.receive({104: 15000, 11: "H1", 250: 9}, 100)
    state.receive({11: "H2"}, 200)
    state.receive({11: "H2"}, 300)
    power = next(dp for dp in state.datapoints() if dp["id"] == 104)
    assert (power["raw"], power["value"], power["receivedAt"]) == (15000, 1500, 100)
    curve = next(dp for dp in state.datapoints() if dp["id"] == 11)
    assert (curve["receivedAt"], curve["changedAt"]) == (300, 200)
    assert curve["capabilities"] == ["adlar_enum_capacity_set", "adlar_sensor_capacity_set"]
    assert next(dp for dp in state.datapoints() if dp["id"] == 250)["writable"] == []
    assert len([event for event in state.get_events() if event["key"] == "11"]) == 2
    assert state.get_events()[0]["kind"] == "initial"
    assert next(cap for cap in state.capabilities() if cap["id"] == "measure_power")["receivedAt"] is None
    # De bovengrens en ondergrens van het warm water komen uit de constanten van het device
    assert next(cap for cap in state.capabilities() if cap["id"] == "adlar_hotwater")["min"] == 35


async def test_missing_curve_parameters_remain_unknown(setup):
    adapter, _timers, state = setup
    assert state.heating_curve()["appCurve"] is None
    adapter.values_.update({"heating_curve_slope": -0.5, "heating_curve_intercept": 47.5})
    assert state.heating_curve()["appCurve"] == {"slope": -0.5, "intercept": 47.5}
    assert state.heating_curve()["presetCurve"] is None


async def test_validation_rejects_unsafe_controls_invalid_types_ranges_steps_and_enums(setup):
    adapter, _timers, state = setup
    for capability, value in (("onoff", "false"), ("target_temperature", 35.5), ("target_temperature", 76),
                              ("adlar_hotwater", 20), ("adlar_enum_mode", "invalid"), ("measure_power", 2),
                              ("target_temperature", math.nan)):
        with pytest.raises(DashboardError) as err:
            state.command(capability, value)
        assert err.value.status == 400, (capability, value)
    assert adapter.writes == []
    adapter.state = "offline"
    with pytest.raises(DashboardError) as err:
        state.command("onoff", False)
    assert err.value.status == 503


async def test_optimistic_capability_updates_never_count_as_received_device_feedback(setup):
    adapter, _timers, state = setup
    state.receive({4: 35})
    command = state.command("target_temperature", 40)
    assert command["status"] == "requested"
    with pytest.raises(DashboardError) as err:
        state.command("target_temperature", 42)
    assert err.value.status == 409
    await flush()
    assert adapter.values_["target_temperature"] == 40
    assert command["status"] == "sent"
    state.receive({4: 39})
    assert command["status"] == "sent"
    state.receive({4: 40})
    assert command["status"] == "observed"
    assert len(adapter.writes) == 1


async def test_feedback_during_send_is_retained_rejection_and_timeout_are_separate_outcomes(setup):
    adapter, timers, state = setup

    async def feedback(_capability, _value):
        state.receive({4: 41})

    adapter.write_impl = feedback
    observed = state.command("target_temperature", 41)
    await flush()
    assert observed["status"] == "observed"

    async def reject(_capability, _value):
        raise RuntimeError("transport error containing secret")

    adapter.write_impl = reject
    failed = state.command("onoff", False)
    await flush()
    assert failed["status"] == "failed"
    assert "secret" not in repr(state.get_events())

    async def silent(_capability, _value):
        return None

    adapter.write_impl = silent
    timed_out = state.command("onoff", False)
    await flush()
    timers.expire()
    assert timed_out["status"] == "unconfirmed"
    state.receive({1: False})
    assert timed_out["status"] == "unconfirmed"


async def test_bounded_logs_bounded_command_history_and_disposal(setup):
    adapter, _timers, state = setup
    for i in range(600):
        state.receive({104: i}, i + 1)
    assert len(state.get_events()) == 500
    state.connection(True)
    state.connection(False)
    state.connection(False)
    assert len([event for event in state.get_events() if event["kind"] == "connection"]) == 2
    for _ in range(105):
        command = state.command("onoff", True)
        await flush()
        state.receive({1: True})
        assert command["status"] == "observed"
    assert len(state.commands) == 100
    pending = state.command("onoff", False)
    state.destroy()
    await flush()
    assert len(adapter.writes) == 105  # opgeruimd voordat de schrijfactie in de rij begon
    assert state.get_command(pending["id"]) is None
    state.receive({4: 55})
    assert state.get_events() == []


async def test_missing_runtime_options_fall_back_to_the_manifest(setup):
    adapter, _timers, state = setup

    def options(capability: str) -> dict:
        if capability in ("adlar_enum_mode", "onoff"):
            raise RuntimeError("Capability options not found")
        return {"title": {"en": "Water target"}} if capability == "target_temperature" else {}

    adapter.options = options
    capabilities = state.capabilities()
    mode = next(cap for cap in capabilities if cap["id"] == "adlar_enum_mode")
    assert mode["optionsUnavailable"] is True
    assert mode["type"] == "enum"
    assert any(option["id"] == "heating" for option in mode["values"])
    assert next(cap for cap in capabilities if cap["id"] == "target_temperature")["title"]["en"] == "Water target"
    assert state.datapoints()
    with pytest.raises(DashboardError) as err:
        state.command("adlar_enum_mode", "invalid")
    assert err.value.status == 400
    assert adapter.writes == []


async def test_parameter_overview_tracks_all_dps_previous_values_and_bounded_change_intervals(setup):
    adapter, _timers, state = setup

    def row(dps_id: int) -> dict | None:
        return next((dp for dp in state.change_overview() if dp["id"] == dps_id), None)

    assert row(104)["raw"] is None
    assert row(104)["firstSeen"] is None
    assert row(104)["changeCount"] == 0
    state.receive({104: 10000, 250: False}, 1000)
    assert row(104)["firstSeen"] == 1000
    assert row(104)["lastChanged"] is None
    state.receive({104: 10000}, 1500)
    assert row(104)["changeCount"] == 0
    assert row(104)["receivedAt"] == 1500
    state.receive({104: 0, 250: True}, 2000)
    assert row(104)["previousRaw"] == 10000
    assert row(104)["previousValue"] == 1000
    assert (row(104)["raw"], row(104)["value"]) == (0, 0)
    assert row(104)["previousChangedAt"] == 1000
    assert row(250)["previousRaw"] is False
    assert row(250)["writable"] == []
    adapter.values_["measure_power.internal"] = 9000
    assert row(104)["value"] == 0  # een optimistische capability-waarde is geen waarneming van de DPS
    state.receive({104: 20000}, 4000)
    assert row(104)["previousRaw"] == 0
    assert row(104)["changeCount"] == 2
    assert (row(104)["avgInterval"], row(104)["minInterval"], row(104)["maxInterval"]) == (1500, 1000, 2000)
    for i in range(1, 51):
        state.receive({104: 20000 + i}, 4000 + i * 3000)
    assert row(104)["changeCount"] == 52
    assert (row(104)["avgInterval"], row(104)["minInterval"], row(104)["maxInterval"]) == (3000, 3000, 3000)
    assert row(250)["receivedAt"] == 2000  # een gedeeltelijke update laat de andere rijen staan
    state.destroy()
    assert row(104)["firstSeen"] is None
    assert row(250) is None
