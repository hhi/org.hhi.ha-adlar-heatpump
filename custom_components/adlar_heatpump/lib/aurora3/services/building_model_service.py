"""Port van lib/aurora3/services/building-model-service.ts: subklasse van de Modbus-port met de verschillen van de
hoofdrepo (tests/test_aurora3_shared_sources.py):
  - De modus staat in `adlar_mode_aurora3` (Reg 4-2100). Uit ('0') en koelen ('1') verwarmen het gebouw niet; Auto
    telt mee, omdat niet bekend is of de unit dan verwarmt of koelt.
  - Extra poort: tijdens tapwaterverwarming (`adlar_dhw_active`, Reg 3-9 bit 2) gaat het vermogen naar de boiler.
  - De afgiftevertraging volgt geen moduscapability: de modi van Aurora III maken geen onderscheid tussen vloer en
    radiatoren.
"""
from __future__ import annotations

from ...modbus.services.building_model_service import BuildingModelService as _ModbusBuildingModelService


class BuildingModelService(_ModbusBuildingModelService):
    mode_capability = "adlar_mode_aurora3"
    non_heating_modes = ("0", "1")
    emitter_mode_capability = None

    async def _blocked_after_mode_gate(self) -> bool:
        if self._device.get_capability_value("adlar_dhw_active") is True:
            await self._blocked("Hot water heating active", "building_model.blocked_dhw_active",
                                "BuildingModelService: ⏭️ EXIT - DHW heating active, skipping sample")
            return True
        return False


__all__ = ["BuildingModelService"]
