"""Een Aurora III als echte Modbus TCP-server op localhost (pymodbus), voor tests zonder warmtepomp.

Zoals ``fake_adlar.FakeAdlar``, maar met een aparte tabel input registers voor FC04. De standaardinhoud zijn de ruwe
waarden van de Aurora III-simulator van de hoofdrepo (``golden/aurora3_sim3_registers.json``, uit
``test/aurora3/test-sim3-registers-dump.txt``): 110 input registers (0–109) en 15 holding registers (2100–2114).
Adressen buiten die tabellen geven 'illegal data address'.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pymodbus.constants import ExcCodes

from .fake_adlar import FakeAdlar, _Context, _Device

_SIM3 = json.loads((Path(__file__).parent / "golden" / "aurora3_sim3_registers.json").read_text())


def sim3_input_registers() -> dict[int, int]:
    return {int(address): value for address, value in _SIM3["input"].items()}


def sim3_holding_registers() -> dict[int, int]:
    return {int(address): value for address, value in _SIM3["holding"].items()}


class _Device3(_Device):
    def __init__(self, registers: dict[int, int], inputs: dict[int, int]) -> None:
        super().__init__(registers, {})
        self.inputs = {a: v & 0xFFFF for a, v in inputs.items()}

    def _table(self, func_code: int) -> dict[int, Any] | None:
        if func_code == 4:
            return self.inputs
        return super()._table(func_code)

    async def async_setValues(self, func_code: int, address: int, values: list) -> ExcCodes | None:
        if func_code == 4:
            return ExcCodes.ILLEGAL_FUNCTION
        return await super().async_setValues(func_code, address, values)


class FakeAdlar3(FakeAdlar):
    def __init__(self, registers: dict[int, int] | None = None, inputs: dict[int, int] | None = None) -> None:
        super().__init__()
        self.device = _Device3(sim3_holding_registers() if registers is None else registers,
                               sim3_input_registers() if inputs is None else inputs)
        self.context = _Context(self.device)

    def input(self, address: int) -> int:
        return self.device.inputs[address]

    def set_input(self, address: int, value: int) -> None:
        self.device.inputs[address] = value & 0xFFFF
