"""Testopzet. Integratietests vragen zelf om enable_custom_integrations; de rest draait zonder Home Assistant."""
from __future__ import annotations

import pytest

from .fake_adlar import FakeAdlar, aurora2_registers

pytest_plugins = ["pytest_homeassistant_custom_component"]


@pytest.fixture
async def adlar(socket_enabled):
    """Een draaiende Aurora II op localhost met de waarden van het scenario running_x1."""
    unit = FakeAdlar(aurora2_registers(), coils={0x1000: 0, 0x1001: 0})
    await unit.start()
    yield unit
    await unit.stop()


@pytest.fixture
def geen_verbinding(monkeypatch):
    """Voor tests van de koppeling zelf: het device legt geen verbinding."""
    async def niets(*_args, **_kwargs) -> None:
        return None

    from custom_components.adlar_heatpump.driver_registry import DRIVERS
    for driver in DRIVERS.values():
        for method in ("on_init", "on_settings"):
            monkeypatch.setattr(driver.device_class, method, niets)
