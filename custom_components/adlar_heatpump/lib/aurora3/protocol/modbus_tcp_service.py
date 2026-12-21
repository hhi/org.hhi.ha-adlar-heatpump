"""Port van lib/aurora3/protocol/modbus-tcp-service.ts — het Modbus TCP-transport van de Aurora III.

De hoofdrepo heeft voor de Aurora III een eigen, oudere kopie van het transport van ``lib/modbus``. Verbinden,
herverbinden, verzoeken, schrijven, coils, de pauze na een verworpen antwoord en de poll-planning zijn gelijk; die
komen hier uit de Modbus-port (``lib/modbus/protocol/modbus_tcp_service.py``). Deze subklasse heeft alleen de
verschillen:

  - FC04 (``read_input_registers``): de Aurora III leest vrijwel alle sensor- en statusdata uit input registers.
    Ze komen in dezelfde cache als de holding registers (de adresbereiken overlappen niet: 0–109 en 2100–2114).
  - Een poll-blok met ``fc: 'input'`` leest met FC04, anders met FC03.
  - Geen bewaakte instelregisters, geen herkomst van wijzigingen, geen herlezen ter bevestiging: elke gepolde
    wijziging telt direct, met de laatste 100 tussenpozen.
  - ``get_register_cache`` geeft de cache zelf terug, geen kopie.
  - De wijzigingslog en de statistieken kennen geen schrijfroute (``lastWriter``) en geen niet bevestigde wijzigingen.

De transporttimers van de Modbus-port lopen zonder schrijfherkomst (``without_write_origin``); de Aurora III zet nooit
een schrijfherkomst, dus dat verandert hier niets.
"""
from __future__ import annotations

from typing import Literal, TypedDict

from ...modbus.protocol.modbus_tcp_service import (
    BACKOFF_BASE,
    BACKOFF_MAX,
    ModbusBlockError,
    ModbusErrorCode,
    ModbusMismatchInfo,
    ModbusResponseMismatchError,
    ModbusResponseStats,
    ModbusTcpConfig,
    ModbusTcpService as _ModbusTcpService,
    PollGroup,
    RegisterChangeEntry,
    RegisterChangeLogMode,
    RegisterChangeSource,
    classify_error,
)
from ...shared.node_compat import TimerProvider, now_ms

# Zelfde exports als het TS-bestand.
__all__ = [
    "BACKOFF_BASE", "BACKOFF_MAX", "ModbusBlockError", "ModbusErrorCode", "ModbusMismatchInfo",
    "ModbusResponseMismatchError", "ModbusResponseStats", "ModbusTcpConfig", "ModbusTcpService", "PollBlock",
    "PollGroup", "RegisterChangeEntry", "RegisterChangeLogMode", "RegisterChangeSource", "TimerProvider",
    "classify_error",
]


class PollBlock(TypedDict, total=False):
    start: int
    count: int
    label: str
    fc: Literal["holding", "input"]  # afwezig = holding (FC03)
    optional: bool  # afwezig = required


class ModbusTcpService(_ModbusTcpService):
    """Events zoals de Modbus-port, zonder 'unconfirmed'."""

    async def read_input_registers(self, start_addr: int, count: int, source: RegisterChangeSource | None = None) -> None:
        """FC04 — Read Input Registers. Resultaten gaan naar dezelfde cache als de holding registers."""
        socket = self.socket
        self._assert_active(socket)
        addr_hex = f"0x{start_addr:04x}"
        self._log(f"FC04 READ  {addr_hex} count={count}")
        try:
            if self._quiet_until > now_ms():
                await self._wait_for_quiet()
                self._assert_active(socket)
            resp = await self._request(socket, lambda: socket.client.read_input_registers(
                start_addr, count=count, device_id=self.cfg.unitId))
            self._assert_active(socket)
            values = resp.registers
            if len(values) != count:
                raise self._register_mismatch(fc=4, start=start_addr, kind="length", expected=count,
                                              received=len(values))
            self._store_holding_registers(start_addr, [value & 0xFFFF for value in values], source)
        except Exception as err:
            self.stats.errors += 1
            self._log(f"  ✗ FC04 {addr_hex}: {err}")
            raise

    async def _read_holding_registers_and_detect_change(self, start_addr: int, count: int) -> bool:
        socket = self.socket
        await self.read_holding_registers(start_addr, count, "poll")
        self._assert_active(socket)
        return self._detect_polled_changes(start_addr, count)

    async def _read_input_registers_and_detect_change(self, start_addr: int, count: int) -> bool:
        socket = self.socket
        await self.read_input_registers(start_addr, count, "poll")
        self._assert_active(socket)
        return self._detect_polled_changes(start_addr, count)

    def _detect_polled_changes(self, start_addr: int, count: int) -> bool:
        now = now_ms()
        any_changed = False
        for i in range(count):
            addr = start_addr + i
            value = self.cache[addr]
            entry = self.change_log.get(addr)
            if entry is None:
                self.change_log[addr] = self._create_change_entry(now, value, "poll")
                continue
            if entry["lastValue"] != value:
                if entry["lastSource"] == "poll":
                    entry["intervals"].append(now - entry["lastChanged"])
                    if len(entry["intervals"]) > 100:
                        entry["intervals"].pop(0)
                entry["previousValue"] = entry["lastValue"]
                entry["previousChangedAt"] = entry["lastChanged"]
                entry["lastValue"] = value
                entry["changeCount"] += 1
                entry["pollChangeCount"] += 1
                entry["lastChanged"] = now
                entry["lastSource"] = "poll"
                any_changed = True
        return any_changed

    def _record_cache_observation(self, addr: int, previous: int | None, new_val: int, source: RegisterChangeSource,
                                  writer: object = None) -> None:
        now = now_ms()
        entry = self.cache_change_log.get(addr)
        if entry is None:
            entry = self._create_change_entry(now, new_val, source)
            if source == "expert-write":
                entry["changeCount"] = 1
                entry["actionChangeCount"] = 1
            self.cache_change_log[addr] = entry
            return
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

    def _record_expert_write(self, addr: int, previous: int | None, new_val: int, writer: object = None,
                             is_coil: bool = False) -> None:
        now = now_ms()
        entry = self.change_log.get(addr)
        if entry is None:
            entry = self._create_change_entry(now, new_val, "expert-write")
            entry["changeCount"] = 1
            entry["actionChangeCount"] = 1
            self.change_log[addr] = entry
            return
        entry["lastSource"] = "expert-write"
        if entry["lastValue"] == new_val:
            return
        entry["previousValue"] = previous if previous is not None else entry["lastValue"]
        entry["previousChangedAt"] = entry["lastChanged"]
        entry["changeCount"] += 1
        entry["actionChangeCount"] += 1
        entry["lastChanged"] = now
        entry["lastValue"] = new_val

    def get_register_cache(self) -> dict[int, int]:
        """De cache zelf, geen kopie (anders dan de Modbus-versie)."""
        return self.cache

    def get_response_stats(self) -> ModbusResponseStats:
        """Verworpen antwoorden in deze sessie (teller en laatste geval)."""
        last = self.stats.lastMismatch
        return {"mismatches": self.stats.mismatches, "lastMismatch": dict(last) if last else None}  # type: ignore[typeddict-item]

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
                if blk.get("fc") == "input":
                    block_changed = await self._read_input_registers_and_detect_change(blk["start"], blk["count"])
                else:
                    block_changed = await self._read_holding_registers_and_detect_change(blk["start"], blk["count"])
                changed = block_changed or changed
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
