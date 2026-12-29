"""Port van de gebouwinzichtentests van de hoofdrepo (test/unit/building-insights-*.test.js).

- lifecycle: één evaluatie-interval, ook na een tweede initialize(); destroy() ruimt het op;
- no-amounts: geen bedragen in euro's; de conditie 'besparing boven' geeft False, het token is 0;
- preheat: het voorverwarmadvies leest target_temperature.indoor en gebruikt het gemeten vermogen;
- transient-blocking: kortdurende blokkeerredenen pas na 6 cycli, ontbrekende bronnen meteen.

De hoofdrepo draait elke test voor tuya, modbus en aurora3; de port heeft alleen de Modbus-driver. Het deel van
transient-blocking over het prestatierapport volgt met die service in fase 6.

Daarna tests van de twee reparaties uit Homey 3.16.2 en van inzicht en aanbeveling als aparte teksten.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.adlar_heatpump.lib.modbus.services.building_insights_service import BuildingInsightsService
from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.shared.adaptive.building_model_blocking import (
    TRANSIENT_BLOCK_CYCLES,
    is_transient_blocking_key,
    should_show_blocked,
)
from custom_components.adlar_heatpump.lib.shared.adaptive.building_insight_texts import (
    get_building_insight_texts,
    start_pre_heating_advice,
)
from custom_components.adlar_heatpump.lib.shared.utils.preheat_calculator import estimate_pre_heat_duration
from tests.adaptive_helpers import TestDevice, building_device, make_building_model

INSIGHT_CAPABILITIES = ["building_insight_insulation", "building_insight_preheating", "building_insight_profile",
                        "building_insight_thermal_storage", "building_insights_diagnostics"]


def insights_device(settings: dict | None = None, lang: str = "en", values: dict | None = None,
                    capabilities: list[str] | None = None) -> TestDevice:
    """Het device van de hoofdrepo-tests: `__` geeft de sleutel terug, de taal is instelbaar."""
    device = TestDevice({"building_insights_enabled": True, "insights_min_confidence": 70, **(settings or {})},
                        capabilities=capabilities or [], with_defaults=False)
    device.homey._get_language = lambda: lang
    device.homey.__ = lambda key, tokens=None: key
    device._values.update(values or {})
    return device


def create_service(device: TestDevice, model: dict | None = None, *, diagnostics: dict | None = None,
                   conditions: Any = ..., dynamic_pricing: bool = True, indoor: float | None = None
                   ) -> BuildingInsightsService:
    building_model = SimpleNamespace(get_learner=lambda: SimpleNamespace(get_model=lambda: model),
                                     get_pre_heat_model=lambda: model)
    if diagnostics is not None:
        async def get_diagnostic_status() -> dict:
            return diagnostics

        building_model.get_diagnostic_status = get_diagnostic_status
    if conditions is not ...:
        building_model.get_pre_heat_conditions = lambda: conditions
    external = SimpleNamespace(get_indoor_temperature=lambda: indoor, get_indoor_staleness=lambda: "fresh")
    adaptive = SimpleNamespace(has_dynamic_pricing=lambda: dynamic_pricing,
                               get_external_temperature_service=lambda: external)
    logs = device.logs
    return BuildingInsightsService({"device": device, "buildingModelService": building_model,
                                    "adaptiveControlService": adaptive,
                                    "logger": lambda *a: logs.append(" ".join(map(str, a)))})


# ── lifecycle ────────────────────────────────────────────────────────────────

async def test_a7_initialize_twice_keeps_one_evaluation_interval_and_destroy_clears_it():
    device = insights_device()
    service = create_service(device)

    async def nothing() -> None:
        return None

    service._restore_state = nothing
    service._persist_state = nothing
    service._evaluate_insights = nothing
    await service.initialize()
    await service.initialize()
    assert len(device.homey.timer_provider._intervals) == 1
    await service.destroy()
    assert len(device.homey.timer_provider._intervals) == 0


# ── no-amounts ───────────────────────────────────────────────────────────────

DIAGNOSTICS = {"confidence": 90, "blockingReason": None, "sampleCount": 500}
INSULATION_MODEL = {"C": 21.6, "UA": 0.8, "g": 0.5, "pInt": 0.3, "tau": 27, "confidence": 90}


def test_insulation_insight_shows_the_verdict_without_an_amount():
    for lang in ("nl", "en"):
        service = create_service(insights_device({"building_profile": "average"}, lang), INSULATION_MODEL)
        insight = service._detect_insulation_insights(DIAGNOSTICS)
        assert insight, lang
        assert "€" not in insight["insight"] + insight["recommendation"]
        assert "estimatedSavings" not in insight
    service = create_service(insights_device({"building_profile": "average"}, "nl"), INSULATION_MODEL)
    assert service._detect_insulation_insights(DIAGNOSTICS)["insight"] == "🔴 Hoog verlies • Dak/muren/ramen"


def test_thermal_storage_insight_shows_the_verdict_without_an_amount_also_with_dynamic_prices():
    model = {"C": 40, "UA": 0.1, "g": 0.5, "pInt": 0.3, "tau": 400, "confidence": 90}
    service = create_service(insights_device({"building_profile": "average"}, "nl"), model)
    insight = service._detect_thermal_storage_insights(DIAGNOSTICS)
    assert "Grote buffer • Weinig verlies" in insight["insight"]
    assert "€" not in insight["insight"] + insight["recommendation"]
    assert insight["priority"] == 90


async def test_savings_above_condition_returns_false_and_the_trigger_token_is_0():
    device = insights_device({"building_profile": "average"}, "nl")
    service = create_service(device, INSULATION_MODEL)
    assert service.are_savings_above("insulation_performance", 0) is False
    insight = service._detect_insulation_insights(DIAGNOSTICS)
    await service._trigger_insight_flow_card(insight)
    fired = next((t for t in device.triggers if t["id"] == "building_insight_detected"), None)
    assert fired, [t["id"] for t in device.triggers]
    assert fired["tokens"]["estimated_savings_eur_month"] == 0


# ── preheat ──────────────────────────────────────────────────────────────────

PREHEAT_MODEL = {"C": 15, "UA": 0.3, "g": 0.5, "pInt": 0.3, "tau": 50, "confidence": 80}
CONDITIONS = {"UA": 0.3, "pInt": 0.3, "outdoorTemp": 5, "maxHeatingPowerKw": 8}


def preheat_service(conditions: Any = ...) -> tuple[BuildingInsightsService, TestDevice]:
    device = insights_device(values={"target_temperature.indoor": 21})
    service = create_service(device, PREHEAT_MODEL, diagnostics={"confidence": 80}, conditions=conditions,
                             indoor=19)
    return service, device


async def test_a1_pre_heat_recommendation_uses_target_temperature_indoor():
    service, device = preheat_service()
    await service._check_pre_heat_threshold({"confidence": 80})
    assert len(device.triggers) == 1
    assert device.triggers[0]["id"] == "pre_heat_recommendation"
    assert device.triggers[0]["tokens"]["target_temp"] == 21


async def test_g14_pre_heat_recommendation_uses_the_measured_heating_power():
    service, device = preheat_service(CONDITIONS)
    await service._check_pre_heat_threshold({"confidence": 80})
    assert len(device.triggers) == 1
    expected = round(estimate_pre_heat_duration(50, 19, 21, CONDITIONS) * 10) / 10
    assert device.triggers[0]["tokens"]["duration_hours"] == expected
    assert expected < 24, "korter dan de 24 uur van de klassen voor 2 °C"


async def test_g14_without_a_power_history_the_trigger_keeps_the_classes():
    service, device = preheat_service(None)
    await service._check_pre_heat_threshold({"confidence": 80})
    assert device.triggers[0]["tokens"]["duration_hours"] == 24


def test_g14_the_pre_heat_insight_names_the_time_at_the_current_weather():
    import re

    service, _ = preheat_service(CONDITIONS)
    insight = service._detect_pre_heating_insights({"confidence": 80})
    assert re.fullmatch(r"Very slow \(~24 hours for 2°C\) · at 5°C outside now ~\d+ hours", insight["insight"])
    without_history, _ = preheat_service(None)
    assert (without_history._detect_pre_heating_insights({"confidence": 80})["insight"]
            == "Very slow (~24 hours for 2°C)")


# ── transient-blocking ───────────────────────────────────────────────────────

def diag(blocking_reason_key: str | None, blocking_streak: int, blocking_reason: str | None = "blocked") -> dict:
    return {"confidence": 90, "sampleCount": 500, "blockingReason": blocking_reason,
            "blockingReasonKey": blocking_reason_key, "blockingStreak": blocking_streak}


def test_shared_classification_and_threshold():
    assert TRANSIENT_BLOCK_CYCLES == 6
    for key in ("no_cop", "defrost", "dhw_active", "dhw_mode", "aux_heating"):
        assert is_transient_blocking_key(f"building_model.blocked_{key}"), key
    for key in ("no_indoor_temp", "no_outdoor_temp", "no_power", "disabled"):
        assert not is_transient_blocking_key(f"building_model.blocked_{key}"), key
    assert not is_transient_blocking_key(None)
    assert should_show_blocked(diag("building_model.blocked_no_cop", 5)) is False
    assert should_show_blocked(diag("building_model.blocked_no_cop", 6)) is True
    assert should_show_blocked(diag("building_model.blocked_no_indoor_temp", 1)) is True
    assert should_show_blocked(diag(None, 0, None)) is False
    assert should_show_blocked(diag(None, 0, "Collecting initial samples (500/10)")) is False


def model_service(indoor: float | None = 20.1, values: dict | None = None):
    device = building_device(store={}, indoor=indoor, values={"adlar_state_compressor_state": True, **(values or {})})
    return make_building_model(device), device


async def test_blocking_streak_counts_blocked_cycles_and_an_accepted_sample_resets_it():
    service, device = model_service(values={"adlar_cop": 0})  # compressor draait, geen COP (start zonder stroming)
    await service.collect_and_learn()
    status = await service.get_diagnostic_status()
    assert status["blockingReasonKey"] == "building_model.blocked_no_cop"
    assert status["blockingStreak"] == 1
    assert status["blockingTransient"] is True
    for _ in range(5):
        await service.collect_and_learn()
    status = await service.get_diagnostic_status()
    assert status["blockingStreak"] == 6
    device._values["adlar_cop"] = 3.5
    await service.collect_and_learn()
    status = await service.get_diagnostic_status()
    assert status["blockingStreak"] == 0
    assert status["blockingReasonKey"] is None


async def test_changing_transient_reasons_stay_one_streak():
    service, device = model_service(values={"adlar_cop": 0})
    await service.collect_and_learn()
    device._values["adlar_state_defrost_state"] = True
    await service.collect_and_learn()
    status = await service.get_diagnostic_status()
    assert status["blockingReasonKey"] == "building_model.blocked_defrost"
    assert status["blockingStreak"] == 2
    assert status["blockingTransient"] is True


async def test_a_missing_source_is_not_transient():
    service, _ = model_service(indoor=None)
    await service.collect_and_learn()
    status = await service.get_diagnostic_status()
    assert status["blockingReasonKey"] == "building_model.blocked_no_indoor_temp"
    assert status["blockingTransient"] is False


async def test_diagnostics_json_contains_streak_and_transient_flag():
    service, _ = model_service(values={"adlar_cop": 0})
    await service.collect_and_learn()
    diagnostics = await service.get_diagnostics()
    assert diagnostics["learning"]["blockingStreak"] == 1
    assert diagnostics["learning"]["blockingTransient"] is True


BLOCKING_MODEL = {"C": 21.6, "UA": 0.3, "g": 0.5, "pInt": 0.3, "tau": 72, "confidence": 90}


def blocking_insights() -> BuildingInsightsService:
    return create_service(insights_device({"building_profile": "average"}, "nl"), BLOCKING_MODEL,
                          dynamic_pricing=False)


def test_insights_hide_a_short_transient_block_and_show_a_persistent_one():
    insights = blocking_insights()
    short = insights._detect_insulation_insights(diag("building_model.blocked_no_cop", 1))
    assert not short["insight"].startswith("🚫"), short["insight"]
    long_defrost = insights._detect_insulation_insights(diag("building_model.blocked_defrost", 6))
    assert long_defrost["insight"] == "🚫 building_model.blocked_defrost"
    storage = insights._detect_thermal_storage_insights(diag("building_model.blocked_defrost", 6))
    assert storage["insight"] == "🚫 building_model.blocked_defrost"


def test_insights_show_a_missing_source_immediately():
    insight = blocking_insights()._detect_insulation_insights(diag("building_model.blocked_no_indoor_temp", 1))
    assert insight["insight"] == "🚫 building_model.blocked_no_indoor_temp"


def learned_service(confidence: float):
    """Een geleerd model: voorbij de beginfase, met een vaste betrouwbaarheid (isoleert de statusregel)."""
    service, device = model_service()
    service._learner._sample_count = 300
    service._learner._calculate_confidence = lambda: confidence
    return service, device


async def test_diagnostics_status_is_learning_below_the_confidence_threshold():
    service, _ = learned_service(40)
    assert (await service.get_diagnostics())["status"] == "learning"


async def test_diagnostics_status_is_converged_from_the_confidence_threshold():
    service, _ = learned_service(85)
    assert (await service.get_diagnostics())["status"] == "converged"


async def test_a_single_transient_block_does_not_make_the_status_insufficient_data():
    service, device = learned_service(85)
    device._values["adlar_cop"] = 0
    await service.collect_and_learn()
    assert (await service.get_diagnostics())["status"] == "converged"
    for _ in range(5):
        await service.collect_and_learn()
    assert (await service.get_diagnostics())["status"] == "insufficient_data"


# ── Reparaties uit Homey 3.16.2 ──────────────────────────────────────────────

class _Confidence:
    value = 72


def drift_service() -> tuple[BuildingInsightsService, TestDevice, _Confidence]:
    confidence = _Confidence()
    device = insights_device({"building_profile": "average"}, capabilities=INSIGHT_CAPABILITIES)
    service = create_service(device, {"C": 15, "UA": 0.3, "g": 0.5, "pInt": 0.3, "tau": 50, "confidence": 0},
                             dynamic_pricing=False)

    async def get_diagnostic_status() -> dict:
        return {"confidence": confidence.value, "blockingReason": None, "blockingReasonKey": None,
                "blockingStreak": 0, "sampleCount": 500}

    service._building_model.get_diagnostic_status = get_diagnostic_status
    return service, device, confidence


async def test_a_confidence_jump_of_10_points_bypasses_the_12_hour_rest():
    service, device, confidence = drift_service()
    await service.evaluate_insights()
    first = len(device.triggers)
    assert first == 4
    confidence.value = 95
    await service.evaluate_insights()
    assert len(device.triggers) == 2 * first


async def test_a_small_confidence_change_stays_within_the_12_hour_rest():
    service, device, confidence = drift_service()
    await service.evaluate_insights()
    for value in (75, 79):
        confidence.value = value
        await service.evaluate_insights()
        assert len(device.triggers) == 4
    confidence.value = 82
    await service.evaluate_insights()
    assert len(device.triggers) == 8


async def test_after_12_hours_an_insight_fires_again(monkeypatch):
    service, device, _ = drift_service()
    now = 1_800_000_000_000
    monkeypatch.setattr(node_compat, "now_ms", lambda: now)
    await service.evaluate_insights()
    now += 12 * 60 * 60 * 1000
    await service.evaluate_insights()
    assert len(device.triggers) == 8


async def test_enabling_insights_in_the_settings_starts_the_evaluation_interval():
    service, device, _ = drift_service()
    service._enabled = False
    await service.initialize()
    assert device.homey.timer_provider._intervals == []
    await service.on_settings_changed({"building_insights_enabled": True, "insights_min_confidence": 70})
    assert len(device.homey.timer_provider._intervals) == 1
    assert device.get_capability_value("building_insight_insulation")
    await service.on_settings_changed({"building_insights_enabled": True, "insights_min_confidence": 75})
    assert len(device.homey.timer_provider._intervals) == 1
    state = device.get_store_value("building_insights_state")
    await service.on_settings_changed({"building_insights_enabled": False})
    assert device.homey.timer_provider._intervals == []
    await service.destroy()
    assert device.get_store_value("building_insights_state") == state

    restarted = create_service(device, None)
    restarted._enabled = False
    await restarted.initialize()
    await restarted.destroy()
    assert device.get_store_value("building_insights_state") == state


async def test_capabilities_diagnostics_and_store_after_an_evaluation():
    service, device, _ = drift_service()
    await service.evaluate_insights()
    await asyncio.sleep(0)
    import json

    diagnostics = json.loads(device.get_capability_value("building_insights_diagnostics"))
    assert {i["category"] for i in diagnostics["active_insights"]} == {
        "insulation_performance", "pre_heating", "thermal_storage", "profile_mismatch"}
    assert diagnostics["settings"] == {"enabled": True, "min_confidence": 70}
    state = device.get_store_value("building_insights_state")
    assert len(state["activeInsights"]) == 4 and len(state["history"]) == 4
    assert diagnostics["last_evaluation"] == node_compat.iso_string(state["lastEvaluation"])
    restored = create_service(device, None)
    await restored._restore_state()
    assert restored.is_insight_active("thermal_storage")


# ── Inzicht en aanbeveling zijn twee teksten (melding 25) ────────────────────

WEATHER = {"UA": 0.3, "pInt": 0.3, "outdoorTemp": 10, "maxHeatingPowerKw": 8}
OUTCOMES = {
    "isolatie slecht": ("insulation", {"C": 20, "UA": 0.8}, {},
                        "🔴 Hoog verlies • Dak/muren/ramen", "Laat de isolatie van dak, muren en ramen controleren."),
    "isolatie goed": ("insulation", {"C": 20, "UA": 0.1}, {}, "✅ Goed geïsoleerd", "Je hoeft niets te doen."),
    "isolatie gewoon": ("insulation", {"C": 20, "UA": 0.3}, {}, "✅ Binnen verwachting", "Je hoeft niets te doen."),
    "voorverwarmen, klassen": (
        "pre_heating", {"C": 15, "UA": 0.3}, {"conditions": None},
        "Zeer langzaam (~24 uur voor 2°C)", "Begin ongeveer 24 uur van tevoren met verwarmen voor 2 °C warmer."),
    "voorverwarmen, dit weer": (
        "pre_heating", {"C": 15, "UA": 0.3}, {"conditions": WEATHER},
        "Zeer langzaam (~24 uur voor 2°C) · bij 10°C buiten nu ~7 uur",
        "Begin ongeveer 7 uur van tevoren met verwarmen voor 2 °C warmer."),
    "voorverwarmen, niet binnen 48 uur": (
        "pre_heating", {"C": 15, "UA": 0.3}, {"conditions": {**WEATHER, "outdoorTemp": -10, "maxHeatingPowerKw": 3}},
        "Zeer langzaam (~24 uur voor 2°C) · bij -10°C buiten nu 2 dagen of langer",
        "Begin ruim op tijd met verwarmen: 2 °C warmer duurt bij dit weer 2 dagen of langer."),
    "opslag klein en lek": ("thermal_storage", {"C": 5, "UA": 0.8}, {},
                            "🔴 Kleine buffer • Veel verlies", "Warmte vooraf opslaan heeft weinig zin."),
    "opslag klein": ("thermal_storage", {"C": 9, "UA": 0.1}, {},
                     "🟡 Kleine buffer • Weinig verlies", "Warmte vooraf opslaan levert weinig op."),
    "opslag lek": ("thermal_storage", {"C": 12, "UA": 1.5}, {},
                   "🟠 Gem. buffer • Veel verlies", "Warmte vooraf opslaan heeft weinig zin."),
    "opslag geschikt, prijzen": ("thermal_storage", {"C": 40, "UA": 0.1}, {},
                                 "🟢 Grote buffer • Weinig verlies", "Verwarm extra in goedkope uren."),
    "opslag geschikt, geen prijzen": (
        "thermal_storage", {"C": 40, "UA": 0.1}, {"dynamic_pricing": False},
        "🟢 Grote buffer • Weinig verlies • Voeg dynamische prijzen toe",
        "Verwarm dan extra in goedkope uren."),
}


@pytest.mark.parametrize("name", OUTCOMES)
async def test_the_flow_gets_two_different_texts_in_every_language(name: str):
    category, model, options, dutch_insight, dutch_recommendation = OUTCOMES[name]
    insights, recommendations = set(), set()
    for lang in ("nl", "en", "de", "fr"):
        device = insights_device({"building_profile": "average"}, lang, values={"target_temperature.indoor": 21})
        service = create_service(device, model, **options)
        found = getattr(service, f"_detect_{category}_insights")(DIAGNOSTICS)
        await service._trigger_insight_flow_card(found)
        fired, = device.triggers
        assert fired["id"] == "building_insight_detected"
        insight, recommendation = fired["tokens"]["insight"], fired["tokens"]["recommendation"]
        assert insight and recommendation and "{" not in insight + recommendation
        assert insight not in recommendation and recommendation not in insight
        if lang == "nl":
            assert (insight, recommendation) == (dutch_insight, dutch_recommendation)
        insights.add(insight)
        recommendations.add(recommendation)
    assert len(insights) == len(recommendations) == 4, "vertaald in alle vier de talen"


def test_profile_insights_have_their_own_recommendation():
    def detect(model: dict) -> dict:
        service = create_service(insights_device({"building_profile": "average"}, "nl"), model)
        return service._detect_profile_mismatch(DIAGNOSTICS)

    matches, mismatch = detect({"C": 15, "UA": 0.3}), detect({"C": 40, "UA": 0.05})
    assert matches["insight"].startswith("✅ Profiel 'average'")
    assert matches["recommendation"] == "Je hoeft niets te doen."
    assert mismatch["insight"].startswith("🔄 Wijzig naar '")
    assert mismatch["recommendation"] == "Kies dit gebouwprofiel in de instellingen."


def test_one_hour_is_singular():
    for lang, words in (("en", " 1 hour ahead"), ("de", " 1 Stunde vorher"), ("fr", " 1 heure à")):
        assert words in start_pre_heating_advice(get_building_insight_texts(lang), 1)
    assert get_building_insight_texts("sv") is get_building_insight_texts("en")
