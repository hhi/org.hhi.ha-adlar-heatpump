"""Port van lib/modbus/protocol/modbus-tcp-service.ts — generieke Modbus TCP-service.

Pad: Home Assistant → Elfin EW11A (RS485-naar-TCP, poort 502) → warmtepomp Modbus RTU.

Protocol-agnostische Modbus TCP-client:
  - verbindingsbeheer (connect, reconnect met backoff, destroy)
  - FC03 (read_holding_registers), FC06 (write_single_register), FC01/FC05 (coils)
  - registercache (adres → uint16)
  - poll-engine met meerdere groepen
  - batchvertraging tussen verzoeken (voor trage bridges)

Bevat GEEN apparaatspecifieke logica (registers, schaalfactoren, momentopnamen).

Verschillen met de hoofdrepo (transport, niet het gedrag):
  - pymodbus ``AsyncModbusTcpClient`` in plaats van jsmodbus op een ``net.Socket``. Een "socket" is hier een
    ``_Session`` om één client; na sluiten wordt een nieuwe gemaakt, zoals de hoofdrepo een nieuwe socket maakt.
  - pymodbus herverbindt zelf niet (``reconnect_delay=0``) en probeert een verzoek niet opnieuw (``retries=0``):
    herverbinden doet deze service, met dezelfde backoff als de hoofdrepo.
  - TCP keep-alive en de socket-idle-timeout van Node bestaan hier niet; een weggevallen verbinding merkt
    pymodbus bij het volgende verzoek of via ``trace_connect``.
  - Foutmeldingen van pymodbus worden vertaald naar teksten die ``classify_error`` herkent (zoals bij jsmodbus).
  - De foutregel die pymodbus zelf logt bij een onbeantwoord verzoek vervalt (``timeout_watch``).
  - pymodbus koppelt een antwoord net als jsmodbus op transactie-ID en functiecode; het aantal registers en de
    schrijfecho controleert deze service zelf, zoals de hoofdrepo.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Callable, Literal, NotRequired, TypedDict

from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ConnectionException, ModbusException, ModbusIOException

from ...shared.node_compat import GLOBAL_TIMER_PROVIDER, EventEmitter, TimerProvider, now_ms, spawn
from .timeout_watch import own_request
from .write_origin import WriteOrigin, current_write_origin, without_write_origin

_LOGGER = logging.getLogger(__name__)

# ============================================================================
# MODBUS BLOCK ERROR
# ============================================================================

# 'mismatch': antwoord past niet bij het verzoek (aantal registers of echo)
ModbusErrorCode = Literal["unsupported", "protocol", "timeout", "disconnect", "mismatch", "unknown"]


class ModbusBlockError(Exception):
    def __init__(self, message: str, code: ModbusErrorCode, block_start: int, group_name: str, optional: bool):
        super().__init__(message)
        self.code = code
        self.block_start = block_start
        self.group_name = group_name
        self.optional = optional


class ModbusMismatchInfo(TypedDict):
    """Wat er bij een verworpen antwoord gevraagd en ontvangen is."""
    at: int  # tijdstip van de afwijzing (ms)
    fc: int  # functiecode van het verzoek (1, 3, 4, 5 of 6)
    start: int  # startadres van het verzoek
    kind: Literal["length", "echo"]  # 'length': verkeerd aantal registers/bytes; 'echo': schrijfecho wijkt af
    expected: int  # gevraagd aantal registers (length) of verstuurde waarde (echo)
    received: int  # ontvangen aantal registers (length) of teruggestuurde waarde (echo)
    receivedAddress: NotRequired[int]  # teruggestuurd adres (alleen bij echo); bij FC05 alleen het adres gecontroleerd


class ModbusUnconfirmedInfo(TypedDict):
    """Een gepolde wijziging van een beschrijfbaar register die het direct herlezen niet bevestigde. Een antwoord
    van een ander verzoek met hetzelfde aantal registers komt door de lengtecontrole; het herlezen vangt het."""
    at: int  # tijdstip van het herlezen (ms)
    start: int  # startadres van het blok
    count: int  # aantal registers van het blok
    address: int  # eerste beschrijfbare register dat afweek
    previous: int | None  # laatst bevestigde waarde; None bij de eerste lezing (geen referentie)
    first: int  # waarde bij de eerste van de twee lezingen
    second: int  # waarde bij het herlezen


class ModbusResponseStats(TypedDict):
    """Verworpen en niet bevestigde antwoorden in de lopende sessie van de service."""
    mismatches: int
    lastMismatch: ModbusMismatchInfo | None
    unconfirmed: int
    lastUnconfirmed: ModbusUnconfirmedInfo | None


class ModbusResponseMismatchError(Exception):
    """Het antwoord past niet bij het verzoek: de gateway of de RS485-bus koppelde een antwoord aan het verkeerde
    verzoek. De Modbus-client controleert transactie-ID en functiecode, niet het aantal registers of de echo."""

    def __init__(self, message: str, info: ModbusMismatchInfo) -> None:
        super().__init__(message)
        self.info = info


def classify_error(err: BaseException) -> ModbusErrorCode:
    if isinstance(err, ModbusResponseMismatchError):
        return "mismatch"
    msg = str(err).lower()
    if "illegal data address" in msg:
        return "unsupported"
    if "illegal data value" in msg:
        return "protocol"
    if "timeout" in msg:
        return "timeout"
    if "connection closed" in msg or "econnreset" in msg:
        return "disconnect"
    return "unknown"


# Modbus-exceptioncodes → teksten zoals jsmodbus ze geeft
_EXCEPTION_TEXT = {
    1: "Illegal Function", 2: "Illegal Data Address", 3: "Illegal Data Value", 4: "Slave Device Failure",
    5: "Acknowledge", 6: "Slave Device Busy", 10: "Gateway Path Unavailable", 11: "Gateway Target Device Failed",
}

# ============================================================================
# CONFIGURATIE
# ============================================================================


class WatchedBaselineEntry(TypedDict):
    """Laatst geziene waarde van een bewaakt register en sinds wanneer hij die waarde heeft."""
    value: int
    seenAt: int


# Opgeslagen basiswaarden, sleutel = registeradres (decimaal, als tekst)
WatchedBaseline = dict[str, WatchedBaselineEntry]


@dataclass
class WatchedRegisterConfig:
    addresses: frozenset[int] | set[int]
    loadBaseline: Callable[[], WatchedBaseline | None] | None = None  # noqa: N815
    saveBaseline: Callable[[WatchedBaseline], None] | None = None  # noqa: N815


@dataclass
class ModbusTcpConfig:
    # IP-adres van de Modbus TCP gateway (bijv. Elfin EW11A)
    host: str
    # TCP-poort. Elfin EW11A Modbus TCP mode: 502 (of 1502).
    port: int = 502
    # Modbus Unit ID — in de MBAP-header meegestuurd.
    unitId: int = 1  # noqa: N815 — sleutel zoals in de hoofdrepo
    # Request timeout in ms
    timeoutMs: int = 5_000  # noqa: N815
    # Extra delay tussen FC03/FC06/FC05 operaties (ms). Nodig voor RS485 bridges die rust nodig hebben.
    batchDelayMs: int = 90  # noqa: N815
    # Pauze na een verworpen antwoord (ms). Een laat antwoord dat nog in de gateway hangt, komt dan aan terwijl er
    # geen verzoek openstaat; de client negeert het dan.
    mismatchPauseMs: int = 1_000  # noqa: N815
    # Max reconnect pogingen (0 = onbeperkt)
    maxReconnects: int = 0  # noqa: N815
    # Optionele timer-facade; leeg = timers op de asyncio-lus
    timerProvider: TimerProvider | None = None  # noqa: N815
    # Optioneel: instelregisters waarvan de herkomst van een wijziging wordt bepaald (eigen schrijfactie of buiten
    # de app), met opslag van de laatst geziene waarden.
    watchedRegisters: WatchedRegisterConfig | None = None  # noqa: N815
    # Optioneel: registers waarvan een gepolde wijziging, en de eerste lezing na een start, pas telt als het direct
    # herlezen van het blok dezelfde waarde geeft (beschrijfbare instelregisters).
    confirmRegisters: frozenset[int] | set[int] | None = None  # noqa: N815


# ============================================================================
# POLL GROUP DEFINITIE
# ============================================================================


class PollBlock(TypedDict, total=False):
    start: int
    count: int
    label: str
    optional: bool  # afwezig = required


@dataclass
class AdaptivePolling:
    enabled: bool
    activeIntervalMs: int  # noqa: N815
    idleIntervalMs: int  # noqa: N815


@dataclass
class PollGroup:
    name: str
    intervalMs: int  # noqa: N815
    blocks: list[PollBlock]
    adaptive: AdaptivePolling | None = None


# ============================================================================
# RECONNECT CONSTANTEN
# ============================================================================

BACKOFF_BASE = 2_000
BACKOFF_MAX = 60_000

RegisterChangeSource = Literal["poll", "expert-read", "expert-write"]
RegisterChangeLogMode = Literal["poll", "cache"]

# Herkomst van de laatste wijziging van een bewaakt register:
#   - een WriteOrigin: eigen schrijfactie via die route
#   - 'pump-adjusted': eerste poll na een eigen schrijfactie gaf een andere waarde
#   - 'external': pollwijziging zonder eigen schrijfactie ervoor
#   - 'external-offline': gewijzigd terwijl de app niet verbonden was
#   - 'baseline': eerste waarneming, nog geen opgeslagen waarde
RegisterOrigin = WriteOrigin | Literal["pump-adjusted", "external", "external-offline", "baseline"]


class RegisterChangeEntry(TypedDict):
    firstSeen: int
    lastChanged: int
    changeCount: int
    pollChangeCount: int
    actionChangeCount: int
    cacheChangeCount: int
    intervals: list[int]  # laatste 50 tussenpozen tussen wijzigingen in ms
    lastValue: int
    previousValue: int | None
    previousChangedAt: int | None
    lastSource: RegisterChangeSource
    lastWriter: NotRequired[WriteOrigin]  # route van de laatste eigen schrijfactie
    lastOrigin: NotRequired[RegisterOrigin]  # herkomst van de laatste wijziging; alleen voor bewaakte registers
    awaitingReadback: NotRequired[bool]  # eigen schrijfactie gedaan, eerstvolgende poll is de readback
    lastPolledAt: NotRequired[int]  # tijdstip van de laatste poll van dit register


class _SessionClosedError(ConnectionError):
    """Lopend verzoek afgewezen omdat de verbinding sloot (``Offline`` van jsmodbus)."""


class _Session:
    """Eén verbinding (de ``net.Socket`` van de hoofdrepo)."""

    def __init__(self, cfg: ModbusTcpConfig, on_trace: Any) -> None:
        self.client = AsyncModbusTcpClient(
            cfg.host, port=cfg.port, timeout=cfg.timeoutMs / 1000, retries=0, reconnect_delay=0,
            trace_connect=on_trace,
        )
        self.destroyed = False
        self.closed = False

    @property
    def writable_ended(self) -> bool:
        return self.destroyed

    def close(self) -> None:
        self.client.close()
        self.reject_pending()

    def reject_pending(self) -> None:
        """Wijs een lopend verzoek af, zoals jsmodbus doet bij elke 'close' van de socket, ook als de unit de
        verbinding sloot.

        pymodbus laat het antwoord van een lopend verzoek openstaan tot de timeout; zonder deze afwijzing overleeft
        een poll het stoppen van de service. De fout is geen ``ConnectionException``, zodat ``_request`` er geen
        socketfout van maakt: jsmodbus wijst af zonder 'error' van de socket.
        """
        pending = getattr(self.client.ctx, "response_future", None)
        if pending is not None and not pending.done():
            pending.set_exception(_SessionClosedError("connection to modbus server closed"))
            pending.exception()  # als opgehaald markeren: zonder lopend verzoek wacht niemand op dit antwoord


@dataclass
class _Stats:
    polls: int = 0
    errors: int = 0
    reconnects: int = 0
    lastPollMs: int = 0  # noqa: N815
    # Verworpen antwoorden in deze sessie van de service
    mismatches: int = 0
    lastMismatch: ModbusMismatchInfo | None = None  # noqa: N815
    # Gepolde wijzigingen van beschrijfbare registers die het herlezen niet bevestigde
    unconfirmed: int = 0
    lastUnconfirmed: ModbusUnconfirmedInfo | None = None  # noqa: N815


class ModbusTcpService(EventEmitter):
    """Events:
      'connected'                     — TCP verbinding succesvol
      'disconnected' (reason: str)    — verbinding verbroken
      'reconnecting' (attempt, delayMs)
      'error' (err, ctx)
      'poll-complete' (groupName)     — alle blokken in poll-groep geslaagd
      'poll-partial'  (groupName)     — required blokken OK, ≥1 optional blok gefaald
      'mismatch'      (info)          — antwoord verworpen (aantal registers of echo)
      'unconfirmed'   (info)          — wijziging niet bevestigd bij herlezen
    """

    def __init__(self, cfg: ModbusTcpConfig) -> None:
        super().__init__()
        self.cfg = cfg
        self._timers: TimerProvider = cfg.timerProvider or GLOBAL_TIMER_PROVIDER
        self._debug = False

        # Holding register cache: adres → unsigned 16-bit
        self.cache: dict[int, int] = {}
        # Per-register poll-wijzigingsstatistieken (in-memory, reset bij herstart)
        self.change_log: dict[int, RegisterChangeEntry] = {}
        # Per-register cache-observaties (in-memory, reset bij herstart)
        self.cache_change_log: dict[int, RegisterChangeEntry] = {}

        # Bewaakte instelregisters (herkomst van wijzigingen)
        self._watched = frozenset(cfg.watchedRegisters.addresses) if cfg.watchedRegisters else frozenset()
        # Beschrijfbare registers waarvan een gepolde wijziging eerst bevestigd wordt
        self._confirm = frozenset(cfg.confirmRegisters or ())
        # Laatst geziene waarden van bewaakte registers, ook over herstarts
        self._baseline: dict[int, WatchedBaselineEntry] = {}
        self._baseline_dirty = False
        # Begin van de huidige TCP-sessie; polls daarvóór horen bij een vorige sessie
        self._session_started_at = 0
        # Geen nieuwe verzoeken vóór dit tijdstip (pauze na een verworpen antwoord)
        self._quiet_until = 0

        self._connected = False
        self._destroyed = False
        self._stopped = False
        self._session_generation = 0
        self._connecting: asyncio.Future | None = None
        self._closing: asyncio.Future | None = None
        self._batch_timers: dict[Any, asyncio.Future] = {}
        self._reconnect_n = 0
        self._reconnect_tm: Any = None
        self._poll_timers: dict[str, Any] = {}
        self._poll_groups: list[PollGroup] = []
        self._poll_generation = 0
        self._request_lock = asyncio.Lock()   # één verzoek tegelijk, zoals de wachtrij van jsmodbus

        self.stats = _Stats()
        self._load_baseline()
        self.socket = self._new_session()

    @property
    def connected(self) -> bool:
        return self._connected

    def set_debug(self, on: bool) -> None:
        """Schakel debug logging in/uit."""
        self._debug = on

    def _log(self, *args: Any) -> None:
        if self._debug:
            _LOGGER.debug("[ModbusTCP] %s", " ".join(str(a) for a in args))

    # ── Sessie (socket) en gebeurtenissen ─────────────────────────────────────

    def _new_session(self) -> _Session:
        holder: dict[str, _Session] = {}
        session = _Session(self.cfg, lambda connected: self._on_trace(holder["s"], connected))
        holder["s"] = session
        return session

    def _current(self, socket: _Session) -> bool:
        return socket is self.socket and not self._stopped and not self._destroyed

    def _on_trace(self, socket: _Session, connected: bool) -> None:
        if connected:
            return  # afgehandeld in connect(), na een geslaagde verbinding
        socket.closed = True
        socket.reject_pending()
        self._on_close(socket, had_error=True)

    def _on_connect(self, socket: _Session) -> None:
        if not self._current(socket) or socket.destroyed:
            return
        self._connected = True
        self._reconnect_n = 0
        self._session_started_at = now_ms()
        self.stats.lastPollMs = now_ms()
        self._log(f"Connected to {self.cfg.host}:{self.cfg.port} (unit {self.cfg.unitId})")
        self.emit("connected")

    def _on_close(self, socket: _Session, had_error: bool) -> None:
        if not self._current(socket) or not self._connected:
            return
        self._connected = False
        self._session_generation += 1
        self._stop_polling()
        self._cancel_batch_delays()
        self._log(f"Disconnected (hadError={had_error})")
        self.emit("disconnected", "socket error" if had_error else "remote closed")
        if not self._destroyed:
            self._schedule_reconnect()

    def _on_socket_error(self, socket: _Session, err: BaseException) -> None:
        """Verzoek mislukt omdat de verbinding weg is: zoals 'error' + 'close' van de socket."""
        if not self._current(socket):
            return
        self._log(f"Socket error: {err}")
        self.emit("error", err, "socket")
        if not socket.closed:
            socket.closed = True
            socket.destroyed = True
            socket.close()
            self._on_close(socket, had_error=True)

    # ── Verbindingsbeheer ──────────────────────────────────────────────────────

    async def connect(self) -> None:
        if self._destroyed:
            raise RuntimeError("Service destroyed")
        if self._closing:
            await self._closing
        if self._destroyed:
            raise RuntimeError("Service destroyed")
        if self._connecting:
            await asyncio.shield(self._connecting)
            return
        self._stopped = False
        if self._connected:
            return
        self._clear_backoff()
        if self.socket.destroyed or self.socket.closed:
            self.socket = self._new_session()
        socket = self.socket

        self._log(f"Connecting to {self.cfg.host}:{self.cfg.port}...")

        async def _do_connect() -> None:
            ok = await socket.client.connect()
            if not ok:
                socket.closed = True
                socket.destroyed = True
                raise ConnectionError(f"Connection refused or timeout: {self.cfg.host}:{self.cfg.port}")
            self._on_connect(socket)
            if not self._is_active(socket):
                raise ConnectionError("Modbus session closed")

        connecting = asyncio.ensure_future(_do_connect())
        self._connecting = connecting
        try:
            await connecting
        finally:
            if self._connecting is connecting:
                self._connecting = None

    async def disconnect(self) -> None:
        was_connected = self._connected
        self._stopped = True
        self._session_generation += 1
        self._connected = False
        self._stop_polling()
        self._clear_backoff()
        self._cancel_batch_delays()
        closing = self._close_socket()
        if was_connected and not self._destroyed:
            self.emit("disconnected", "manual")
        await closing

    async def destroy(self) -> None:
        self._destroyed = True
        await self.disconnect()
        self.remove_all_listeners()

    async def _close_socket(self) -> None:
        if self._closing:
            await self._closing
            return
        socket = self.socket
        if socket.closed and socket.destroyed:
            return
        socket.destroyed = True
        socket.closed = True
        socket.close()

    def _is_active(self, socket: _Session) -> bool:
        return (socket is self.socket and self._connected and not self._stopped
                and not self._destroyed and not socket.destroyed and not socket.writable_ended)

    def _assert_active(self, socket: _Session) -> None:
        if not self._is_active(socket):
            raise ConnectionError("Modbus session closed")

    def _schedule_reconnect(self) -> None:
        if self._destroyed or self._stopped or self._reconnect_tm:
            return
        self._reconnect_n += 1
        self.stats.reconnects += 1

        max_reconnects = self.cfg.maxReconnects
        if max_reconnects > 0 and self._reconnect_n > max_reconnects:
            self.emit("error", RuntimeError(f"Max reconnects ({max_reconnects}) bereikt"), "reconnect")
            return

        ms = min(BACKOFF_BASE * 2 ** (self._reconnect_n - 1), BACKOFF_MAX)
        self._log(f"Reconnect #{self._reconnect_n} in {ms}ms")
        self.emit("reconnecting", self._reconnect_n, ms)

        if self._destroyed or self._stopped:
            return

        generation = self._session_generation
        socket = self.socket
        holder: dict[str, Any] = {}

        def fire() -> None:
            if self._reconnect_tm is not holder.get("t"):
                return
            self._reconnect_tm = None
            if (generation != self._session_generation or socket is not self.socket
                    or self._destroyed or self._stopped or self._connected):
                return
            spawn(self._attempt_reconnect())

        # Transport-timers erven geen schrijfherkomst van de aanroep die verbond.
        holder["t"] = without_write_origin(lambda: self._timers.set_timeout(fire, ms))
        self._reconnect_tm = holder["t"]

    def _clear_backoff(self) -> None:
        if self._reconnect_tm:
            self._timers.clear_timeout(self._reconnect_tm)
            self._reconnect_tm = None

    async def _attempt_reconnect(self) -> None:
        if self._destroyed or self._stopped or self._connected:
            return
        try:
            await self.connect()
            if self._is_active(self.socket) and self._poll_groups:
                self.start_polling(self._poll_groups)
        except Exception:  # noqa: BLE001
            self._schedule_reconnect()

    async def _ensure_connected(self) -> None:
        """Zorgt voor een actieve verbinding voor een schrijfoperatie: geplande backoff annuleren en direct
        opnieuw verbinden, zonder backoff-vertraging."""
        if self._destroyed:
            raise RuntimeError("Service destroyed")
        if self._stopped:
            raise ConnectionError("Modbus session closed")
        if self._is_active(self.socket):
            return
        self._clear_backoff()
        await self.connect()
        self._assert_active(self.socket)
        if self._poll_groups:
            self.start_polling(self._poll_groups)

    # ── Modbus TCP operaties ──────────────────────────────────────────────────

    async def _request(self, socket: _Session, call: Any) -> Any:
        """Eén verzoek via pymodbus; fouten als teksten die ``classify_error`` herkent."""
        async with self._request_lock:
            self._assert_active(socket)
            try:
                with own_request():
                    result = await call()
            except ModbusIOException as err:
                raise TimeoutError(f"Timeout: {err}") from err
            except ConnectionException as err:
                self._on_socket_error(socket, err)
                raise ConnectionError(f"Connection closed: {err}") from err
            except ModbusException as err:
                raise RuntimeError(str(err)) from err
        if result.isError():
            code = getattr(result, "exception_code", None)
            raise RuntimeError(_EXCEPTION_TEXT.get(code, f"Modbus exception {code}"))
        return result

    async def read_holding_registers(self, start_addr: int, count: int, source: RegisterChangeSource | None = None) -> None:
        """FC03 — Read Holding Registers. Resultaten gaan naar de interne cache."""
        socket = self.socket
        self._assert_active(socket)
        self._log(f"FC03 READ  0x{start_addr:04x} count={count}")
        values = await self._fetch_holding_registers(start_addr, count)
        self._store_holding_registers(start_addr, values, source)

    async def _fetch_holding_registers(self, start_addr: int, count: int) -> list[int]:
        """FC03-verzoek met lengtecontrole, zonder de cache bij te werken. Fouten tellen mee in stats.errors en
        worden doorgegeven."""
        socket = self.socket
        try:
            if self._quiet_until > now_ms():
                await self._wait_for_quiet()
                self._assert_active(socket)
            resp = await self._request(socket, lambda: socket.client.read_holding_registers(
                start_addr, count=count, device_id=self.cfg.unitId))
            self._assert_active(socket)
            values = resp.registers
            if len(values) != count:
                raise self._register_mismatch(fc=3, start=start_addr, kind="length", expected=count,
                                              received=len(values))
            return [value & 0xFFFF for value in values]
        except Exception as err:
            self.stats.errors += 1
            self._log(f"  ✗ FC03 0x{start_addr:04x}: {err}")
            raise

    def _store_holding_registers(self, start_addr: int, values: list[int],
                                 source: RegisterChangeSource | None = None) -> None:
        """Zet opgehaalde registerwaarden in de cache en registreer de cache-observaties."""
        for i, val in enumerate(values):
            addr = start_addr + i
            previous = self.cache.get(addr)
            self.cache[addr] = val
            if source:
                self._record_cache_observation(addr, previous, val, source)
        if self._debug:
            preview = ", ".join(f"0x{start_addr + i:04x}={v}" for i, v in enumerate(values[:8]))
            self._log(f"  → {preview}{f' ... (+{len(values) - 8} meer)' if len(values) > 8 else ''}")

    async def read_holding_register_values(self, start: int, count: int) -> list[int]:
        """Lees een diagnoseblok over de bestaande sessie, met de bridge-vertraging."""
        socket = self.socket
        await self.read_holding_registers(start, count)
        self._assert_active(socket)
        values = [self.u16(start + index) for index in range(count)]
        await self._batch_delay()
        self._assert_active(socket)
        return values

    async def _read_holding_registers_and_detect_change(self, start_addr: int, count: int) -> bool:
        socket = self.socket
        self._assert_active(socket)
        addr_hex = f"0x{start_addr:04x}"
        self._log(f"FC03 READ  {addr_hex} count={count}")
        values = await self._fetch_holding_registers(start_addr, count)
        self._assert_active(socket)

        # Een antwoord van een ander verzoek met hetzelfde aantal registers komt door de lengtecontrole. Wijkt een
        # beschrijfbaar register af, of is het de eerste lezing na een start, dan eerst het blok opnieuw lezen; de
        # cache ziet de kandidaatwaarde pas na bevestiging (andere groepen lezen hem tussendoor).
        suspect = self._first_unconfirmed_change(start_addr, values)
        if suspect:
            await self._batch_delay()
            self._assert_active(socket)
            previous_text = suspect["previous"] if suspect["previous"] is not None else "eerste lezing"
            self._log(f"FC03 HERLEES {addr_hex} count={count} (0x{suspect['address']:04x}: {previous_text} "
                      f"→ {suspect['first']})")
            second = await self._fetch_holding_registers(start_addr, count)
            self._assert_active(socket)
            # Alleen de beschrijfbare registers moeten gelijk zijn; meetwaarden in hetzelfde blok (zoals de klok in
            # 0x0300–0x030D) mogen tussen de twee lezingen verschuiven.
            if any(start_addr + i in self._confirm and second[i] != first for i, first in enumerate(values)):
                self._register_unconfirmed(start=start_addr, count=count, address=suspect["address"],
                                           previous=suspect["previous"], first=suspect["first"],
                                           second=second[suspect["address"] - start_addr])
                return False
            values = second
        self._store_holding_registers(start_addr, values, "poll")

        now = now_ms()
        any_changed = False
        for i in range(count):
            addr = start_addr + i
            new_val = self.cache[addr]
            watched = addr in self._watched
            entry = self.change_log.get(addr)
            if entry is None:
                entry = self._create_change_entry(now, new_val, "poll")
                if watched:
                    self._apply_baseline(entry, addr, new_val, now)
                self.change_log[addr] = entry
            elif entry.get("awaitingReadback"):
                # Eerste poll na een eigen schrijfactie: wijkt hij af, dan paste de pomp de waarde aan.
                entry["awaitingReadback"] = False
                if entry["lastValue"] != new_val:
                    self._record_poll_change(entry, new_val, now)
                    if watched:
                        entry["lastOrigin"] = "pump-adjusted"
                    any_changed = True
            elif entry["lastValue"] != new_val:
                # Vergelijk tegen lastValue (laatste poll-waarde), niet de cache: die kan tussentijds door een
                # expert-read zijn bijgewerkt, waardoor de echte delta gemist zou worden.
                previous_session = (entry.get("lastPolledAt") is not None
                                    and entry["lastPolledAt"] < self._session_started_at)
                self._record_poll_change(entry, new_val, now)
                if watched:
                    entry["lastOrigin"] = "external-offline" if previous_session else "external"
                any_changed = True
            entry["lastPolledAt"] = now
            if watched:
                self._update_baseline(addr, new_val, now)
        return any_changed

    def _first_unconfirmed_change(self, start_addr: int, values: list[int]) -> dict | None:
        """Eerste beschrijfbare register in een opgehaald blok dat bevestigd moet worden: het wijkt af van de laatst
        bevestigde waarde (de laatste poll-waarde, of bij de eerste poll van een bewaakt register de opgeslagen
        waarde), of er is nog geen referentie (eerste waarneming na een start; previous is dan None)."""
        for i, value in enumerate(values):
            address = start_addr + i
            if address not in self._confirm:
                continue
            entry = self.change_log.get(address)
            previous = entry["lastValue"] if entry is not None else None
            if previous is None and address in self._watched and address in self._baseline:
                previous = self._baseline[address]["value"]
            if previous is None:
                return {"address": address, "previous": None, "first": value}
            if previous != value:
                return {"address": address, "previous": previous, "first": value}
        return None

    def _register_unconfirmed(self, **info: Any) -> None:
        """Registreer een niet bevestigde wijziging: tellen, onthouden en een pauze voor nieuwe verzoeken."""
        at = now_ms()
        full: ModbusUnconfirmedInfo = {"at": at, **info}  # type: ignore[typeddict-item]
        self.stats.unconfirmed += 1
        self.stats.lastUnconfirmed = full
        self._quiet_until = at + self.cfg.mismatchPauseMs
        previous_text = info["previous"] if info["previous"] is not None else "eerste lezing"
        self._log(f"  ✗ FC03 0x{info['start']:04x}: niet bevestigd (0x{info['address']:04x}: {previous_text} "
                  f"→ {info['first']}, herlezen {info['second']})")
        self.emit("unconfirmed", full)

    @staticmethod
    def _record_poll_change(entry: RegisterChangeEntry, new_val: int, now: int) -> None:
        if entry["lastSource"] == "poll":
            entry["intervals"].append(now - entry["lastChanged"])
            if len(entry["intervals"]) > 50:
                entry["intervals"].pop(0)
        entry["previousValue"] = entry["lastValue"]
        entry["previousChangedAt"] = entry["lastChanged"]
        entry["changeCount"] += 1
        entry["pollChangeCount"] += 1
        entry["lastChanged"] = now
        entry["lastValue"] = new_val
        entry["lastSource"] = "poll"

    def _apply_baseline(self, entry: RegisterChangeEntry, addr: int, new_val: int, now: int) -> None:
        """Eerste poll van een bewaakt register in deze service: vergelijk met de opgeslagen waarde."""
        stored = self._baseline.get(addr)
        if not stored:
            entry["lastOrigin"] = "baseline"
            return
        if stored["value"] == new_val:
            return
        entry["previousValue"] = stored["value"]
        entry["previousChangedAt"] = stored["seenAt"]
        entry["changeCount"] = 1
        entry["pollChangeCount"] = 1
        entry["lastChanged"] = now
        entry["lastOrigin"] = "external-offline"

    def _update_baseline(self, addr: int, value: int, now: int) -> None:
        current = self._baseline.get(addr)
        if current is not None and current["value"] == value:
            return
        self._baseline[addr] = {"value": value, "seenAt": now}
        self._baseline_dirty = True

    def _load_baseline(self) -> None:
        load = self.cfg.watchedRegisters.loadBaseline if self.cfg.watchedRegisters else None
        if not load:
            return
        try:
            stored = load()
            if not stored or not isinstance(stored, dict):
                return
            for key, item in stored.items():
                try:
                    addr = int(key)
                except (TypeError, ValueError):
                    continue
                if addr not in self._watched or not item:
                    continue
                value, seen_at = item.get("value"), item.get("seenAt")
                if isinstance(value, bool) or not isinstance(value, int):
                    continue
                if isinstance(seen_at, bool) or not isinstance(seen_at, (int, float)) or seen_at != seen_at \
                        or seen_at in (float("inf"), float("-inf")):
                    continue
                self._baseline[addr] = {"value": value, "seenAt": seen_at}
        except Exception as err:  # noqa: BLE001
            self._log(f"Basiswaarden laden mislukt: {err}")

    def _flush_baseline(self) -> None:
        save = self.cfg.watchedRegisters.saveBaseline if self.cfg.watchedRegisters else None
        if not self._baseline_dirty or not save:
            return
        self._baseline_dirty = False
        data: WatchedBaseline = {str(addr): dict(item) for addr, item in self._baseline.items()}  # type: ignore[misc]
        try:
            save(data)
        except Exception as err:  # noqa: BLE001
            self._log(f"Basiswaarden opslaan mislukt: {err}")

    def get_response_stats(self) -> ModbusResponseStats:
        """Verworpen en niet bevestigde antwoorden in deze sessie (tellers en laatste geval)."""
        return {
            "mismatches": self.stats.mismatches,
            "lastMismatch": dict(self.stats.lastMismatch) if self.stats.lastMismatch else None,  # type: ignore[typeddict-item]
            "unconfirmed": self.stats.unconfirmed,
            "lastUnconfirmed": dict(self.stats.lastUnconfirmed) if self.stats.lastUnconfirmed else None,  # type: ignore[typeddict-item]
        }

    def is_watched_register(self, addr: int) -> bool:
        """Is dit register een bewaakt instelregister?"""
        return addr in self._watched

    def get_change_log(self, mode: RegisterChangeLogMode = "poll") -> dict[int, RegisterChangeEntry]:
        return self.cache_change_log if mode == "cache" else self.change_log

    def clear_register_cache(self, start: int, count: int) -> None:
        """Diagnosewaarden ongeldig maken zonder operationele registerwaarden weg te gooien."""
        for address in range(start, start + count):
            self.cache.pop(address, None)

    def get_register_cache(self) -> dict[int, int]:
        return dict(self.cache)

    async def write_single_register(self, addr: int, value: int) -> None:
        """FC06 — Write Single Register. De cache wordt na een geslaagde write bijgewerkt."""
        session = self._session_generation
        await self._ensure_connected()
        socket = self.socket
        self._assert_active(socket)
        if session != self._session_generation:
            raise ConnectionError("Modbus session closed")
        raw = value & 0xFFFF
        addr_hex = f"0x{addr:04x}"
        self._log(f"FC06 WRITE {addr_hex} = {raw}")
        try:
            if self._quiet_until > now_ms():
                await self._wait_for_quiet()
                self._assert_active(socket)
            resp = await self._request(socket, lambda: socket.client.write_register(
                addr, raw, device_id=self.cfg.unitId))
            self._assert_active(socket)
            echo_address, echo_value = resp.address, resp.registers[0]
            if echo_address != addr or echo_value != raw:
                # Onbekend of de schrijfactie is aangekomen. De cache houdt de oude waarde (wissen zou lezers
                # terugvallen op 0); de volgende poll leest de echte waarde.
                raise self._register_mismatch(fc=6, start=addr, kind="echo", expected=raw, received=echo_value,
                                              receivedAddress=echo_address)
            previous = self.cache.get(addr)
            self.cache[addr] = raw
            writer = current_write_origin()
            self._record_cache_observation(addr, previous, raw, "expert-write", writer)
            self._record_expert_write(addr, previous, raw, writer, False)
            self._log("  → OK")
            await self._batch_delay()
        except Exception as err:
            self.stats.errors += 1
            self._log(f"  ✗ FC06 {addr_hex}: {err}")
            if self._is_active(socket):
                self.emit("error", err, f"fc06:{addr_hex}")
            raise

    async def read_single_coil(self, coil_addr: int, source: RegisterChangeSource | None = None) -> int:
        """FC01 — Read Single Coil. 1 als de coil actief is, anders 0."""
        socket = self.socket
        self._assert_active(socket)
        addr_hex = f"0x{coil_addr:04x}"
        self._log(f"FC01 COIL  {addr_hex} lezen")
        try:
            if self._quiet_until > now_ms():
                await self._wait_for_quiet()
                self._assert_active(socket)
            resp = await self._request(socket, lambda: socket.client.read_coils(
                coil_addr, count=1, device_id=self.cfg.unitId))
            self._assert_active(socket)
            number_of_bytes = len(resp.bits) // 8  # pymodbus pakt elke ontvangen byte uit tot 8 bits
            if number_of_bytes != 1:
                raise self._register_mismatch(fc=1, start=coil_addr, kind="length", expected=1,
                                              received=number_of_bytes)
            result = 1 if resp.bits[0] else 0
            if source:
                previous = self.cache_change_log.get(coil_addr, {}).get("lastValue")
                self._record_cache_observation(coil_addr, previous, result, source)
            self._log(f"  → {result}")
            return result
        except Exception as err:
            self.stats.errors += 1
            self._log(f"  ✗ FC01 {addr_hex}: {err}")
            raise

    async def write_single_coil(self, coil_addr: int, state: bool) -> None:
        """FC05 — Write Single Coil."""
        session = self._session_generation
        await self._ensure_connected()
        socket = self.socket
        self._assert_active(socket)
        if session != self._session_generation:
            raise ConnectionError("Modbus session closed")
        addr_hex = f"0x{coil_addr:04x}"
        self._log(f"FC05 COIL  {addr_hex} = {'ON' if state else 'OFF'}")
        try:
            if self._quiet_until > now_ms():
                await self._wait_for_quiet()
                self._assert_active(socket)
            resp = await self._request(socket, lambda: socket.client.write_coil(
                coil_addr, state, device_id=self.cfg.unitId))
            self._assert_active(socket)
            # Alleen het adres, zoals de hoofdrepo: jsmodbus 4.0.10 levert de echowaarde van FC05 niet bruikbaar af.
            if resp.address != coil_addr:
                raise self._register_mismatch(fc=5, start=coil_addr, kind="echo", expected=1 if state else 0,
                                              received=1 if state else 0, receivedAddress=resp.address)
            raw = 1 if state else 0
            previous = self.cache_change_log.get(coil_addr, {}).get("lastValue")
            writer = current_write_origin()
            self._record_cache_observation(coil_addr, previous, raw, "expert-write", writer)
            self._record_expert_write(coil_addr, previous, raw, writer, True)
            self._log("  → OK")
            await self._batch_delay()
        except Exception as err:
            self.stats.errors += 1
            self._log(f"  ✗ FC05 {addr_hex}: {err}")
            if self._is_active(socket):
                self.emit("error", err, f"fc05:{addr_hex}")
            raise

    @staticmethod
    def _create_change_entry(now: int, value: int, source: RegisterChangeSource) -> RegisterChangeEntry:
        return {"firstSeen": now, "lastChanged": now, "changeCount": 0, "pollChangeCount": 0,
                "actionChangeCount": 0, "cacheChangeCount": 0, "intervals": [], "lastValue": value,
                "previousValue": None, "previousChangedAt": None, "lastSource": source}

    def _record_cache_observation(self, addr: int, previous: int | None, new_val: int, source: RegisterChangeSource,
                                  writer: WriteOrigin | None = None) -> None:
        now = now_ms()
        entry = self.cache_change_log.get(addr)
        if entry is None:
            entry = self._create_change_entry(now, new_val, source)
            if source == "expert-write":
                entry["changeCount"] = 1
                entry["actionChangeCount"] = 1
                entry["lastWriter"] = writer  # type: ignore[typeddict-item]
            self.cache_change_log[addr] = entry
            return
        if writer:
            entry["lastWriter"] = writer
        if entry["lastValue"] == new_val:
            return
        entry["lastSource"] = source
        entry["previousValue"] = previous if previous is not None else entry["lastValue"]
        entry["previousChangedAt"] = entry["lastChanged"]
        entry["changeCount"] += 1
        if source == "poll":
            entry["pollChangeCount"] += 1
        elif source == "expert-write":
            entry["actionChangeCount"] += 1
        else:
            entry["cacheChangeCount"] += 1
        entry["lastChanged"] = now
        entry["lastValue"] = new_val

    def _record_expert_write(self, addr: int, previous: int | None, new_val: int, writer: WriteOrigin,
                             is_coil: bool) -> None:
        now = now_ms()
        # Coils worden niet gepolld en delen hun adresruimte niet met de bewaakte registers.
        watched = not is_coil and addr in self._watched
        if watched:
            # Basiswaarde volgt de eigen schrijfactie, zodat een herstart vóór de readback de eigen waarde niet als
            # externe wijziging ziet.
            self._update_baseline(addr, new_val, now)
            self._flush_baseline()
        entry = self.change_log.get(addr)
        if entry is None:
            entry = self._create_change_entry(now, new_val, "expert-write")
            entry["changeCount"] = 1
            entry["actionChangeCount"] = 1
            entry["lastWriter"] = writer
            if not is_coil:
                entry["awaitingReadback"] = True
            if watched:
                entry["lastOrigin"] = writer
            self.change_log[addr] = entry
            return
        entry["lastSource"] = "expert-write"
        entry["lastWriter"] = writer
        if not is_coil:
            entry["awaitingReadback"] = True
        if entry["lastValue"] == new_val:
            return
        entry["previousValue"] = previous if previous is not None else entry["lastValue"]
        entry["previousChangedAt"] = entry["lastChanged"]
        entry["changeCount"] += 1
        entry["actionChangeCount"] += 1
        entry["lastChanged"] = now
        entry["lastValue"] = new_val
        if watched:
            entry["lastOrigin"] = writer

    async def _batch_delay(self) -> None:
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        holder: dict[str, Any] = {}

        def fire() -> None:
            self._batch_timers.pop(holder["t"], None)
            if not future.done():
                future.set_result(None)

        holder["t"] = self._timers.set_timeout(fire, self.cfg.batchDelayMs)
        self._batch_timers[holder["t"]] = future
        await future

    def _register_mismatch(self, **info: Any) -> ModbusResponseMismatchError:
        """Registreer een verworpen antwoord: tellen, onthouden en een pauze voor nieuwe verzoeken."""
        at = now_ms()
        full: ModbusMismatchInfo = {"at": at, **info}  # type: ignore[typeddict-item]
        self.stats.mismatches += 1
        self.stats.lastMismatch = full
        self._quiet_until = at + self.cfg.mismatchPauseMs
        start_hex = f"0x{info['start']:04x}"
        received_address = info.get("receivedAddress")
        echo_hex = f"0x{(received_address if received_address is not None else info['start']):04x}"
        if info["kind"] == "length":
            detail = f"{info['expected']} gevraagd, {info['received']} ontvangen"
        elif received_address != info["start"]:
            detail = f"echo voor {echo_hex}"
        else:
            detail = f"verstuurd {info['expected']}, echo {info['received']}"
        message = f"Modbus response mismatch: FC{info['fc']:02d} {start_hex} ({detail})"
        self.emit("mismatch", full)
        return ModbusResponseMismatchError(message, full)

    async def _wait_for_quiet(self) -> None:
        """Wacht tot de pauze na een verworpen antwoord voorbij is."""
        remaining = self._quiet_until - now_ms()
        if remaining <= 0:
            return
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        holder: dict[str, Any] = {}

        def fire() -> None:
            self._batch_timers.pop(holder["t"], None)
            if not future.done():
                future.set_result(None)

        holder["t"] = self._timers.set_timeout(fire, remaining)
        self._batch_timers[holder["t"]] = future
        await future

    def _cancel_batch_delays(self) -> None:
        for timer, future in self._batch_timers.items():
            self._timers.clear_timeout(timer)
            if not future.done():
                future.set_result(None)
        self._batch_timers.clear()

    # ── Cache helpers ──────────────────────────────────────────────────────────

    def u16(self, addr: int, dflt: int = 0) -> int:
        """Unsigned 16-bit uit de cache."""
        return self.cache.get(addr, dflt)

    def s16(self, addr: int, dflt: int = 0) -> int:
        """Signed 16-bit (two's complement)."""
        v = self.cache.get(addr)
        if v is None:
            return dflt
        return v - 0x10000 if v > 0x7FFF else v

    def scaled(self, addr: int, scale: float, dflt: float = 0) -> float:
        """Signed 16-bit met schaalfactor."""
        v = self.cache.get(addr)
        if v is None:
            return dflt
        return (v - 0x10000 if v > 0x7FFF else v) * scale

    def has(self, addr: int) -> bool:
        return addr in self.cache

    # ── Poll-engine ────────────────────────────────────────────────────────────

    def start_polling(self, groups: list[PollGroup], stagger_ms: int = 0) -> None:
        """Start multi-tier polling. De groepen worden bewaard zodat ze na reconnect herstarten."""
        self._stop_polling()
        self._poll_groups = groups
        if not self._is_active(self.socket):
            return
        poll_generation = self._poll_generation
        stagger_index = 0
        for group in groups:
            if group.intervalMs <= 0:
                # eenmalig (bijv. versie-info); zonder de schrijfherkomst van de aanroep die de polling startte
                without_write_origin(lambda g=group: spawn(self._run_poll_group(g, poll_generation)))
                continue
            self._schedule_poll_group(group, stagger_index * stagger_ms, poll_generation)
            stagger_index += 1

    def stop_polling(self) -> None:
        self._stop_polling()

    def _stop_polling(self) -> None:
        self._poll_generation += 1
        for t in self._poll_timers.values():
            self._timers.clear_timeout(t)
        self._poll_timers.clear()

    def _group_still_scheduled(self, group: PollGroup, poll_generation: int) -> bool:
        return (not self._destroyed and poll_generation == self._poll_generation
                and any(g.name == group.name for g in self._poll_groups))

    def _schedule_poll_group(self, group: PollGroup, delay_ms: int, poll_generation: int) -> None:
        def fire() -> None:
            if poll_generation != self._poll_generation:
                return
            self._poll_timers.pop(group.name, None)

            async def run() -> None:
                try:
                    changed = await self._run_poll_group(group, poll_generation)
                except Exception:  # noqa: BLE001
                    if self._group_still_scheduled(group, poll_generation):
                        self._schedule_poll_group(group, group.intervalMs, poll_generation)
                    return
                if not self._group_still_scheduled(group, poll_generation):
                    return
                next_delay = group.intervalMs
                if group.adaptive and group.adaptive.enabled:
                    next_delay = group.adaptive.activeIntervalMs if changed else group.adaptive.idleIntervalMs
                self._schedule_poll_group(group, next_delay, poll_generation)

            spawn(run())

        # Poll-timers erven geen schrijfherkomst van de aanroep die de polling startte.
        self._poll_timers[group.name] = without_write_origin(lambda: self._timers.set_timeout(fire, delay_ms))

    async def _run_poll_group(self, group: PollGroup, poll_generation: int | None = None) -> bool:
        if poll_generation is None:
            poll_generation = self._poll_generation
        socket = self.socket

        def active() -> bool:
            return self._is_active(socket) and poll_generation == self._poll_generation

        if not active():
            return False
        required_failed = False
        optional_failed = False
        changed = False

        for blk in group.blocks:
            if not active():
                return changed
            try:
                changed = (await self._read_holding_registers_and_detect_change(blk["start"], blk["count"])) or changed
                self._flush_baseline()
                if not active():
                    return changed
                await self._batch_delay()
            except Exception as e:  # noqa: BLE001
                if not active():
                    return changed
                block_error = ModbusBlockError(str(e), classify_error(e), blk["start"], group.name,
                                               bool(blk.get("optional", False)))
                self.emit("error", block_error, f"poll:{group.name}:block:0x{blk['start']:x}")
                if blk.get("optional"):
                    optional_failed = True
                else:
                    required_failed = True

        if not active():
            return changed
        if required_failed:
            return changed  # geen poll-complete — ModbusBlockError is al geëmit

        self.stats.polls += 1
        self.stats.lastPollMs = now_ms()
        self.emit("poll-partial" if optional_failed else "poll-complete", group.name)
        return changed
