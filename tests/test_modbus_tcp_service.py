"""ModbusTcpService en Adlar2ModbusService tegen een echte Modbus TCP-server op localhost.

Naar test/support/modbus-tcp-lifecycle.js van de hoofdrepo, voor zover het gedrag niet aan jsmodbus/net.Socket
hangt: normale functiecodes, pollgroepen, verbreken, herverbinden met backoff, idempotent sluiten.
"""
from __future__ import annotations

import asyncio

import pytest

from custom_components.adlar_heatpump.lib.modbus.protocol.adlar2_modbus_service import (
    Adlar2ModbusConfig,
    Adlar2ModbusService,
)
from custom_components.adlar_heatpump.lib.modbus.protocol.modbus_tcp_service import (
    ModbusBlockError,
    ModbusTcpConfig,
    ModbusTcpService,
    PollGroup,
)

from .fake_adlar import FakeAdlar, RecordingTimers, aurora2_registers


def config(unit: FakeAdlar, timers: RecordingTimers, **extra) -> ModbusTcpConfig:
    return ModbusTcpConfig(host="127.0.0.1", port=unit.port, timeoutMs=500, batchDelayMs=0, timerProvider=timers,
                           **extra)


async def connected_service(unit: FakeAdlar, **extra):
    timers = RecordingTimers()
    service = ModbusTcpService(config(unit, timers, **extra))
    errors: list = []
    service.on("error", lambda err, ctx: errors.append((ctx, err)))
    await service.connect()
    return service, timers, errors


async def next_event(emitter, event: str, timeout: float = 2):
    future = asyncio.get_running_loop().create_future()
    emitter.once(event, lambda *args: future.done() or future.set_result(args))
    return await asyncio.wait_for(future, timeout)


async def test_normal_fc03_fc01_fc06_fc05(adlar):
    service, timers, errors = await connected_service(adlar)
    try:
        await service.read_holding_registers(0x0301, 1)
        assert service.u16(0x0301) == 45
        assert await service.read_single_coil(0x1000) == 0
        await service.write_single_register(0x0300, -5)
        await service.write_single_coil(0x1001, True)
        assert service.s16(0x0300) == -5
        assert adlar.get(0x0300) == 0xFFFB
        assert adlar.coil(0x1001) == 1
        assert errors == []
    finally:
        await service.destroy()
    assert timers.active == {}


async def test_poll_group_complete_partial_and_required_failure(socket_enabled):
    unit = FakeAdlar({0x10: 1, 0x11: 2})
    await unit.start()
    service, _, errors = await connected_service(unit)
    events: list = []
    service.on("poll-complete", lambda name: events.append(("complete", name)))
    service.on("poll-partial", lambda name: events.append(("partial", name)))
    try:
        await service._run_poll_group(PollGroup("fast", 0, [{"start": 0x10, "count": 2}]))
        await service._run_poll_group(PollGroup("medium", 0, [
            {"start": 0x10, "count": 2}, {"start": 0x40, "count": 1, "optional": True}]))
        await service._run_poll_group(PollGroup("slow", 0, [{"start": 0x40, "count": 1}]))
        assert events == [("complete", "fast"), ("partial", "medium")]
        assert [ctx for ctx, _ in errors] == ["poll:medium:block:0x40", "poll:slow:block:0x40"]
        block_errors = [err for _, err in errors]
        assert all(isinstance(err, ModbusBlockError) and err.code == "unsupported" for err in block_errors)
        assert [err.optional for err in block_errors] == [True, False]
        assert service.connected  # een niet-ondersteund blok is geen verbindingsfout
    finally:
        await service.destroy()
        await unit.stop()


async def test_change_log_counts_changes_between_polls(adlar):
    service, _, _ = await connected_service(adlar)
    try:
        group = PollGroup("fast", 0, [{"start": 0x0050, "count": 1}])
        await service._run_poll_group(group)
        adlar.set(0x0050, 36)
        await service._run_poll_group(group)
        entry = service.get_change_log()[0x0050]
        assert entry["lastValue"] == 36
        assert entry["previousValue"] == 35
    finally:
        await service.destroy()


async def test_remote_close_reconnects_once_and_resumes_polling(adlar):
    service, timers, _ = await connected_service(adlar)
    disconnects: list[str] = []
    service.on("disconnected", disconnects.append)
    try:
        service.start_polling([PollGroup("fast", 1000, [{"start": 0x0301, "count": 1}])])
        port = adlar.port
        await adlar.stop()
        await asyncio.sleep(0.05)
        assert disconnects == ["socket error"]
        assert not service.connected
        reconnect = timers.take(2000)  # eerste backoff
        await adlar.start(port)
        adlar.set(0x0301, 46)
        connected = asyncio.ensure_future(next_event(service, "connected"))
        reconnect()
        await connected
        await next_event(service, "poll-complete")
        assert service.u16(0x0301) == 46
        assert service.stats.reconnects == 1
    finally:
        await service.destroy()
    assert timers.active == {}


