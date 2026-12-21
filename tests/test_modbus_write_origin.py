"""Port van test/unit/modbus-write-origin.test.js: de route van een eigen schrijfactie reist mee met de
aanroepketen, en bij bewaakte instelregisters bepaalt de service de herkomst van een wijziging."""
from __future__ import annotations

import asyncio

import pytest

from custom_components.adlar_heatpump.lib.modbus.protocol.modbus_tcp_service import (
    ModbusTcpConfig,
    ModbusTcpService,
    PollGroup,
    WatchedRegisterConfig,
)
from custom_components.adlar_heatpump.lib.modbus.protocol.watched_registers import ADLAR2_WATCHED_SETTING_REGISTERS
from custom_components.adlar_heatpump.lib.modbus.protocol.write_origin import (
    current_write_origin,
    with_default_write_origin,
    with_write_origin,
    without_write_origin,
)

from .fake_bridge import FakeBridge

WATCHED = 0x0313  # koelcurve, bewaakt
NOT_WATCHED = 0x0301  # verwarmingssetpoint, DPS 4


@pytest.fixture
async def bridge(socket_enabled):
    fake = FakeBridge()
    await fake.start()
    yield fake
    await fake.stop()


@pytest.fixture
async def make(bridge):
    services: list[ModbusTcpService] = []

    async def connected(load=None, save=None) -> ModbusTcpService:
        service = ModbusTcpService(ModbusTcpConfig(
            host="127.0.0.1", port=bridge.port, timeoutMs=200, batchDelayMs=0,
            watchedRegisters=WatchedRegisterConfig(addresses={WATCHED}, loadBaseline=load, saveBaseline=save)))
        service.on("error", lambda *args: None)
        services.append(service)
        await service.connect()
        return service

    yield connected
    for service in services:
        await service.destroy()


async def poll(service: ModbusTcpService, addr: int) -> dict:
    await service._read_holding_registers_and_detect_change(addr, 1)
    return service.get_change_log("poll").get(addr)


async def test_write_origin_follows_the_call_chain_over_await_and_timers():
    assert current_write_origin() == "app"

    async def inner():
        await asyncio.sleep(0.001)
        assert current_write_origin() == "flow"
        future = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_later(0.001, future.set_result, None)
        await future
        assert current_write_origin() == "flow"

    await with_write_origin("flow", inner)
    assert current_write_origin() == "app"


async def test_a_capability_listener_inside_a_flow_keeps_the_flow_origin_explicit_routes_override():
    async def expect(origin):
        assert current_write_origin() == origin

    await with_write_origin("flow", lambda: with_default_write_origin("capability", lambda: expect("flow")))
    await with_default_write_origin("capability", lambda: expect("capability"))
    await with_write_origin("settings", lambda: with_write_origin("adaptive", lambda: expect("adaptive")))
    await with_write_origin("flow", lambda: without_write_origin(lambda: expect("app")))


def test_watched_list_holds_no_dps_related_or_doubtful_registers():
    for addr in (0x0300, 0x0301, 0x0302, 0x0303, 0x0304, 0x0305, 0x0306, 0x0307, 0x030C, 0x030D,
                 0x0314, 0x0315, 0x0174, 0x0813, 0x00FA, 0x0317, 0x0319):
        assert addr not in ADLAR2_WATCHED_SETTING_REGISTERS, f"0x{addr:x}"
    assert WATCHED in ADLAR2_WATCHED_SETTING_REGISTERS


async def test_first_poll_without_stored_value_is_a_baseline_a_later_poll_change_is_external(bridge, make):
    service = await make()
    bridge.values[WATCHED] = 2
    assert (await poll(service, WATCHED))["lastOrigin"] == "baseline"
    bridge.values[WATCHED] = 3
    entry = await poll(service, WATCHED)
    assert entry["lastOrigin"] == "external"
    assert entry["previousValue"] == 2
    assert entry["lastValue"] == 3


async def test_own_write_keeps_its_route_the_readback_with_the_same_value_is_no_change(bridge, make):
    service = await make()
    bridge.values[WATCHED] = 2
    await poll(service, WATCHED)
    await with_write_origin("flow", lambda: service.write_single_register(WATCHED, 4))
    entry = service.get_change_log("poll")[WATCHED]
    assert entry["lastOrigin"] == "flow"
    assert entry["lastWriter"] == "flow"
    changes = entry["changeCount"]
    entry = await poll(service, WATCHED)
    assert entry["lastOrigin"] == "flow"
    assert entry["changeCount"] == changes
    assert entry["awaitingReadback"] is False


