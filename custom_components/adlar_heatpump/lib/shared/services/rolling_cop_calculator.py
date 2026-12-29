"""Port van lib/shared/services/rolling-cop-calculator.ts: gemiddelde COP over 24 uur, 7 en 30 dagen, en de trend.

Het gemiddelde is de totale warmte gedeeld door de totale stroom, geen gemiddelde van COP-waarden. Elke meting telt
voor de tijd tot de volgende; de totalen staan per uur en blijven 30 dagen bewaard. Alleen de tijd dat de compressor
draait telt: ontdooien wel (dat haalt warmte uit het water), koelen en stilstand niet.

Metingen en uitkomsten zijn dicts met de camelCase-sleutels van de hoofdrepo.
"""
from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .. import node_compat
from ..js_compat import js_is_finite_number, js_or, js_round, js_to_fixed
from .water_heat import may_be_cooling

MS_PER_HOUR = 60 * 60 * 1000
HOURS_PER_DAY = 24
MONTH_HOURS = 30 * HOURS_PER_DAY
DEFAULT_MAX_GAP_MS = 60 * 1000
# Met minder draaitijd van de compressor is er geen gemiddelde
MIN_RUNTIME_SECONDS = 30 * 60
# Zo lang moet er gemeten zijn voordat het week- en maandgemiddelde iets zeggen
MIN_RECORDED_WEEK_MS = 3 * HOURS_PER_DAY * MS_PER_HOUR
MIN_RECORDED_MONTH_MS = 14 * HOURS_PER_DAY * MS_PER_HOUR
# Vanaf dit deel van de draaitijd gelden de gemeten totalen, daaronder de schattingen
MIN_MEASURED_SHARE = 0.5
# Zoveel warmte levert geen enkele ondersteunde warmtepomp: een hogere waarde is een leesfout
MAX_PLAUSIBLE_THERMAL_W = 40000
TREND_SENSITIVITY = 0.15
MIN_TREND_HOURS = 3


@dataclass(slots=True)
class _HourTotals:
    """Totalen van één klokuur; de velden staan in de volgorde van de store."""

    hour: int  # uren sinds 1 januari 1970
    heat_wh: float = 0
    electricity_wh: float = 0
    measured_seconds: float = 0
    estimated_seconds: float = 0
    estimated_cop_seconds: float = 0


def to_cop_sample(result: dict, inputs: dict) -> dict | None:
    """`toCOPSample`: wat een COP-berekening aan het gemiddelde bijdraagt; None als ze niet mag meetellen.

    Een COP onder de ondergrens wordt niet getoond, maar de warmte en stroom zijn echt: bij ontdooien en vlak na een
    start. In een stand die kan koelen geldt zo'n waarde als koelen en telt ze niet mee.
    """
    # Een vaste rekenmethode geeft ook een COP als de compressor uit staat
    if inputs.get("compressorFrequency") == 0:
        return None
    cop, method = result["cop"], result["method"]
    if not math.isfinite(cop) or method in ("idle_mode", "insufficient_data"):
        return None
    if method not in ("direct_thermal", "power_module"):
        return {"estimatedCOP": cop} if cop > 0 and not result["isOutlier"] else None

    details = result.get("calculationDetails") or {}
    thermal = details.get("thermalOutput")
    power = details.get("calculatedPower") if method == "power_module" else inputs.get("electricalPower")
    if thermal is None or power is None or not power > 0 or not abs(thermal) <= MAX_PLAUSIBLE_THERMAL_W:
        return None
    if result["isOutlier"] and cop > 1:
        return None  # boven de bovengrens: onmogelijk, dus een meetfout
    if result["isOutlier"] or cop < 0:  # de controle op uitschieters kan uitstaan
        mode = inputs.get("systemMode")
        if may_be_cooling(mode) and not inputs.get("isDefrosting"):
            return None
    return {"thermalOutput": thermal, "electricalPower": power}


