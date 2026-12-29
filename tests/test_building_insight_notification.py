"""Melding 25 in Home Assistant: de voorbeeldautomatisering uit docs/flowkaarten.md toont geen tekst dubbel.

Van het gebouwmodel tot de melding die de gebruiker ziet: een geleerd model, de beoordeling, de apparaattrigger, de
automatisering met `insight` en `recommendation` en de blijvende melding.
"""
from __future__ import annotations

import pytest
from homeassistant.components import automation, persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.adlar_heatpump.const import DOMAIN

from .fake_adlar import FakeAdlar
from .test_flow_automations import setup

MODEL = {"C": 9, "UA": 0.15, "g": 0.5, "pInt": 0.3, "tau": 60, "confidence": 85}
DIAGNOSTICS = {"confidence": 85, "blockingReason": None, "blockingReasonKey": None, "blockingStreak": 0,
               "sampleCount": 500}


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations, monkeypatch):
    from custom_components.adlar_heatpump.lib.modbus.services import modbus_connection_service

    monkeypatch.setattr(modbus_connection_service, "INITIAL_CONNECT_DELAY_MS", 0)


async def test_the_notification_shows_every_text_once(hass: HomeAssistant, adlar: FakeAdlar, monkeypatch):
    hass.config.language = "nl"
    entry, device, device_id = await setup(hass, adlar)
    assert await async_setup_component(hass, "persistent_notification", {})
    assert await async_setup_component(hass, automation.DOMAIN, {automation.DOMAIN: {
        "alias": "Warmtepomp - nieuw gebouwinzicht",
        "triggers": [{"trigger": "device", "domain": DOMAIN, "device_id": device_id,
                      "type": "building_insight_detected"}],
        "actions": [{"action": "persistent_notification.create", "data": {
            "title": "Gebouwinzicht: {{ trigger.tokens.category }}",
            "message": "{{ trigger.tokens.insight }} {{ trigger.tokens.recommendation }}"}}],
        "mode": "queued"}})

    insights = device.coordinator.get_building_insights()

    async def diagnostics() -> dict:
        return DIAGNOSTICS

    monkeypatch.setattr(insights, "_enabled", True)
    monkeypatch.setattr(insights._building_model, "get_diagnostic_status", diagnostics)
    monkeypatch.setattr(insights._building_model.get_learner(), "get_model", lambda: MODEL)
    monkeypatch.setattr(insights._building_model, "get_pre_heat_model", lambda: MODEL)
    await insights.evaluate_insights()
    await hass.async_block_till_done()

    shown = {n["title"]: n["message"] for n in persistent_notification._async_get_or_create_notifications(hass).values()
             if n["title"].startswith("Gebouwinzicht")}
    assert shown == {
        "Gebouwinzicht: insulation_performance": "✅ Goed geïsoleerd Je hoeft niets te doen.",
        "Gebouwinzicht: pre_heating": "Zeer langzaam (~24 uur voor 2°C) Begin ongeveer 24 uur van tevoren met "
                                      "verwarmen voor 2 °C warmer.",
        "Gebouwinzicht: thermal_storage": "🟡 Kleine buffer • Weinig verlies Warmte vooraf opslaan levert weinig op.",
    }
    assert await hass.config_entries.async_unload(entry.entry_id)
