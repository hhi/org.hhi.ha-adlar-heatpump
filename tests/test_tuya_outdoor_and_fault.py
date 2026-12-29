"""Het Tuya-device leert ontdooiingen op de gemeten buitentemperatuur, nooit op een verzonnen 0 °C, en geeft een storing
door in elke taal van de app. Zie test/unit/tuya-outdoor-and-fault.test.js in de hoofdrepo."""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from custom_components.adlar_heatpump.drivers.intelligent_heat_pump.device import DRIVER_CAPABILITIES, AdlarTuyaDevice
from custom_components.adlar_heatpump.drivers.intelligent_heat_pump.dps import FAULT_CODE_DESCRIPTIONS
from custom_components.adlar_heatpump.lib.shared import node_compat

OUTDOOR, FAULT, DEFROST = "26", "15", "33"


class Rig:
    """Het device zonder verbinding; `learned` en `fired` leggen vast wat het doorgeeft."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, language: str = "nl") -> None:
        self.now = 1_798_000_000_000
        monkeypatch.setattr(node_compat, "now_ms", lambda: self.now)
        self.learned: list[tuple[float, float]] = []
        self.fired: list[dict] = []
        self.device = AdlarTuyaDevice(name="Warmtepomp", settings={}, store={}, save_store=lambda _s: None,
                                      get_timezone=lambda: "UTC", initial_capabilities=DRIVER_CAPABILITIES,
                                      get_language=lambda: language)
        self.device.coordinator = MagicMock()
        self.device.coordinator.on_defrost_complete = lambda outdoor, seconds: self.learned.append((outdoor, seconds))

        async def trigger(card_id: str, tokens: dict, _state: dict | None = None) -> None:
            if card_id == "fault_detected":
                self.fired.append(tokens)

        self.device.trigger_flow_card = trigger

    def defrost(self) -> None:
        """Een ontdooiing van vijf minuten."""
        self.device.update_capabilities_from_dps({DEFROST: False})
        self.device.update_capabilities_from_dps({DEFROST: True})
        self.now += 5 * 60 * 1000
        self.device.update_capabilities_from_dps({DEFROST: False})


async def test_a_defrost_is_learned_at_the_measured_outdoor_temperature(monkeypatch):
    rig = Rig(monkeypatch)
    for outdoor in (-4, 0, 3):
        rig.device.update_capabilities_from_dps({OUTDOOR: outdoor})
        rig.defrost()
    assert rig.learned == [(-4, 300), (0, 300), (3, 300)]
    await rig.device.shutdown()


async def test_the_external_outdoor_temperature_counts_without_the_sensor(monkeypatch):
    rig = Rig(monkeypatch)
    rig.device.set_capability_value("adlar_external_ambient", 2.5)
    rig.defrost()
    assert rig.learned == [(2.5, 300)]
    await rig.device.shutdown()


async def test_without_an_outdoor_temperature_the_defrost_is_only_counted(monkeypatch):
    rig = Rig(monkeypatch)
    rig.defrost()
    assert rig.learned == []
    assert rig.device.get_capability_value("adlar_defrost_count_24h") == 1
    await rig.device.shutdown()


async def test_every_fault_code_has_a_description_in_every_language(monkeypatch):
    texts = {}
    for language in ("en", "nl", "de", "fr", "es"):
        rig = Rig(monkeypatch, language)
        for code in (*range(1, 16), 77):
            rig.device.update_capabilities_from_dps({FAULT: 0})
            rig.device.update_capabilities_from_dps({FAULT: code})
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        texts[language] = {tokens["fault_code"]: tokens["fault_description"] for tokens in rig.fired}
        await rig.device.shutdown()

    for code in range(1, 16):
        found = [texts[language][code] for language in ("en", "nl", "de", "fr")]
        assert all(isinstance(text, str) and len(text) > 5 for text in found), code
        assert len(set(found)) == 4, code
    assert texts["de"][1] == "Hochdruckschutz"
    assert texts["fr"][13] == "Erreur de communication"
    assert texts["de"][77] == "Unbekannte Störung (code: 77)"
    assert texts["es"] == texts["en"]  # een taal die de app niet heeft
    assert all(set(text) == {"en", "nl", "de", "fr"} for text in FAULT_CODE_DESCRIPTIONS.values())
