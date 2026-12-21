"""De verbindingsthread (lib/tuya/tuya_link.py) tegen een nep-warmtepomp over TCP (tests/fake_tuya.py)."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from custom_components.adlar_heatpump.lib.tuya.tuya_link import TuyaLink, TuyaLinkError

from .fake_tuya import DEVICE_ID, LOCAL_KEY, FakeTuyaDevice


@pytest.fixture
async def fake(socket_enabled):
    device = FakeTuyaDevice()
    await device.start()
    yield device
    await device.stop()


class Events:
    def __init__(self) -> None:
        self.data: list[tuple[dict[str, Any], bool]] = []
        self.heartbeats = 0
        self.disconnected: list[str] = []

    def on_data(self, dps: dict[str, Any], refresh: bool) -> None:
        self.data.append((dps, refresh))

    def on_heartbeat(self) -> None:
        self.heartbeats += 1

    def on_disconnected(self, reason: str) -> None:
        self.disconnected.append(reason)


def make_link(fake: FakeTuyaDevice, events: Events, key: str = LOCAL_KEY, **timing: float) -> TuyaLink:
    link = TuyaLink(dev_id=DEVICE_ID, key=key, ip="127.0.0.1", version="3.3", port=fake.port,
                    on_data=events.on_data, on_heartbeat=events.on_heartbeat,
                    on_disconnected=events.on_disconnected)
    for name, value in timing.items():
        setattr(link, name, value)
    return link


async def until(condition: Callable[[], bool], timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("voorwaarde niet bereikt")
        await asyncio.sleep(0.02)


async def test_connect_returns_all_dps(fake):
    link = make_link(fake, events := Events())
    assert await link.connect() == {"1": True, "4": 45, "104": 25000}
    assert link.connected and fake.open_connections == 1
    assert fake.received[0][0] == 10  # eerst DPS opvragen
    await link.disconnect()
    assert events.disconnected == []


async def test_set_writes_and_the_status_report_arrives_as_data(fake):
    link = make_link(fake, events := Events())
    await link.connect()
    await link.set({4: 50, 1: False})
    assert fake.dps["4"] == 50 and fake.dps["1"] is False
    assert fake.received[-1][0] == 7 and fake.received[-1][1]["dps"] == {"4": 50, "1": False}
    await until(lambda: events.data)
    assert events.data[-1] == ({"4": 50, "1": False}, False)
    await link.disconnect()


async def test_get_returns_dps_and_also_sends_data(fake):
    link = make_link(fake, events := Events())
    await link.connect()
    fake.dps["4"] = 41
    assert (await link.get())["4"] == 41
    await until(lambda: events.data)
    assert events.data[-1][0]["4"] == 41
    await link.disconnect()


async def test_a_report_without_request_arrives_as_data(fake):
    link = make_link(fake, events := Events())
    await link.connect()
    fake.push({"21": 352})
    await until(lambda: events.data)
    assert events.data == [({"21": 352}, False)]
    await link.disconnect()


async def test_heartbeat_every_interval(fake):
    link = make_link(fake, events := Events(), HEARTBEAT_INTERVAL_S=0.1)
    await link.connect()
    await until(lambda: events.heartbeats >= 2)
    assert sum(1 for cmd, _ in fake.received if cmd == 9) >= 2
    await link.disconnect()


async def test_a_dropped_connection_is_reported_once_and_not_restored(fake):
    link = make_link(fake, events := Events())
    await link.connect()
    fake.drop()
    await until(lambda: events.disconnected)
    await asyncio.sleep(0.2)
    assert len(events.disconnected) == 1 and not link.connected
    assert fake.connections == 1  # tinytuya verbindt niet zelf opnieuw
    with pytest.raises(TuyaLinkError):
        await link.get()


async def test_a_silent_device_fails_the_request_and_ends_the_connection(fake):
    link = make_link(fake, events := Events(), HEARTBEAT_INTERVAL_S=0.1, SOCKET_TIMEOUT_S=0.4)
    await link.connect()
    await until(lambda: events.heartbeats >= 1)
    fake.silent = True
    before = events.heartbeats
    with pytest.raises(TuyaLinkError):
        await link.get()
    await until(lambda: events.disconnected)
    assert events.heartbeats == before
    assert fake.connections == 1


async def test_disconnect_closes_the_socket_without_event(fake):
    link = make_link(fake, events := Events())
    await link.connect()
    await link.disconnect()
    await until(lambda: fake.open_connections == 0)
    assert not link.connected and events.disconnected == []
    with pytest.raises(TuyaLinkError):
        await link.set({1: True})


async def test_a_link_is_used_once(fake):
    link = make_link(fake, Events())
    await link.connect()
    await link.disconnect()
    with pytest.raises(TuyaLinkError):
        await link.connect()


async def test_refused_connection_fails_connect(fake):
    fake.refuse = True
    link = make_link(fake, events := Events(), SOCKET_TIMEOUT_S=0.5)
    with pytest.raises(TuyaLinkError):
        await link.connect()
    assert not link.connected and events.disconnected == []


async def test_wrong_local_key_fails_connect(fake):
    link = make_link(fake, Events(), key="fedcba9876543210", SOCKET_TIMEOUT_S=0.5)
    with pytest.raises(TuyaLinkError):
        await link.connect()
    assert not link.connected
