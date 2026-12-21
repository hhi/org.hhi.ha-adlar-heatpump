"""De foutgeschiedenis van de klassieke PI-regeling over een herstart heen.

De regeling middelt de laatste 24 fouten buiten de dode zone (2 uur regelrondes). De hoofdrepo bewaarde die lijst
sinds v2.4.9 alleen bij het uitzetten van de regeling: na een herstart begon hij leeg, of kwam een lijst van vóór
een pauze terug die het advies kon omkeren. Nu wordt hij na elke klassieke ronde met het tijdstip opgeslagen en bij
het starten alleen teruggezet als hij hoogstens 2 uur oud is.
"""
from __future__ import annotations

import copy

import pytest

from custom_components.adlar_heatpump.lib.aurora3.services.adaptive_control_service import (
    AdaptiveControlService as Aurora3Service,
)
from custom_components.adlar_heatpump.lib.modbus.services.adaptive_control_service import (
    AdaptiveControlService as ModbusService,
)
from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.tuya.services.adaptive_control_service import (
    AdaptiveControlService as TuyaService,
)

from .adaptive_helpers import TestDevice

SERVICES = pytest.mark.parametrize("service_class", [TuyaService, ModbusService, Aurora3Service],
                                   ids=["tuya", "modbus", "aurora3"])
CLASSIC = {"adaptive_control_mode": "classic", "adaptive_coast_enabled": False, "cop_optimizer_enabled": False,
           "price_optimizer_enabled": False, "enable_weather_forecast": False, "building_model_enabled": False,
           "wind_correction_enabled": False}
TWO_HOURS_MS = 2 * 60 * 60 * 1000
_started: list = []


@pytest.fixture(autouse=True)
async def _destroy_services():
    """initialize() start de timers van onder meer de weersverwachting; destroy() ruimt ze op."""
    yield
    while _started:
        await _started.pop().destroy()


async def start_service(service_class, store: dict, indoor: float = 20):
    """Een service op een kopie van de opgeslagen gegevens, zoals na een herstart."""
    device = TestDevice(CLASSIC, store=copy.deepcopy(store))
    device._values.update({"target_temperature": 40, "target_temperature.indoor": 20})
    service = service_class({"device": device, "logger": lambda *args: device.logs.append(" ".join(map(str, args)))})
    external = service._external_temperature
    external.is_configured = lambda: True
    external.get_indoor_staleness = lambda: "fresh"
    external.get_indoor_temperature = lambda: indoor
    await service.initialize()
    service._is_enabled = True  # regelrondes zonder de lus van start()
    _started.append(service)
    return service, device


def pi_history(service) -> list[float]:
    return service._heating_controller.get_error_history()


@SERVICES
async def test_pi_history_survives_a_restart(service_class):
    service, device = await start_service(service_class, {}, indoor=18.5)
    for _ in range(3):
        await service.execute_control_cycle()
    assert pi_history(service) == [1.5, 1.5, 1.5]

    # Geen nette afsluiting nodig: wat er opgeslagen is na de laatste ronde komt terug
    restarted, _ = await start_service(service_class, device.store_data, indoor=18.5)
    assert pi_history(restarted) == [1.5, 1.5, 1.5]


@SERVICES
async def test_pi_history_older_than_two_hours_is_not_restored(service_class, monkeypatch):
    now = [1_797_789_258_000]
    monkeypatch.setattr(node_compat, "now_ms", lambda: now[0])
    service, device = await start_service(service_class, {}, indoor=18.5)
    await service.execute_control_cycle()

    now[0] += TWO_HOURS_MS
    assert len(pi_history((await start_service(service_class, device.store_data))[0])) == 1
    now[0] += 1
    assert pi_history((await start_service(service_class, device.store_data))[0]) == []


@SERVICES
async def test_pi_history_without_a_time_is_not_restored(service_class):
    # Oudere versies bewaarden de kale lijst, alleen bij het uitzetten
    restarted, _ = await start_service(service_class, {"adaptive_pi_history": [2, 2, 2]})
    assert pi_history(restarted) == []


@SERVICES
@pytest.mark.parametrize("expected_lingering_timers", [True])  # de eerste ronde van start() na 1 s
async def test_switching_off_leaves_no_pi_history_for_later(service_class):
    service, device = await start_service(service_class, {}, indoor=18)
    await service.start()
    for _ in range(3):
        await service.execute_control_cycle()
    await service.stop()
    assert pi_history(service) == []
    assert device.store_data["adaptive_pi_history"] is None

    await service.start()
    assert pi_history(service) == []
    await service.stop()
