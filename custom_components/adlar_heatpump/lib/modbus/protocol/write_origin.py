"""Port van lib/modbus/protocol/write-origin.ts — welke route in deze app een Modbus-schrijfactie startte.

De route reist mee met de aanroepketen (AsyncLocalStorage in Node, hier een ``ContextVar``), zodat alleen de
ingangen (flowactie, capability-listener, regelcyclus, dashboard-actie, instellingen) haar zetten.
ModbusTcpService leest haar bij het schrijven van een register.

Zoals bij AsyncLocalStorage nemen taken en timers de context mee van het moment waarop ze gemaakt worden; de
timers van het transport (pollen, herverbinden) gebruiken daarom ``without_write_origin``.
"""
from __future__ import annotations

import asyncio
import contextvars
import inspect
from typing import Any, Callable, Literal

WriteOrigin = Literal["flow", "capability", "adaptive", "dashboard", "settings", "app"]

_origin: contextvars.ContextVar[WriteOrigin | None] = contextvars.ContextVar("adlar_write_origin", default=None)


async def _run(fn: Callable[[], Any]) -> Any:
    result = fn()
    if inspect.isawaitable(result):
        result = await result
    return result


async def with_write_origin(origin: WriteOrigin, fn: Callable[[], Any]) -> Any:
    """Voer fn uit met deze herkomst; vervangt een herkomst die hoger in de keten gezet is."""
    token = _origin.set(origin)
    try:
        return await _run(fn)
    finally:
        _origin.reset(token)


async def with_default_write_origin(origin: WriteOrigin, fn: Callable[[], Any]) -> Any:
    """Voer fn uit met deze herkomst, alleen als er nog geen herkomst gezet is.
    Voor capability-listeners: een flow die via een capability schrijft, blijft 'flow'."""
    if _origin.get() is not None:
        return await _run(fn)
    return await with_write_origin(origin, fn)


def without_write_origin(fn: Callable[[], Any]) -> Any:
    """Voer fn uit zonder herkomst. Voor timers en taken van het transport zelf (pollen, herverbinden), zodat ze
    de herkomst van de aanroep die verbond niet erven."""
    ctx = contextvars.copy_context()
    ctx.run(_origin.set, None)
    result = ctx.run(fn)
    if inspect.iscoroutine(result):
        # De body van een coroutine loopt pas bij het awaiten; als taak in deze context, zoals storage.exit
        # een async functie buiten de store laat lopen.
        return asyncio.get_running_loop().create_task(result, context=ctx)
    return result


def current_write_origin() -> WriteOrigin:
    """Herkomst van de huidige aanroepketen; 'app' voor een schrijfactie van een ongemarkeerde route."""
    return _origin.get() or "app"
