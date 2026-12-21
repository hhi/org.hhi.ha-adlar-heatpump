"""Port van lib/shared/seasonal-mode-calculator.ts: verwarmingsseizoen 1 oktober t/m 15 mei.

De datum is die in de tijdzone van Home Assistant, zoals de hoofdrepo sinds 3.16.2 de tijdzone van Homey gebruikt
(daarvoor UTC).
"""
from __future__ import annotations

import math
from datetime import datetime

from .utils.time_format import zoned_time_to_utc

HEATING_SEASON_START_MONTH = 10
HEATING_SEASON_START_DAY = 1
HEATING_SEASON_END_MONTH = 5
HEATING_SEASON_END_DAY = 15


def is_heating_season(local: datetime) -> bool:
    if local.month >= HEATING_SEASON_START_MONTH or local.month < HEATING_SEASON_END_MONTH:
        return True
    if local.month == HEATING_SEASON_END_MONTH:
        return local.day <= HEATING_SEASON_END_DAY
    return False


def get_days_until_season_change(local: datetime, time_zone: str) -> int:
    """Dagen tot de volgende seizoenswissel (16 mei of 1 oktober, middernacht lokale tijd), naar boven afgerond."""
    if is_heating_season(local):
        year = local.year if local.month <= HEATING_SEASON_END_MONTH else local.year + 1
        change = zoned_time_to_utc(year, HEATING_SEASON_END_MONTH, HEATING_SEASON_END_DAY + 1, 0, 0, time_zone)
    else:
        change = zoned_time_to_utc(local.year, HEATING_SEASON_START_MONTH, HEATING_SEASON_START_DAY, 0, 0,
                                   time_zone)
    return math.ceil((change.timestamp() - local.timestamp()) / 86400)


def get_current_season(now: datetime, time_zone: str) -> dict:
    """``getCurrentSeason``; ``now`` is een tijdstip met tijdzone."""
    from zoneinfo import ZoneInfo

    local = now.astimezone(ZoneInfo(time_zone))
    heating = is_heating_season(local)
    return {"mode": "heating" if heating else "cooling", "isHeatingSeason": heating, "isCoolingSeason": not heating,
            "month": local.month, "day": local.day,
            "daysUntilSeasonChange": get_days_until_season_change(local, time_zone)}
