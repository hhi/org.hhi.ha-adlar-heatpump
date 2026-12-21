"""Bouwstenen uit Node.js die de hoofdrepo gebruikt: ``EventEmitter``, timers en ``Date.now``.

Zo kan code uit de hoofdrepo met dezelfde opbouw geport worden. Timers lopen op de asyncio-lus van Home Assistant;
een callback die in TypeScript een promise start met ``.catch(() => {})``, start hier een taak met :func:`spawn`.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

_LOGGER = logging.getLogger(__name__)
_TASKS: set[asyncio.Task] = set()


def now_ms() -> int:
    """``Date.now()``: milliseconden sinds 1970."""
    return int(time.time() * 1000)


def iso_string(ms: float | None = None) -> str:
    """``new Date(ms).toISOString()`` (zonder ``ms``: nu): UTC met milliseconden en ``Z``."""
    from datetime import UTC, datetime

    value = now_ms() if ms is None else ms
    stamp = datetime.fromtimestamp(int(value) // 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{stamp}.{int(value) % 1000:03d}Z"


def spawn(awaitable: Awaitable[Any], on_error: Callable[[BaseException], None] | None = None, *,
          eager: bool = False) -> asyncio.Task:
    """Start een taak zonder erop te wachten, zoals ``promise.catch(...)`` in de hoofdrepo.

    Fouten gaan naar ``on_error``; zonder ``on_error`` worden ze stil genegeerd, zoals ``.catch(() => {})``.
    Met ``eager`` loopt de coroutine meteen door tot de eerste echte wachtstap, zoals een async functie in
    JavaScript; nodig waar de hoofdrepo leest wat er op het moment van aanroepen is.
    """
    if eager and asyncio.iscoroutine(awaitable):
        task = asyncio.Task(awaitable, loop=asyncio.get_running_loop(), eager_start=True)
    else:
        task = asyncio.ensure_future(awaitable)
    if task.done():
        if not task.cancelled() and task.exception() is not None and on_error is not None:
            on_error(task.exception())
        return task
    _TASKS.add(task)

    def _done(t: asyncio.Task) -> None:
        _TASKS.discard(t)
        if t.cancelled():
            return
        err = t.exception()
        if err is not None and on_error is not None:
            on_error(err)

    task.add_done_callback(_done)
    return task


class EventEmitter:
    """Minimale ``events.EventEmitter``: on, once, off, emit, listener_count, remove_all_listeners."""

    def __init__(self) -> None:
        self._listeners: dict[str, list[tuple[Callable[..., Any], bool]]] = {}

    def on(self, event: str, listener: Callable[..., Any]) -> EventEmitter:
        self._listeners.setdefault(event, []).append((listener, False))
        return self

    add_listener = on

    def once(self, event: str, listener: Callable[..., Any]) -> EventEmitter:
        self._listeners.setdefault(event, []).append((listener, True))
        return self

    def off(self, event: str, listener: Callable[..., Any]) -> EventEmitter:
        items = self._listeners.get(event, [])
        for i, (fn, _once) in enumerate(items):
            if fn is listener:
                del items[i]
                break
        return self

    remove_listener = off

    def emit(self, event: str, *args: Any) -> bool:
        items = list(self._listeners.get(event, []))
        if not items:
            if event == "error":
                # Node gooit bij een 'error' zonder luisteraar; hier alleen loggen.
                _LOGGER.debug("Onbehandelde error-gebeurtenis: %s", args[:1])
            return False
        for fn, once in items:
            if once:
                self.off(event, fn)
            try:
                fn(*args)
            except Exception:  # noqa: BLE001 — een luisteraar mag de bron niet laten vallen
                _LOGGER.exception("Fout in luisteraar voor '%s'", event)
        return True

    def listener_count(self, event: str) -> int:
        return len(self._listeners.get(event, []))

    def remove_all_listeners(self, event: str | None = None) -> EventEmitter:
        if event is None:
            self._listeners.clear()
        else:
            self._listeners.pop(event, None)
        return self


class TimerProvider(Protocol):
    """Injecteerbare timers, zoals ``TimerProvider`` in modbus-tcp-service.ts (tijden in ms)."""

    def set_timeout(self, fn: Callable[[], Any], ms: float) -> Any: ...
    def clear_timeout(self, handle: Any) -> None: ...
    def set_interval(self, fn: Callable[[], Any], ms: float) -> Any: ...
    def clear_interval(self, handle: Any) -> None: ...


class AsyncioTimerProvider:
    """Timers op de lopende asyncio-lus. ``set_interval`` herhaalt tot ``clear_interval``."""

    def set_timeout(self, fn: Callable[[], Any], ms: float) -> asyncio.TimerHandle:
        return asyncio.get_running_loop().call_later(max(ms, 0) / 1000, fn)

    def clear_timeout(self, handle: asyncio.TimerHandle | None) -> None:
        if handle is not None:
            handle.cancel()

    def set_interval(self, fn: Callable[[], Any], ms: float) -> dict:
        loop = asyncio.get_running_loop()
        state: dict = {}

        def tick() -> None:
            state["handle"] = loop.call_later(max(ms, 0) / 1000, tick)
            fn()

        state["handle"] = loop.call_later(max(ms, 0) / 1000, tick)
        return state

    def clear_interval(self, handle: dict | None) -> None:
        if handle is not None and handle.get("handle") is not None:
            handle["handle"].cancel()


GLOBAL_TIMER_PROVIDER = AsyncioTimerProvider()
