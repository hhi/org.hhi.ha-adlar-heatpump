"""Port van lib/tuya/services/tuya-connection-service.ts: de verbinding met een Tuya-warmtepomp bewaken en herstellen.

Volgens besluit G (docs/plan.md) wordt het gedrag geport, niet de omwegen om tuyapi heen. De verbinding zelf is een
TuyaLink (lib/tuya/tuya_link.py): één thread met tinytuya. Wat vervalt:

- de diepe socket-foutafhandeling en de TCP-keepalive via de interne socket van tuyapi;
- het aanvraagslot `queryInProgress`: de thread voert aanvragen altijd na elkaar uit;
- het hergebruik van een tuyapi-instantie: elke poging krijgt een nieuwe TuyaLink, dus
  `instancesReusedOnReconnect` in de telemetrie blijft 0;
- `find()`: met een bekend IP-adres deed tuyapi daar niets mee.

Wat blijft, zoals de hoofdrepo: laag 0 (geen antwoord op de heartbeat binnen 35 s; de heartbeat stuurt de thread
nu zelf), laag 1 en 2 (elke 5 minuten DPS opvragen en anders DPS 1 met de huidige waarde schrijven; geen antwoord =
zombie), laag 3 (15 minuten geen gegevens), het opnieuw verbinden met oplopende wachttijd en stroomonderbreker, de
wekpoging na herhaald mislukken, de DPS-verversing elke 15 minuten, de publieke verbindingsstatus pas bij aanhoudende
uitval, de meldingen, de dagteller van verbroken verbindingen en de telemetrie.

Gebeurtenissen van de TuyaLink tellen alleen zolang die de huidige is (zoals `removeAllListeners` in de hoofdrepo).
Een verbroken verbinding meldt de TuyaLink als één gebeurtenis; die volgt de `disconnected`-afhandeling van de
hoofdrepo (tuyapi meldde bij een socketfout eerst nog `error`).
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
from datetime import UTC, datetime
import json
from typing import Any, Literal
from zoneinfo import ZoneInfo

from ...shared import node_compat
from ...shared.error_types import CategorizedError, TuyaErrorCategorizer
from ...shared.utils.time_format import get_zoned_date
from ..constants_data import DEVICE_CONSTANTS as DC
from ..tuya_link import TuyaLink

Status = Literal["connected", "disconnected", "reconnecting", "error", "initializing"]
TelemetryDetector = Literal["layer0", "layer1", "layer2", "layer3", "layer4", "clean"]

STOPPED = "Tuya connection service has stopped"
CANCELLED = "Tuya connection attempt cancelled"

_MONTHS = {
    "en": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
    "nl": ["jan", "feb", "mrt", "apr", "mei", "jun", "jul", "aug", "sep", "okt", "nov", "dec"],
    "de": ["Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez"],
    "fr": ["janv", "févr", "mars", "avr", "mai", "juin", "juil", "août", "sept", "oct", "nov", "déc"],
}


def create_telemetry_day(date: str) -> dict[str, Any]:
    return {
        "date": date,
        "dataEvents": 0,
        "dpRefreshEvents": 0,
        "layer1": {"data": 0, "dp_refresh": 0, "none": 0, "request_failed": 0},
        "layer2": {"data": 0, "dp_refresh": 0, "none": 0, "request_failed": 0},
        "detectors": {"layer0": 0, "layer1": 0, "layer2": 0, "layer3": 0, "layer4": 0, "clean": 0},
        "disconnectsZombie": 0,
        "reconnectAttempts": 0,
        "instancesCreated": 0,
        "instancesReusedOnReconnect": 0,
        "recoveryCount": 0,
        "totalRecoveryMs": 0,
    }


def _locale_time(ms: float, language: str, time_zone: str, seconds: bool) -> str:
    """`toLocaleTimeString(language, { hour: '2-digit', minute: '2-digit'[, second] , timeZone })`."""
    local = datetime.fromtimestamp(ms / 1000, tz=UTC).astimezone(ZoneInfo(time_zone))
    if language == "en":
        text = local.strftime("%I:%M:%S" if seconds else "%I:%M")
        return f"{text} {'AM' if local.hour < 12 else 'PM'}"
    return local.strftime("%H:%M:%S" if seconds else "%H:%M")


def _error(message: str) -> Exception:
    return Exception(message)


class TuyaConnectionService:
    DAILY_DISCONNECT_COUNT_KEY = "daily_disconnect_count"
    DAILY_DISCONNECT_DATE_KEY = "daily_disconnect_date"
    CONNECTION_TELEMETRY_KEY = "tuya_connection_telemetry"
    CONNECTION_TELEMETRY_RETENTION_DAYS = 14
    MAX_RECONNECTION_INTERVAL_MS = 30 * 60 * 1000
    MAX_CIRCUIT_BREAKER_CYCLES = 3
    NATIVE_HEARTBEAT_TIMEOUT_MS = 35000
    NATIVE_HEARTBEAT_CHECK_MS = 10000  # hoofdrepo: vast 10 s
    STARTUP_DELAY_MS = 5000  # hoofdrepo: vast 5 s

    def __init__(self, *, device: Any, logger: Callable[..., None] | None = None,
                 on_data: Callable[[dict], None] | None = None,
                 on_dp_refresh: Callable[[dict], None] | None = None,
                 on_connected: Callable[[], None] | None = None,
                 on_disconnected: Callable[[], None] | None = None,
                 on_error: Callable[[CategorizedError], None] | None = None,
                 create_link: Callable[..., TuyaLink] | None = None) -> None:
        self.device = device
        self.logger = logger or (lambda *args: None)
        self._on_data_handler = on_data
        self._on_dp_refresh_handler = on_dp_refresh
        self._on_connected_handler = on_connected
        self._on_disconnected_handler = on_disconnected
        self._on_error_handler = on_error
        self._create_link = create_link or TuyaLink

        self.tuya: TuyaLink | None = None
        self.is_connected = False
        self.connection_operation: asyncio.Future | None = None
        self.reinitialization: asyncio.Future | None = None
        self._cancel_connection_wait: Callable[[Exception], None] | None = None

        self.current_status: Status = "initializing"
        self.last_status_change_time = node_compat.now_ms()

        self.consecutive_failures = 0
        self.backoff_multiplier: float = 1
        self.circuit_breaker_open = False
        self.circuit_breaker_open_time = 0
        self.circuit_breaker_reset_time = 5 * 60 * 1000
        self.max_backoff_seconds = 300
        self.connection_attempts = 0
        self.passive_reconnection_attempts = 0

        self.outage_start_time = 0
        self.total_outage_duration = 0
        self.has_ever_connected = False
        self.next_reconnection_time = 0
        self.circuit_breaker_cycles = 0

        self.outage_id: str | None = None
        self.outage_notification_sent = False

        self.public_connected: bool | None = None
        self.public_availability_applied = False
        self.public_status_changed_at = node_compat.now_ms()
        self.public_outage_started_at = 0
        self.public_recovery_attempts = 0
        self._public_outage_timer: Any = None
        self._public_status_writes: asyncio.Future | None = None
        self.public_status_destroyed = False

        self._reconnect_interval: Any = None
        self._heartbeat_interval: Any = None
        self._dps_refresh_interval: Any = None

        self.last_data_event_received = 0
        self.last_data_event_source: Literal["data", "dp_refresh"] | None = None
        self.last_successful_request_at = 0

        self.last_data_event_time = node_compat.now_ms()
        self.last_heartbeat_time = 0
        self.heartbeat_in_progress = False

        self.last_native_heartbeat_time = 0
        self._native_heartbeat_monitor_interval: Any = None

        self.data_event_context = "spontaneous"
        self._context_reset_timer: Any = None

        self.connection_telemetry: dict[str, Any] = {"version": 1, "days": []}
        self._telemetry_persist_timer: Any = None
        self.telemetry_incident_started_at = 0
        self.telemetry_incident_detector: TelemetryDetector | None = None

        self.zombie_recovery_attempts = 0
        self.last_disconnect_source: str | None = None
        self.last_disconnect_time = 0
        self.device_config: dict[str, Any] | None = None

    # ── Homey-hulpjes ───────────────────────────────────────────────────────

    @property
    def homey(self) -> Any:
        return self.device.homey

    def _spawn(self, awaitable: Awaitable[Any]) -> None:
        self.homey.spawn(awaitable)

    async def _sleep(self, ms: float) -> None:
        future = asyncio.get_running_loop().create_future()
        handle = self.homey.set_timeout(lambda: future.done() or future.set_result(None), ms)
        try:
            await future
        finally:
            self.homey.clear_timeout(handle)

    # ── Opstarten en opnieuw instellen ──────────────────────────────────────

    async def initialize(self, config: dict[str, Any]) -> None:
        await self._run_connection_operation(lambda: self._initialize_connection(config))

    async def _initialize_connection(self, config: dict[str, Any]) -> None:
        self.logger("TuyaConnectionService: Initializing Tuya device connection")
        self.device_config = config

        stored_timestamp = self.device.get_store_value("last_connection_timestamp")
        stored_status = self.device.get_store_value("last_connection_status")
        if isinstance(stored_timestamp, (int, float)) and not isinstance(stored_timestamp, bool) and stored_timestamp:
            days_since = (node_compat.now_ms() - stored_timestamp) / (1000 * 60 * 60 * 24)
            if days_since < 7:
                self.last_status_change_time = stored_timestamp
                if stored_status in ("connected", "disconnected", "reconnecting", "error"):
                    self.current_status = stored_status

        public_status = self.device.get_capability_value("adlar_connection_active")
        if isinstance(public_status, bool):
            self.public_connected = public_status
            public_timestamp = self.device.get_store_value("public_connection_timestamp")
            if isinstance(public_timestamp, (int, float)) and not isinstance(public_timestamp, bool):
                self.public_status_changed_at = public_timestamp

        await self._initialize_daily_disconnect_counter()
        await self._initialize_connection_telemetry()
        await self._publish_telemetry_capabilities()
        if self.public_status_destroyed:
            raise _error(STOPPED)

        self.tuya = self._new_link()
        # Opstartpauze: de vorige instantie moet haar verbinding kunnen loslaten (de warmtepomp neemt er maar één)
        await self._wait_for_connection(self.STARTUP_DELAY_MS)
        await self._establish_connection()
        self._start_reconnect_interval()
        self._start_heartbeat()
        self._start_periodic_dps_refresh()
        self.logger("TuyaConnectionService: Initialization completed successfully")

    def reinitialize(self, config: dict[str, Any]) -> asyncio.Future:
        """Nieuwe inloggegevens (herstellen): alleen de laatste aanvraag in de rij telt. True als die is toegepast."""
        previous = self.connection_operation

        async def run() -> bool:
            if previous is not None:
                with contextlib.suppress(Exception):
                    await asyncio.shield(previous)
            if self.reinitialization is not request:
                return False
            try:
                await self._run_connection_operation(lambda: self._reinitialize_connection(config))
            except Exception:
                if self.reinitialization is not request:
                    return False
                raise
            return self.reinitialization is request

        request = asyncio.ensure_future(run())

        def finished(_: asyncio.Future) -> None:
            if self.reinitialization is request:
                self.reinitialization = None

        request.add_done_callback(finished)
        self.reinitialization = request
        return request

    async def _reinitialize_connection(self, config: dict[str, Any] | None = None) -> None:
        try:
            self._stop_reconnect_interval()
            self._stop_heartbeat()
            self._stop_periodic_dps_refresh()
            await self._destroy_tuya_instance()
            await self._update_status_timestamp("disconnected")
            self._reset_error_recovery_state()
            if config:
                self.device_config = config
            await self._establish_connection()
            self._start_reconnect_interval()
            self._start_heartbeat()
            self._start_periodic_dps_refresh()
            await self._notify_recovery_and_complete_outage()
        except Exception:
            if not self.public_status_destroyed:
                self._start_reconnect_interval()
            raise

    async def connect_tuya(self) -> None:
        active = self.reinitialization or self.connection_operation
        if active is not None:
            await self._join_connection(active)
            return
        await self._run_connection_operation(self._establish_connection)

    def _run_connection_operation(self, run: Callable[[], Awaitable[None]]) -> asyncio.Future:
        if self.connection_operation is not None:
            future = asyncio.get_running_loop().create_future()
            future.set_exception(_error("A Tuya connection attempt is already running"))
            return future

        async def operation() -> None:
            await asyncio.sleep(0)
            if self.public_status_destroyed:
                raise _error(STOPPED)
            await run()

        task = asyncio.ensure_future(operation())

        def finished(_: asyncio.Future) -> None:
            if self.connection_operation is task:
                self.connection_operation = None

        task.add_done_callback(finished)
        self.connection_operation = task
        return task

    async def _join_connection(self, active: asyncio.Future) -> None:
        attempt = active
        while True:
            try:
                await asyncio.shield(attempt)
            except Exception:
                if self.reinitialization is None or self.reinitialization is attempt:
                    raise
            latest = self.reinitialization
            if latest is None or latest is attempt:
                break
            attempt = latest
        if not self.is_connected:
            raise _error("Tuya connection could not be established")

    async def _wait_for_connection(self, timeout_ms: float, work: Callable[[], Awaitable[Any]] | None = None) -> None:
        """Wachten (zonder work) of work laten lopen tot de tijd om is; af te breken met disconnect/destroy."""
        if self.public_status_destroyed:
            raise _error(STOPPED)
        loop = asyncio.get_running_loop()
        cancelled: asyncio.Future = loop.create_future()
        self._cancel_connection_wait = lambda err: cancelled.done() or cancelled.set_exception(err)
        task = asyncio.ensure_future(work()) if work is not None else None
        try:
            waiting = {cancelled} if task is None else {cancelled, task}
            done, _ = await asyncio.wait(waiting, timeout=timeout_ms / 1000, return_when=asyncio.FIRST_COMPLETED)
            if cancelled in done:
                cancelled.result()
            if task is not None:
                if task in done:
                    task.result()
                else:
                    raise _error("Tuya connection timed out during discovery or session negotiation")
        finally:
            self._cancel_connection_wait = None
            if not cancelled.done():
                cancelled.cancel()
            elif not cancelled.cancelled():
                cancelled.exception()  # niet als onopgehaalde fout loggen
            if task is not None and not task.done():
                task.cancel()

    def _new_link(self) -> TuyaLink:
        if not self.device_config:
            raise _error("Cannot connect: device config not initialized")
        config = self.device_config
        holder: dict[str, TuyaLink] = {}
        link = self._create_link(
            dev_id=config["id"], key=config["key"], ip=config["ip"], version=config.get("version") or "3.3",
            on_data=lambda dps, refresh: self._on_link_data(holder["link"], dps, refresh),
            on_heartbeat=lambda: self._on_link_heartbeat(holder["link"]),
            on_disconnected=lambda reason: self._on_link_disconnected(holder["link"], reason))
        holder["link"] = link
        self._record_connection_telemetry(lambda day: day.__setitem__("instancesCreated", day["instancesCreated"] + 1))
        return link

    async def _establish_connection(self) -> None:
        if self.public_status_destroyed:
            raise _error(STOPPED)
        if self.is_connected:
            return

        self._begin_public_outage()
        self.public_recovery_attempts += 1

        if self.tuya is None:
            self.tuya = self._new_link()

        self.connection_attempts += 1
        self.passive_reconnection_attempts += 1
        client = self.tuya
        initial: dict[str, Any] | None = None

        try:
            if self.passive_reconnection_attempts >= DC["WAKE_UP_ATTEMPT_THRESHOLD"]:
                # Wekpoging: tuyapi verbond bij set() zelf; hier verbinden en DPS 1 met de huidige waarde schrijven
                current_on_off = self.device.get_capability_value("onoff") or False

                async def wake_up() -> None:
                    nonlocal initial
                    initial = await client.connect()
                    await client.set({1: current_on_off})

                try:
                    await self._wait_for_connection(DC["WAKE_UP_TIMEOUT_MS"], wake_up)
                except Exception as err:  # noqa: BLE001
                    self.logger(f"TuyaConnectionService: Wake-up attempt failed: {err}")
                if self.tuya is not client:
                    raise _error(CANCELLED)
                if not client.connected:
                    # Een TuyaLink verbindt maar één keer: voor de gewone poging een nieuwe
                    await client.disconnect()
                    initial = None
                    client = self.tuya = self._new_link()

            if not client.connected:
                async def connect() -> None:
                    nonlocal initial
                    initial = await client.connect()

                await self._wait_for_connection(DC["CONNECTION_ATTEMPT_TIMEOUT_MS"], connect)
            if self.tuya is not client:
                raise _error(CANCELLED)

            self._on_link_connected(client)
            self.is_connected = True
            self.has_ever_connected = True
            await self._update_status_timestamp("connected")
            if self.tuya is not client:
                raise _error(CANCELLED)
            self.last_data_event_time = node_compat.now_ms()
            if initial is not None:
                # Wat de warmtepomp bij het verbinden stuurde, als eerste `data`
                self._on_link_data(client, initial, False)
        except Exception as err:
            if self.tuya is not client:
                raise
            await self._destroy_tuya_instance()
            categorized = self._handle_tuya_error(err, "Tuya device connection")
            if self._on_error_handler:
                self._on_error_handler(categorized)
            raise categorized from err

    async def _destroy_tuya_instance(self) -> None:
        """De huidige TuyaLink loslaten; een TuyaLink wordt nooit hergebruikt."""
        link = self.tuya
        self.tuya = None
        self.is_connected = False
        self.heartbeat_in_progress = False
        self._stop_native_heartbeat_monitoring()
        if link is not None:
            try:
                await link.disconnect()
            except Exception as err:  # noqa: BLE001
                self.logger(f"TuyaConnectionService: Error while releasing connection: {err}")

    async def disconnect(self) -> None:
        if self._cancel_connection_wait:
            self._cancel_connection_wait(_error(CANCELLED))
        await self._destroy_tuya_instance()

    async def _verify_connection_health(self) -> bool:
        pre_query = self.last_data_event_received
        try:
            await self.tuya.get()  # type: ignore[union-attr]
            start = node_compat.now_ms()
            while node_compat.now_ms() - start < DC["HEARTBEAT_DATA_EVENT_TIMEOUT_MS"]:
                if self.last_data_event_received > pre_query:
                    return True
                await self._sleep(100)
            return False
        except Exception:  # noqa: BLE001
            return False

    async def force_reconnect(self) -> None:
        active = self.reinitialization or self.connection_operation
        if active is not None:
            await self._join_connection(active)
            return
        await self._run_connection_operation(self._force_reconnect_impl)

    async def _force_reconnect_impl(self) -> None:
        self._stop_reconnect_interval()
        self._stop_heartbeat()
        self._stop_periodic_dps_refresh()
        await self.disconnect()
        await self._wait_for_connection(2000)
        self._reset_error_recovery_state()
        try:
            await self._establish_connection()
        except Exception:
            self.is_connected = False
            self.consecutive_failures += 1
            self._schedule_next_reconnection_attempt()
            raise
        await self._notify_recovery_and_complete_outage()
        if not self.public_status_destroyed:
            self._start_reconnect_interval()
            self._start_heartbeat()
            self._start_periodic_dps_refresh()

    async def send_command(self, dps: dict[int | str, Any]) -> None:
        client = self.tuya
        if client is None or not self.is_connected or self.is_connection_changing():
            raise _error("Device not connected")
        try:
            await client.set(dps)
            self.logger("TuyaConnectionService: Command sent successfully:", dps)
        except Exception as err:
            categorized = self._handle_tuya_error(err, "Send command")
            self.logger("TuyaConnectionService: Error sending command:", categorized.user_message)
            raise categorized from err

    # ── Status ──────────────────────────────────────────────────────────────

    def get_connection_status(self) -> dict[str, Any]:
        return {
            "isConnected": self.is_connected,
            "lastConnected": None,
            "lastDisconnected": None,
            "consecutiveFailures": self.consecutive_failures,
            "circuitBreakerOpen": self.circuit_breaker_open,
            "backoffMultiplier": self.backoff_multiplier,
            "connectionAttempts": self.connection_attempts,
        }

    def get_current_connection_status(self) -> Status:
        return self.current_status

    def get_public_connection_state(self) -> bool | None:
        return self.public_connected

    def get_last_data_received_at(self) -> int | None:
        return self.last_data_event_received if self.last_data_event_received > 0 else None

    @staticmethod
    def _format_time_interval(seconds: int) -> str:
        if seconds < 60:
            return f"{seconds}s"
        minutes, rest = divmod(seconds, 60)
        return f"{minutes}m" if rest == 0 else f"{minutes}m {rest}s"

    def get_formatted_connection_status(self) -> str:
        display = "initializing"
        if self.public_connected is not None:
            display = "connected" if self.public_connected else "disconnected"
        label = self.homey.__(f"connection_status.{display}")
        now = node_compat.now_ms()
        context = ""
        if display == "disconnected" and self.public_outage_started_at > 0:
            context = f" [{(now - self.public_outage_started_at) // 60000} min"
            if self.next_reconnection_time > now:
                seconds = -(-(self.next_reconnection_time - now) // 1000)
                context += f", retry in {self._format_time_interval(int(seconds))}"
            context += "]"

        time_zone = self.homey.clock.get_timezone() or "UTC"
        changed = datetime.fromtimestamp(self.public_status_changed_at / 1000, tz=UTC)
        today = datetime.fromtimestamp(now / 1000, tz=UTC)
        changed_date = get_zoned_date(changed, time_zone)
        same_day = changed_date == get_zoned_date(today, time_zone)
        language = self.homey.get_language()
        if language not in _MONTHS:
            language = "en"
        if same_day:
            time_string = _locale_time(self.public_status_changed_at, language, time_zone, seconds=True)
        else:
            month = _MONTHS[language][changed_date["month"] - 1]
            clock = _locale_time(self.public_status_changed_at, language, time_zone, seconds=False)
            time_string = f"{changed_date['day']}-{month} {clock}"
        return f"{label}{context} ({time_string})"

    async def _update_status_timestamp(self, new_status: Status) -> None:
        if new_status != "connected":
            self._begin_public_outage()
        if self.current_status == new_status:
            return
        previous = self.current_status
        self.current_status = new_status
        self.last_status_change_time = node_compat.now_ms()

        if new_status == "disconnected" and self.last_disconnect_source:
            try:
                if self.device.has_capability("adlar_disconnect_source"):
                    self.device.set_capability_value("adlar_disconnect_source", self.last_disconnect_source)
            except Exception as err:  # noqa: BLE001
                self.logger(f"TuyaConnectionService: Failed to update disconnect_source capability: {err}")

        if previous == "connected" and new_status == "disconnected":
            self._spawn(self._increment_daily_disconnect_count())

        try:
            await self.device.set_store_value("last_connection_timestamp", self.last_status_change_time)
            await self.device.set_store_value("last_connection_status", self.current_status)
            if self.last_disconnect_source:
                await self.device.set_store_value("last_disconnect_source", self.last_disconnect_source)
        except Exception as err:  # noqa: BLE001
            self.logger(f"TuyaConnectionService: Failed to persist connection state: {err}")

    # ── Publieke status: pas bij aanhoudende uitval ─────────────────────────

    def _begin_public_outage(self) -> None:
        if self.public_status_destroyed or self.public_outage_started_at > 0:
            return
        self.public_outage_started_at = node_compat.now_ms()
        self.public_recovery_attempts = 0

        def check() -> None:
            self._public_outage_timer = None
            if self.public_status_destroyed or self.public_outage_started_at == 0:
                return
            if (node_compat.now_ms() - self.public_outage_started_at >= DC["OUTAGE_NOTIFICATION_DELAY_MS"]
                    and self.public_recovery_attempts >= DC["OUTAGE_MIN_RECOVERY_ATTEMPTS"]):
                self._publish_public_connection(False)
            self._public_outage_timer = self.homey.set_timeout(check, DC["RECONNECTION_INTERVAL_MS"])

        self._public_outage_timer = self.homey.set_timeout(check, DC["RECONNECTION_INTERVAL_MS"])

    def _confirm_public_recovery(self) -> None:
        if self.public_status_destroyed:
            return
        self.public_outage_started_at = 0
        self.public_recovery_attempts = 0
        if self._public_outage_timer is not None:
            self.homey.clear_timeout(self._public_outage_timer)
        self._public_outage_timer = None
        self._publish_public_connection(True)

    def _publish_public_connection(self, connected: bool) -> None:
        previous = self._public_status_writes

        async def write() -> None:
            if previous is not None:
                with contextlib.suppress(Exception):
                    await previous
            try:
                await self._write_public_connection(connected)
            except Exception as err:  # noqa: BLE001
                self.logger("TuyaConnectionService: Failed to publish confirmed connection status:", err)

        self._public_status_writes = asyncio.ensure_future(write())

    async def _write_public_connection(self, connected: bool) -> None:
        if self.public_status_destroyed:
            return
        if (self.public_connected == connected and self.public_availability_applied
                and (not self.outage_notification_sent if connected else self.outage_notification_sent)):
            return
        if not connected and self.public_outage_started_at == 0:
            return
        if connected and self.public_outage_started_at > 0:
            return
        if self.public_connected != connected:
            self.device.set_capability_value("adlar_connection_active", connected)
            self.public_connected = connected
            self.public_status_changed_at = node_compat.now_ms()
            try:
                await self.device.set_store_value("public_connection_timestamp", self.public_status_changed_at)
            except Exception as err:  # noqa: BLE001
                self.logger("TuyaConnectionService: Failed to persist public status timestamp:", err)
        self.public_availability_applied = False
        if connected:
            self.device.set_available()
            if self.outage_notification_sent:
                if await self._send_user_notification("Verbinding Hersteld", "Warmtepomp wisselt weer gegevens uit."):
                    self.outage_notification_sent = False
        else:
            self.device.set_unavailable("Heat pump disconnected - attempting reconnection...")
            if self.public_status_destroyed or self.public_outage_started_at == 0:
                return
            self.outage_notification_sent = await self._send_user_notification(
                "Extended Device Outage", "Heat pump remains offline after repeated recovery attempts.")
        self.public_availability_applied = True

    # ── Telemetrie en dagteller ─────────────────────────────────────────────

    def _get_today_key(self) -> str:
        time_zone = self.homey.clock.get_timezone() or "UTC"
        return datetime.fromtimestamp(node_compat.now_ms() / 1000, tz=UTC).astimezone(
            ZoneInfo(time_zone)).strftime("%Y-%m-%d")

    async def _initialize_connection_telemetry(self) -> None:
        try:
            stored = self.device.get_store_value(self.CONNECTION_TELEMETRY_KEY)
            if isinstance(stored, dict) and isinstance(stored.get("days"), list):
                days = [day for day in stored["days"] if isinstance(day, dict) and isinstance(day.get("date"), str)]
                self.connection_telemetry = {"version": 1,
                                             "days": days[-self.CONNECTION_TELEMETRY_RETENTION_DAYS:]}
            self._get_telemetry_day()
        except Exception as err:  # noqa: BLE001
            self.logger("TuyaConnectionService: Failed to load connection telemetry:", err)
            self.connection_telemetry = {"version": 1, "days": []}
            self._get_telemetry_day()

    def _get_telemetry_day(self) -> dict[str, Any]:
        today = self._get_today_key()
        for day in self.connection_telemetry["days"]:
            if day.get("date") == today:
                return day
        day = create_telemetry_day(today)
        self.connection_telemetry["days"].append(day)
        self.connection_telemetry["days"] = self.connection_telemetry["days"][-self.CONNECTION_TELEMETRY_RETENTION_DAYS:]
        return day

    def _record_connection_telemetry(self, record: Callable[[dict[str, Any]], Any]) -> None:
        record(self._get_telemetry_day())
        self._schedule_connection_telemetry_persist()

    def _flush_connection_telemetry(self) -> None:
        if self._telemetry_persist_timer is not None:
            self.homey.clear_timeout(self._telemetry_persist_timer)
            self._telemetry_persist_timer = None
        self._spawn(self._persist_connection_telemetry())
        self._spawn(self._publish_telemetry_capabilities())

    async def _publish_telemetry_capabilities(self) -> None:
        day = self._get_telemetry_day()
        if self.device.has_capability("adlar_zombie_detections_daily"):
            try:
                self.device.set_capability_value("adlar_zombie_detections_daily",
                                                 day["detectors"]["layer1"] + day["detectors"]["layer2"])
            except Exception as err:  # noqa: BLE001
                self.logger("TuyaConnectionService: Failed to update adlar_zombie_detections_daily:", err)
        if self.device.has_capability("adlar_connection_diagnostics"):
            try:
                self.device.set_capability_value("adlar_connection_diagnostics",
                                                 json.dumps(self.connection_telemetry, separators=(",", ":"),
                                                            ensure_ascii=False))
            except Exception as err:  # noqa: BLE001
                self.logger("TuyaConnectionService: Failed to update adlar_connection_diagnostics:", err)

    def _schedule_connection_telemetry_persist(self) -> None:
        if self._telemetry_persist_timer is not None:
            return

        def persist() -> None:
            self._telemetry_persist_timer = None
            self._spawn(self._persist_connection_telemetry())

        self._telemetry_persist_timer = self.homey.set_timeout(persist, 60000)

    async def _persist_connection_telemetry(self) -> None:
        await self.device.set_store_value(self.CONNECTION_TELEMETRY_KEY, self.connection_telemetry)

    def _record_detector(self, detector: TelemetryDetector, zombie: bool = False) -> None:
        if self.telemetry_incident_detector:
            return
        self.telemetry_incident_detector = detector
        self.telemetry_incident_started_at = node_compat.now_ms()

        def record(day: dict[str, Any]) -> None:
            day["detectors"][detector] += 1
            if zombie:
                day["disconnectsZombie"] += 1

        self._record_connection_telemetry(record)
        self._flush_connection_telemetry()

    async def _initialize_daily_disconnect_counter(self) -> None:
        today = self._get_today_key()
        stored_date = self.device.get_store_value(self.DAILY_DISCONNECT_DATE_KEY)
        stored_count = self.device.get_store_value(self.DAILY_DISCONNECT_COUNT_KEY)
        count = stored_count if isinstance(stored_count, (int, float)) and not isinstance(stored_count, bool) else 0
        if not (isinstance(stored_date, str) and stored_date) or stored_date != today:
            count = 0
            await self.device.set_store_value(self.DAILY_DISCONNECT_DATE_KEY, today)
            await self.device.set_store_value(self.DAILY_DISCONNECT_COUNT_KEY, 0)
        if self.device.has_capability("adlar_daily_disconnect_count"):
            try:
                self.device.set_capability_value("adlar_daily_disconnect_count", count)
            except Exception as err:  # noqa: BLE001
                self.logger(f"TuyaConnectionService: Failed to initialize adlar_daily_disconnect_count: {err}")

    async def _increment_daily_disconnect_count(self) -> None:
        today = self._get_today_key()
        stored_date = self.device.get_store_value(self.DAILY_DISCONNECT_DATE_KEY)
        stored_count = self.device.get_store_value(self.DAILY_DISCONNECT_COUNT_KEY)
        valid_count = stored_count if isinstance(stored_count, (int, float)) and not isinstance(stored_count, bool) else 0
        if not (isinstance(stored_date, str) and stored_date) or stored_date != today:
            new_count = 1
        else:
            new_count = valid_count + 1
        await self.device.set_store_value(self.DAILY_DISCONNECT_DATE_KEY, today)
        await self.device.set_store_value(self.DAILY_DISCONNECT_COUNT_KEY, new_count)
        if self.device.has_capability("adlar_daily_disconnect_count"):
            self.device.set_capability_value("adlar_daily_disconnect_count", new_count)

    async def reset_daily_disconnect_counter(self) -> None:
        await self.device.set_store_value(self.DAILY_DISCONNECT_DATE_KEY, self._get_today_key())
        await self.device.set_store_value(self.DAILY_DISCONNECT_COUNT_KEY, 0)
        if self.device.has_capability("adlar_daily_disconnect_count"):
            try:
                self.device.set_capability_value("adlar_daily_disconnect_count", 0)
            except Exception as err:  # noqa: BLE001
                self.logger(f"TuyaConnectionService: Failed to reset adlar_daily_disconnect_count: {err}")

    def get_tuya_instance(self) -> TuyaLink | None:
        return self.tuya

    def is_connection_changing(self) -> bool:
        return self.connection_operation is not None or self.reinitialization is not None

    def is_device_connected(self) -> bool:
        return self.is_connected

    # ── Gebeurtenissen van de TuyaLink ──────────────────────────────────────

    def _on_link_data(self, link: TuyaLink, dps: dict[str, Any], refresh: bool) -> None:
        if link is not self.tuya:
            return
        now = node_compat.now_ms()
        self.last_data_event_time = now
        self.last_data_event_received = now
        self.last_data_event_source = "dp_refresh" if refresh else "data"
        if isinstance(dps, dict) and dps:
            self._confirm_public_recovery()
        key = "dpRefreshEvents" if refresh else "dataEvents"
        self._record_connection_telemetry(lambda day: day.__setitem__(key, day[key] + 1))
        if self.zombie_recovery_attempts > 0:
            self.zombie_recovery_attempts = 0
        handler = self._on_dp_refresh_handler if refresh else self._on_data_handler
        if handler and isinstance(dps, dict):
            handler({"dps": dps})

    def _on_link_connected(self, link: TuyaLink) -> None:
        if link is not self.tuya:
            return
        self.is_connected = True
        self.has_ever_connected = True
        self._spawn(self._update_status_timestamp("connected"))
        self._set_data_event_context("initial_sync")
        self._reset_error_recovery_state()
        self._start_native_heartbeat_monitoring()
        if self._on_connected_handler:
            self._on_connected_handler()

    def _on_link_heartbeat(self, link: TuyaLink) -> None:
        if link is not self.tuya:
            return
        self.last_native_heartbeat_time = node_compat.now_ms()

    def _on_link_disconnected(self, link: TuyaLink, reason: str) -> None:
        if link is not self.tuya:
            return
        self.logger(f"TuyaConnectionService: Connection lost: {reason}")
        idle = round((node_compat.now_ms() - self.last_data_event_time) / 1000)
        self.last_disconnect_source = f"tuya_disconnected_event (idle: {idle}s)"
        self.last_disconnect_time = node_compat.now_ms()
        self._record_detector("clean")
        self.is_connected = False
        self._spawn(self._update_status_timestamp("disconnected"))
        self.backoff_multiplier = min(self.backoff_multiplier * 1.2, 4)
        if self._on_disconnected_handler:
            self._on_disconnected_handler()

    # ── Timers ──────────────────────────────────────────────────────────────

    def _start_reconnect_interval(self) -> None:
        self._stop_reconnect_interval()
        self._schedule_next_reconnection_attempt()

    def _stop_reconnect_interval(self) -> None:
        if self._reconnect_interval is not None:
            self.homey.clear_timeout(self._reconnect_interval)
            self._reconnect_interval = None

    def _start_heartbeat(self) -> None:
        self._stop_heartbeat()
        self._heartbeat_interval = self.homey.set_interval(lambda: self._spawn(self._perform_heartbeat()),
                                                           DC["CONNECTION_HEARTBEAT_INTERVAL_MS"])

    def _stop_heartbeat(self) -> None:
        if self._heartbeat_interval is not None:
            self.homey.clear_interval(self._heartbeat_interval)
            self._heartbeat_interval = None

    def _start_native_heartbeat_monitoring(self) -> None:
        """Laag 0: geen antwoord op de heartbeat binnen 35 s = verbinding weg (elke 10 s gecontroleerd)."""
        self._stop_native_heartbeat_monitoring()
        self.last_native_heartbeat_time = node_compat.now_ms()

        def check() -> None:
            if not self.is_connected:
                return
            since = node_compat.now_ms() - self.last_native_heartbeat_time
            if since > self.NATIVE_HEARTBEAT_TIMEOUT_MS:
                self._record_detector("layer0", True)
                self.is_connected = False
                self.last_disconnect_source = f"layer0_native_heartbeat_timeout ({round(since / 1000)}s)"
                self.last_disconnect_time = node_compat.now_ms()
                self._spawn(self._update_status_timestamp("disconnected"))
                self.consecutive_failures += 1
                self._schedule_next_reconnection_attempt()
                if self._on_disconnected_handler:
                    self._on_disconnected_handler()

        self._native_heartbeat_monitor_interval = self.homey.set_interval(check, self.NATIVE_HEARTBEAT_CHECK_MS)

    def _stop_native_heartbeat_monitoring(self) -> None:
        if self._native_heartbeat_monitor_interval is not None:
            self.homey.clear_interval(self._native_heartbeat_monitor_interval)
            self._native_heartbeat_monitor_interval = None

    def _start_periodic_dps_refresh(self) -> None:
        self._stop_periodic_dps_refresh()

        async def refresh() -> None:
            client = self.tuya
            if not self.is_connected or client is None or self.connection_operation is not None:
                return
            before = self.last_data_event_received
            self._set_data_event_context("dps_refresh")
            try:
                await client.get()
                if client is not self.tuya:
                    return
                await self._sleep(500)
                if client is not self.tuya:
                    return
                if self.last_data_event_received > before:
                    self.last_data_event_time = node_compat.now_ms()
            except Exception as err:  # noqa: BLE001
                self.logger(f"TuyaConnectionService: DPS refresh failed: {err}")

        self._dps_refresh_interval = self.homey.set_interval(lambda: self._spawn(refresh()),
                                                             DC["DPS_REFRESH_INTERVAL_MS"])

    def _stop_periodic_dps_refresh(self) -> None:
        if self._dps_refresh_interval is not None:
            self.homey.clear_interval(self._dps_refresh_interval)
            self._dps_refresh_interval = None

    # ── Heartbeat: laag 1 (DPS opvragen) en laag 2 (DPS 1 schrijven) ────────

    async def _request_with_timeout(self, request: Awaitable[Any], message: str) -> Exception | None:
        try:
            await asyncio.wait_for(request, DC["HEARTBEAT_TIMEOUT_MS"] / 1000)
            self.last_successful_request_at = node_compat.now_ms()
            return None
        except TimeoutError:
            return _error(message)
        except Exception as err:  # noqa: BLE001
            return err

    async def _perform_heartbeat(self) -> None:
        client = self.tuya
        if client is None or self.connection_operation is not None or self.reinitialization is not None:
            return

        if not self.is_connected:
            outage = node_compat.now_ms() - self.outage_start_time if self.outage_start_time > 0 else 0
            if outage < DC["HEARTBEAT_DISCONNECTED_DELAY_MS"]:
                return
            # Wekpoging tijdens lange uitval
            current_on_off = self.device.get_capability_value("onoff") or False
            try:
                await asyncio.wait_for(client.set({1: current_on_off}), DC["WAKE_UP_TIMEOUT_MS"] / 1000)
                if client is not self.tuya:
                    return
                self.last_data_event_time = node_compat.now_ms()
            except Exception as err:  # noqa: BLE001
                self.logger(f"TuyaConnectionService: Heartbeat wake-up probe failed: {err}")
            return

        if self.heartbeat_in_progress:
            return
        if node_compat.now_ms() - self.last_data_event_time < DC["CONNECTION_HEARTBEAT_INTERVAL_MS"] * 0.5:
            return

        self.heartbeat_in_progress = True
        self.last_heartbeat_time = node_compat.now_ms()
        try:
            pre_layer1 = self.last_data_event_received
            self._set_data_event_context("heartbeat_probe")
            layer1_error = await self._request_with_timeout(client.get(), "Heartbeat get() timeout")
            if client is not self.tuya:
                return
            layer1_data = await self._wait_for_data_event(DC["HEARTBEAT_DATA_EVENT_TIMEOUT_MS"], pre_layer1)
            if client is not self.tuya:
                return
            self._record_layer("layer1", layer1_error, layer1_data)
            if layer1_data:
                self.last_data_event_time = node_compat.now_ms()
                return

            current_on_off = self.device.get_capability_value("onoff") or False
            pre_layer2 = self.last_data_event_received
            layer2_error = await self._request_with_timeout(client.set({1: current_on_off}), "Heartbeat set() timeout")
            if client is not self.tuya:
                return
            layer2_data = await self._wait_for_data_event(DC["HEARTBEAT_DATA_EVENT_TIMEOUT_MS"], pre_layer2)
            if client is not self.tuya:
                return
            self._record_layer("layer2", layer2_error, layer2_data)
            if layer2_data:
                self.last_data_event_time = node_compat.now_ms()
                return

            layer1_status = f"failed: {layer1_error}" if layer1_error else "no data event"
            layer2_status = f"failed: {layer2_error}" if layer2_error else "no data event"
            self.last_disconnect_source = f"zombie_heartbeat (Layer1={layer1_status}, Layer2={layer2_status})"
            self.last_disconnect_time = node_compat.now_ms()
            self._record_detector("layer1" if layer1_error else "layer2", not layer1_error and not layer2_error)

            self.zombie_recovery_attempts += 1
            if self.zombie_recovery_attempts <= 1:
                await self.force_reconnect()
            elif self.connection_operation is None and self.reinitialization is None:
                await self._run_connection_operation(self._reinitialize_connection)
        except Exception as err:  # noqa: BLE001
            if client is not self.tuya:
                return
            self.last_disconnect_source = f"heartbeat_exception ({err})"
            self.last_disconnect_time = node_compat.now_ms()
            self.is_connected = False
            self._spawn(self._update_status_timestamp("disconnected"))
            self.consecutive_failures += 1
            self._schedule_next_reconnection_attempt()
        finally:
            if client is self.tuya:
                self.heartbeat_in_progress = False

    def _record_layer(self, layer: str, error: Exception | None, data_received: bool) -> None:
        outcome = "none"
        if error is not None:
            outcome = "request_failed"
        elif data_received:
            outcome = self.last_data_event_source or "none"
        self._record_connection_telemetry(lambda day: day[layer].__setitem__(outcome, day[layer][outcome] + 1))

    async def _wait_for_data_event(self, timeout_ms: float, previous: int) -> bool:
        start = node_compat.now_ms()
        while True:
            await self._sleep(100)
            if self.last_data_event_received > previous:
                return True
            if node_compat.now_ms() - start >= timeout_ms:
                return False

    # ── Opnieuw verbinden ───────────────────────────────────────────────────

    def _set_reconnect_timer(self, fn: Callable[[], None], ms: float) -> None:
        self._reconnect_interval = self.homey.set_timeout(fn, ms)

    def _schedule_next_reconnection_attempt(self) -> None:
        if self.public_status_destroyed:
            return
        # Zoals de hoofdrepo: een nog lopende timer wordt niet opgeruimd, alleen overschreven
        now = node_compat.now_ms()
        if self.has_ever_connected and not self.is_connected and self.outage_start_time == 0:
            self.outage_start_time = now
            self.outage_id = f"outage-{self.outage_start_time}"

        if self.is_connected:
            since = now - self.last_data_event_time
            if since > DC["STALE_CONNECTION_THRESHOLD_MS"]:
                # Laag 3: verbonden, maar te lang geen gegevens
                idle_minutes = round(since / 60000)
                threshold = DC["STALE_CONNECTION_THRESHOLD_MS"] / 60000
                self.last_disconnect_source = (f"stale_connection (idle: {idle_minutes}min, "
                                               f"threshold: {threshold:g}min)")
                self.last_disconnect_time = now
                self._record_detector("layer3", True)
                self.is_connected = False
                self._spawn(self._update_status_timestamp("error"))
                self.backoff_multiplier = min(self.backoff_multiplier * 1.5, 8)
            else:
                if self.outage_start_time > 0 or self.telemetry_incident_started_at > 0:
                    self._spawn(self._notify_recovery_and_complete_outage())
                self._set_reconnect_timer(self._schedule_next_reconnection_attempt, DC["RECONNECTION_INTERVAL_MS"])
                return

        if self.circuit_breaker_open:
            since_open = now - self.circuit_breaker_open_time
            if since_open < self.circuit_breaker_reset_time:
                if since_open % 30000 < 10000:
                    self._spawn(self._probe_internet())
                self._set_reconnect_timer(self._schedule_next_reconnection_attempt, 10000)
                return
            self.circuit_breaker_cycles += 1
            self.circuit_breaker_open = False
            if self.circuit_breaker_cycles >= self.MAX_CIRCUIT_BREAKER_CYCLES:
                self.backoff_multiplier = 8
            else:
                self.consecutive_failures = 0
                self.backoff_multiplier = 1

        interval = min(DC["RECONNECTION_INTERVAL_MS"] * self.backoff_multiplier, self.max_backoff_seconds * 1000)
        since_last = now - self.next_reconnection_time if self.next_reconnection_time > 0 else 0
        if since_last > self.MAX_RECONNECTION_INTERVAL_MS:
            interval = 1000
        self.next_reconnection_time = now + interval

        def attempt() -> None:
            async def run() -> None:
                try:
                    await self._attempt_reconnection_with_recovery()
                except Exception as err:  # noqa: BLE001
                    self.logger(f"TuyaConnectionService: Reconnection attempt failed: {err}")
                    self.backoff_multiplier = min(self.backoff_multiplier * 2, 32)
                    self.consecutive_failures += 1
                    self._schedule_next_reconnection_attempt()

            self._spawn(run())

        self._set_reconnect_timer(attempt, interval)

    async def _probe_internet(self) -> None:
        """Tijdens de afkoeltijd van de stroomonderbreker: werkt DNS weer, dan meteen een nieuwe poging."""
        try:
            await asyncio.get_running_loop().getaddrinfo("google.com", None)
        except OSError:
            return
        self.circuit_breaker_open = False
        self.circuit_breaker_cycles = 0
        self.consecutive_failures = 0
        self._schedule_next_reconnection_attempt()

    async def _attempt_reconnection_with_recovery(self) -> None:
        if self.public_status_destroyed or self.connection_operation is not None or self.reinitialization is not None:
            return
        await self._run_connection_operation(self._reconnect_automatically)

    async def _reconnect_automatically(self) -> None:
        if self.is_connected:
            self._reset_error_recovery_state()
            await self._notify_recovery_and_complete_outage()
            return
        self._record_connection_telemetry(lambda day: day.__setitem__("reconnectAttempts", day["reconnectAttempts"] + 1))
        await self._destroy_tuya_instance()
        await self._wait_for_connection(2000)
        await self._update_status_timestamp("reconnecting")
        try:
            await self._establish_connection()
            self._reset_error_recovery_state()
            await self._notify_recovery_and_complete_outage()
            self._schedule_next_reconnection_attempt()
        except Exception as err:  # noqa: BLE001
            if self.public_status_destroyed:
                return
            categorized = err if isinstance(err, CategorizedError) else self._handle_tuya_error(err, "Reconnect")
            self.consecutive_failures += 1
            await self._update_recovery_strategy(categorized)
            self._begin_public_outage()
            self._schedule_next_reconnection_attempt()

    async def _update_recovery_strategy(self, error: CategorizedError) -> None:
        if not error.recoverable:
            await self._update_status_timestamp("error")
            self.backoff_multiplier = min(self.backoff_multiplier * 2, 32)
        else:
            self.backoff_multiplier = min(self.backoff_multiplier * 1.5, 16)
        if self.consecutive_failures >= DC["MAX_CONSECUTIVE_FAILURES"] * 2:
            self.circuit_breaker_open = True
            self.circuit_breaker_open_time = node_compat.now_ms()

    def _reset_error_recovery_state(self) -> None:
        self.consecutive_failures = 0
        self.backoff_multiplier = 1
        self.circuit_breaker_open = False
        self.circuit_breaker_open_time = 0
        self.circuit_breaker_cycles = 0
        self.next_reconnection_time = 0
        self.passive_reconnection_attempts = 0

    async def _notify_recovery_and_complete_outage(self) -> None:
        if self.telemetry_incident_started_at > 0:
            duration = node_compat.now_ms() - self.telemetry_incident_started_at

            def record(day: dict[str, Any]) -> None:
                day["recoveryCount"] += 1
                day["totalRecoveryMs"] += duration

            self._record_connection_telemetry(record)
            self.telemetry_incident_started_at = 0
            self.telemetry_incident_detector = None
            self._flush_connection_telemetry()
        self.outage_start_time = 0
        self.total_outage_duration = 0
        self.outage_id = None

    def _set_data_event_context(self, context: str) -> None:
        self.data_event_context = context
        if self._context_reset_timer is not None:
            self.homey.clear_timeout(self._context_reset_timer)

        def reset() -> None:
            self.data_event_context = "spontaneous"
            self._context_reset_timer = None

        self._context_reset_timer = self.homey.set_timeout(reset, 2000)

    def _handle_tuya_error(self, error: BaseException, context: str) -> CategorizedError:
        return TuyaErrorCategorizer.categorize(error, context)

    async def _send_user_notification(self, title: str, message: str) -> bool:  # noqa: ARG002 - zoals de hoofdrepo
        try:
            await self.homey.notifications.create_notification({"excerpt": f"{self.device.get_name()}: {title}"})
            return True
        except Exception as err:  # noqa: BLE001
            self.logger(f"TuyaConnectionService: Failed to send notification: {err}")
            return False

    def get_diagnostics(self) -> dict[str, Any]:
        return {
            "isConnected": self.is_connected,
            "consecutiveFailures": self.consecutive_failures,
            "backoffMultiplier": self.backoff_multiplier,
            "circuitBreakerOpen": self.circuit_breaker_open,
            "circuitBreakerOpenTime": self.circuit_breaker_open_time,
            "connectionAttempts": self.connection_attempts,
            "hasReconnectInterval": self._reconnect_interval is not None,
            "tuyaInstanceExists": self.tuya is not None,
            "lastSuccessfulRequestAt": self.last_successful_request_at,
            "outageId": self.outage_id,
            "outageNotificationSent": self.outage_notification_sent,
            "connectionTelemetry": self.connection_telemetry,
        }

    async def destroy(self) -> None:
        self.public_status_destroyed = True
        if self._cancel_connection_wait:
            self._cancel_connection_wait(_error(STOPPED))
        if self._public_outage_timer is not None:
            self.homey.clear_timeout(self._public_outage_timer)
        self._public_outage_timer = None
        self._stop_reconnect_interval()
        self._stop_heartbeat()
        self._stop_native_heartbeat_monitoring()
        self._stop_periodic_dps_refresh()
        if self._context_reset_timer is not None:
            self.homey.clear_timeout(self._context_reset_timer)
            self._context_reset_timer = None
        if self._telemetry_persist_timer is not None:
            self.homey.clear_timeout(self._telemetry_persist_timer)
            self._telemetry_persist_timer = None
        try:
            await self._persist_connection_telemetry()
        except Exception as err:  # noqa: BLE001
            self.logger(f"TuyaConnectionService: Failed to persist telemetry on destroy: {err}")
        await self._destroy_tuya_instance()
