"""Een Aurora II als echte Modbus TCP-server op localhost (pymodbus), voor tests zonder warmtepomp.

Adressen die niet in de registerinhoud staan, geven 'illegal data address' (code 2), zoals een echte unit
bij een niet-ondersteund blok.

De registers staan in een eigen opslag, niet in de datastore van pymodbus: die is in 3.13 omgebouwd tot een
simulator die waarden als signed 16 bits opslaat en de opslag kopieert, en in 3.16 is `setValues` verdwenen.
`_Context` bedient beide manieren waarop de server de opslag aanroept: tot en met 3.12 via
`context[device_id].async_getValues(fc, adres, aantal)`, vanaf 3.13 via
`context.async_getValues(device_id, fc, adres, aantal)`. Adressen zijn die van het protocol, zonder verschuiving.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from pymodbus.constants import ExcCodes
from pymodbus.datastore import ModbusServerContext
from pymodbus.server import ModbusTcpServer

from custom_components.adlar_heatpump.lib.modbus.protocol import adlar_modbus_registers as R

_SCENARIOS = json.loads((Path(__file__).parent / "golden" / "scenarios.json").read_text())


def poll_addresses(include_optional: bool = True) -> set[int]:
    addresses: set[int] = set()
    for group in (R.POLL_GROUP_ONCE, R.POLL_GROUP_SUPERFAST, R.POLL_GROUP_FAST, R.POLL_GROUP_MEDIUM,
                  R.POLL_GROUP_SLOW):
        for block in group["reads"]:
            if block.get("optional") and not include_optional:
                continue
            addresses.update(range(block["start"], block["start"] + block["count"]))
    return addresses


# Grenswaarden van L28 (stooklijncoëfficiënt k) in de L-banken: max 0, min -50 (two's complement)
L28_LIMITS = {0x0851: 0, 0x0891: 0xFFCE}


def aurora2_registers(scenario: str = "running_x1", include_optional: bool = True) -> dict[int, int]:
    """Alle adressen van de pollgroepen en bedieningsregisters op 0, met de waarden van een golden scenario erover.

    Plus de grenswaarden van L28; de rest van de grenswaardenbanken ontbreekt (illegal data address).
    """
    registers = dict.fromkeys(poll_addresses(include_optional), 0)
    registers.update({d["address"]: 0 for d in R.CONTROL_REGISTERS.values() if d["address"] not in registers})
    registers.update(L28_LIMITS)
    values = next(s for s in _SCENARIOS["scenarios"] if s["name"] == scenario)["registers"]
    for address, value in values.items():
        if int(address, 16) in registers:
            registers[int(address, 16)] = value
    return registers


_REGISTER_CODES = {3, 6, 16, 22, 23}
_COIL_CODES = {1, 5, 15}


class _Device:
    """Holding registers en coils van één unit; ontbrekende adressen geven 'illegal data address'."""

    def __init__(self, registers: dict[int, int], coils: dict[int, int]) -> None:
        self.registers = {a: v & 0xFFFF for a, v in registers.items()}
        self.coils = dict(coils)
        # Met `hold` gezet antwoordt de unit pas als het event vrijgegeven is; `waiting` meldt een wachtend verzoek.
        self.hold: asyncio.Event | None = None
        self.waiting = asyncio.Event()

    def _table(self, func_code: int) -> dict[int, Any] | None:
        if func_code in _REGISTER_CODES:
            return self.registers
        if func_code in _COIL_CODES:
            return self.coils
        return None

    async def async_getValues(self, func_code: int, address: int, count: int = 1) -> list | ExcCodes:
        if self.hold is not None:
            self.waiting.set()
            await self.hold.wait()
        table = self._table(func_code)
        if table is None:
            return ExcCodes.ILLEGAL_FUNCTION
        if any(a not in table for a in range(address, address + count)):
            return ExcCodes.ILLEGAL_ADDRESS
        return [table[a] for a in range(address, address + count)]

    async def async_setValues(self, func_code: int, address: int, values: list) -> ExcCodes | None:
        table = self._table(func_code)
        if table is None:
            return ExcCodes.ILLEGAL_FUNCTION
        if any(a not in table for a in range(address, address + len(values))):
            return ExcCodes.ILLEGAL_ADDRESS
        for offset, value in enumerate(values):
            table[address + offset] = value & 0xFFFF if table is self.registers else value
        return None


class _Context(ModbusServerContext):
    """Eén unit voor elk unit-id. Subklasse van ModbusServerContext, zodat de server van 3.13 haar zelf aanroept
    in plaats van haar in zijn simulator te verpakken; de constructor van de basisklasse wordt bewust niet
    aangeroepen."""

    def __init__(self, device: _Device) -> None:  # pylint: disable=super-init-not-called
        self.device = device
        self.single = True
        self.simdevices: list = []

    def __getitem__(self, device_id: int) -> _Device:
        return self.device

    def __contains__(self, device_id: int) -> bool:
        return True

    def device_ids(self) -> list[int]:
        return [0]

    async def async_getValues(self, device_id: int, func_code: int, address: int, count: int = 1):
        return await self.device.async_getValues(func_code, address, count)

    async def async_setValues(self, device_id: int, func_code: int, address: int, values: list):
        return await self.device.async_setValues(func_code, address, values)


class FakeAdlar:
    def __init__(self, registers: dict[int, int] | None = None, coils: dict[int, int] | None = None) -> None:
        self.device = _Device(registers or {}, coils or {})
        self.context = _Context(self.device)
        self.server: ModbusTcpServer | None = None
        self.port = 0
        self.connections: list[bool] = []

    async def start(self, port: int | None = None) -> None:
        self.server = ModbusTcpServer(self.context, address=("127.0.0.1", port if port is not None else self.port),
                                      trace_connect=self.connections.append)
        await self.server.listen()
        self.port = self.server.transport.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self.server:
            await self.server.shutdown()
            self.server = None
            await asyncio.sleep(0)

    def get(self, address: int) -> int:
        return self.device.registers[address]

    def set(self, address: int, value: int) -> None:
        self.device.registers[address] = value & 0xFFFF

    def coil(self, address: int) -> int:
        return self.device.coils[address]

    def set_coil(self, address: int, value: int) -> None:
        self.device.coils[address] = value


class RecordingTimers:
    """Echte asyncio-timers die bijhouden wat er nog loopt (zoals timers() in de lifecycle-tests)."""

    def __init__(self) -> None:
        self.active: dict[Any, dict] = {}

    def set_timeout(self, fn, ms):
        holder: dict = {}

        def run():
            self.active.pop(holder["h"], None)
            fn()

        holder["h"] = asyncio.get_running_loop().call_later(max(ms, 0) / 1000, run)
        self.active[holder["h"]] = {"fn": fn, "ms": ms}
        return holder["h"]

    def clear_timeout(self, handle):
        if handle is not None:
            handle.cancel()
            self.active.pop(handle, None)

    def set_interval(self, fn, ms):
        raise NotImplementedError

    def clear_interval(self, handle):
        raise NotImplementedError

    def take(self, ms: float):
        """Haal de lopende timer met deze vertraging weg en geef zijn functie terug."""
        handle, entry = next((h, e) for h, e in self.active.items() if e["ms"] == ms)
        self.clear_timeout(handle)
        return entry["fn"]
