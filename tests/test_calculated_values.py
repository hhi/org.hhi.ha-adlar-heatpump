"""Berekende waarden tegen een uitkomst die los is nagerekend (versie 3.19.2 van de hoofdrepo): waarvan de COP-optimizer
leert, het besparingspotentieel, de grens aan zonnestraling en de COP in het prestatierapport."""
from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from custom_components.adlar_heatpump.lib.aurora3.services.adaptive_control_service import AdaptiveControlService as Aurora3Control
from custom_components.adlar_heatpump.lib.aurora3.services.building_model_service import BuildingModelService as Aurora3Building
from custom_components.adlar_heatpump.lib.aurora3.services.performance_report_service import PerformanceReportService as Aurora3Report
from custom_components.adlar_heatpump.lib.modbus.adaptive.cop_optimizer import COPOptimizer
from custom_components.adlar_heatpump.lib.modbus.services.adaptive_control_service import AdaptiveControlService as ModbusControl
from custom_components.adlar_heatpump.lib.modbus.services.building_model_service import BuildingModelService as ModbusBuilding
from custom_components.adlar_heatpump.lib.modbus.services.performance_report_service import PerformanceReportService as ModbusReport
from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.shared.energy_last_24h import EnergyLast24h
from custom_components.adlar_heatpump.lib.shared.utils.clear_sky import limit_to_clear_sky, max_horizontal_radiation, max_tilted_radiation
from custom_components.adlar_heatpump.lib.tuya.services.adaptive_control_service import AdaptiveControlService as TuyaControl
from custom_components.adlar_heatpump.lib.tuya.services.building_model_service import BuildingModelService as TuyaBuilding
from custom_components.adlar_heatpump.lib.tuya.services.performance_report_service import PerformanceReportService as TuyaReport

from .adaptive_helpers import TestDevice

MINUTE = 60_000
HOUR = 60 * MINUTE
NAMES = ("tuya", "modbus", "aurora3")


def ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp() * 1000)


START = ms("2026-12-01T00:00:00+00:00")
MIDNIGHT = ms("2026-12-28T23:00:00+00:00")  # middernacht in Nederland


# ── COP-optimizer ──

def noise(seed: int):
    """Herhaalbaar toeval van −1 tot 1."""
    state = seed

    def step() -> float:
        nonlocal state
        state = (state * 48271) % 2147483647
        return state / 2147483647 * 2 - 1

    return step


def real_cop(supply: float, outdoor: float) -> float:
    """Een echte warmtepomp: 45 % van het theoretische maximum bij deze water- en buitentemperatuur."""
    return 0.45 * (supply + 273.15) / (supply - outdoor + 5)


def make_optimizer() -> COPOptimizer:
    return COPOptimizer({"minAcceptableCOP": 2.5, "targetCOP": 5, "strategy": "balanced", "minSupplyTemp": 25,
                         "maxSupplyTemp": 55, "historySize": 500})


def add_run(optimizer: COPOptimizer, start: float, points: list[dict]) -> float:
    """Een run met om de 5 minuten een meting, tussen twee keer stilstand; geeft de tijd erna."""
    optimizer.compressor_stopped(start)
    for i, point in enumerate(points):
        optimizer.add_measurement({"timestamp": start + (i + 1) * 5 * MINUTE, "outdoorTemp": 6, **point})
    end = start + (len(points) + 1) * 5 * MINUTE
    optimizer.compressor_stopped(end)
    return end


def test_the_cop_of_a_run_is_the_heat_divided_by_the_electricity():
    optimizer = make_optimizer()
    # Elke meting 4000 W warmte: 20 000 / 6 000 = 3,333; het gemiddelde van de metingen zou 3,6 zijn
    add_run(optimizer, START, [{"setpoint": 42, "cop": 2, "electricPower": 2000},
                               *[{"setpoint": 42, "cop": 4, "electricPower": 1000}] * 4])
    [run] = optimizer.get_history()
    assert run == {"timestamp": START + 25 * MINUTE, "outdoorTemp": 6, "setpoint": 42, "cop": 3.333, "minutes": 20}


def test_without_a_power_measurement_the_cop_of_a_run_is_the_average():
    optimizer = make_optimizer()
    add_run(optimizer, START, [{"setpoint": 42, "cop": cop, "electricPower": None} for cop in (2, 4, 4, 4, 4)])
    assert optimizer.get_history()[0]["cop"] == 3.6


