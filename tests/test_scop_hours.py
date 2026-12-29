"""Port van test/unit/scop-hours.test.js (hoofdrepo, Modbus-driver): één SCOP-meting per UTC-uur."""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from custom_components.adlar_heatpump.lib.modbus.services.scop_calculator import SCOPCalculator

HOUR = 60 * 60 * 1000
START = int(datetime(2026, 12, 1, tzinfo=UTC).timestamp() * 1000)  # 1 dec 2026, in het stookseizoen


def measurement(timestamp: int, cop: float = 4) -> dict:
    return {"cop": cop, "method": "direct_thermal", "timestamp": timestamp, "ambientTemperature": 5,
            "loadRatio": 0.5, "confidence": "high"}


class Logger:
    def __init__(self) -> None:
        self.logs: list[str] = []

    def log(self, *args) -> None:
        self.logs.append(" ".join(str(a) for a in args))

    def error(self, *args) -> None:
        pass


def create_scop() -> tuple[SCOPCalculator, list[str]]:
    logger = Logger()
    calc = SCOPCalculator(logger)
    calc.import_data({"currentSeasonStart": 2026})  # los van de datum waarop de test draait
    return calc, logger.logs


def test_120_cop_measurements_within_one_utc_hour_count_as_one_hour():
    calc, _ = create_scop()
    added = [calc.add_cop_measurement(measurement(START + 10 * HOUR + i * 30_000)) for i in range(120)]
    assert len([a for a in added if a]) == 1
    assert calc.calculate_scop()["totalHours"] == 1


def test_a_gap_of_several_hours_adds_no_extra_hours():
    calc, _ = create_scop()
    calc.add_cop_measurement(measurement(START + 2 * HOUR))
    calc.add_cop_measurement(measurement(START + 7 * HOUR + 59 * 60_000))
    assert calc.calculate_scop()["totalHours"] == 2


def test_stored_data_with_a_measurement_every_30_s_is_regrouped_per_hour_and_stays_so():
    measurements = [measurement(START + 10 * HOUR + i * 30_000) for i in range(120)]
    measurements.append(measurement(START + 11 * HOUR + 5 * 60_000))
    stored = {
        "currentSeasonStart": 2026,
        "dailyData": [["2026-12-01", {
            "date": "2026-12-01", "dayOfYear": 335, "weightedCOP": 4, "totalHours": len(measurements),
            "methodBreakdown": {"direct_thermal": len(measurements)}, "qualityScore": 1,
            "ambientTempAverage": 5, "measurements": measurements,
        }]],
    }
    calc, _ = create_scop()
    calc.import_data(json.loads(json.dumps(stored)))
    first = calc.calculate_scop()
    assert first["totalHours"] == 2
    assert calc.export_data()["dailyData"][0][1]["methodBreakdown"] == {"direct_thermal": 2}

    # Na een herstart telt het opgeslagen laatste uur één keer
    assert calc.add_cop_measurement(measurement(START + 11 * HOUR + 40 * 60_000)) is False

    # De gehergroepeerde data opnieuw importeren geeft dezelfde totalen
    again, _ = create_scop()
    again.import_data(json.loads(json.dumps(calc.export_data())))
    assert again.calculate_scop()["totalHours"] == 2
    assert again.calculate_scop()["scop"] == first["scop"]


def test_confidence_stays_low_below_400_hours_and_the_warning_is_logged_on_a_change_only():
    calc, logs = create_scop()
    for h in range(399):
        calc.add_cop_measurement(measurement(START + h * HOUR))
    below = calc.calculate_scop()
    calc.calculate_scop()
    assert below["totalHours"] == 399
    assert below["confidence"] == "low"
    assert below["dataQuality"] == "Insufficient data - 399 of 400 hours with measurements"
    assert len([line for line in logs if "Insufficient data" in line]) == 1

    calc.add_cop_measurement(measurement(START + 399 * HOUR))
    enough = calc.calculate_scop()
    assert enough["totalHours"] == 400
    assert enough["confidence"] != "low"
    assert not enough["dataQuality"].startswith("Insufficient"), enough["dataQuality"]


# ── Het gemiddelde over het uur, niet de eerste COP na een start (hoofdrepo 3.19.2) ─────


def at_start(hour: int, cop: float) -> dict:
    return {**measurement(START + hour * HOUR + 21 * 60_000, cop), "runtimeHours": 0}


def hourly(*entries: tuple[int, float, float]) -> dict[int, dict]:
    return {START // HOUR + hour: {"averageCOP": cop, "runtimeHours": runtime, "measured": True}
            for hour, cop, runtime in entries}


def test_a_new_hour_counts_once_its_average_is_known():
    calc, _ = create_scop()
    assert calc.add_cop_measurement(at_start(16, 0.87)) is True
    assert calc.calculate_scop() is None
    calc.apply_hourly_cop(hourly((16, 3.5, 0.6)))
    assert calc.calculate_scop()["totalHours"] == 1
    assert calc.calculate_scop()["scop"] == pytest.approx(3.5)
    assert calc.export_data()["dailyData"][0][1]["methodBreakdown"] == {"direct_thermal": 1}


def test_hours_count_by_compressor_time_within_a_day():
    calc, _ = create_scop()
    calc.add_cop_measurement(at_start(16, 0.87))
    calc.add_cop_measurement(at_start(17, 2))
    calc.apply_hourly_cop(hourly((16, 3.6, 0.9), (17, 1.6, 0.1)))
    assert calc.calculate_scop()["scop"] == pytest.approx(3.4)
    assert calc.calculate_scop()["totalHours"] == 2


def test_stored_hours_are_corrected_when_their_average_is_known_others_keep_their_value():
    calc, _ = create_scop()
    calc.add_cop_measurement(measurement(START + 5 * HOUR, 3))  # opgeslagen vóór 0.4.0
    calc.add_cop_measurement(measurement(START + 6 * HOUR, 0.9))
    calc.apply_hourly_cop(hourly((6, 4, 1)))
    scop = calc.calculate_scop()["scop"]
    assert scop == pytest.approx(3.5)

    again, _ = create_scop()
    again.import_data(json.loads(json.dumps(calc.export_data())))
    assert again.calculate_scop()["scop"] == scop
