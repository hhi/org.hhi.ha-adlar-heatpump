"""Berekende waarden tegen een uitkomst die los is nagerekend (versie 3.19.3 van de hoofdrepo): waarvan de COP-optimizer
leert en wat hij adviseert, het voordeel in het goedkoopste blok, de grens aan zonnestraling en de COP in het prestatierapport."""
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
from custom_components.adlar_heatpump.lib.shared.adaptive.price_day_advantage import calculate_day_advantage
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


def make_optimizer(**config) -> COPOptimizer:
    return COPOptimizer({"minAcceptableCOP": 2.5, "targetCOP": 5, "strategy": "balanced", "minSupplyTemp": 25,
                         "maxSupplyTemp": 55, "historySize": 500, **config})


def with_runs(runs: list[tuple], **config) -> COPOptimizer:
    """Een optimizer die alleen deze runs van 40 minuten kent (ingesteld, COP, eventueel buiten); de laatste eindigde op START."""
    optimizer = make_optimizer(**config)
    optimizer.restore_state({"history": [
        {"timestamp": START - (len(runs) - 1 - i) * 90 * MINUTE, "outdoorTemp": outdoor[0] if outdoor else 6,
         "setpoint": setpoint, "cop": cop, "minutes": 40} for i, (setpoint, cop, *outdoor) in enumerate(runs)]})
    return optimizer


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
        # De laatste run stond op 48 °C: één stap lager, richting 40 °C
        action = optimizer.calculate_action(3.2, 6, 48, time)
        assert (action["action"], action["magnitude"]) == ("decrease", 2)


def test_one_exceptional_temperature_decides_nothing_and_a_higher_one_is_never_advised():
    assert with_runs([(40, 3.9)] * 20 + [(54, 6)] * 4).get_optimal_settings()[6] == 40
    for cop in (1.5, 2.4, 2.6, 3, 4, 4.9, 6):
        high = with_runs([(50, 6)] * 10 + [(40, cop)])
        assert high.get_optimal_settings()[6] == 50
        for setpoint in (30, 40, 47, 50):
            assert high.calculate_action(cop, 6, setpoint, START)["action"] != "increase", (cop, setpoint)


def test_a_real_run_with_a_cop_between_2_4_and_4_1_gives_no_advice_below_the_minimum():
    # Gemeten op 29 december 2026: (ingesteld, aanvoer, W, COP van dat moment). De lage COP hoort bij het begin en het einde.
    measured = [(43, 38.9, 449, 2.62), (43.1, 42.7, 1126, 3.15), (44, 46, 1714, 3.46), (44, 47.5, 1630, 4.06),
                (44, 49.6, 1824, 3.57), (44, 51, 1541, 3.52), (44, 48.5, 772, 2.88), (44, 47.3, 398, 2.38)]
    optimizer, time = make_optimizer(targetCOP=3.5), START
    for run in range(8):
        optimizer.compressor_stopped(time)
        for setpoint, supply, power, cop in measured:
            time += 5 * MINUTE
            optimizer.add_measurement({"timestamp": time, "outdoorTemp": 7, "setpoint": setpoint, "supplyTemp": supply,
                                       "electricPower": power, "cop": cop})
            action = optimizer.calculate_action(3.3, 7, setpoint, time)
            assert action is None if run == 0 else action["action"] == "maintain", (run, cop)
        time += 5 * MINUTE
        optimizer.compressor_stopped(time)
    heat, electricity = sum(p * c for _, _, p, c in measured), sum(p for _, _, p, _ in measured)
    assert optimizer.get_history()[0]["cop"] == pytest.approx(heat / electricity, abs=0.0006) and heat / electricity > 3.4