def test_the_really_most_efficient_temperature_wins_also_with_a_rising_supply_and_outliers():
    assert real_cop(40, 6) > real_cop(44, 6) > real_cop(48, 6)
    for seed in range(1, 21):
        random, optimizer, time = noise(seed * 7919), make_optimizer(), START
        for i in range(60):
            setpoint, outdoor = (40, 44, 48)[i % 3], 6 + random()
            length = 6 + round(3 * abs(random()))
            points = []
            for step in range(length):
                # Het water begint 8 °C onder de ingestelde temperatuur en eindigt er 6 °C boven
                supply = setpoint - 8 + 14 * step / (length - 1)
                outlier = 2 if i % 17 == 0 and step == 3 else 0
                points.append({"setpoint": setpoint, "supplyTemp": supply, "outdoorTemp": outdoor,
                               "cop": real_cop(supply, outdoor) + 0.2 * random() + outlier,
                               "electricPower": 1100 + 10 * supply})
            time = add_run(optimizer, time, points) + HOUR
        assert optimizer.get_optimal_settings()[6] == 40, seed
        action = optimizer.calculate_action(3.2, 3.2, 6, 48)
        assert (action["action"], action["magnitude"]) == ("decrease", 2)


def test_one_exceptional_temperature_decides_nothing_and_a_higher_one_is_never_advised():
    def runs(optimizer: COPOptimizer, count: int, setpoint: float, cop: float, time: float) -> float:
        for _ in range(count):
            time = add_run(optimizer, time, [{"setpoint": setpoint, "cop": cop, "electricPower": 1000}] * 6) + HOUR
        return time

    optimizer = make_optimizer()
    runs(optimizer, 4, 54, 6, runs(optimizer, 20, 40, 3.9, START))
    assert optimizer.get_optimal_settings()[6] == 40

    high = make_optimizer()
    runs(high, 10, 50, 4.5, START)
    assert high.get_optimal_settings()[6] == 50
    for cop in (1.5, 2.4, 2.6, 3, 4, 4.9, 6):
        for setpoint in (30, 40, 47, 50):
            assert high.calculate_action(cop, cop, 6, setpoint)["action"] != "increase", (cop, setpoint)


def test_incomplete_runs_and_hot_water_do_not_count():
    point = {"setpoint": 42, "cop": 4, "electricPower": 1000}

    def measured(minutes: list[int], stopped_before: bool) -> list[dict]:
        optimizer = make_optimizer()
        if stopped_before:
            optimizer.compressor_stopped(START - 5 * MINUTE)
        for minute in minutes:
            optimizer.add_measurement({"timestamp": START + minute * MINUTE, "outdoorTemp": 6, **point})
        optimizer.compressor_stopped(START + (minutes[-1] + 5) * MINUTE)
        return optimizer.get_history()

    assert len(measured([0, 5, 10, 15, 20], True)) == 1
    assert measured([0, 5, 10, 15], True) == []  # te kort
    assert measured([0, 5, 10, 15, 20, 25], False) == []  # begin niet gezien
    assert measured([0, 5, 10, 15, 60, 65, 70, 75, 80, 85], True) == []  # gat halverwege

    hot_water = make_optimizer()
    add_run(hot_water, START, [{**point, "supplyTemp": 55}] * 6)
    assert hot_water.get_history() == []


def test_a_heat_pump_that_never_stops_is_learned_from_in_parts_of_four_hours():
    optimizer = make_optimizer()
    stored = sum(optimizer.add_measurement({"timestamp": START + minute * MINUTE, "outdoorTemp": 6, "setpoint": 35,
                                            "cop": 4.8, "electricPower": 700}) for minute in range(0, 25 * 60 + 1, 5))
    assert stored == 5  # de eerste vier uur hebben geen bekend begin
    assert optimizer.get_optimal_settings()[6] == 36


def test_single_measurements_from_an_older_version_and_infinite_values_are_dropped():
    optimizer = make_optimizer()
    old = [{"timestamp": START + i * 5 * MINUTE, "outdoorTemp": 6, "supplyTemp": 54, "cop": 5, "compressorFreq": 60}
           for i in range(300)]
    broken = {"timestamp": START, "outdoorTemp": 6, "setpoint": 40, "cop": math.inf, "minutes": 30}
    optimizer.restore_state({"history": [*old, broken], "optimalSettings": [[6, 54]]})
    assert optimizer.get_history() == [] and optimizer.get_optimal_settings() == {}
    assert optimizer.get_estimated_cop_at_temp(6) is None
    add_run(optimizer, START, [{"setpoint": 42, "cop": value, "electricPower": 1000} for value in (math.inf, math.nan)] * 4)
    assert optimizer.get_history() == []


