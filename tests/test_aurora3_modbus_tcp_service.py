"""Het Aurora III-transport en Adlar3ModbusService tegen een echte Modbus TCP-server op localhost.

De hoofdrepo draait test/support/modbus-tcp-lifecycle.js ook tegen lib/aurora3/protocol/modbus-tcp-service
(test/unit/aurora3/modbus-tcp-lifecycle.test.js). Verbinden, herverbinden en sluiten komen in de port uit de
Modbus-versie en zijn daar al getest (test_modbus_tcp_service.py); hier de verschillen (FC04, polling over beide
functiecodes, de eenvoudiger wijzigingslog, de cache zelf) en de levenscyclus nog eens met deze subklasse.
"""
from __future__ import annotations

import asyncio

import pytest

from custom_components.adlar_heatpump.lib.aurora3.protocol.adlar3_modbus_service import (
    ADLAR3_POLL_GROUP_DEFINITIONS,
    Adlar3ModbusConfig,
    Adlar3ModbusService,
)
from custom_components.adlar_heatpump.lib.aurora3.protocol.modbus_tcp_service import (
    ModbusBlockError,
    ModbusTcpConfig,
    ModbusTcpService,
    PollGroup,
)

from .fake_adlar import RecordingTimers
from .fake_adlar3 import FakeAdlar3


@pytest.fixture
async def adlar3(socket_enabled):
    unit = FakeAdlar3()
    await unit.start()
    yield unit
    await unit.stop()


async def connected_service(unit: FakeAdlar3):
    timers = RecordingTimers()
    service = ModbusTcpService(ModbusTcpConfig(host="127.0.0.1", port=unit.port, timeoutMs=500, batchDelayMs=0,
                                               timerProvider=timers))
    errors: list = []
    service.on("error", lambda err, ctx: errors.append((ctx, err)))
    await service.connect()
    return service, timers, errors


async def next_event(emitter, event: str, timeout: float = 2):
    future = asyncio.get_running_loop().create_future()
    emitter.once(event, lambda *args: future.done() or future.set_result(args))
    return await asyncio.wait_for(future, timeout)


async def test_fc04_and_fc03_share_one_cache(adlar3):
    service, timers, errors = await connected_service(adlar3)
    try:
        await service.read_input_registers(42, 2, "expert-read")
        await service.read_holding_registers(2105, 1)
        assert service.u16(42) == 300 and service.u16(43) == 350 and service.u16(2105) == 500
        assert service.get_register_cache() is service.cache  # de cache zelf, zoals de hoofdrepo
        assert service.get_change_log("cache")[42]["lastSource"] == "expert-read"
        await service.write_single_register(2105, 450)
        assert adlar3.get(2105) == 450
        entry = service.get_change_log()[2105]
        assert entry["actionChangeCount"] == 1 and "lastWriter" not in entry and "awaitingReadback" not in entry
        assert service.get_response_stats() == {"mismatches": 0, "lastMismatch": None}
        assert errors == []
    finally:
        await service.destroy()
    assert timers.active == {}


async def test_poll_blocks_use_their_function_code(adlar3):
    service, _, errors = await connected_service(adlar3)
    events: list = []
    service.on("poll-complete", lambda name: events.append(("complete", name)))
    service.on("poll-partial", lambda name: events.append(("partial", name)))
    try:
        await service._run_poll_group(PollGroup("medium", 0, [
            {"start": 86, "count": 18, "fc": "input", "optional": True},
            {"start": 2100, "count": 15, "fc": "holding"}]))
        # Een input-adres met FC03 bestaat niet: optioneel → partial; verplicht → geen poll-complete.
        await service._run_poll_group(PollGroup("slow", 0, [
            {"start": 2100, "count": 1}, {"start": 10, "count": 1, "optional": True}]))
        await service._run_poll_group(PollGroup("once", 0, [{"start": 10, "count": 1}]))
        assert events == [("complete", "medium"), ("partial", "slow")]
        assert service.u16(86) == 2600 and service.u16(2114) == 210
        assert [ctx for ctx, _ in errors] == ["poll:slow:block:0xa", "poll:once:block:0xa"]
        assert all(isinstance(err, ModbusBlockError) and err.code == "unsupported" for _, err in errors)
    finally:
        await service.destroy()


