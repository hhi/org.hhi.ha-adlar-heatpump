"""De Tuya-verbindingsservice (lib/tuya/services/tuya_connection_service.py).

Eerst de port van de gedragsdelen van test/unit/tuya-connection-service.zombie.test.js (incidentadministratie,
meetbaarheid, publieke verbindingsstatus); F0-2 tot F0-4 testen omwegen om tuyapi heen en vervallen (besluit G).
Daarna eigen tests tegen de nep-warmtepomp over TCP (tests/fake_tuya.py).
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest

from custom_components.adlar_heatpump.homey.device import Homey
from custom_components.adlar_heatpump.lib.tuya.services import tuya_connection_service as module
from custom_components.adlar_heatpump.lib.tuya.services.tuya_connection_service import TuyaConnectionService
from custom_components.adlar_heatpump.lib.tuya.tuya_link import TuyaLink

from .fake_tuya import CONTROL, DEVICE_ID, LOCAL_KEY, FakeTuyaDevice


class TestDevice:
    """Minimale Homey-device: alleen wat de service aanraakt (zoals makeDevice in de hoofdrepo)."""

    __test__ = False

    def __init__(self, capabilities: list[str] | None = None) -> None:
        self.capabilities = capabilities or []
        self.written: dict[str, Any] = {}
        self.store: dict[str, Any] = {}
        self.values: dict[str, Any] = {}
        self.available = True
        self.homey = Homey(lambda: "Europe/Amsterdam")

    def get_name(self) -> str:
        return "Test heatpump"

    def get_capability_value(self, capability: str) -> Any:
        return self.values.get(capability, False)

    def has_capability(self, capability: str) -> bool:
        return capability in self.capabilities

    def set_capability_value(self, capability: str, value: Any) -> None:
        self.written[capability] = value

    def get_store_value(self, key: str) -> Any:
        return self.store.get(key)

    async def set_store_value(self, key: str, value: Any) -> None:
        self.store[key] = value

    def set_available(self) -> None:
        self.available = True

    def set_unavailable(self, message: str | None = None) -> None:  # noqa: ARG002
        self.available = False


class FakeLink:
    """Een TuyaLink zonder netwerk; de test zendt zelf gebeurtenissen uit."""

    def __init__(self, **kwargs: Any) -> None:
        self.on_data: Callable[[dict, bool], None] = kwargs["on_data"]
        self.on_heartbeat: Callable[[], None] = kwargs["on_heartbeat"]
        self.on_disconnected: Callable[[str], None] = kwargs["on_disconnected"]
        self.connected = False
        self.disconnect_calls = 0

    async def connect(self) -> dict:
        self.connected = True
        return {"1": True}

    async def get(self) -> dict:
        self.on_data({"1": True}, False)
        return {"1": True}

    async def set(self, dps: dict) -> None:
        pass

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.connected = False


def make_service(capabilities: list[str] | None = None, link: bool = True) -> tuple[TuyaConnectionService, Any]:
    device = TestDevice(capabilities)
    service = TuyaConnectionService(device=device, create_link=FakeLink)
    fake = None
    if link:
        # Zoals service.tuya = tuya; setupTuyaEventHandlers() in de hoofdrepo, zonder apparaatconfiguratie
        holder: dict[str, Any] = {}
        fake = FakeLink(on_data=lambda dps, refresh: service._on_link_data(holder["link"], dps, refresh),
                        on_heartbeat=lambda: service._on_link_heartbeat(holder["link"]),
                        on_disconnected=lambda reason: service._on_link_disconnected(holder["link"], reason))
        holder["link"] = fake
        service.tuya = fake
    return service, fake


async def flush(service: TuyaConnectionService) -> None:
    if service._public_status_writes is not None:
        await service._public_status_writes


# ── Incidentadministratie — een hersteld incident wordt afgesloten ─────────────

async def test_a_spontaneous_recovery_closes_the_incident_also_via_the_early_return():
    service, _ = make_service()
    service._record_detector("layer0", True)
    service.outage_start_time = module.node_compat.now_ms() - 60_000
    service.outage_notification_sent = False
    assert service.telemetry_incident_detector is not None

    # De verbinding was al terug voordat de hersteltimer afging
    service.is_connected = True
    await service._attempt_reconnection_with_recovery()

    assert service.telemetry_incident_detector is None
    assert service.outage_start_time == 0
    assert service.outage_notification_sent is False
    await service.destroy()


async def test_after_recovery_new_detections_are_counted_again():
    service, _ = make_service()
    service._record_detector("layer0", True)
    service.is_connected = True
    await service._attempt_reconnection_with_recovery()
    before = service._get_telemetry_day()["detectors"]["layer1"]
    service._record_detector("layer1", True)
    assert service._get_telemetry_day()["detectors"]["layer1"] == before + 1
    await service.destroy()


async def test_a_detected_request_failure_does_not_count_as_zombie():
    service, _ = make_service()
    day = service._get_telemetry_day()
    before_zombie, before_detector = day["disconnectsZombie"], day["detectors"]["layer1"]
    service._record_detector("layer1", False)
    assert service._get_telemetry_day()["detectors"]["layer1"] == before_detector + 1
    assert service._get_telemetry_day()["disconnectsZombie"] == before_zombie
    await service.destroy()


# ── Meetbaarheid — de zombieteller landt in een capability ───────────────────

async def test_a_heartbeat_detection_raises_adlar_zombie_detections_daily():
    service, _ = make_service(["adlar_zombie_detections_daily", "adlar_connection_diagnostics"])
    service._record_detector("layer1", True)
    await asyncio.sleep(0.02)
    assert service.device.written["adlar_zombie_detections_daily"] == 1
    raw = service.device.written["adlar_connection_diagnostics"]
    assert isinstance(raw, str)
    assert len(json.loads(raw)["days"]) >= 1
    await service.destroy()


async def test_without_the_capabilities_nothing_happens():
    service, _ = make_service()
    service._record_detector("layer1", True)
    await asyncio.sleep(0.02)
    assert service.device.written == {}
    await service.destroy()


# ── Publieke verbindingsstatus — alleen aanhoudende uitval ────────────────────

class PublicSetup:
    def __init__(self) -> None:
        self.service, self.tuya = make_service()
        self.events: list[Any] = []
        self.timers: dict[int, Callable[[], None]] = {}
        self._next = 0
        device = self.service.device
        events = self.events

        def set_capability_value(capability: str, value: Any) -> None:
            if capability == "adlar_connection_active":
                events.append(value)

        device.set_capability_value = set_capability_value
        device.set_available = lambda: events.append("available")
        device.set_unavailable = lambda message=None: events.append("unavailable")

        async def create_notification(options: dict) -> None:
            events.append(options["excerpt"])

        device.homey.notifications.create_notification = create_notification

        def set_timeout(fn: Callable[[], None], ms: float) -> int:  # noqa: ARG001
            self._next += 1
            self.timers[self._next] = fn
            return self._next

        device.homey.set_timeout = set_timeout
        device.homey.clear_timeout = lambda handle: self.timers.pop(handle, None)
        self.service.public_connected = True
        self.service.public_availability_applied = True
        self.service.current_status = "connected"

    async def check(self) -> None:
        handle = self.service._public_outage_timer
        callback = self.timers.pop(handle)
        callback()
        await flush(self.service)


def minutes_ago(minutes: float) -> int:
    return module.node_compat.now_ms() - int(minutes * 60 * 1000)


async def test_short_outage_and_recovery_at_attempt_3_stay_silent():
    setup = PublicSetup()
    service = setup.service
    await service._update_status_timestamp("disconnected")
    service.public_recovery_attempts = 3
    await service._update_status_timestamp("connected")
    setup.tuya.on_data({"1": True}, False)
    await flush(service)
    assert setup.events == []
    assert service._public_outage_timer is None


async def test_15_minutes_alone_is_not_enough_at_least_three_attempts_needed():
    setup = PublicSetup()
    service = setup.service
    await service._update_status_timestamp("error")
    service.public_outage_started_at = minutes_ago(16)
    service.public_recovery_attempts = 2
    await setup.check()
    assert setup.events == []
    service.public_recovery_attempts = 3
    await setup.check()
    assert setup.events[0] is False and setup.events[1] == "unavailable" and len(setup.events) == 3
    await setup.check()
    assert len(setup.events) == 3, "geen dubbele melding"


async def test_three_attempts_before_the_time_limit_give_no_notification():
    setup = PublicSetup()
    await setup.service._update_status_timestamp("disconnected")
    setup.service.public_recovery_attempts = 3
    await setup.check()
    assert setup.events == []


async def test_socket_status_heartbeat_and_empty_data_do_not_end_a_reported_outage():
    setup = PublicSetup()
    service, tuya, events = setup.service, setup.tuya, setup.events
    await service._update_status_timestamp("disconnected")
    service.public_outage_started_at = minutes_ago(16)
    service.public_recovery_attempts = 3
    await setup.check()
    await service._update_status_timestamp("connected")
    await service._notify_recovery_and_complete_outage()
    tuya.on_heartbeat()
    tuya.on_data({}, False)
    await flush(service)
    assert len(events) == 3
    tuya.on_data({"1": True}, True)  # dp-refresh
    await flush(service)
    assert events[3] is True and events[4] == "available" and "Verbinding Hersteld" in events[5]
    tuya.on_data({"1": True}, False)
    await flush(service)
    assert len(events) == 6


async def test_recovery_cancels_an_unpublished_disconnect():
    setup = PublicSetup()
    await setup.service._update_status_timestamp("disconnected")
    setup.service._publish_public_connection(False)
    setup.tuya.on_data({"1": True}, False)
    await flush(setup.service)
    assert setup.events == []


async def test_connection_attempts_are_counted_and_data_recovery_starts_a_new_incident():
    setup = PublicSetup()
    service, tuya = setup.service, setup.tuya
    service.tuya = None
    for _ in range(3):
        with pytest.raises(Exception, match="config not initialized"):
            await service.connect_tuya()
    assert service.public_recovery_attempts == 3
    service.tuya = tuya  # de gebeurtenissen van deze verbinding tellen weer
    tuya.on_data({"1": True}, False)
    await flush(service)
    assert service.public_recovery_attempts == 0 and service.public_outage_started_at == 0
    service.tuya = None
    with pytest.raises(Exception, match="config not initialized"):
        await service.connect_tuya()
    assert service.public_recovery_attempts == 1


async def test_a_stored_offline_status_does_not_suppress_a_new_outage_notification():
    setup = PublicSetup()
    service = setup.service
    service.public_connected = False
    await service._update_status_timestamp("disconnected")
    service.public_outage_started_at = minutes_ago(16)
    service.public_recovery_attempts = 3
    await setup.check()
    assert setup.events[:1] == ["unavailable"]
    assert "Extended Device Outage" in setup.events[1]


async def test_destroy_clears_the_timer_and_blocks_late_publications():
    setup = PublicSetup()
    service = setup.service
    await service._update_status_timestamp("disconnected")
    timer = service._public_outage_timer
    service._publish_public_connection(False)
    await service.destroy()
    await flush(service)
    assert timer not in setup.timers
    assert setup.events == []


# ── Eigen tests tegen de nep-warmtepomp ──────────────────────────────────────

@pytest.fixture
async def fake(socket_enabled):
    device = FakeTuyaDevice()
    await device.start()
    yield device
    await device.stop()


@pytest.fixture
def fast(monkeypatch):
    """Korte wachttijden, zodat herstel binnen een test past."""
    monkeypatch.setattr(TuyaConnectionService, "STARTUP_DELAY_MS", 0)
    monkeypatch.setattr(TuyaConnectionService, "NATIVE_HEARTBEAT_CHECK_MS", 100)
    monkeypatch.setattr(TuyaConnectionService, "NATIVE_HEARTBEAT_TIMEOUT_MS", 500)
    monkeypatch.setitem(module.DC, "RECONNECTION_INTERVAL_MS", 100)
    monkeypatch.setitem(module.DC, "CONNECTION_ATTEMPT_TIMEOUT_MS", 2000)
    monkeypatch.setattr(TuyaLink, "HEARTBEAT_INTERVAL_S", 0.1)
    monkeypatch.setattr(TuyaLink, "SOCKET_TIMEOUT_S", 1.0)


def link_factory(fake: FakeTuyaDevice) -> Callable[..., TuyaLink]:
    return lambda **kwargs: TuyaLink(port=fake.port, **kwargs)


class Recorder:
    def __init__(self) -> None:
        self.data: list[dict] = []
        self.connected = 0
        self.disconnected = 0


def real_service(fake: FakeTuyaDevice, capabilities: list[str] | None = None) -> tuple[TuyaConnectionService, Recorder]:
    recorder = Recorder()
    service = TuyaConnectionService(
        device=TestDevice(capabilities), create_link=link_factory(fake),
        on_data=recorder.data.append,
        on_connected=lambda: setattr(recorder, "connected", recorder.connected + 1),
        on_disconnected=lambda: setattr(recorder, "disconnected", recorder.disconnected + 1))
    return service, recorder


CONFIG = {"id": DEVICE_ID, "key": LOCAL_KEY, "ip": "127.0.0.1", "version": "3.3"}


async def until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("voorwaarde niet bereikt")
        await asyncio.sleep(0.02)


async def test_initialize_connects_and_delivers_the_first_data(fake, fast):
    service, recorder = real_service(fake, ["adlar_daily_disconnect_count"])
    await service.initialize(CONFIG)
    assert service.is_device_connected() and service.get_current_connection_status() == "connected"
    assert recorder.connected == 1
    assert recorder.data[0] == {"dps": {"1": True, "4": 45, "104": 25000}}
    assert service.device.store["last_connection_status"] == "connected"
    assert service.device.written["adlar_daily_disconnect_count"] == 0
    assert service.get_last_data_received_at() is not None
    assert service._get_telemetry_day()["instancesCreated"] == 1
    await service.destroy()
    await until(lambda: fake.open_connections == 0)


async def test_send_command_writes_dps(fake, fast):
    service, recorder = real_service(fake)
    await service.initialize(CONFIG)
    await service.send_command({4: 50})
    assert fake.dps["4"] == 50
    await until(lambda: any(item["dps"].get("4") == 50 for item in recorder.data))
    await service.destroy()


async def test_send_command_without_connection_fails(fake, fast):
    service, _ = real_service(fake)
    with pytest.raises(Exception, match="Device not connected"):
        await service.send_command({1: True})


async def test_a_dropped_connection_is_counted_and_restored_with_one_connection_at_a_time(fake, fast):
    service, recorder = real_service(fake, ["adlar_daily_disconnect_count", "adlar_disconnect_source"])
    await service.initialize(CONFIG)
    fake.drop()
    await until(lambda: recorder.disconnected == 1)
    assert not service.is_device_connected()
    await until(lambda: service.device.written.get("adlar_daily_disconnect_count") == 1)
    assert service.device.written["adlar_disconnect_source"].startswith("tuya_disconnected_event (idle: ")
    # De vaste controle (elke RECONNECTION_INTERVAL_MS) verbindt opnieuw, met een nieuwe TuyaLink
    await until(lambda: service.is_device_connected() and recorder.connected == 2)
    assert fake.connections == 2 and fake.open_connections == 1
    assert service._get_telemetry_day()["reconnectAttempts"] == 1
    await service.destroy()


async def test_layer0_detects_a_silent_heat_pump_and_reconnects(fake, fast):
    service, recorder = real_service(fake)
    await service.initialize(CONFIG)
    fake.silent = True
    await until(lambda: recorder.disconnected >= 1)
    assert service.last_disconnect_source.startswith("layer0_native_heartbeat_timeout")
    assert service._get_telemetry_day()["detectors"]["layer0"] == 1
    fake.silent = False
    await until(lambda: service.is_device_connected() and recorder.connected >= 2)
    assert fake.open_connections == 1
    await service.destroy()


@pytest.mark.parametrize("is_on", [True, False])
async def test_reconnecting_after_many_failures_keeps_what_was_chosen_during_the_outage(fake, fast, is_on):
    fake.dps["1"] = not is_on
    service, recorder = real_service(fake)
    service.device.get_capability_value = lambda _capability: not is_on  # wat de app nog weet van vóór de uitval
    await service.initialize(CONFIG)
    await service.disconnect()
    fake.dps["1"] = is_on  # op het bedieningspaneel
    fake.received.clear()
    fake.refuse = True
    for _ in range(6):
        with pytest.raises(Exception):  # noqa: B017, PT011
            await service._establish_connection()
    fake.refuse = False
    await service._establish_connection()
    await until(lambda: recorder.data[-1]["dps"].get("1") is is_on)
    assert fake.dps["1"] is is_on
    assert CONTROL not in [command for command, _ in fake.received]
    await service.destroy()


@pytest.mark.parametrize("answers_again", [True, False])
async def test_a_silent_connection_gets_a_second_question_and_no_command(fake, fast, monkeypatch, answers_again):
    monkeypatch.setitem(module.DC, "HEARTBEAT_DATA_EVENT_TIMEOUT_MS", 150)
    service, _ = real_service(fake)
    await service.initialize(CONFIG)
    reconnects = []

    async def force_reconnect():
        reconnects.append(1)

    monkeypatch.setattr(service, "force_reconnect", force_reconnect)
    monkeypatch.setattr(TuyaConnectionService, "NATIVE_HEARTBEAT_TIMEOUT_MS", 60_000)
    asked = []

    async def get():
        asked.append("get")
        if answers_again and len(asked) == 2:
            service._on_link_data(service.tuya, {"1": True}, False)

    service.tuya.get = get
    fake.received.clear()
    service.last_data_event_time -= 3 * 60_000  # langer stil dan de helft van de controletijd
    await service._perform_heartbeat()
    assert asked == ["get", "get"]
    assert reconnects == ([] if answers_again else [1])
    assert CONTROL not in [command for command, _ in fake.received]
    await service.destroy()


async def test_force_reconnect_replaces_the_connection(fake, fast):
    service, recorder = real_service(fake)
    await service.initialize(CONFIG)
    await service.force_reconnect()
    assert service.is_device_connected() and recorder.connected == 2
    await until(lambda: fake.open_connections == 1)
    assert fake.connections == 2
    await service.destroy()


async def test_reinitialize_with_new_credentials(fake, fast):
    service, recorder = real_service(fake)
    await service.initialize(CONFIG)
    assert await service.reinitialize(dict(CONFIG, version="3.3")) is True
    assert service.is_device_connected() and recorder.connected == 2
    await service.destroy()


def assert_monitored(service: TuyaConnectionService) -> None:
    assert service._heartbeat_interval is not None  # laag 1 en 2
    assert service._dps_refresh_interval is not None
    assert service._reconnect_interval is not None  # laag 3


async def test_a_failed_start_is_followed_by_new_attempts(fake, fast):
    service, recorder = real_service(fake)
    fake.refuse = True
    with pytest.raises(Exception):  # noqa: B017, PT011
        await service.initialize(CONFIG)
    refused = fake.connections
    await until(lambda: fake.connections > refused)
    fake.refuse = False
    await until(lambda: service.is_device_connected() and recorder.connected == 1, 20)
    assert fake.open_connections == 1
    assert_monitored(service)
    await service.destroy()


@pytest.mark.parametrize("action", ["reinitialize", "force_reconnect"])
async def test_the_monitoring_survives_a_failed_manual_connection(fake, fast, action):
    service, recorder = real_service(fake)
    await service.initialize(CONFIG)
    fake.refuse = True
    with pytest.raises(Exception):  # noqa: B017, PT011
        await (service.reinitialize(CONFIG) if action == "reinitialize" else service.force_reconnect())
    fake.refuse = False
    await until(lambda: service.is_device_connected() and recorder.connected == 2, 20)
    assert_monitored(service)
    await service.destroy()


async def test_a_start_that_is_stopped_gets_no_new_attempt(fake, fast, monkeypatch):
    monkeypatch.setattr(TuyaConnectionService, "STARTUP_DELAY_MS", 5000)
    service, _ = real_service(fake)
    start = asyncio.ensure_future(service.initialize(CONFIG))
    await until(lambda: service._cancel_connection_wait is not None)
    await service.destroy()
    with pytest.raises(Exception, match="stopped"):
        await start
    assert service._reconnect_interval is None
    assert service._heartbeat_interval is None
    assert service._dps_refresh_interval is None
    assert fake.connections == 0


async def test_initialize_with_a_wrong_key_fails_as_authentication_error(fake, fast):
    service, _ = real_service(fake)
    with pytest.raises(Exception) as caught:
        await service.initialize(dict(CONFIG, key="fedcba9876543210"))
    assert not service.is_device_connected()
    assert type(caught.value).__name__ == "CategorizedError"
    await service.destroy()


async def test_formatted_status_in_the_language_of_home_assistant(fake, fast, monkeypatch):
    service, _ = real_service(fake)
    service.public_connected = True
    service.public_status_changed_at = 1_765_900_000_000  # 16 december 2025, 15:46:40 UTC = 16:46:40 CET
    monkeypatch.setattr(module.node_compat, "now_ms", lambda: 1_765_900_000_000 + 60_000)
    assert service.get_formatted_connection_status() == "Connected (04:46:40 PM)"
    monkeypatch.setattr(module.node_compat, "now_ms", lambda: 1_765_900_000_000 + 2 * 86_400_000)
    assert service.get_formatted_connection_status() == "Connected (16-Dec 04:46 PM)"
    service.device.homey = Homey(lambda: "Europe/Amsterdam", lambda: "nl")
    service.public_connected = False
    service.public_outage_started_at = 1_765_900_000_000 + 2 * 86_400_000 - 5 * 60_000
    assert service.get_formatted_connection_status() == "Verbroken [5 min] (16-dec 16:46)"