def _average_of(hours: list[_HourTotals], min_runtime_seconds: float) -> dict | None:
    """COP over een aantal uren, of None als de compressor nauwelijks draaide."""
    measured_seconds = sum(h.measured_seconds for h in hours)
    estimated_seconds = sum(h.estimated_seconds for h in hours)
    runtime_seconds = measured_seconds + estimated_seconds
    if runtime_seconds <= 0 or runtime_seconds < min_runtime_seconds:
        return None
    measured = measured_seconds >= runtime_seconds * MIN_MEASURED_SHARE
    if measured:
        total, divisor = sum(h.heat_wh for h in hours), sum(h.electricity_wh for h in hours)
    else:
        total, divisor = sum(h.estimated_cop_seconds for h in hours), estimated_seconds
    if not divisor or not math.isfinite(total / divisor) or total / divisor <= 0:
        return None
    return {"averageCOP": js_to_fixed(total / divisor, 2), "runtimeHours": runtime_seconds / 3600,
            "measured": measured}


class RollingCOPCalculator:
    def __init__(self, config: dict | None = None) -> None:
        config = config or {}
        self._logger: Callable[..., None] = config.get("logger") or (lambda *args: None)
        self._device = config.get("device")
        self._hours: list[_HourTotals] = []  # oudste uur eerst, hooguit 30 dagen
        self._recording_since: int | None = None
        self._changed = False
        self._previous: tuple[int, dict] | None = None
        self._last_trend: str | None = None
        self._last_daily_cop: float = 0
        self._last_monthly_cop: float = 0

    def add_sample(self, sample: dict | None, max_gap_ms: float = DEFAULT_MAX_GAP_MS) -> None:
        """Voeg de huidige meting toe.

        De vorige telt voor de tijd sindsdien, hooguit `max_gap_ms`: een verbroken verbinding wordt niet opgevuld.
        Geef None als er vanaf nu niets mag tellen (compressor uit, koelen, geen verbinding).
        """
        now = node_compat.now_ms()
        previous = self._previous
        self._previous = (now, sample) if sample else None
        if sample and self._recording_since is None:
            self._recording_since = now
        if previous is None:
            return
        timestamp, values = previous
        seconds = min(now - timestamp, max_gap_ms) / 1000
        if not seconds > 0:
            return
        self._changed = True
        totals = self._totals_for(timestamp)
        if "estimatedCOP" in values:
            totals.estimated_seconds += seconds
            totals.estimated_cop_seconds += values["estimatedCOP"] * seconds
        else:
            totals.measured_seconds += seconds
            totals.heat_wh += (values["thermalOutput"] * seconds) / 3600
            totals.electricity_wh += (values["electricalPower"] * seconds) / 3600

    def get_daily_cop(self) -> dict | None:
        """COP over de laatste 24 uur, of None als de compressor nauwelijks draaide."""
        return self._average_over(HOURS_PER_DAY)

    def get_weekly_cop(self) -> dict | None:
        """COP over de laatste 7 dagen, of None in de eerste 3 dagen."""
        if self._recorded_ms() < MIN_RECORDED_WEEK_MS:
            return None
        return self._average_over(7 * HOURS_PER_DAY)

    def get_monthly_cop(self) -> dict | None:
        """COP over de laatste 30 dagen, of None in de eerste 14 dagen."""
        if self._recorded_ms() < MIN_RECORDED_MONTH_MS:
            return None
        return self._average_over(MONTH_HOURS)

    def get_hourly_cop(self) -> dict[int, dict]:
        """Gemiddelde COP per uur sinds 1970, hoe kort de compressor ook draaide; voor SCOP (hoofdrepo 3.19.2)."""
        averages = {totals.hour: _average_of([totals], 0) for totals in self._hours}
        return {hour: average for hour, average in averages.items() if average}

    def get_trend_analysis(self, hours: float = HOURS_PER_DAY) -> dict | None:
        """Vergelijk het eerste en laatste derde deel van de uren met draaitijd.

        De totalen staan per uur, dus een periode onder de 3 uur wordt gelezen als 3 uur.
        """
        window = max(MIN_TREND_HOURS, hours)
        running = [h for h in self._hours_in_window(window) if h.measured_seconds + h.estimated_seconds > 0]
        # Vanaf een halve dag zijn zes uren nodig: één of twee keer draaien zegt weinig over een trend
        if len(running) < (MIN_TREND_HOURS if window < 12 else 6):
            return None
        third = len(running) // 3
        first = _average_of(running[:third], 0)
        last = _average_of(running[-third:], 0)
        if not first or not last or not first["averageCOP"]:
            return None
        change = (last["averageCOP"] - first["averageCOP"]) / first["averageCOP"]
        strength = js_to_fixed(abs(change), 3)
        if change > TREND_SENSITIVITY:
            return {"trend": "improving", "strength": strength,
                    "trendKey": "strong_improvement" if strength > 0.3 else "moderate_improvement"}
        if change < -TREND_SENSITIVITY:
            return {"trend": "degrading", "strength": strength,
                    "trendKey": "significant_decline" if strength > 0.3 else "moderate_decline"}
        return {"trend": "stable", "strength": strength, "trendKey": "stable"}

    def has_unsaved_data(self) -> bool:
        """Of er sinds de laatste export iets bijkwam; stilstand vraagt geen nieuwe schrijfactie."""
        return self._changed

    def export_data(self) -> dict:
        """Voor de store: ongeveer 20 kB bij 30 volle dagen."""
        self._changed = False
        return {
            "version": 2,
            "recordingSince": self._recording_since,
            "hours": [[h.hour, js_to_fixed(h.heat_wh, 1), js_to_fixed(h.electricity_wh, 1),
                       js_round(h.measured_seconds), js_round(h.estimated_seconds),
                       js_to_fixed(h.estimated_cop_seconds, 1)] for h in self._hours],
        }

    def import_data(self, data: Any) -> None:
        """Zet opgeslagen totalen terug. De losse COP-waarden van oudere versies bevatten geen bruikbare totalen."""
        hours = data.get("hours") if isinstance(data, Mapping) and data.get("version") == 2 else None
        if not isinstance(hours, (list, tuple)):
            return
        self._hours = sorted(
            (_HourTotals(*entry) for entry in hours
             if isinstance(entry, (list, tuple)) and len(entry) == 6 and all(js_is_finite_number(v) for v in entry)),
            key=lambda h: h.hour)
        since = data.get("recordingSince")
        self._recording_since = since if js_is_finite_number(since) and since <= node_compat.now_ms() else None
        self._previous = None
        self._remove_old_hours()

    def check_and_trigger_trend_change(self, analysis: dict | None) -> None:
        """Laat de trendkaart afgaan als de trend over 24 uur van richting verandert."""
        if not analysis:
            return
        trend, strength = analysis["trend"], analysis["strength"]
        changed = self._last_trend is not None and trend != self._last_trend
        self._last_trend = trend
        if not changed or not self._device:
            return
        description = "Efficiency stable"
        if trend == "improving":
            description = f"{'Strong' if strength > 0.3 else 'Moderate'} improvement in efficiency"
        elif trend == "degrading":
            description = f"{'Significant' if strength > 0.3 else 'Moderate'} decline in efficiency"
        daily = js_or(self._device.get_capability_value("adlar_cop_daily"), 0)
        self._trigger("cop_trend_detected", {
            "trend_direction": trend,
            "trend_strength": js_round(strength * 100) / 100,
            "trend_description": description,
            "current_daily_cop": js_round(daily * 100) / 100,
        }, {"trend": trend})

    def check_and_trigger_cop_changes(self, daily_cop: float | None = None,
                                      monthly_cop: float | None = None) -> None:
        """Laat de dag- en maandkaart afgaan als het gemiddelde 0,2 of meer veranderde sinds de vorige keer."""
        if daily_cop is not None and daily_cop > 0:
            self._last_daily_cop = self._trigger_cop_change("daily", self._last_daily_cop, daily_cop)
        if monthly_cop is not None and monthly_cop > 0:
            self._last_monthly_cop = self._trigger_cop_change("monthly", self._last_monthly_cop, monthly_cop)

    def destroy(self) -> None:
        self._hours = []
        self._previous = None

    def _trigger_cop_change(self, period: str, previous: float, current: float) -> float:
        """Geeft het gemiddelde terug om het volgende mee te vergelijken: dat van de vorige keer dat de kaart afging.

        Zo telt een langzame verandering op.
        """
        # De COP heeft twee decimalen: op die precisie vergelijken, dus ook bij precies 0,20
        change = js_round((current - previous) * 100) / 100
        if previous <= 0:
            return current
        if abs(change) < 0.2:
            return previous
        self._trigger(f"{period}_cop_efficiency_changed", {
            f"current_{period}_cop": current,
            f"previous_{period}_cop": previous,
            "change": change,
        }, {"condition": "above" if change > 0 else "below", "cop_value": current})
        return current

    def _trigger(self, card_id: str, tokens: dict, state: dict) -> None:
        """triggerFlowCard(...).catch(...): op de achtergrond, een fout wordt gelogd."""
        if not self._device:
            return

        async def run() -> None:
            await self._device.trigger_flow_card(card_id, tokens, state)

        # Zoals in JavaScript loopt de aanroep meteen tot de eerste wachtstap.
        node_compat.spawn(run(), lambda err: self._logger(f"Failed to trigger {card_id}:", err), eager=True)

    def _totals_for(self, timestamp: int) -> _HourTotals:
        hour = timestamp // MS_PER_HOUR
        existing = next((h for h in reversed(self._hours) if h.hour == hour), None)
        if existing:
            return existing
        totals = _HourTotals(hour)
        self._hours.append(totals)
        self._hours.sort(key=lambda h: h.hour)  # maakt alleen verschil als de klok terugging
        self._remove_old_hours()
        return totals

    def _average_over(self, window: int) -> dict | None:
        """Het gemiddelde over een periode die nu eindigt.

        De periode begint midden in een klokuur: dat uur telt voor het deel dat er nog in valt. Voor de minimale
        draaitijd telt het heel mee, zodat een keer draaien niet te vroeg verdwijnt.
        """
        now = node_compat.now_ms()
        recent = self._hours_in_window(window)
        first_hour = now // MS_PER_HOUR - window
        oldest = next((h for h in self._hours if h.hour == first_hour), None)
        if oldest is None:
            return _average_of(recent, MIN_RUNTIME_SECONDS)
        if not _average_of([oldest, *recent], MIN_RUNTIME_SECONDS):
            return None
        share = 1 - (now % MS_PER_HOUR) / MS_PER_HOUR
        partial = _HourTotals(oldest.hour, oldest.heat_wh * share, oldest.electricity_wh * share,
                              oldest.measured_seconds * share, oldest.estimated_seconds * share,
                              oldest.estimated_cop_seconds * share)
        return _average_of([partial, *recent], 0)

    def _hours_in_window(self, window: float) -> list[_HourTotals]:
        """Het huidige klokuur en de uren ervoor."""
        current = node_compat.now_ms() // MS_PER_HOUR
        return [h for h in self._hours if current - window < h.hour <= current]

    def _remove_old_hours(self) -> None:
        oldest = node_compat.now_ms() // MS_PER_HOUR - MONTH_HOURS
        self._hours = [h for h in self._hours if h.hour >= oldest]

    def _recorded_ms(self) -> int:
        return 0 if self._recording_since is None else node_compat.now_ms() - self._recording_since