async def test_change_log_counts_every_polled_change(adlar3):
    service, _, _ = await connected_service(adlar3)
    try:
        group = PollGroup("superfast", 0, [{"start": 42, "count": 2, "fc": "input"}])
        assert await service._run_poll_group(group) is False  # eerste lezing is geen wijziging
        adlar3.set_input(42, 310)
        assert await service._run_poll_group(group) is True
        entry = service.get_change_log()[42]
        assert (entry["previousValue"], entry["lastValue"], entry["pollChangeCount"]) == (300, 310, 1)
        assert "lastOrigin" not in entry
    finally:
        await service.destroy()


async def test_remote_close_reconnects_once_and_resumes_polling(adlar3):
    service, timers, _ = await connected_service(adlar3)
    disconnects: list[str] = []
    service.on("disconnected", disconnects.append)
    try:
        service.start_polling([PollGroup("fast", 1000, [{"start": 42, "count": 1, "fc": "input"}])])
        port = adlar3.port
        await adlar3.stop()
        await asyncio.sleep(0.05)
        assert disconnects == ["socket error"]
        reconnect = timers.take(2000)
        await adlar3.start(port)
        adlar3.set_input(42, 315)
        connected = asyncio.ensure_future(next_event(service, "connected"))
        reconnect()
        await connected
        await next_event(service, "poll-complete")
        assert service.u16(42) == 315
    finally:
        await service.destroy()
    assert timers.active == {}


async def test_disconnect_rejects_an_fc04_request_in_flight(adlar3):
    service, _, _ = await connected_service(adlar3)
    adlar3.device.hold = asyncio.Event()
    try:
        read = asyncio.ensure_future(service.read_input_registers(42, 1))
        await asyncio.wait_for(adlar3.device.waiting.wait(), 1)
        await service.disconnect()
        with pytest.raises(ConnectionError, match="closed"):
            await asyncio.wait_for(read, 0.2)
    finally:
        adlar3.device.hold.set()
        await service.destroy()


async def test_disconnect_and_destroy_are_idempotent(adlar3):
    service, _, _ = await connected_service(adlar3)
    await asyncio.gather(service.destroy(), service.disconnect(), service.destroy())
    with pytest.raises(RuntimeError, match="destroyed"):
        await service.connect()


async def test_all_poll_groups_read_the_simulator_without_errors(adlar3):
    """Alle poll-groepen van de service passen op de registerkaart van de simulator."""
    service, _, errors = await connected_service(adlar3)
    events: list = []
    service.on("poll-complete", events.append)
    try:
        for definition in ADLAR3_POLL_GROUP_DEFINITIONS:
            await service._run_poll_group(PollGroup(definition["name"], 0, [dict(b) for b in definition["reads"]]))
        assert events == ["superfast", "fast", "medium", "slow", "once"]
        assert errors == []
    finally:
        await service.destroy()


async def test_adlar3_service_connects_polls_and_builds_snapshot(adlar3):
    timers = RecordingTimers()
    service = Adlar3ModbusService(Adlar3ModbusConfig(
        transport=ModbusTcpConfig(host="127.0.0.1", port=adlar3.port, timeoutMs=500, batchDelayMs=0),
        timerProvider=timers))
    errors: list = []
    snapshots: list = []
    service.on("error", lambda err, ctx: errors.append((ctx, str(err))))
    service.on("data", snapshots.append)
    try:
        connected = asyncio.ensure_future(next_event(service, "connected"))
        await service.connect()
        await connected
        service.start_polling(superfast=100, fast=100, medium=100, slow=100)
        for _ in range(50):
            if any(s.sourcePollGroup == "medium" for s in snapshots):
                break
            await asyncio.sleep(0.05)
        snap = next(s for s in snapshots if s.sourcePollGroup == "medium")
        assert errors == []
        assert snap.control.mode == 2 and snap.control.modeName == "Heat"
        assert snap.control.on is False  # Reg 2101 = 0 in de simulator
        assert snap.control.dhwEnabled is True and snap.control.dhwSetpointC == 50.0
        assert snap.control.dhwSetpointRange == {"min": 20, "max": 75}  # Reg 14 = 15: niet plausibel
        assert snap.control.silentLevel2Allowed is True  # Reg 7 = 1 (R290)
        assert snap.status.dhwActive is True and snap.status.compressorOn is True
        assert snap.cop.thermalMode == "heating" and snap.cop.valid is True
        assert snap.sensors["highPressure"].value == 2600 and snap.sensors["highPressure"].pollGroup == "medium"
        await service.set_temperature("dhw", 48)
        assert adlar3.get(2105) == 480
    finally:
        await service.destroy()
    assert timers.active == {}