# ── Stroom van de afgelopen 24 uur en het besparingspotentieel ──

def meter_at(hour: float) -> float:
    """'s Nachts (0–6 uur) 0,6 kWh per uur en overdag 0,2 kWh: 7,2 kWh per dag."""
    day, rest = divmod(hour, 24)
    return 1000 + day * 7.2 + min(rest, 6) * 0.6 + max(0, rest - 6) * 0.2


def test_the_past_24_hours_give_a_whole_day_at_every_moment():
    energy = EnergyLast24h()
    for minute in range(0, 4 * 24 * 60 + 1, 5):
        hour = minute / 60
        energy.add(MIDNIGHT + hour * HOUR, meter_at(hour))
        if hour >= 24:
            assert energy.get_kwh(MIDNIGHT + hour * HOUR, meter_at(hour)) == pytest.approx(7.2, abs=0.05), hour
    assert len(energy.get_state()) <= 26

    restarted = EnergyLast24h()
    restarted.restore_state(json.loads(json.dumps(energy.get_state())))
    assert restarted.get_kwh(MIDNIGHT + 96 * HOUR, meter_at(96)) == pytest.approx(7.2, abs=0.05)


def test_a_short_history_is_scaled_and_a_meter_that_starts_again_gives_nothing():
    energy = EnergyLast24h()
    for hour in range(13):
        energy.add(MIDNIGHT + hour * HOUR, 50 + hour * 0.3)
    assert energy.get_kwh(MIDNIGHT + 12 * HOUR, 53.6) == pytest.approx(7.2)
    assert energy.get_kwh(MIDNIGHT + 5 * HOUR, 51.5) is None
    assert energy.get_kwh(MIDNIGHT + 12.5 * HOUR, 0.1) is None
    assert energy.add(MIDNIGHT + 13 * HOUR, math.inf) is False