async def test_a_readback_that_differs_from_the_own_write_is_pump_adjusted_the_next_change_external(bridge, make):
    service = await make()
    bridge.values[WATCHED] = 2
    await poll(service, WATCHED)
    await with_write_origin("dashboard", lambda: service.write_single_register(WATCHED, 4))
    bridge.values[WATCHED] = 3  # de pomp begrenst de waarde
    assert (await poll(service, WATCHED))["lastOrigin"] == "pump-adjusted"
    bridge.values[WATCHED] = 5
    assert (await poll(service, WATCHED))["lastOrigin"] == "external"


async def test_registers_outside_the_watched_list_get_no_origin(bridge, make):
    service = await make()
    bridge.values[NOT_WATCHED] = 450
    await poll(service, NOT_WATCHED)
    bridge.values[NOT_WATCHED] = 460
    entry = await poll(service, NOT_WATCHED)
    assert "lastOrigin" not in entry
    assert entry["changeCount"] == 1
    await with_write_origin("capability", lambda: service.write_single_register(NOT_WATCHED, 470))
    assert "lastOrigin" not in service.get_change_log("poll")[NOT_WATCHED]
    assert service.get_change_log("poll")[NOT_WATCHED]["lastWriter"] == "capability"


async def test_a_stored_value_that_differs_at_the_first_poll_is_external_offline_and_saved(bridge, make):
    saved: list = []
    service = await make(load=lambda: {str(WATCHED): {"value": 2, "seenAt": 1000}}, save=saved.append)
    bridge.values[WATCHED] = 6
    entry = await poll(service, WATCHED)
    assert entry["lastOrigin"] == "external-offline"
    assert entry["previousValue"] == 2
    assert entry["previousChangedAt"] == 1000
    assert entry["changeCount"] == 1
    # De poll zelf slaat niet op; dat gebeurt na het blok in de pollgroep.
    service._flush_baseline()
    assert saved[-1][str(WATCHED)]["value"] == 6


async def test_a_stored_value_equal_to_the_first_poll_gives_no_origin_and_no_save(bridge, make):
    saved: list = []
    service = await make(load=lambda: {str(WATCHED): {"value": 2, "seenAt": 1000}}, save=saved.append)
    bridge.values[WATCHED] = 2
    entry = await poll(service, WATCHED)
    assert "lastOrigin" not in entry
    assert entry["changeCount"] == 0
    service._flush_baseline()
    assert saved == []


async def test_an_own_write_updates_the_stored_value_right_away(bridge, make):
    saved: list = []
    service = await make(save=saved.append)
    await with_write_origin("flow", lambda: service.write_single_register(WATCHED, 7))
    assert saved[-1][str(WATCHED)]["value"] == 7


async def test_a_change_first_seen_in_a_new_session_is_external_offline(bridge, make):
    service = await make()
    bridge.values[WATCHED] = 2
    await poll(service, WATCHED)
    service._session_started_at = service.get_change_log("poll")[WATCHED]["lastPolledAt"] + 1000  # reconnect
    bridge.values[WATCHED] = 3
    assert (await poll(service, WATCHED))["lastOrigin"] == "external-offline"


async def test_a_coil_write_does_not_mark_a_register_with_the_same_number_as_awaiting_readback(bridge, make):
    service = await make()
    bridge.values[WATCHED] = 2
    await poll(service, WATCHED)
    await service.write_single_coil(WATCHED, True)
    assert service.get_change_log("poll")[WATCHED].get("awaitingReadback") is not True


async def test_poll_timers_started_from_a_marked_route_do_not_inherit_its_origin(bridge, make):
    service = await make()
    seen = asyncio.get_running_loop().create_future()
    service.once("poll-complete", lambda _name: seen.done() or seen.set_result(current_write_origin()))
    groups = [PollGroup(name="medium", intervalMs=5, blocks=[{"start": WATCHED, "count": 1, "label": "test"}])]
    await with_write_origin("settings", lambda: service.start_polling(groups))
    assert await asyncio.wait_for(seen, 2) == "app"
    service.stop_polling()