async def test_disconnect_cancels_backoff_and_queued_callback_is_inert(adlar):
    service, timers, _ = await connected_service(adlar)
    await adlar.stop()
    await asyncio.sleep(0.05)
    callback = next(e["fn"] for e in timers.active.values() if e["ms"] == 2000)
    old_socket = service.socket
    await service.disconnect()
    callback()
    await asyncio.sleep(0)
    assert service.socket is old_socket
    assert not service.connected
    assert timers.active == {}
    await service.destroy()


async def test_requests_after_disconnect_are_rejected(adlar):
    service, _, _ = await connected_service(adlar)
    await service.disconnect()
    with pytest.raises(Exception, match="closed"):
        await service.read_holding_registers(0, 1)
    await service.destroy()
    with pytest.raises(Exception, match="destroyed|closed"):
        await service.write_single_register(0, 1)


async def test_disconnect_rejects_a_request_in_flight(adlar):
    """Zoals jsmodbus bij 'close' van de socket: een lopend verzoek wordt meteen afgewezen, niet pas na de timeout
    (500 ms). Anders overleeft een poll het uitladen van de koppeling."""
    service, _, _ = await connected_service(adlar)
    adlar.device.hold = asyncio.Event()
    try:
        read = asyncio.ensure_future(service.read_holding_registers(0x0301, 1))
        await asyncio.wait_for(adlar.device.waiting.wait(), 1)
        await service.disconnect()
        with pytest.raises(ConnectionError, match="closed"):
            await asyncio.wait_for(read, 0.2)
    finally:
        adlar.device.hold.set()
        await service.destroy()


async def test_remote_close_rejects_a_request_in_flight(adlar):
    """Ook als de unit de verbinding sluit, wordt een lopend verzoek meteen afgewezen (jsmodbus bij 'close'), zonder
    socketfout: de service maakt bij herverbinden een nieuwe sessie en zou het oude verzoek anders vergeten."""
    service, _, errors = await connected_service(adlar)
    adlar.device.hold = asyncio.Event()
    try:
        read = asyncio.ensure_future(service.read_holding_registers(0x0301, 1))
        await asyncio.wait_for(adlar.device.waiting.wait(), 1)
        await adlar.stop()
        with pytest.raises(ConnectionError, match="closed"):
            await asyncio.wait_for(read, 0.2)
        assert [ctx for ctx, _ in errors if ctx == "socket"] == []
    finally:
        adlar.device.hold.set()
        await service.destroy()


async def test_disconnect_and_destroy_are_idempotent(adlar):
    service, _, _ = await connected_service(adlar)
    await asyncio.gather(service.destroy(), service.disconnect(), service.destroy())
    await service.disconnect()
    with pytest.raises(RuntimeError, match="destroyed"):
        await service.connect()


async def test_connect_refused_raises(socket_enabled):
    unit = FakeAdlar({})
    await unit.start()
    port = unit.port
    await unit.stop()
    service = ModbusTcpService(ModbusTcpConfig(host="127.0.0.1", port=port, timeoutMs=500))
    with pytest.raises(ConnectionError):
        await service.connect()
    assert not service.connected
    await service.destroy()


async def test_adlar2_connects_validates_and_builds_snapshot(socket_enabled):
    unit = FakeAdlar(aurora2_registers())
    await unit.start()
    timers = RecordingTimers()
    service = Adlar2ModbusService(Adlar2ModbusConfig(
        transport=ModbusTcpConfig(host="127.0.0.1", port=unit.port, timeoutMs=500, batchDelayMs=0),
        timerProvider=timers))
    errors: list = []
    service.on("error", lambda err, ctx: errors.append((ctx, str(err))))
    try:
        connected = asyncio.ensure_future(next_event(service, "connected"))
        await service.connect()
        await connected
        assert service.active_temperature_scale == "x1"
        assert service.temperature_scale_blocked is None
        assert errors == []
        snapshots: list = []
        service.on("data", snapshots.append)
        service.start_polling(superfast=5000, fast=10_000, medium=30_000, slow=300_000)
        # 'once' draait direct; de groepen met een interval na hun eerste vertraging (0 zonder spreiding)
        for _ in range(40):
            await asyncio.sleep(0.05)
            if {"fast", "medium", "once"} <= {s.sourcePollGroup for s in snapshots}:
                break
        groups = {s.sourcePollGroup for s in snapshots}
        assert {"fast", "medium", "once"} <= groups
        last = service.get_snapshot()
        assert last.sensors["outletT7"].value == 35
        assert last.control.heatingSetpointC == 45
        assert last.version.programVersion == "v4.3.3"
        assert last.status.running is True
    finally:
        await service.destroy()
        await unit.stop()
    assert timers.active == {}
