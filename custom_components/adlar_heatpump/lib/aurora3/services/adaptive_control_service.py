"""Port van lib/aurora3/services/adaptive-control-service.ts: subklasse van de Modbus-port met de verschillen van de
hoofdrepo (tests/test_aurora3_shared_sources.py):
  - Het gebouwmodel van Aurora III (modus `adlar_mode_aurora3`, tapwaterpoort).
  - Geen vaste stooklijnen en geen DIY-stooklijn van de pomp (G15/G16): de keuze `adaptive_curve_fixed` bestaat
    niet, een wijziging van de app-stooklijn telt alleen als eigen keuze van de gebruiker.
  - De logregel noemt het verwarmingssetpoint 4-2107.
  - De regelcyclus zet geen schrijfherkomst ('adaptive'); het transport van Aurora III kent geen herkomst, dus de
    herkomst die de Modbus-port zet heeft hier geen gevolg.
  - De Aurora III-versie heeft geen `getProcessSchemaReadings` (het processchema van het Modbus-dashboard); de
    geërfde methode wordt niet gebruikt.
De gebruikte constanten (ADAPTIVE_MAX_SETPOINT, SETTINGS_DEFER_DELAY_MS) zijn in beide drivers gelijk.
"""
from __future__ import annotations

from typing import Any

from ...modbus.services.adaptive_control_service import AdaptiveControlService as _ModbusAdaptiveControlService
from .building_model_service import BuildingModelService


class AdaptiveControlService(_ModbusAdaptiveControlService):
    building_model_class = BuildingModelService
    setpoint_register_label = "Aurora III heating setpoint 4-2107"

    def _fixed_curve_from(self, curve_id: Any) -> dict | None:  # noqa: ARG002
        return None


__all__ = ["AdaptiveControlService"]
