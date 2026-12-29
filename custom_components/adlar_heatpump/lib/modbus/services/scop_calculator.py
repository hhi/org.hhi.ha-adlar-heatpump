"""Port van lib/modbus/services/scop-calculator.ts: seizoens-COP (SCOP) volgens EN 14825 met kwaliteitsweging.

Datums: Homey-apps draaien in UTC, dus `new Date()`, `getFullYear()` en de dag van het jaar zijn hier in UTC.
Dagsamenvattingen en metingen zijn dicts met de camelCase-sleutels van de hoofdrepo, zodat de opslag
(`scop_data`) gelijk blijft.
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from ...shared import node_compat
from ...shared.js_compat import js_or, js_round, js_to_fixed_str
from ..constants_data import DEVICE_CONSTANTS as DC

MS_PER_HOUR = 60 * 60 * 1000
HIGH_QUALITY_METHODS = ("direct_thermal", "power_module", "refrigerant_circuit", "carnot_estimation")


def _date(timestamp_ms: float) -> datetime:
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=UTC)


def _day_of_year(date: datetime) -> int:
    """getDayOfYear: dagen sinds 31 december van het vorige jaar (1 januari = 1)."""
    return date.timetuple().tm_yday


def _date_string(timestamp_ms: float) -> str:
    return _date(timestamp_ms).strftime("%Y-%m-%d")


def _hour_key(timestamp_ms: float) -> str:
    return _date(timestamp_ms).strftime("%Y-%m-%dT%H")


def _year_of_date_string(date: str) -> int:
    """`new Date('YYYY-MM-DD').getFullYear()`: middernacht UTC, in UTC gelezen."""
    try:
        return int(date[:4])
    except ValueError:
        return -1


class SCOPCalculator:
    # De constanten van de driver: lib/tuya/services/scop_calculator.py zet die van Tuya
    constants: dict[str, Any] = DC
    # Methoden van hoge kwaliteit: lib/aurora3/services/scop_calculator.py zet die zonder refrigerant_circuit
    high_quality_methods: tuple[str, ...] = HIGH_QUALITY_METHODS

    def __init__(self, homey: Any) -> None:
        self.homey = homey
        self.daily_data: dict[str, dict] = {}
        self.current_season_start = 0
        self._last_insufficient_data: bool | None = None
        self._initialize_current_season()

    def _initialize_current_season(self) -> None:
        now = _date(node_compat.now_ms())
        if _day_of_year(now) >= self.constants["SCOP_SEASON_START_DAY"]:
            self.current_season_start = now.year
        else:
            self.current_season_start = now.year - 1

    def add_cop_measurement(self, measurement: dict) -> bool:
        """Eén meting per UTC-uur telt; geeft True als de meting is opgenomen.

        Dat is de eerste van het uur, vaak vlak na een start: `apply_hourly_cop` vervangt haar COP door het gemiddelde
        over dat uur. Met `runtimeHours` 0 telt een meting pas mee als dat gemiddelde er is.
        """
        if not self._is_in_heating_season(measurement["timestamp"]):
            return False
        date = _date_string(measurement["timestamp"])
        daily = self.daily_data.get(date)
        if daily is None:
            daily = self._create_empty_daily_summary(date, measurement["timestamp"])
            self.daily_data[date] = daily
        hour_key = _hour_key(measurement["timestamp"])
        if any(_hour_key(m["timestamp"]) == hour_key for m in daily["measurements"]):
            return False
        daily["measurements"].append(measurement)
        self._update_daily_summary(daily)
        self._cleanup_old_seasonal_data()
        return True

    def apply_hourly_cop(self, averages: dict[int, dict]) -> None:
        """Geef de opgeslagen uren de gemiddelde COP over dat uur (hoofdrepo 3.19.2).

        `averages` komt uit `RollingCOPCalculator.get_hourly_cop`: per uur sinds 1970.
        """
        for daily in self.daily_data.values():
            changed = False
            for m in daily["measurements"]:
                average = averages.get(int(m["timestamp"] // MS_PER_HOUR))
                if average and (m["cop"], m.get("runtimeHours")) != (average["averageCOP"], average["runtimeHours"]):
                    m["cop"] = average["averageCOP"]
                    m["runtimeHours"] = average["runtimeHours"]
                    changed = True
            if changed:
                self._update_daily_summary(daily)

    def calculate_scop(self) -> dict | None:
        seasonal = self._current_season_data()
        if not seasonal:
            return None
        total_hours = sum(day["totalHours"] for day in seasonal)
        min_hours = self.constants["SCOP_QUALITY_REQUIREMENTS"]["HIGH_QUALITY_HOURS_MIN"]
        insufficient = total_hours < min_hours
        if insufficient != self._last_insufficient_data:
            self._last_insufficient_data = insufficient
            if insufficient:
                self.homey.log(f"⚠️ SCOP: Insufficient data ({total_hours} hours with measurements < "
                               f"{min_hours} required)")
            else:
                self.homey.log(f"SCOP: Enough data ({total_hours} hours with measurements)")
        bins = self._map_to_temperature_bins(seasonal)
        quality = self._quality_metrics(seasonal)
        return {
            "scop": self._weighted_scop(bins),
            "confidence": self._determine_confidence(quality, total_hours),
            "dataQuality": self._data_quality_description(quality, total_hours),
            "seasonalCoverage": self._seasonal_coverage(seasonal),
            "totalHours": total_hours,
            "methodContribution": self._method_contribution(seasonal),
            "temperatureBins": bins,
            "qualityMetrics": quality,
        }

    @staticmethod
    def _create_empty_daily_summary(date: str, timestamp: float) -> dict:
        return {"date": date, "dayOfYear": _day_of_year(_date(timestamp)), "weightedCOP": 0, "totalHours": 0,
                "methodBreakdown": {}, "qualityScore": 0, "ambientTempAverage": 0, "measurements": []}

    @classmethod
    def _update_daily_summary(cls, daily: dict) -> None:
        measurements = [m for m in daily["measurements"] if m.get("runtimeHours") != 0]
        daily["totalHours"] = len(measurements)  # één meting per UTC-uur
        daily["methodBreakdown"] = {}
        for m in measurements:
            daily["methodBreakdown"][m["method"]] = js_or(daily["methodBreakdown"].get(m["method"]), 0) + 1
        if not measurements:
            daily["weightedCOP"] = 0
            daily["qualityScore"] = 0
            return
        # Naar kwaliteit en draaitijd, want een uur kan ook alleen het eind van een run bevatten
        total_weighted = total_weight = 0.0
        for m in measurements:
            runtime = m.get("runtimeHours")  # ontbreekt in gegevens van vóór 0.4.0
            weight = js_or(cls.constants["SCOP_METHOD_WEIGHTS"].get(m["method"]), 0.1)
            weight *= 1 if runtime is None else runtime
            total_weighted += m["cop"] * weight
            total_weight += weight
        daily["weightedCOP"] = total_weighted / total_weight if total_weight > 0 else 0
        high = len([m for m in measurements if m["method"] in cls.high_quality_methods])
        daily["qualityScore"] = high / daily["totalHours"]
        daily["ambientTempAverage"] = sum(m["ambientTemperature"] for m in measurements) / len(measurements)

    def _map_to_temperature_bins(self, seasonal: list[dict]) -> list[dict]:
        bins = [{**b, "hours": 0, "weightedCOP": 0.0, "totalWeight": 0.0} for b in self.constants["SCOP_TEMPERATURE_BINS"]]
        for daily in seasonal:
            b = bins[self._closest_temperature_bin(daily["ambientTempAverage"])]
            b["hours"] += daily["totalHours"]
            b["weightedCOP"] += daily["weightedCOP"] * daily["totalHours"] * daily["qualityScore"]
            b["totalWeight"] += daily["totalHours"] * daily["qualityScore"]
        for b in bins:
            if b["totalWeight"] > 0:
                b["weightedCOP"] /= b["totalWeight"]
            else:
                b["weightedCOP"] = self._estimate_cop_for_temperature(b["temp"])
        return [{"temp": b["temp"], "hours": b["hours"], "weightedCOP": b["weightedCOP"], "binName": b["bin_name"]}
                for b in bins]

    @classmethod
    def _weighted_scop(cls, bins: list[dict]) -> float:
        total_efficiency = total_hours = 0.0
        for b in bins:
            standard = next((s for s in cls.constants["SCOP_TEMPERATURE_BINS"] if s["temp"] == b["temp"]), None)
            load_ratio = js_or(standard and standard.get("load_ratio"), 0.5)
            total_efficiency += b["weightedCOP"] * b["hours"] * load_ratio
            total_hours += b["hours"] * load_ratio
        return total_efficiency / total_hours if total_hours > 0 else 0

    @staticmethod
    def _quality_metrics(seasonal: list[dict]) -> dict:
        total_hours = sum(day["totalHours"] for day in seasonal)
        high = method3 = total_quality = 0.0
        for daily in seasonal:
            high += daily["totalHours"] * daily["qualityScore"]
            method3 += js_or(daily["methodBreakdown"].get("temperature_difference"), 0)
            total_quality += daily["qualityScore"] * daily["totalHours"]
        return {
            "highQualityHours": high,
            "method3Contribution": method3 / total_hours if total_hours > 0 else 0,
            "overallQualityScore": total_quality / total_hours if total_hours > 0 else 0,
        }

    @classmethod
    def _determine_confidence(cls, quality: dict, total_hours: float) -> str:
        req = cls.constants["SCOP_QUALITY_REQUIREMENTS"]
        if total_hours < req["HIGH_QUALITY_HOURS_MIN"]:
            return "low"
        if quality["method3Contribution"] > req["METHOD3_MAX_CONTRIBUTION"]:
            return "low"
        if quality["overallQualityScore"] >= req["HIGH_CONFIDENCE_THRESHOLD"]:
            return "high"
        if quality["overallQualityScore"] >= req["MEDIUM_CONFIDENCE_THRESHOLD"]:
            return "medium"
        return "low"

    @staticmethod
    def _method_contribution(seasonal: list[dict]) -> dict[str, float]:
        total_hours = sum(day["totalHours"] for day in seasonal)
        totals: dict[str, float] = {}
        for daily in seasonal:
            for method, hours in daily["methodBreakdown"].items():
                totals[method] = js_or(totals.get(method), 0) + hours
        return {m: (h / total_hours) * 100 if total_hours > 0 else 0 for m, h in totals.items()}

    @classmethod
    def _is_in_heating_season(cls, timestamp: float) -> bool:
        day = _day_of_year(_date(timestamp))
        return day >= cls.constants["SCOP_SEASON_START_DAY"] or day <= cls.constants["SCOP_SEASON_END_DAY"]

    def _current_season_data(self) -> list[dict]:
        start = self.current_season_start
        return [d for date, d in self.daily_data.items()
                if d["totalHours"] != 0 and _year_of_date_string(date) in (start, start + 1)]

    @classmethod
    def _closest_temperature_bin(cls, temperature: float) -> int:
        bins = cls.constants["SCOP_TEMPERATURE_BINS"]
        closest, min_diff = 0, abs(bins[0]["temp"] - temperature)
        for i in range(1, len(bins)):
            diff = abs(bins[i]["temp"] - temperature)
            if diff < min_diff:
                min_diff, closest = diff, i
        return closest

    @staticmethod
    def _estimate_cop_for_temperature(ambient: float) -> float:
        if ambient >= 10:
            return 4.0
        if ambient >= 0:
            return 3.0 + (ambient / 10)
        if ambient >= -10:
            return 2.5 + ((ambient + 10) / 10) * 0.5
        return 2.0

    @staticmethod
    def _seasonal_coverage(seasonal: list[dict]) -> float:
        if not seasonal:
            return 0
        return min(len(seasonal) / 165, 1.0)

    @classmethod
    def _data_quality_description(cls, quality: dict, total_hours: float) -> str:
        score, method3 = quality["overallQualityScore"], quality["method3Contribution"]
        min_hours = cls.constants["SCOP_QUALITY_REQUIREMENTS"]["HIGH_QUALITY_HOURS_MIN"]
        if total_hours < min_hours:
            return f"Insufficient data - {total_hours} of {min_hours} hours with measurements"
        if method3 > 0.5:
            return f"Low quality - {js_round(method3 * 100)}% from inaccurate temperature method"
        if score >= 0.8:
            return f"High quality - {js_round(score * 100)}% reliable methods"
        if score >= 0.5:
            return f"Medium quality - {js_round(score * 100)}% reliable methods"
        return f"Low quality - {js_round(score * 100)}% reliable methods"

    def _cleanup_old_seasonal_data(self) -> None:
        now = _date(node_compat.now_ms())
        years = self.constants["SCOP_DATA_LIMITS"]["MAX_SEASONAL_HISTORY"]
        try:
            cutoff = now.replace(year=now.year - years)
        except ValueError:  # 29 februari: setFullYear schuift door naar 1 maart
            cutoff = now.replace(year=now.year - years, month=3, day=1)
        for date in list(self.daily_data):
            try:
                day = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=UTC)
            except ValueError:
                continue  # Invalid Date: een vergelijking is altijd onwaar
            if day < cutoff:
                del self.daily_data[date]

    def get_seasonal_summary(self) -> dict:
        current = self._current_season_data()
        total_hours = sum(day["totalHours"] for day in current)
        avg_quality = sum(day["qualityScore"] for day in current) / len(current) if current else 0
        return {"seasonStart": self.current_season_start, "daysWithData": len(current), "totalHours": total_hours,
                "avgQualityScore": js_or(avg_quality, 0), "currentSCOP": self.calculate_scop()}

    def export_data(self) -> dict:
        return {"dailyData": [[date, daily] for date, daily in self.daily_data.items()],
                "currentSeasonStart": self.current_season_start}

    def import_data(self, data: dict) -> None:
        daily_data = data.get("dailyData")
        if isinstance(daily_data, list):
            self.daily_data = {entry[0]: entry[1] for entry in daily_data}
            self.homey.log(f"SCOPCalculator: Imported {len(self.daily_data)} daily summaries from storage")
            self._regroup_to_hourly_measurements()
        season = data.get("currentSeasonStart")
        if isinstance(season, (int, float)) and not isinstance(season, bool):
            self.current_season_start = season
            self.homey.log(f"SCOPCalculator: Restored season start year: {self.current_season_start}")

    def _regroup_to_hourly_measurements(self) -> None:
        before = after = 0
        for daily in self.daily_data.values():
            if not isinstance(daily.get("measurements"), list):
                continue
            before += daily["totalHours"]
            by_hour: dict[str, dict] = {}
            for m in sorted(daily["measurements"], key=lambda m: m["timestamp"]):
                by_hour.setdefault(_hour_key(m["timestamp"]), m)
            daily["measurements"] = list(by_hour.values())
            self._update_daily_summary(daily)
            after += daily["totalHours"]
        if before != after:
            self.homey.log(f"SCOPCalculator: Regrouped stored data to one measurement per UTC hour "
                           f"({before} → {after} hours)")

    def destroy(self) -> None:
        size = len(self.daily_data)
        self.homey.log(f"SCOPCalculator: Destroying service - clearing {size} daily summaries "
                       f"(~{js_to_fixed_str((size * 7.5) / 1024, 1)} MB)")
        self.daily_data.clear()
        self.current_season_start = 0
        self.homey.log("SCOPCalculator: Service destroyed - memory released")
