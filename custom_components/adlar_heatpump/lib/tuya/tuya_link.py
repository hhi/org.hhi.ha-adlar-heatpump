"""Verbinding met de warmtepomp via tinytuya, in één eigen thread (besluit G in docs/plan.md).

Geen tegenhanger in de hoofdrepo: dit vervangt de npm-bibliotheek tuyapi. De aanroepen lijken op die van tuyapi
(`connect`, `get`, `set`, `disconnect`) en de gebeurtenissen ook (`data`, `dp-refresh`, `heartbeat`,
`disconnected`), zodat de verbindingsservice dicht bij de hoofdrepo blijft.

Eén thread bezit de socket. Hij leest wat de warmtepomp stuurt, stuurt elke 10 seconden een heartbeat (zoals
tuyapi) en voert commando's uit een wachtrij uit. Er lopen dus nooit twee aanvragen tegelijk, en een fout in de
socket blijft in deze thread. tinytuya verbindt hier nooit zelf opnieuw: na het openen staat de herhaalgrens op 0,
zodat een verbroken verbinding als `disconnected` bij de verbindingsservice aankomt, die het herstel regelt.

Alleen openbare onderdelen van tinytuya: `Device`, `status`, `set_multiple_values`, `receive`, `heartbeat`,
`close`, het veld `socket` (None zodra tinytuya de verbinding na een fout sloot) en `raw_recv` (de ontvangen
berichten van de laatste aanroep, met hun soort: 9 is een heartbeat, 18 het antwoord op een DPS-verversing).

De DPS-sleutels blijven tekst ("1"), zoals in de JSON van de warmtepomp en in tuyapi.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Future
import logging
import queue
import select
import socket
import threading
import time
from typing import Any

import tinytuya

_LOGGER = logging.getLogger(__name__)

HEART_BEAT = 9  # tinytuya.HEART_BEAT
UPDATEDPS = 18  # tinytuya.UPDATEDPS


class TuyaLinkError(Exception):
    """Verbinden of een aanvraag mislukte; de tekst komt van tinytuya ("Network Error: …")."""


def _resolve(future: Future, result: Any = None, error: BaseException | None = None) -> None:
    """Uitkomst zetten, tenzij de aanroeper al afhaakte (asyncio annuleert dan ook deze Future)."""
    if future.done():
        return
    if error is not None:
        future.set_exception(error)
    else:
        future.set_result(result)


def _error_text(result: Any) -> str | None:
    """De foutmelding in een antwoord van tinytuya, of None als het geen fout is."""
    if isinstance(result, dict) and "Err" in result:
        return f"{result.get('Error', 'Error')} ({result['Err']})"
    return None


class TuyaLink:
    """Eén verbinding met één warmtepomp. Na `disconnect` of een verbroken verbinding is hij op: maak een nieuwe."""

    HEARTBEAT_INTERVAL_S = 10.0  # zoals tuyapi (pingTimeout 10 s)
    SOCKET_TIMEOUT_S = 5.0  # verbinden en het antwoord op een aanvraag (tuyapi: 5 s)

    def __init__(self, *, dev_id: str, key: str, ip: str, version: str,
                 on_data: Callable[[dict[str, Any], bool], None],
                 on_heartbeat: Callable[[], None],
                 on_disconnected: Callable[[str], None],
                 port: int = 6668) -> None:
        self._config = (dev_id, ip, key, float(version or "3.3"), port)
        self._on_data = on_data
        self._on_heartbeat = on_heartbeat
        self._on_disconnected = on_disconnected
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._commands: queue.Queue[tuple[str, Any, Future]] = queue.Queue()
        self._stop = threading.Event()
        self._wake_r, self._wake_w = socket.socketpair()
        self._device: tinytuya.Device | None = None
        self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected

    async def connect(self) -> dict[str, Any]:
        """Open de verbinding en vraag alle DPS op; geeft die terug. Fout: TuyaLinkError."""
        if self._thread is not None:
            raise TuyaLinkError("Deze verbinding is al gebruikt")
        self._loop = asyncio.get_running_loop()
        opened: Future = Future()
        self._thread = threading.Thread(target=self._run, args=(opened,), name="adlar_tuya", daemon=True)
        self._thread.start()
        return await asyncio.wrap_future(opened)

    async def get(self) -> dict[str, Any]:
        """Alle DPS opvragen (tuyapi `get({ schema: true })`); stuurt ook `data`."""
        return await self._command("get", None)

    async def set(self, dps: dict[int | str, Any]) -> None:
        """Eén of meer DPS schrijven (tuyapi `set({ multiple: true, data })`)."""
        await self._command("set", {str(key): value for key, value in dps.items()})

    async def disconnect(self) -> None:
        """Verbinding sluiten en wachten tot de thread klaar is. Stuurt geen `disconnected`."""
        self._stop.set()
        self._wake()
        thread = self._thread
        if thread is None:
            self._wake_r.close()
            self._wake_w.close()
        if thread is not None and thread.is_alive():
            await asyncio.get_running_loop().run_in_executor(None, thread.join, self.SOCKET_TIMEOUT_S + 1)

    async def _command(self, kind: str, data: Any) -> Any:
        if not self._connected or self._stop.is_set():
            raise TuyaLinkError("Niet verbonden")
        done: Future = Future()
        self._commands.put((kind, data, done))
        self._wake()
        return await asyncio.wrap_future(done)

    def _wake(self) -> None:
        try:
            self._wake_w.send(b"\0")
        except OSError:
            pass

    # ── In de thread ────────────────────────────────────────────────────────

    def _emit(self, callback: Callable[..., None], *args: Any) -> None:
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(callback, *args)

    def _run(self, opened: Future) -> None:
        dev_id, ip, key, version, port = self._config
        reason: str | None = None
        try:
            device = tinytuya.Device(dev_id, ip, key, version=version, persist=True, port=port,
                                     connection_timeout=self.SOCKET_TIMEOUT_S, connection_retry_limit=1,
                                     connection_retry_delay=0, send_retry_limit=0)
            device.set_retry(False)
            self._device = device
            result = device.status()
            error = _error_text(result) or (None if isinstance(result, dict) and "dps" in result
                                            else "Geen DPS in het antwoord")
            if error or device.socket is None:
                _resolve(opened, error=TuyaLinkError(error or "Verbinding gesloten"))
                return
            if opened.cancelled():
                # connect() is afgebroken (time-out van de verbindingsservice): niet blijven hangen
                return
            # Vanaf nu nooit zelf opnieuw verbinden: dat doet de verbindingsservice
            device.set_socketRetryLimit(0)
            self._connected = True
            _resolve(opened, dict(result["dps"]))
            reason = self._loop_until_stopped(device)
        except Exception as err:  # noqa: BLE001 - alles wat de thread stopt, gaat naar de service
            _LOGGER.debug("Tuya-thread gestopt", exc_info=True)
            if not opened.done():
                _resolve(opened, error=TuyaLinkError(str(err)))
            elif not opened.cancelled():
                reason = str(err)
        finally:
            self._connected = False
            if self._device is not None:
                self._device.close()
            self._fail_pending("Verbinding gesloten")
            self._wake_r.close()
            self._wake_w.close()
            if reason is not None and not self._stop.is_set():
                self._emit(self._on_disconnected, reason)

    def _loop_until_stopped(self, device: tinytuya.Device) -> str | None:
        next_heartbeat = time.monotonic() + self.HEARTBEAT_INTERVAL_S
        while not self._stop.is_set():
            while not self._commands.empty() and not self._stop.is_set():
                kind, data, done = self._commands.get_nowait()
                self._execute(device, kind, data, done)
            sock = device.socket
            if sock is None:
                return "Verbinding verbroken"
            wait = max(0.0, next_heartbeat - time.monotonic())
            readable, _, _ = select.select([sock, self._wake_r], [], [], wait)
            if self._wake_r in readable:
                self._wake_r.recv(64)
            if sock in readable and not self._stop.is_set():
                if reason := self._dispatch(device, device.receive()):
                    return reason
            if time.monotonic() >= next_heartbeat and not self._stop.is_set():
                next_heartbeat = time.monotonic() + self.HEARTBEAT_INTERVAL_S
                device.heartbeat(nowait=True)
                if device.socket is None:
                    return "Heartbeat niet verstuurd"
        return None

    def _execute(self, device: tinytuya.Device, kind: str, data: Any, done: Future) -> None:
        result = device.status() if kind == "get" else device.set_multiple_values(data)
        reason = self._dispatch(device, result)
        if error := _error_text(result):
            _resolve(done, error=TuyaLinkError(error))
        elif kind == "get" and not (isinstance(result, dict) and "dps" in result):
            _resolve(done, error=TuyaLinkError("Geen DPS in het antwoord"))
        else:
            _resolve(done, dict(result["dps"]) if kind == "get" else None)
        if reason:
            # Het antwoord is verwerkt; de lus ziet daarna dat de socket weg is
            _LOGGER.debug("Tuya-verbinding na %s: %s", kind, reason)

    def _dispatch(self, device: tinytuya.Device, result: Any) -> str | None:
        """Gebeurtenissen voor wat er binnenkwam; geeft de reden als de verbinding daarna weg is."""
        commands = [getattr(message, "cmd", None) for message in (device.raw_recv or [])]
        if HEART_BEAT in commands:
            self._emit(self._on_heartbeat)
        if isinstance(result, dict) and "Err" not in result and isinstance(result.get("dps"), dict):
            self._emit(self._on_data, dict(result["dps"]), UPDATEDPS in commands)
        if device.socket is None:
            return _error_text(result) or "Verbinding verbroken"
        return None

    def _fail_pending(self, reason: str) -> None:
        while True:
            try:
                _, _, done = self._commands.get_nowait()
            except queue.Empty:
                return
            _resolve(done, error=TuyaLinkError(reason))
