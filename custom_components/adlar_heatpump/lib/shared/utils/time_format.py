"""Port van lib/shared/utils/time-format.ts.

Tijden voor de gebruiker staan in de tijdzone van Home Assistant (in Homey: die van de Homey).
"""
from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def format_hour_minute(date: datetime, time_zone: str) -> str:
    """"HH:MM" (24 uur) in de gegeven tijdzone."""
    return date.astimezone(ZoneInfo(time_zone)).strftime("%H:%M")


def format_day_month_time(date: datetime, time_zone: str) -> str:
    """"D-Mon HH:MM" in de gegeven tijdzone, voor de verbindingsstatus (bijv. "1-Nov 00:30")."""
    local = date.astimezone(ZoneInfo(time_zone))
    return f"{local.day}-{_MONTHS[local.month - 1]} {local.strftime('%H:%M')}"


def _zoned(date: datetime, time_zone: str) -> datetime:
    """getZonedParts: kloktijd in de tijdzone, tot op de seconde."""
    return date.astimezone(ZoneInfo(time_zone)).replace(microsecond=0)


def format_date_time_minutes(date: datetime, time_zone: str) -> str:
    """"YYYY-MM-DD HH:MM" in de gegeven tijdzone, voor de diagnose "laatst ontvangen"."""
    return _zoned(date, time_zone).strftime("%Y-%m-%d %H:%M")


def get_zoned_minute_of_day(date: datetime, time_zone: str) -> int:
    """Minuten sinds middernacht (0–1439) in de gegeven tijdzone."""
    p = _zoned(date, time_zone)
    return p.hour * 60 + p.minute


def get_zoned_date(date: datetime, time_zone: str) -> dict[str, int]:
    """Kalenderdatum in de gegeven tijdzone (maand 1–12)."""
    p = _zoned(date, time_zone)
    return {"year": p.year, "month": p.month, "day": p.day}


def zoned_time_to_utc(year: int, month: int, day: int, hour: int, minute: int, time_zone: str) -> datetime:
    """Kloktijd in de tijdzone naar een tijdstip. Dag-overloop wordt genormaliseerd; een tijd in het
    zomertijdgat valt na het gat, een dubbele tijd (wintertijd) op het tweede voorkomen (zoals de hoofdrepo)."""
    zone = ZoneInfo(time_zone)
    base = datetime(year, month, 1, tzinfo=UTC) + timedelta(days=day - 1)
    naive = datetime(base.year, base.month, base.day, hour, minute)
    second = naive.replace(tzinfo=zone, fold=1)
    if second.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != naive:
        # Tijd bestaat niet (zomertijdgat): fold=0 rekent met de offset van vóór het gat en valt erna.
        return naive.replace(tzinfo=zone, fold=0).astimezone(UTC)
    return second.astimezone(UTC)


def start_of_local_day(date: datetime, time_zone: str) -> datetime:
    """Begin (00:00) van de lokale dag waarin het tijdstip valt."""
    p = _zoned(date, time_zone)
    return zoned_time_to_utc(p.year, p.month, p.day, 0, 0, time_zone)


def next_local_midnight(date: datetime, time_zone: str) -> datetime:
    """Eerste lokale middernacht strikt na het gegeven tijdstip."""
    local = date.astimezone(ZoneInfo(time_zone))
    return zoned_time_to_utc(local.year, local.month, local.day + 1, 0, 0, time_zone)


def next_local_time(hour: int, minute: int, time_zone: str, now: datetime | None = None) -> datetime:
    """Eerstvolgende lokale kloktijd HH:MM strikt na het tijdstip."""
    now = now or datetime.now(UTC)
    p = _zoned(now, time_zone)
    today = zoned_time_to_utc(p.year, p.month, p.day, hour, minute, time_zone)
    if today > now:
        return today
    return zoned_time_to_utc(p.year, p.month, p.day + 1, hour, minute, time_zone)


def get_zoned_hour(date: datetime, time_zone: str) -> float:
    """Uur in de gegeven tijdzone als breuk (14,5 = 14:30)."""
    p = _zoned(date, time_zone)
    return p.hour + p.minute / 60


def get_solar_hour(date: datetime, longitude: float) -> float:
    """Gemiddelde zonnetijd in uren op een lengtegraad (zonnemiddag ≈ 12,0), zonder tijdsvereffening."""
    utc = date.astimezone(UTC)
    value = utc.hour + utc.minute / 60 + longitude / 15
    return math.fmod(math.fmod(value, 24) + 24, 24)


def resolve_homey_timezone(homey: object) -> str:
    """resolveHomeyTimezone: de tijdzone van de Homey (hier: van Home Assistant), anders UTC."""
    clock = getattr(homey, "clock", None)
    zone = clock.get_timezone() if clock is not None else None
    return zone or "UTC"


def local_date_string(timestamp_ms: float, time_zone: str) -> str:
    """`new Date(ts).toLocaleDateString('en-CA', { timeZone })`: JJJJ-MM-DD in de gegeven tijdzone."""
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=UTC).astimezone(ZoneInfo(time_zone)).strftime("%Y-%m-%d")
