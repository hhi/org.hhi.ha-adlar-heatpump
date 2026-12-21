"""Port van test/unit/tuya-connection-settings.test.js: verbindingsinstellingen opslaan in het Tuya-device.

De hoofdrepo speelt de handdruk van TuyAPI na met een nep-socket. Hier praat het device via tinytuya met de
nep-warmtepomp op localhost (protocol 3.3). Een andere protocolversie gaat naar een server die de verbinding aanneemt
en daarna niets terugstuurt (een warmtepomp die niet onderhandelt), of die de verbinding meteen weer sluit. Wat
onSettings in Homey als melding teruggeeft, staat hier in het logboek van het device.

Verschil door tinytuya (besluit G): een gesloten verbinding vóór de onderhandeling meldt tinytuya meteen; TuyAPI
wacht in de hoofdrepo tot de deadline van de poging. Een warmtepomp die zwijgt, stopt in beide op die deadline
(20 s; in deze tests 2 s), of eerder als tinytuya zelf opgeeft.
"""
from __future__ import annotations

import asyncio
import contextlib

import pytest

from custom_components.adlar_heatpump.drivers.intelligent_heat_pump import device as device_module
from custom_components.adlar_heatpump.lib.tuya.services import tuya_connection_service as connection_module
from custom_components.adlar_heatpump.lib.tuya.services.tuya_connection_service import TuyaConnectionService
from custom_components.adlar_heatpump.lib.tuya.tuya_link import TuyaLink

from .fake_tuya import DEVICE_ID, LOCAL_KEY, FakeTuyaDevice
from .test_tuya_device import make_device, until


@pytest.fixture
async def fake(socket_enabled):
    device = FakeTuyaDevice({"1": True, "4": 45})
    await device.start()
    yield device
    await device.stop()


class Silent:
    """Neemt verbindingen aan, leest alles en antwoordt nooit; of sluit meteen (``close``)."""

    def __init__(self) -> None:
        self.close = False
        self.port = 0
        self._writers: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for writer in list(self._writers):
            writer.close()
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.close:
            writer.close()
            return
        self._writers.add(writer)
        with contextlib.suppress(ConnectionError):
            while await reader.read(1024):
                pass
        self._writers.discard(writer)
        writer.close()


@pytest.fixture
async def silent(socket_enabled):
    server = Silent()
    await server.start()
    yield server
    await server.stop()


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(TuyaConnectionService, "STARTUP_DELAY_MS", 0)
    monkeypatch.setitem(connection_module.DC, "CONNECTION_ATTEMPT_TIMEOUT_MS", 2000)
    monkeypatch.setattr(TuyaLink, "SOCKET_TIMEOUT_S", 1.0)


@pytest.fixture
def defer(monkeypatch):
    monkeypatch.setitem(device_module.DEVICE_CONSTANTS, "SETTINGS_DEFER_DELAY_MS", 10)


class Harness:
    def __init__(self, fake: FakeTuyaDevice, silent: Silent) -> None:
        self.device = make_device(fake)
        self.links: list[str] = []
        self.logs: list[str] = []
        self.errors: list[str] = []
        self.settings_writes: list[dict] = []

        def create_link(**kwargs) -> TuyaLink:
            self.links.append(kwargs["version"])
            return TuyaLink(port=fake.port if kwargs["version"] == "3.3" else silent.port, **kwargs)

        device = self.device
        device.create_link = create_link
        device.log = lambda *args: self.logs.append(" ".join(str(arg) for arg in args))
        device.error = lambda *args: self.errors.append(" ".join(str(arg) for arg in args))
        original = device.set_settings

        async def set_settings(settings: dict) -> None:
            self.settings_writes.append(dict(settings))
            await original(settings)

        device.set_settings = set_settings

    def save(self, version: str, changed_keys: list[str], force_reconnect: bool = False) -> asyncio.Task:
        new_settings = {**self.device.get_settings(), "device_id": DEVICE_ID, "local_key": LOCAL_KEY,
                        "ip_address": "127.0.0.1", "protocol_version": version, "force_reconnect": force_reconnect}
        return asyncio.ensure_future(self.device.on_settings({}, new_settings, changed_keys))

    @property
    def service(self):
        return self.device.coordinator.get_tuya_connection()


@pytest.fixture
async def harness(fake, silent, fast, defer):
    h = Harness(fake, silent)
    await h.device.on_init()
    await until(lambda: h.service.is_device_connected())
    h.links.clear()
    h.settings_writes.clear()
    yield h
    await h.device.on_uninit()


async def test_one_save_switches_protocol_once_and_resets_the_reconnect_checkbox(harness):
    await harness.save("3.3", ["protocol_version", "force_reconnect"], True)
    assert harness.links == ["3.3"]
    assert "Tuya device reconnected using protocol 3.3." in harness.logs
    assert harness.service.is_device_connected()
    await until(lambda: harness.settings_writes == [{"force_reconnect": False}])
    assert harness.links == ["3.3"]


async def test_a_heat_pump_that_does_not_negotiate_gives_a_bounded_settings_failure(harness):
    started = asyncio.get_running_loop().time()
    await harness.save("3.5", ["protocol_version", "force_reconnect"], True)
    # Binnen de deadline van de poging (2 s in deze tests), niet pas bij de volgende herstelronde
    assert asyncio.get_running_loop().time() - started < 3
    assert harness.links == ["3.5"]
    assert any("Failed to reconnect Tuya device" in error for error in harness.errors)
    assert not harness.device.available
    assert not harness.service.is_device_connected()
    await until(lambda: harness.settings_writes == [{"force_reconnect": False}])


async def test_a_heat_pump_that_closes_before_negotiation_fails_at_once(harness, silent):
    silent.close = True
    await harness.save("3.5", ["protocol_version", "force_reconnect"], True)
    assert harness.links == ["3.5"]
    assert any("Failed to reconnect Tuya device" in error for error in harness.errors)
    assert not harness.device.available
    await until(lambda: harness.settings_writes == [{"force_reconnect": False}])


async def test_rapid_saves_use_only_the_last_protocol_and_manual_recovery_joins_it(harness):
    initial = harness.save("3.5", ["protocol_version"])
    await asyncio.sleep(0.05)
    manual = harness.save("3.5", ["force_reconnect"], True)
    intermediate = harness.save("3.4", ["protocol_version"])
    final = harness.save("3.3", ["protocol_version"])
    await asyncio.sleep(0.05)
    # Een geplande herstelpoging die al loopt, neemt een wijziging van de instellingen niet over
    await harness.service._attempt_reconnection_with_recovery()
    with pytest.raises(Exception, match="not connected"):
        await harness.device._send_tuya_command(1, True)
    assert harness.links == ["3.5"]

    await asyncio.gather(initial, manual, intermediate, final)
    # 3.4 wordt overgeslagen: alleen de laatste aanvraag in de rij telt
    assert harness.links == ["3.5", "3.3"]
    assert harness.logs.count("A newer connection setting is being applied.") == 2
    assert "Tuya device reconnected using protocol 3.3." in harness.logs
    assert "Tuya device reconnected." in harness.logs
    assert harness.service.is_device_connected()
    assert harness.service.device_config["version"] == "3.3"


async def test_stopping_cancels_a_pending_session(harness):
    saved = harness.save("3.5", ["protocol_version"])
    await asyncio.sleep(0.05)
    await harness.device.on_uninit()
    await saved
    assert any("connection service has stopped" in error for error in harness.errors)
    assert harness.links == ["3.5"]
