"""Port van lib/aurora3/services/modbus-connection-service.ts: subklasse van de Modbus-port met de verschillen van
de hoofdrepo:
  - Configuratie met `timeoutMs` (de time-out van een verzoek, doorgegeven aan de fabriek van de service).
  - Schrijven: `set_feature` (tapwater aan/uit, stille modus, geforceerde bijverwarming) in plaats van stooklijnen,
    DIY-stooklijn en gebruikersmodus; die methoden van de Modbus-versie bestaan bij Aurora III niet en geven hier
    een fout.
  - Geen parameterbanken: geen leesroutes ervoor en geen schrijfblokkade op bankwoorden.
  - FC04: `read_input_register`.
  - Statistieken zonder niet bevestigde wijzigingen.
  - Een andere logregel bij de eerste wachttijd.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ...modbus.services.modbus_connection_service import (
    CONNECT_RETRY_DELAY_MS,
    INITIAL_CONNECT_DELAY_MS,
)
from ...modbus.services.modbus_connection_service import ModbusConnectionConfig as _ModbusConnectionConfig
from ...modbus.services.modbus_connection_service import ModbusConnectionService as _ModbusConnectionService
from ..protocol.modbus_runtime_service import DeviceFeature


@dataclass
class ModbusConnectionConfig(_ModbusConnectionConfig):
    timeoutMs: int | None = None  # noqa: N815


def _not_on_aurora3(name: str):
    async def method(self, *_args: Any) -> None:
        raise AttributeError(f"{name} bestaat niet bij Aurora III")
    return method


class ModbusConnectionService(_ModbusConnectionService):
    initial_delay_message = "ModbusConnectionService: Wachten 5s voor initiële Modbus-polling..."

    set_heating_curve = _not_on_aurora3("set_heating_curve")
    set_hot_water_curve = _not_on_aurora3("set_hot_water_curve")
    set_cooling_curve = _not_on_aurora3("set_cooling_curve")
    set_floor_heating_curve = _not_on_aurora3("set_floor_heating_curve")
    set_diy_heating_curve = _not_on_aurora3("set_diy_heating_curve")
    set_user_mode = _not_on_aurora3("set_user_mode")
    read_parameter_bank_words = _not_on_aurora3("read_parameter_bank_words")
    read_parameter_ranges = _not_on_aurora3("read_parameter_ranges")

    def get_parameter_ranges(self) -> list:
        raise AttributeError("get_parameter_ranges bestaat niet bij Aurora III")

    async def set_feature(self, feature: DeviceFeature, value: float) -> None:
        """Schrijf een apparaatfunctie (tapwater aan/uit, stille modus, geforceerde bijverwarming)."""
        await self._require().set_feature(feature, value)

    def get_response_stats(self) -> dict:
        stats = getattr(self._service, "get_response_stats", None) if self._service else None
        if stats:
            return stats()
        return {"mismatches": 0, "lastMismatch": None}

    async def read_input_register(self, addr: int) -> int:
        """FC04 — lees één input register; de ruwe waarde met teken."""
        return await self._require("Niet verbonden").read_input_register(addr)

    async def write_raw(self, addr: int, raw_value: int, is_coil: bool) -> None:
        """FC06 of FC05 — schrijf één register of coil met de ruwe waarde."""
        service = self._require("Niet verbonden")
        if is_coil:
            await service.write_coil(addr, raw_value == 1)
        else:
            await service.write_register(addr, raw_value)


__all__ = ["CONNECT_RETRY_DELAY_MS", "INITIAL_CONNECT_DELAY_MS", "ModbusConnectionConfig", "ModbusConnectionService"]
