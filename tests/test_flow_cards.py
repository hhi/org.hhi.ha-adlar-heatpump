"""Fase 6: snapshottrigger, prestatierapport, melding vervallen kaart, voorverwarmkaart en het flowkaartbeheer.

Ports van de hoofdrepo-tests (op 3.16.1): modbus-snapshot-trigger-service, performance-report (de Modbus-driver),
deprecated-card-notice en de voorverwarmtests van time-zone-schedule; daarna de reparaties van Homey 3.16.2 en de run listeners.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.adlar_heatpump.homey.device import Flow
from custom_components.adlar_heatpump.lib.modbus.protocol.locales_data import LOCALES
from custom_components.adlar_heatpump.lib.modbus.services import flow_card_manager_service as fcm
from custom_components.adlar_heatpump.lib.modbus.services.capability_health_service import CapabilityHealthService
from custom_components.adlar_heatpump.lib.modbus.services.flow_card_manager_service import (
    THRESHOLD_TRIGGER_CARDS,
    FlowCardManagerService,
)
from custom_components.adlar_heatpump.lib.modbus.services.performance_report_service import PerformanceReportService
from custom_components.adlar_heatpump.lib.modbus.services.snapshot_trigger_service import SnapshotTriggerService
from custom_components.adlar_heatpump.lib.shared import curve_calculator, node_compat, time_schedule_calculator
from custom_components.adlar_heatpump.lib.shared.deprecated_card_notice import (
    SAVINGS_ABOVE_NOTICE_MESSAGE_KEY,
    SAVINGS_ABOVE_NOTICE_STORE_KEY,
    notify_once,
)
from custom_components.adlar_heatpump.lib.shared.seasonal_mode_calculator import get_current_season
from custom_components.adlar_heatpump.lib.shared.utils.preheat_calculator import (
    calculate_pre_heat_duration,
    estimate_pre_heat_duration,
)

from .adaptive_helpers import TestDevice

HOUR = 3600 * 1000


def fix_now(monkeypatch, ms: float) -> None:
    monkeypatch.setattr(node_compat, "now_ms", lambda: int(ms))


def utc_ms(*args: int) -> int:
    return int(datetime(*args, tzinfo=UTC).timestamp() * 1000)


# ── Snapshottrigger (modbus-snapshot-trigger-service.test.js) ────────────────────────────────────────────────────

SENSOR_KEYS = ["ambientT1", "inletT6", "outletT7", "dhwTankTemp", "outerCoilT2", "innerCoilT3", "suctionT4",
               "exhaustT5", "econInT8", "econOutT9", "hpSatTemp", "lpSatTemp", "eevStep", "eviStep", "waterFlow",
               "compRunningFreq", "fanSpeed"]


def snapshot(values: dict, mode: int = 1, user_mode: int = 0, faults: list[str] | None = None) -> Any:
    return SimpleNamespace(
        sensors={key: SimpleNamespace(value=values[key]) for key in SENSOR_KEYS if key in values},
        control=SimpleNamespace(mode=mode, userMode=user_mode), status=SimpleNamespace(activeFaults=faults or []))


def collect(service: SnapshotTriggerService, snap: Any) -> list[dict]:
    fired: list[dict] = []
    service.detect(snap, lambda card_id, tokens, state: fired.append(
        {"cardId": card_id, "tokens": tokens, "state": state}))
    return fired


def test_every_threshold_card_carries_the_state_field_its_run_listener_reads():
    service = SnapshotTriggerService()
    collect(service, snapshot({key: 10 for key in SENSOR_KEYS}))
    fired = collect(service, snapshot({key: 60 for key in SENSOR_KEYS}))
    assert len(THRESHOLD_TRIGGER_CARDS) == 17
    for entry in THRESHOLD_TRIGGER_CARDS:
        hit = next((f for f in fired if f["cardId"] == entry["cardId"]), None)
        assert hit, f"{entry['cardId']} was not triggered"
        assert hit["state"][entry["stateField"]] == 60
        assert hit["state"]["condition"] == "above"


def test_temperature_alerts_use_the_2_degree_profile_threshold():
    service = SnapshotTriggerService()
    collect(service, snapshot({"dhwTankTemp": 45}))
    assert collect(service, snapshot({"dhwTankTemp": 46.5})) == []
    fired = collect(service, snapshot({"dhwTankTemp": 48.5}))
    assert [f["cardId"] for f in fired] == ["tank_temperature_alert_modbus"]
    assert fired[0]["state"]["temperature"] == 48.5
    assert fired[0]["state"]["condition"] == "above"


def test_pulse_step_alerts_use_the_20_step_profile_threshold():
    service = SnapshotTriggerService()
    collect(service, snapshot({"eevStep": 300}))
    assert collect(service, snapshot({"eevStep": 290})) == []
    fired = collect(service, snapshot({"eevStep": 260}))
    assert [f["cardId"] for f in fired] == ["eev_pulse_steps_alert_modbus"]
    assert fired[0]["state"]["pulse_steps"] == 260
    assert fired[0]["state"]["condition"] == "below"


def test_mode_work_mode_and_new_faults_fire_their_triggers():
    service = SnapshotTriggerService()
    collect(service, snapshot({}, mode=1, user_mode=0, faults=["F1.1"]))
    fired = collect(service, snapshot({}, mode=3, user_mode=2, faults=["F1.1", "F2.3"]))
    by_id = {f["cardId"]: f for f in fired}
    assert by_id["heating_mode_changed"]["tokens"]["previous_mode"] != by_id["heating_mode_changed"]["tokens"]["mode"]
    assert by_id["work_mode_changed"]["tokens"] == {"mode": "ECO", "previous_mode": "Normal"}
    assert by_id["fault_detected_modbus"]["state"]["faultCode"] == "F2.3"
    assert [f["cardId"] for f in fired].count("fault_detected_modbus") == 1


def test_inlet_change_fires_threshold_and_value_changed_cards():
    service = SnapshotTriggerService()
    collect(service, snapshot({"inletT6": 30}))
    fired = collect(service, snapshot({"inletT6": 30.64}))
    assert [f["cardId"] for f in fired] == ["inlet_temperature_changed_modbus", "inlet_temperature_value_changed"]
    assert fired[1]["tokens"] == {"current_temperature": 30.6, "previous_temperature": 30, "delta_temperature": 0.6}


# ── Prestatierapport (performance-report.test.js, Modbus) ────────────────────────────────────────────────────────

C = {"inlet": "measure_temperature.inlet", "outlet": "measure_temperature.outlet",
     "ambient": "measure_temperature.ambient", "condenser": "measure_temperature.inner_coil",
     "highPressureSat": "measure_temperature.hp_sat", "compressorFreq": "measure_frequency.compressor_freq"}


class ReportDevice:
    """Het nagemaakte device van de hoofdrepo-test: alleen de opgegeven capabilities, geen instellingen."""

    def __init__(self, caps: dict, lang: str = "nl", store: dict | None = None) -> None:
        self._caps = caps
        self.homey = SimpleNamespace(get_language=lambda: lang)
        self._store = store
        self.coordinator = None

    def get_setting(self, _key: str) -> Any:
        return None

    def has_capability(self, capability: str) -> bool:
        return capability in self._caps

    def get_capability_value(self, capability: str) -> Any:
        return self._caps.get(capability)

    def __getattr__(self, name: str) -> Any:
        if self.__dict__.get("_store") is None or name not in ("get_store_value", "set_store_value"):
            raise AttributeError(name)
        store = self.__dict__["_store"]
        if name == "get_store_value":
            return store.get

        async def set_store_value(key: str, value: Any) -> None:
            store[key] = value
        return set_store_value


def create_report(caps: dict, lang: str = "nl", store: dict | None = None) -> dict:
    return PerformanceReportService({"device": ReportDevice(caps, lang, store)}).generate_report()


def heating_caps(**overrides: Any) -> dict:
    caps = {C["inlet"]: 30, C["outlet"]: 35, C["ambient"]: 7, C["compressorFreq"]: 60,
            "adlar_state_compressor_state": True, "adlar_state_defrost_state": False, "adlar_cop": 4.4,
            "measure_water": 18, "adlar_connection_active": True, C["condenser"]: 32, C["highPressureSat"]: 38}
    caps.update(overrides)
    return caps


def idle_caps(**overrides: Any) -> dict:
    return heating_caps(**{C["compressorFreq"]: 0, "adlar_cop": None, **overrides})


async def test_report_only_efficiency_telemetry_and_health_are_scored():
    report = create_report({**heating_caps(), "adlar_defrost_count_24h": 2, "adlar_defrost_minutes_24h": 10,
                            "measure_power": 900, "adlar_building_ua": 0.2, "adlar_building_tau": 50})
    assert report["totalDomains"] == 3
    assert report["scoredDomains"] == 3
    for key in ("efficiency", "telemetry", "health"):
        assert report["scores"][key]["status"] == "scored"
    for key in ("defrost", "energy", "building"):
        assert report["scores"][key]["status"] == "informational"
        assert "score" not in report["scores"][key]


async def test_report_health_is_100_when_connected_whatever_the_status_text():
    for text in ("Verbonden (14:32:05)", "Connected (14:32:05)", "Verbunden (14:32:05)", "Connected: 7 dec 14:32"):
        report = create_report({"adlar_connection_active": True, "adlar_connection_status": text,
                                "adlar_daily_disconnect_count": 0})
        assert report["scores"]["health"]["score"] == 100


async def test_report_health_loses_20_points_only_when_the_connection_is_confirmed_lost():
    lost = create_report({"adlar_connection_active": False, "adlar_daily_disconnect_count": 0})
    assert lost["scores"]["health"]["score"] == 80
    assert any("Geen verbinding" in r for r in lost["recommendations"])
    assert create_report({"adlar_daily_disconnect_count": 0})["scores"]["health"]["score"] == 100


async def test_report_health_recommendations_name_the_cause():
    fault = create_report({"adlar_connection_active": True, "adlar_fault": "E03"}, "en")
    assert any("Active faults: E03" in r for r in fault["recommendations"])
    assert not any("connection interruptions" in r for r in fault["recommendations"])
    disconnects = create_report({"adlar_connection_active": True, "adlar_daily_disconnect_count": 8}, "en")
    assert any("(8)" in r for r in disconnects["recommendations"])
    assert not any("wifi" in r.lower() for r in disconnects["recommendations"])


async def test_report_names_the_active_faults_not_their_count():
    """Homey 3.16.2: adlar_fault is in de Modbus-driver het aantal storingen; het rapport noemt de storingen zelf."""
    report = create_report({"adlar_connection_active": True, "adlar_fault": 2,
                            "adlar_fault_active": "F1.1 High pressure; F2.3 Low flow"}, "en")
    assert report["scores"]["health"]["score"] == 75
    assert report["scores"]["health"]["fault"] == "F1.1 High pressure; F2.3 Low flow"
    assert any("F1.1 High pressure; F2.3 Low flow" in r for r in report["recommendations"])
    count_only = create_report({"adlar_fault": 2}, "en")
    assert "active faults: 2" in count_only["scores"]["health"]["detail"]
    assert any("Active faults: 2" in r for r in count_only["recommendations"])
    assert create_report({"adlar_fault": 0, "adlar_fault_active": ""})["scores"]["health"]["score"] == 100


async def test_report_efficiency_compares_the_cop_with_the_carnot_limit():
    report = create_report(heating_caps())
    assert report["scores"]["efficiency"]["status"] == "scored"
    assert report["scores"]["efficiency"]["carnotRatio"] == 0.4
    assert report["scores"]["efficiency"]["score"] == 85
    assert any(r.startswith("COP past bij") for r in report["recommendations"])


async def test_report_the_same_carnot_ratio_scores_the_same_in_mild_and_cold_weather():
    mild = create_report(heating_caps())
    cold = create_report(heating_caps(**{C["ambient"]: -5, C["outlet"]: 40, C["inlet"]: 35, "adlar_cop": 2.78}))
    assert mild["scores"]["efficiency"]["score"] == cold["scores"]["efficiency"]["score"]


async def test_report_a_small_supply_outdoor_difference_gives_no_efficiency_sample():
    assert create_report(heating_caps(**{C["ambient"]: 28}))["scores"]["efficiency"]["status"] == "unavailable"


async def test_report_without_heating_there_is_no_efficiency_or_telemetry_score():
    report = create_report(idle_caps(adlar_cop_daily=3.2))
    assert report["scores"]["efficiency"]["status"] == "unavailable"
    assert "dag-COP 3.2" in report["scores"]["efficiency"]["detail"]
    assert report["scores"]["telemetry"]["status"] == "unavailable"
    assert report["scoredDomains"] == 1
    assert "Niet beoordeeld: Efficiëntie, Telemetrie" in report["summary"]


async def test_report_defrosting_gives_no_sample():
    report = create_report(heating_caps(adlar_state_defrost_state=True))
    assert report["scores"]["efficiency"]["status"] == "unavailable"
    assert report["scores"]["telemetry"]["status"] == "unavailable"


async def test_report_samples_are_kept_for_24_hours(monkeypatch):
    store: dict = {}
    t0 = utc_ms(2026, 12, 7, 10, 0, 0)
    fix_now(monkeypatch, t0)
    create_report(heating_caps(), "nl", store)
    fix_now(monkeypatch, t0 + HOUR)
    idle = create_report(idle_caps(), "nl", store)
    assert idle["scores"]["efficiency"]["status"] == "scored"
    assert idle["scores"]["efficiency"]["score"] == 85
    assert idle["scores"]["telemetry"]["status"] == "scored"
    fix_now(monkeypatch, t0 + 25 * HOUR)
    assert create_report(idle_caps(), "nl", store)["scores"]["efficiency"]["status"] == "unavailable"


async def test_report_at_most_one_sample_per_50_minutes(monkeypatch):
    store: dict = {}
    t0 = utc_ms(2026, 12, 7, 10, 0, 0)
    fix_now(monkeypatch, t0)
    create_report(heating_caps(), "nl", store)
    fix_now(monkeypatch, t0 + 10 * 60 * 1000)
    create_report(heating_caps(), "nl", store)
    assert len(store["performance_report_samples"]) == 1
    fix_now(monkeypatch, t0 + HOUR)
    create_report(heating_caps(), "nl", store)
    assert len(store["performance_report_samples"]) == 2


async def test_report_a_large_water_temperature_difference_gives_a_flow_advice():
    report = create_report(heating_caps(**{C["inlet"]: 26}))
    delta = report["scores"]["telemetry"]["waterCircuit"]["waterDelta"]
    assert delta["value"] == 9
    assert delta["ok"] is False
    assert any("gemiddeld 9 K" in r for r in report["recommendations"])
    normal = create_report(heating_caps())
    assert normal["scores"]["telemetry"]["waterCircuit"]["waterDelta"]["ok"] is True
    assert normal["scores"]["telemetry"]["score"] == 100


async def test_report_no_flow_while_heating_gives_the_circulation_pump_advice():
    report = create_report(heating_caps(measure_water=0))
    assert report["scores"]["telemetry"]["waterCircuit"]["flowIndication"]["ok"] is False
    assert report["scores"]["telemetry"]["score"] == 33
    assert any("circulatiepomp" in r for r in report["recommendations"])


async def test_report_refrigerant_values_are_informational_and_do_not_change_the_score():
    scores = []
    for offset in (-3, 0, 6, 12, 40):
        report = create_report(heating_caps(**{C["condenser"]: 35 + offset, C["highPressureSat"]: 35 + offset}))
        for check in report["scores"]["telemetry"]["refrigerantCircuit"].values():
            assert check["informational"] is True
            assert "ok" not in check
        advice = " ".join(report["recommendations"]).lower()
        for word in ("condensat", "warmtewisselaar", "koudemiddel", "superheat", "druktemperatuur"):
            assert word not in advice
        scores.append(report["scores"]["telemetry"]["score"])
    assert len(set(scores)) == 1


async def test_report_the_supply_temperature_is_shown_with_the_target_without_a_score():
    report = create_report(heating_caps(target_temperature=38))
    supply = report["scores"]["telemetry"]["operationalEfficiency"]["supplyTempOptimality"]
    assert (supply["value"], supply["target"], supply["informational"]) == (35, 38, True)
    assert "ok" not in supply
    assert "aanvoertemperatuur is" not in " ".join(report["recommendations"]).lower()


async def test_report_frequent_defrosting_is_only_flagged_above_the_usual_outdoor_temperature():
    warm = create_report(idle_caps(**{C["ambient"]: 10, "adlar_defrost_count_24h": 6, "adlar_defrost_minutes_24h": 40}))
    assert any("6 in 24 uur" in r for r in warm["recommendations"])
    assert warm["scores"]["defrost"]["detail"] == "6 cycli, 40 min (3% van de dag)"
    cold = create_report(idle_caps(**{C["ambient"]: 1, "adlar_defrost_count_24h": 20,
                                      "adlar_defrost_minutes_24h": 120}))
    assert not any("ontdooicycli" in r for r in cold["recommendations"])


async def test_report_all_texts_follow_the_language_without_open_placeholders():
    import re

    caps = {**heating_caps(**{C["inlet"]: 26, "measure_water": 0, "adlar_connection_active": False}),
            C["ambient"]: 8, "adlar_fault": "E03", "adlar_daily_disconnect_count": 8, "adlar_defrost_count_24h": 6,
            "adlar_defrost_minutes_24h": 40, "adlar_cop_daily": 3.1, "adlar_external_energy_daily": 12.3,
            "measure_power": 900, "adlar_building_ua": 0.2, "adlar_building_tau": 50}
    dutch = ("vandaag", "cycli", "dag-COP", "geen storing", "momentopname", "verbinding")
    for lang in ("nl", "en", "de", "fr"):
        report = create_report(caps, lang)
        texts = [report["summary"], *report["recommendations"],
                 *[t for s in report["scores"].values() for t in (s.get("detail"), s.get("reason")) if t]]
        for text in texts:
            assert not re.search(r"\{\w+\}", text), f"{lang}: {text}"
            if lang != "nl":
                assert not any(word in text for word in dutch), f"{lang}: {text}"
        assert len(report["recommendations"]) >= 5


async def test_report_a_negative_condensation_approach_is_shown_as_information():
    approach = create_report(heating_caps())["scores"]["telemetry"]["refrigerantCircuit"]["condensationApproach"]
    assert approach["value"] == -3
    assert approach["informational"] is True


async def test_report_the_condensation_approach_is_skipped_outside_stable_heating():
    for name, overrides in {"compressor state on at 0 Hz": {C["compressorFreq"]: 0},
                            "no compressor frequency": {C["compressorFreq"]: None},
                            "defrosting": {"adlar_state_defrost_state": True},
                            "defrost state unknown": {"adlar_state_defrost_state": None},
                            "no condenser temperature": {C["condenser"]: None}}.items():
        approach = create_report(heating_caps(**overrides))["scores"]["telemetry"]["refrigerantCircuit"][
            "condensationApproach"]
        assert "value" not in approach, name
        assert approach["informational"] is True, name


# ── Melding vervallen kaart (deprecated-card-notice.test.js) ─────────────────────────────────────────────────────

class NoticeDevice:
    def __init__(self, fail_notice: bool = False) -> None:
        self.store: dict = {}
        self.notices: list[str] = []

        async def create_notification(options: dict) -> None:
            if fail_notice:
                raise RuntimeError("timeline unavailable")
            self.notices.append(options["excerpt"])

        self.homey = SimpleNamespace(notifications=SimpleNamespace(create_notification=create_notification),
                                     __=lambda key: f"text:{key}")

    def get_name(self) -> str:
        return "Heat pump"

    def get_store_value(self, key: str) -> Any:
        return self.store.get(key)

    async def set_store_value(self, key: str, value: Any) -> None:
        self.store[key] = value


async def test_the_notice_is_shown_once_per_device():
    device = NoticeDevice()
    assert await notify_once(device, SAVINGS_ABOVE_NOTICE_STORE_KEY, SAVINGS_ABOVE_NOTICE_MESSAGE_KEY) is True
    assert await notify_once(device, SAVINGS_ABOVE_NOTICE_STORE_KEY, SAVINGS_ABOVE_NOTICE_MESSAGE_KEY) is False
    assert device.notices == [f"Heat pump: text:{SAVINGS_ABOVE_NOTICE_MESSAGE_KEY}"]
    assert device.store[SAVINGS_ABOVE_NOTICE_STORE_KEY] is True


async def test_a_failed_notice_does_not_set_the_flag_so_it_is_tried_again():
    device = NoticeDevice(fail_notice=True)
    with pytest.raises(RuntimeError):
        await notify_once(device, SAVINGS_ABOVE_NOTICE_STORE_KEY, SAVINGS_ABOVE_NOTICE_MESSAGE_KEY)
    assert SAVINGS_ABOVE_NOTICE_STORE_KEY not in device.store


def test_every_language_has_the_notice_text():
    group, key = SAVINGS_ABOVE_NOTICE_MESSAGE_KEY.split(".")
    for lang in ("en", "nl", "de", "fr"):
        assert isinstance(LOCALES[lang][group][key], str) and LOCALES[lang][group][key]


# ── Flowkaartbeheer ────────────────────────────────────────────────────────────────────────────────────────────

class Insights:
    def __init__(self) -> None:
        self.active: set[str] = set()

    async def force_insight_analysis(self) -> dict:
        return {"insights_detected": len(self.active), "confidence": 72}

    def is_insight_active(self, category: str) -> bool:
        return category in self.active

    def confidence_above(self, threshold: float) -> bool:
        return 72 > threshold

    def are_savings_above(self, _category: str, _threshold: float) -> bool:
        return False


def preheat_coordinator(conditions: Any = ..., indoor: float | None = 19) -> Any:
    model_service = SimpleNamespace(
        get_learner=lambda: SimpleNamespace(get_model=lambda: {"C": 15, "UA": 1, "confidence": 80}),
        get_pre_heat_model=lambda: {"C": 15, "UA": 1, "pInt": 0.3})
    if conditions is not ...:
        model_service.get_pre_heat_conditions = lambda: conditions
    adaptive = SimpleNamespace(get_building_model_service=lambda: model_service,
                               get_external_temperature_service=lambda: SimpleNamespace(
                                   get_indoor_temperature=lambda: indoor))
    return SimpleNamespace(get_adaptive_control=lambda: adaptive, get_rolling_cop_calculator=lambda: None)


async def manager(device: TestDevice | None = None, insights: Insights | None = None,
                  coordinator: Any = None) -> tuple[FlowCardManagerService, TestDevice]:
    device = device or TestDevice()
    device.coordinator = coordinator or preheat_coordinator()
    service = FlowCardManagerService({"device": device, "buildingInsightsService": insights or Insights(),
                                      "logger": lambda *a: device.logs.append(" ".join(map(str, a)))})
    await service.initialize()
    return service, device


async def run_action(device: TestDevice, card_id: str, **args: Any) -> Any:
    return await device.homey.flow.get_action_card(card_id).run({**args, "device": device})


def condition(device: TestDevice, card_id: str, **args: Any) -> bool:
    return device.homey.flow.get_condition_card(card_id).run({**args, "device": device})


@pytest.mark.parametrize(("now", "target", "start", "duration"), [
    ("2026-07-15T12:00:00", "23:00", "19:00", 4),   # 14:00 CEST, 1 °C → 4 h
    ("2026-07-15T12:00:00", "16:00", "Now", 4),     # R20: begin al voorbij
    ("2026-10-24T20:00:00", "07:00", "00:00", 8),   # over de wintertijd heen, 2 °C → 8 h
])
async def test_pre_heat_start_time_uses_the_time_zone(monkeypatch, now, target, start, duration):
    fix_now(monkeypatch, datetime.fromisoformat(now).replace(tzinfo=UTC).timestamp() * 1000)
    service, device = await manager()
    temp = 21 if target == "07:00" else 20
    result = await run_action(device, "calculate_preheat_time_modbus", target_clock_time=target,
                              target_indoor_temp=temp)
    assert calculate_pre_heat_duration(15, 1) == 4
    assert (result["start_time"], result["duration_hours"]) == (start, duration)
    service.destroy()


async def test_pre_heat_duration_uses_the_measured_heating_power():
    weak = {"UA": 1, "pInt": 0.5, "outdoorTemp": 5, "maxHeatingPowerKw": 6}
    service, device = await manager(coordinator=preheat_coordinator(weak))
    assert (await run_action(device, "calculate_preheat_time_modbus", target_clock_time="07:00",
                             target_indoor_temp=21))["duration_hours"] == 48
    service.destroy()
    strong = {**weak, "maxHeatingPowerKw": 20}
    service, device = await manager(coordinator=preheat_coordinator(strong))
    result = await run_action(device, "calculate_preheat_time_modbus", target_clock_time="07:00",
                              target_indoor_temp=21)
    assert result["duration_hours"] == round(estimate_pre_heat_duration(15, 19, 21, strong), 1)
    service.destroy()


async def test_pre_heat_invalid_time_and_no_indoor_temperature():
    service, device = await manager(coordinator=preheat_coordinator(indoor=None))
    with pytest.raises(ValueError, match="No indoor temperature"):
        await run_action(device, "calculate_preheat_time_modbus", target_clock_time="07:00", target_indoor_temp=21)
    service.destroy()
    service, device = await manager()
    for text in ("7", "abc", "25:00", "07:61"):
        with pytest.raises(ValueError, match="Invalid time format"):
            await run_action(device, "calculate_preheat_time_modbus", target_clock_time=text, target_indoor_temp=21)
    assert (await run_action(device, "calculate_preheat_time_modbus", target_clock_time="07:00",
                             target_indoor_temp=18))["start_time"] == "Now"
    service.destroy()


async def test_threshold_trigger_starts_only_flows_whose_condition_and_level_match():
    service, device = await manager()
    started: list[tuple[str, dict]] = []
    registry = device.homey.flow.registry
    for name, args in (("above 40", {"condition": "above", "temperature": 40}),
                       ("below 40", {"condition": "below", "temperature": 40}),
                       ("above 50", {"condition": "above", "temperature": 50})):
        registry.add("inlet_temperature_changed_modbus",
                     Flow(args, lambda tokens, name=name: started.append((name, tokens))))
    card = device.homey.flow.get_device_trigger_card("inlet_temperature_changed_modbus")
    await card.trigger(device, {"current_temperature": 45}, {"condition": "above", "temperature": 45})
    assert started == [("above 40", {"current_temperature": 45})]
    started.clear()
    await card.trigger(device, {"current_temperature": 40}, {"condition": "below", "temperature": 40})
    assert [name for name, _ in started] == ["above 40", "below 40"]  # >= en <=, zoals de hoofdrepo
    assert await card.get_argument_values(device) == [
        {"condition": "above", "temperature": 40}, {"condition": "below", "temperature": 40},
        {"condition": "above", "temperature": 50}]
    service.destroy()


async def test_fault_trigger_matches_the_code_case_insensitively():
    service, device = await manager()
    started: list[str] = []
    device.homey.flow.registry.add("fault_detected_modbus", Flow({"fault_code": " f2.3 "}, lambda t: started.append(
        t["fault_code"])))
    card = device.homey.flow.get_device_trigger_card("fault_detected_modbus")
    await card.trigger(device, {"fault_code": "F1.1"}, {"faultCode": "F1.1"})
    await card.trigger(device, {"fault_code": "F2.3"}, {"faultCode": "F2.3"})
    assert started == ["F2.3"]
    service.destroy()


async def test_setters_keep_the_checks_of_the_hoofdrepo():
    service, device = await manager()
    calls: list[tuple[str, Any]] = []

    async def listener(capability: str) -> Any:
        async def run(value: Any) -> None:
            calls.append((capability, value))
        return run

    for capability in ("target_temperature", "target_temperature.dhw", "target_temperature.cooling", "onoff",
                       "adlar_mode", "adlar_enum_work_mode_modbus", "adlar_enum_capacity_set_modbus",
                       "adlar_enum_countdown_set"):
        device.register_capability_listener(capability, await listener(capability))
    await run_action(device, "set_target_temperature_modbus", temperature=45.4, decimal_handling="round")
    with pytest.raises(ValueError, match="whole number"):
        await run_action(device, "set_target_temperature_modbus", temperature=45.5, decimal_handling="error")
    with pytest.raises(ValueError, match="outside supported range 15-60"):
        await run_action(device, "set_target_temperature_modbus", temperature=61, decimal_handling="round")
    with pytest.raises(ValueError, match="outside supported range 20-75"):
        await run_action(device, "set_hotwater_temperature_modbus", temperature=76)
    await run_action(device, "set_device_onoff_modbus", state="off")
    await run_action(device, "set_heating_mode_modbus", mode="floor_heatign_and_hot_water")
    await run_action(device, "set_work_mode_modbus", mode="Boost")
    await run_action(device, "set_capacity_modbus", capacity="H2")
    await run_action(device, "set_curve_for_mode", target="heating", curve="L3")
    device.set_capability_value("adlar_mode", "4")  # warm water + koelen → koelsetpoint
    await run_action(device, "set_setpoint_for_mode", temperature=12, target="auto", decimal_handling="round")
    device.set_capability_value("adlar_mode", "2")  # alleen warm water: geen automatische keuze
    with pytest.raises(ValueError, match="Cannot resolve setpoint automatically in mode 2"):
        await run_action(device, "set_setpoint_for_mode", temperature=40, target="auto", decimal_handling="round")
    assert calls == [("target_temperature", 45), ("onoff", False), ("adlar_mode", "7"),
                     ("adlar_enum_work_mode_modbus", "Boost"), ("adlar_enum_capacity_set_modbus", "H2"),
                     ("adlar_enum_countdown_set", "L3"), ("target_temperature.cooling", 12)]
    service.destroy()


async def test_conditions_follow_the_hoofdrepo():
    service, device = await manager()
    values = {"onoff": True, "target_temperature": 45, "target_temperature.dhw": 50, "adlar_mode": "5",
              "adlar_enum_work_mode_modbus": "ECO", "adlar_fault": 0, "adlar_fault_active": "",
              "measure_frequency.compressor_freq": 0, "adlar_cop": 4, "measure_temperature.ambient": None,
              "measure_temperature.inlet": 30, "measure_temperature.outlet": 37}
    for capability, value in values.items():
        device.set_capability_value(capability, value)
    assert condition(device, "device_power_is_modbus", state="on") is True
    assert condition(device, "target_temperature_is_modbus", comparison="equal", temperature=45.4) is True
    assert condition(device, "hotwater_temperature_is_modbus", comparison="less", temperature=55) is True
    assert condition(device, "heating_mode_is_modbus", mode="heating_and_hot_water") is True
    assert condition(device, "work_mode_is_modbus", mode="Boost") is False
    assert condition(device, "fault_active_modbus") is False
    assert condition(device, "cop_efficiency_check_modbus", threshold=3) is False  # compressor staat stil
    assert condition(device, "temperature_above_modbus", temperature=-1) is True  # Number(null) is 0
    assert condition(device, "temperature_differential_modbus", differential=5) is True
    device.set_capability_value("adlar_fault_active", "F1.1")
    assert condition(device, "fault_active_modbus") is True
    service.destroy()


class Rolling:
    def __init__(self, trend: str | None) -> None:
        self.trend = trend

    def get_trend_analysis(self, _hours: float) -> dict | None:
        return None if self.trend is None else {"trend": self.trend, "strength": 0.2, "trendKey": "x"}


async def test_cop_trend_condition_is_true_for_the_chosen_trend():
    """Homey 3.16.2: een keuze uit drie trends, waar bij gelijke trend."""
    rolling = Rolling("degrading")
    coordinator = preheat_coordinator()
    coordinator.get_rolling_cop_calculator = lambda: rolling
    service, device = await manager(coordinator=coordinator)
    results = {trend: condition(device, "cop_trend_analysis_modbus", hours=24, trend=trend)
               for trend in ("improving", "stable", "degrading")}
    assert results == {"improving": False, "stable": False, "degrading": True}
    rolling.trend = None
    assert condition(device, "cop_trend_analysis_modbus", hours=24, trend="degrading") is False
    service.destroy()


async def test_savings_above_shows_the_notice_once_and_is_false():
    service, device = await manager()
    assert condition(device, "savings_above_modbus", category="pre_heating", threshold=10) is False
    assert condition(device, "savings_above_modbus", category="pre_heating", threshold=10) is False
    for _ in range(3):
        await node_compat.asyncio.sleep(0)
    assert len(device.notifications) == 1
    assert condition(device, "confidence_above_modbus", threshold=70) is True
    service.destroy()


async def test_utility_actions(monkeypatch):
    fix_now(monkeypatch, utc_ms(2026, 5, 15, 21, 30))  # 23:30 CEST op 15 mei: nog verwarmingsseizoen
    service, device = await manager()
    season = await run_action(device, "get_seasonal_mode_modbus")
    assert season == {"mode": "heating", "is_heating_season": True, "is_cooling_season": False,
                      "days_until_season_change": 1}
    fix_now(monkeypatch, utc_ms(2026, 5, 15, 22, 30))  # 00:30 CEST op 16 mei: koelseizoen (UTC: nog 15 mei)
    assert (await run_action(device, "get_seasonal_mode_modbus"))["mode"] == "cooling"
    assert await run_action(device, "calculate_curve_value_modbus", input_value=" -3.5 ",
                            curve="< 0 : 45\n< 10 : 40\ndefault : 35") == {"result_value": 45}
    with pytest.raises(ValueError, match="Invalid input value"):
        await run_action(device, "calculate_curve_value_modbus", input_value="koud", curve="default : 35")
    assert await run_action(device, "calculate_linear_heating_curve_modbus", outdoor_temp="5", reference_temp=45,
                            slope_grade=7) == {"supply_temperature": 59, "formula": "y = 0.7x + 55.5"}
    assert (await run_action(device, "calculate_linear_heating_curve_modbus", outdoor_temp="30", reference_temp=60,
                             slope_grade=10))["supply_temperature"] == 65
    fix_now(monkeypatch, utc_ms(2026, 12, 14, 5, 30))  # 06:30 CET
    assert await run_action(device, "calculate_time_based_value_modbus",
                            schedule="06:00-09:00: 22, 23:00-06:00: 18, default: 20") == {"result_value": 22}
    service.destroy()


def test_curve_and_schedule_errors_match_the_hoofdrepo():
    with pytest.raises(ValueError, match="No matching curve condition found for input value: 5"):
        curve_calculator.evaluate(5, "< 0 : 45")
    with pytest.raises(ValueError, match="Unsupported operator at line 1: '=<'"):
        curve_calculator.parse_curve("=< 5 : 1")
    assert curve_calculator.evaluate(10, "10 : 1, default : 2") == 1  # zonder operator: >=
    with pytest.raises(ValueError, match="start and end times are identical"):
        time_schedule_calculator.parse_schedule("06:00-06:00: 20")
    with pytest.raises(ValueError, match="Invalid start hour at line 1: 24"):
        time_schedule_calculator.parse_schedule("24:00-06:00: 20")
    overnight = datetime(2026, 12, 14, 23, 30, tzinfo=UTC)
    assert time_schedule_calculator.evaluate("23:00-06:00: 18", overnight, "UTC") == 18


def test_seasonal_mode_days_until_change():
    assert get_current_season(datetime(2026, 9, 30, 12, tzinfo=UTC), "Europe/Amsterdam")["daysUntilSeasonChange"] == 1
    winter = get_current_season(datetime(2026, 12, 14, 12, tzinfo=UTC), "Europe/Amsterdam")
    assert (winter["mode"], winter["daysUntilSeasonChange"]) == ("heating", 153)


async def test_performance_report_action_stores_the_report_and_returns_the_tokens(monkeypatch):
    service, device = await manager()
    tokens = await run_action(device, "generate_performance_report_modbus")
    assert set(tokens) == {"overall_score", "rating", "summary", "recommendations", "report_json"}
    assert device.get_capability_value("adlar_performance_score") == tokens["overall_score"]
    assert json.loads(device.get_capability_value("adlar_performance_report"))["overallScore"] == \
        tokens["overall_score"]
    service.destroy()


async def test_daily_report_is_scheduled_at_23_local_time(monkeypatch):
    """Homey 3.16.2: 23:00 in de lokale tijdzone (daarvoor UTC)."""
    fix_now(monkeypatch, utc_ms(2026, 12, 14, 12, 0))  # 13:00 CET
    delays: list[float] = []
    device = TestDevice()
    original = device.homey.set_timeout

    def set_timeout(fn, ms):
        delays.append(ms)
        return original(fn, ms)

    device.homey.set_timeout = set_timeout
    service, _ = await manager(device)
    assert delays[0] == 10 * HOUR  # 13:00 → 23:00 CET
    service.destroy()


async def test_capability_health_reports_degraded_and_recovered(monkeypatch):
    fix_now(monkeypatch, 1_000_000)
    device = TestDevice(capabilities=["measure_power", "onoff"])
    events: list[str] = []
    device.on("capability:health-degraded", lambda _e: events.append("degraded"))
    device.on("capability:health-recovered", lambda _e: events.append("recovered"))
    health = CapabilityHealthService({"device": device})
    health.start()
    device.set_capability_value("measure_power", 100)
    health.update_capability_health("measure_power", 100)  # bij de start nog leeg: hersteld
    events.clear()
    for _ in range(15):
        health.update_capability_health("measure_power", None)
    health.update_capability_health("measure_power", 50)
    # Homey 3.16.2: "degraded" bij de tiende lege waarde (daarvoor nooit)
    assert events == ["degraded", "recovered"]
    assert "measure_power" in await health.detect_capabilities_with_data()
    fix_now(monkeypatch, 1_000_000 + 6 * 60 * 1000)  # SENSOR: 5 minuten
    assert "measure_power" not in await health.detect_capabilities_with_data()
    report = health.generate_diagnostics_report()
    assert report["diagnosticInfo"]["nullThreshold"] == 10
    health.destroy()


def test_flow_card_manager_lists_the_threshold_cards_of_the_card_data():
    from custom_components.adlar_heatpump.flow_cards_data import TRIGGERS

    for entry in fcm.THRESHOLD_TRIGGER_CARDS:
        names = [arg["name"] for arg in TRIGGERS[entry["cardId"]]["args"]]
        assert names == ["condition", entry["thresholdArg"]]


async def test_cop_trend_card_filters_on_the_chosen_trend():
    """Homey 3.16.2: trend_type filtert op de gekozen richting."""
    service, device = await manager()
    started: list[str] = []
    for wanted in ("improving", "degrading", "any"):
        device.homey.flow.registry.add("cop_trend_detected",
                                       Flow({"trend_type": wanted}, lambda _t, w=wanted: started.append(w)))
    card = device.homey.flow.get_device_trigger_card("cop_trend_detected")
    await card.trigger(device, {"trend_direction": "degrading"}, {"trend": "degrading"})
    assert started == ["degrading", "any"]
    service.destroy()


async def test_daily_and_monthly_cop_cards_fire_and_filter():
    """Homey 3.16.2: de Modbus-driver vuurt de kaarten af en de listeners filteren op richting en drempel."""
    from custom_components.adlar_heatpump.lib.shared.services.rolling_cop_calculator import RollingCOPCalculator

    service, device = await manager()
    started: list[str] = []
    for name, args in (("boven 3", {"condition": "above", "threshold": 3}),
                       ("boven 4", {"condition": "above", "threshold": 4}),
                       ("onder 3", {"condition": "below", "threshold": 3})):
        device.homey.flow.registry.add("daily_cop_efficiency_changed",
                                       Flow(args, lambda _t, n=name: started.append(n)))
    fired: list[dict] = []

    async def trigger_flow_card(card_id: str, tokens: dict, state: dict | None = None) -> None:
        fired.append(tokens)
        await device.homey.flow.get_device_trigger_card(card_id).trigger(device, tokens, state or {})

    calculator = RollingCOPCalculator({"device": SimpleNamespace(trigger_flow_card=trigger_flow_card)})
    calculator.check_and_trigger_cop_changes(2.9)       # eerste dagwaarde, maand nog onbekend
    calculator.check_and_trigger_cop_changes(3.0, 3.0) # +0,1 en eerste maandwaarde
    calculator.check_and_trigger_cop_changes(3.1)       # +0,20 op twee decimalen sinds 2,9
    calculator.check_and_trigger_cop_changes(monthly_cop=2.8)
    for _ in range(5):
        await node_compat.asyncio.sleep(0)
    assert started == ["boven 3"]
    assert fired == [
        {"current_daily_cop": 3.1, "previous_daily_cop": 2.9, "change": 0.2},
        {"current_monthly_cop": 2.8, "previous_monthly_cop": 3.0, "change": -0.2},
    ]
    started.clear()
    calculator.check_and_trigger_cop_changes(2.8, 3.0)   # −0,3 naar 2,8
    for _ in range(5):
        await node_compat.asyncio.sleep(0)
    assert started == ["onder 3"]
    service.destroy()