def test_a_run_with_a_low_cop_lowers_the_temperature_by_one_step_not_further_every_cycle():
    optimizer, setpoint = with_runs([(44, 2.2)]), 44
    for minute in range(0, 120, 5):
        # De regeling neemt elke cyclus een deel van het advies over
        setpoint -= min(0.5, optimizer.calculate_action(2.2, 6, setpoint, START + minute * MINUTE)["magnitude"])
        assert setpoint >= 42
    assert setpoint == 42
    # De volgende run op 42 °C is nog steeds slecht: nog één stap
    action = with_runs([(44, 2.2), (42, 2.3)]).calculate_action(2.2, 6, 42, START)
    assert (action["action"], action["magnitude"], action["priority"]) == ("decrease", 2, "high")


def test_the_strategy_sets_the_step_and_the_learned_temperature_is_the_limit():
    def advice(strategy: str, setpoint: float = 48) -> dict:
        return with_runs([(40, 4)] * 5 + [(48, 3)] * 5, strategy=strategy).calculate_action(3, 6, setpoint, START)

    assert [advice(s)["magnitude"] for s in ("conservative", "balanced", "aggressive")] == [1, 2, 3]
    assert advice("aggressive", 41)["action"] == "maintain"  # dicht genoeg bij 40 °C


def test_no_advice_from_an_old_run_from_other_weather_or_after_an_acceptable_run():
    optimizer = with_runs([(44, 2.2)])
    assert optimizer.calculate_action(2.2, 6, 44, START + 25 * HOUR) is None
    assert make_optimizer().calculate_action(2.2, 6, 44, START) is None
    assert optimizer.calculate_action(2.2, 9, 44, START)["action"] == "maintain"
    assert optimizer.calculate_action(2.2, 7, 44, START)["action"] == "decrease"
    assert with_runs([(40, 6)] * 5 + [(48, 5.2)] * 5).calculate_action(4, 6, 48, START)["action"] == "maintain"
    lower = with_runs([(40, 6)] * 5 + [(48, 4)] * 5)
    assert lower.calculate_action(5.5, 6, 48, START)["action"] == "maintain"  # de dag haalde het doel
    assert lower.calculate_action(0, 6, 48, START)["action"] == "decrease"  # de dag-COP is onbekend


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


# ── Voordeel per kWh in het goedkoopste blok ──

# All-inprijzen per uur (€/kWh) van twee dagen in december 2026
DAY_24 = [0.1542, 0.1678, 0.1562, 0.1496, 0.1432, 0.1453, 0.183, 0.2246, 0.2669, 0.2809, 0.2687, 0.256,
          0.2453, 0.2521, 0.2631, 0.2843, 0.2986, 0.304, 0.2994, 0.2962, 0.2982, 0.2954, 0.2972, 0.2899]
DAY_28 = [0.1408, 0.1381, 0.1359, 0.1304, 0.1306, 0.1316, 0.1351, 0.1418, 0.1673, 0.1908, 0.1896, 0.1776,
          0.1729, 0.1712, 0.2066, 0.2324, 0.2763, 0.2923, 0.3166, 0.3156, 0.2929, 0.2819, 0.2549, 0.2206]
MIDNIGHT_24 = ms("2026-12-23T23:00:00+00:00")
MIDNIGHT_28 = ms("2026-12-27T23:00:00+00:00")
AMSTERDAM = "Europe/Amsterdam"


def hourly(start: float, prices: list[float]) -> list[dict]:
    return [{"timestamp": start + i * HOUR, "price": price} for i, price in enumerate(prices)]


