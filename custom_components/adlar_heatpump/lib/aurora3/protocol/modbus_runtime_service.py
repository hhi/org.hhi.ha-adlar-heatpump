"""Port van lib/aurora3/protocol/modbus-runtime-service.ts.

Het TypeScript-bestand is een interface (``ModbusRuntimeService<TSnapshot>``) die Python niet nodig heeft; alleen
het type ``DeviceFeature`` wordt gebruikt.
"""
from __future__ import annotations

from typing import Literal

# Schrijfbare apparaatfuncties naast setpoints, modus en aan/uit. Waarde: vlag of niveau.
DeviceFeature = Literal["dhw_enabled", "silent_mode", "backup_heater_forced"]