@pytest.mark.parametrize(("prices", "expected"), [
    # Gemiddeld € 0,28, goedkoopste blok € 0,18: 7,2 × 20 % × 0,10
    ([0.18] * 4 + [0.30] * 20, 0.144),
    ([0.27] * 24, 0),
    # Gemiddeld € 0, blok −€ 0,10
    ([-0.10] * 4 + [0.02] * 20, 0.144),
], ids=["dynamisch", "gelijke prijzen", "negatieve prijzen"])
@pytest.mark.parametrize("control", [TuyaControl, ModbusControl, Aurora3Control], ids=NAMES)
async def test_the_savings_potential_is_the_same_all_day_and_uses_the_real_prices(control, prices, expected, monkeypatch):
    clock = {"now": MIDNIGHT}
    monkeypatch.setattr(node_compat, "now_ms", lambda: clock["now"])
    device = TestDevice({"adaptive_price_block_hours": 4}, with_defaults=False,
                        capabilities=["adlar_external_energy_total", "adlar_external_energy_daily"])
    service = control({"device": device, "logger": device.log})
    service._energy_optimizer._price_data = [
        {"timestamp": MIDNIGHT + hour * HOUR, "price": price, "category": "normal"} for hour, price in enumerate(prices)]
    service._energy_optimizer._calculate_effective_price = lambda price: price
    for hour in range(49):
        clock["now"] = MIDNIGHT + hour * HOUR
        device.set_capability_value("adlar_external_energy_total", meter_at(hour))
        device.set_capability_value("adlar_external_energy_daily", meter_at(hour) - meter_at(hour // 24 * 24))
        amount = await service._calculate_daily_savings_potential()
        if hour in (24, 25, 30, 36, 47, 48):
            assert amount == pytest.approx(expected, abs=0.001), hour


# ── Zonnestraling ──

LAT, LON = 52.1, 5.18


def limit(iso: str, radiation: float, surface: str = "horizontal") -> float:
    return limit_to_clear_sky(radiation, surface, datetime.fromisoformat(iso), LAT, LON)


def test_impossible_radiation_is_limited_and_a_clear_day_passes_unchanged():
    # Zonsopkomst op 29 december is 08.47 uur; om 08.40 uur staat de zon nog onder de horizon
    assert limit("2026-12-29T07:40:00+00:00", 471) < 60
    assert limit("2026-12-29T08:20:00+00:00", 523) < 100
    for hour in ("00", "03", "20", "23"):
        assert limit(f"2026-12-29T{hour}:00:00+00:00", 100) == 0
        assert limit(f"2026-12-29T{hour}:00:00+00:00", 100, "tilted") == 0
    # De Bilt: rond het middaguur ongeveer 210 W/m² eind december, 890 in juni en 480 op 1 maart
    for iso, clear in (("2026-12-29T11:40", 210), ("2026-06-21T11:40", 890), ("2026-03-01T11:40", 480),
                       ("2026-06-21T06:00", 390), ("2026-12-29T09:30", 90)):
        moment = datetime.fromisoformat(iso + ":00+00:00")
        assert limit_to_clear_sky(clear, "horizontal", moment, LAT, LON) == clear
    noon = datetime(2026, 12, 29, 11, 40, tzinfo=UTC)
    assert max_horizontal_radiation(noon, LAT, LON) < 1.5 * 210
    assert limit_to_clear_sky(600, "tilted", noon, LAT, LON) == 600
    for hour in range(24):
        moment = datetime(2026, 12, 29, hour, tzinfo=UTC)
        assert max_tilted_radiation(moment, LAT, LON) >= max_horizontal_radiation(moment, LAT, LON)
    # Zonder eigen locatie ruimer, voor een huis verder naar het zuiden
    assert limit_to_clear_sky(2000, "horizontal", noon, None, None) > 400


@pytest.mark.parametrize("building", [TuyaBuilding, ModbusBuilding, Aurora3Building], ids=NAMES)
def test_the_building_model_learns_with_the_limited_radiation_of_every_source(building, monkeypatch):
    clock = {"now": ms("2026-12-29T07:40:00+00:00")}
    monkeypatch.setattr(node_compat, "now_ms", lambda: clock["now"])
    device = TestDevice({"forecast_location_lat": LAT, "forecast_location_lon": LON, "solar_panel_wp": 4000,
                         "solar_panel_efficiency": 0.85}, with_defaults=False, capabilities=[],
                        store={"external_solar_radiation_timestamp": clock["now"]})
    device._values["adlar_external_solar_radiation"] = 471
    service = building({"device": device, "logger": device.log})
    sunrise = service.get_solar_radiation_with_priority()
    assert sunrise["source"] == "knmi_radiation" and sunrise["radiation"] < 60

    clock["now"] = ms("2026-12-29T11:40:00+00:00")
    device._store["external_solar_radiation_timestamp"] = clock["now"]
    device._values["adlar_external_solar_radiation"] = 180
    assert service.get_solar_radiation_with_priority()["radiation"] == 180
    # 2040 W van 4000 Wp: 2040 / 4 / 0,85 = 600 W/m² op de schuine panelen
    device._store["external_solar_power_timestamp"] = clock["now"]
    device._values["adlar_external_solar_power"] = 2040
    assert service.get_solar_radiation_with_priority() == {"radiation": pytest.approx(600), "source": "solar_panels"}
    device._store.clear()
    service.set_weather_forecast_service(SimpleNamespace(get_current_solar_radiation=lambda: 700))
    forecast = service.get_solar_radiation_with_priority()
    assert forecast["source"] == "open_meteo" and forecast["radiation"] < 320


# ── Prestatierapport ──

@pytest.mark.parametrize(("report", "frequency"), [
    (TuyaReport, "measure_frequency.compressor_strength"), (ModbusReport, "measure_frequency.compressor_freq"),
    (Aurora3Report, "measure_frequency.compressor_freq")], ids=NAMES)
async def test_with_the_compressor_off_the_report_names_no_cop_of_this_moment(report, frequency):
    device = TestDevice(with_defaults=False, capabilities=[frequency, "adlar_cop", "adlar_cop_daily", "adlar_scop"])

    def detail(**values: float) -> str:
        device._values.update({"adlar_cop_daily": 3.2, "adlar_scop": 0, **values})
        return report({"device": device}).generate_report()["scores"]["efficiency"]["detail"]

    # Modbus en Aurora III schrijven 0 bij stilstand, Tuya houdt de laatste waarde nog even vast
    for cop in (0, 4.4):
        assert detail(adlar_cop=cop, **{frequency: 0}) == "daily COP 3.2"
    assert detail(adlar_cop=4.4, **{frequency: 50}) == "COP 4.4, daily COP 3.2"