def test_the_advantage_is_the_average_price_of_the_day_minus_the_cheapest_four_hours():
    # 24 december: gemiddeld 0,2425; 02.00–06.00 uur (0,1562 + 0,1496 + 0,1432 + 0,1453) / 4 = 0,1486
    assert calculate_day_advantage(hourly(MIDNIGHT_24, DAY_24), 4, MIDNIGHT_24 + 9 * HOUR, AMSTERDAM) == pytest.approx(
        0.0939, abs=0.0001)
    # 28 december: gemiddeld 0,2018; 03.00–07.00 uur (0,1304 + 0,1306 + 0,1316 + 0,1351) / 4 = 0,1319
    assert calculate_day_advantage(hourly(MIDNIGHT_28, DAY_28), 4, MIDNIGHT_28 + 9 * HOUR, AMSTERDAM) == pytest.approx(
        0.0699, abs=0.0001)
    # De prijzen van morgen tellen niet mee
    prices = hourly(MIDNIGHT_24, DAY_24 + [-0.5] * 4 + [0.9] * 20)
    for minute in range(0, 24 * 60, 5):
        assert calculate_day_advantage(prices, 4, MIDNIGHT_24 + minute * MINUTE, AMSTERDAM) == pytest.approx(
            0.0939, abs=0.0001), minute
    assert calculate_day_advantage(hourly(MIDNIGHT_24, [0.27] * 24), 4, MIDNIGHT_24, AMSTERDAM) == pytest.approx(0)
    # Gemiddeld € 0, blok −€ 0,10
    assert calculate_day_advantage(hourly(MIDNIGHT_24, [-0.10] * 4 + [0.02] * 20), 4, MIDNIGHT_24,
                                   AMSTERDAM) == pytest.approx(0.10)


def test_no_amount_with_less_than_three_quarters_of_the_day_or_without_a_whole_block():
    assert calculate_day_advantage([], 4, MIDNIGHT_24, AMSTERDAM) is None
    for known, expected in ((17, False), (18, True)):
        prices = hourly(MIDNIGHT_24, DAY_24)[24 - known:]
        assert (calculate_day_advantage(prices, 4, MIDNIGHT_24 + 8 * HOUR, AMSTERDAM) is not None) is expected, known
    every_fifth_missing = [p for i, p in enumerate(hourly(MIDNIGHT_24, DAY_24)) if i % 5 != 4]
    assert calculate_day_advantage(every_fifth_missing, 8, MIDNIGHT_24, AMSTERDAM) is None


@pytest.mark.parametrize(("start", "length"), [("2026-03-28T23:00:00+00:00", 23), ("2026-10-24T22:00:00+00:00", 25)])
def test_the_days_on_which_the_clock_changes_have_23_and_25_hours(start, length):
    # Het laatste uur is goedkoop; het uur na middernacht telt niet mee
    prices = hourly(ms(start), [0.3] * (length - 1) + [0.1, -1])
    assert calculate_day_advantage(prices, 1, ms(start) + 12 * HOUR, AMSTERDAM) == pytest.approx(
        (0.3 * (length - 1) + 0.1) / length - 0.1)


@pytest.mark.parametrize("control", [TuyaControl, ModbusControl, Aurora3Control], ids=NAMES)
async def test_the_sensor_keeps_the_amount_all_day_also_after_new_prices_and_a_restart(control, monkeypatch):
    clock = {"now": MIDNIGHT_24}
    monkeypatch.setattr(node_compat, "now_ms", lambda: clock["now"])

    def start(block_hours: int = 4):
        device = TestDevice({"adaptive_price_block_hours": block_hours}, with_defaults=False,
                            capabilities=[f"adlar_{name}" for name in (
                                "price_savings_potential", "energy_price_current", "energy_price_next",
                                "energy_price_category", "cheapest_block_start")])
        return control({"device": device, "logger": device.log}), device

    def receive(service, first_hour: int) -> None:
        service._energy_optimizer.set_external_prices({str(i): price for i, price in enumerate(DAY_24[first_hour:])})

    service, device = start()
    for hour in range(24):
        clock["now"] = MIDNIGHT_24 + hour * HOUR + MINUTE
        # Om de drie uur komen de prijzen opnieuw binnen, zonder de uren die voorbij zijn
        if hour % 3 == 0:
            receive(service, hour)
        if hour == 14:
            state = json.loads(json.dumps(service._energy_optimizer.get_state()))
            service, device = start()
            service._energy_optimizer.restore_state(state)
        await service._update_energy_price_capabilities()
        assert device.get_capability_value("adlar_price_savings_potential") == 0.094, hour

    clock["now"] = MIDNIGHT_24
    service, device = start(block_hours=1)
    receive(service, 0)
    await service._update_energy_price_capabilities()
    assert device.get_capability_value("adlar_price_savings_potential") == 0.099  # 0,2425 − 0,1432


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
