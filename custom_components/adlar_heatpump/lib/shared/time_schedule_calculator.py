"""Port van lib/shared/time-schedule-calculator.ts: een waarde uit regels als ``06:00-09:00: 22, default: 18``."""
from __future__ import annotations

import math
import re
from datetime import datetime

from .js_compat import js_parse_float
from .utils.time_format import get_zoned_minute_of_day

MAX_SCHEDULE_ENTRIES = 30
TIME_RANGE_PATTERN = re.compile(r"^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})\s*:\s*(-?[\d.]+)$", re.ASCII)
DEFAULT_PATTERN = re.compile(r"^(default|\*)\s*:\s*(-?[\d.]+)$", re.ASCII | re.IGNORECASE)


def _format_time(hour: int, minute: int) -> str:
    return f"{hour:02d}:{minute:02d}"


def _validate(value: int, name: str, line_number: int, low: int, high: int) -> None:
    if value < low or value > high:
        raise ValueError(f"Invalid {name} at line {line_number}: {value}\n"
                         f"{name[0].upper() + name[1:]} must be between {low} and {high}")


def parse_schedule(schedule_string: object) -> list[dict]:
    if not schedule_string or not isinstance(schedule_string, str):
        raise ValueError("Schedule definition must be a non-empty string")
    trimmed = schedule_string.strip()
    if trimmed == "":
        raise ValueError("Schedule definition cannot be empty")
    entries: list[dict] = []
    for i, raw in enumerate(re.split(r"[\n,]+", trimmed)):
        line = raw.strip()
        if not line:
            continue
        line_number = i + 1
        default = DEFAULT_PATTERN.match(line)
        if default:
            output = js_parse_float(default.group(2))
            if math.isnan(output):
                raise ValueError(f"Invalid output value at line {line_number}: '{default.group(2)}'\n"
                                 "Output value must be a valid number")
            entries.append({"startHour": 0, "startMinute": 0, "endHour": 23, "endMinute": 59, "outputValue": output,
                            "isOvernight": False, "lineNumber": line_number})
            continue
        match = TIME_RANGE_PATTERN.match(line)
        if not match:
            raise ValueError(f"Invalid schedule syntax at line {line_number}: '{line}'\n"
                             "Expected format: 'HH:MM-HH:MM: value' or 'default: value'\n"
                             "Examples: '06:00-09:00: 22', '23:00-06:00: 18', 'default: 20'")
        start_hour, start_minute, end_hour, end_minute = (int(match.group(k)) for k in (1, 2, 3, 4))
        output = js_parse_float(match.group(5))
        _validate(start_hour, "start hour", line_number, 0, 23)
        _validate(start_minute, "start minute", line_number, 0, 59)
        _validate(end_hour, "end hour", line_number, 0, 23)
        _validate(end_minute, "end minute", line_number, 0, 59)
        if math.isnan(output):
            raise ValueError(f"Invalid output value at line {line_number}: '{match.group(5)}'\n"
                             "Output value must be a valid number")
        if start_hour == end_hour and start_minute == end_minute:
            raise ValueError(f"Invalid time range at line {line_number}: start and end times are identical\n"
                             f"{_format_time(start_hour, start_minute)}-{_format_time(end_hour, end_minute)}\n"
                             "Time ranges must have different start and end times")
        start, end = start_hour * 60 + start_minute, end_hour * 60 + end_minute
        entries.append({"startHour": start_hour, "startMinute": start_minute, "endHour": end_hour,
                        "endMinute": end_minute, "outputValue": output, "isOvernight": end <= start,
                        "lineNumber": line_number})
    if not entries:
        raise ValueError("Schedule definition must contain at least one valid entry")
    if len(entries) > MAX_SCHEDULE_ENTRIES:
        raise ValueError(f"Schedule definition exceeds maximum allowed entries ({MAX_SCHEDULE_ENTRIES}).\n"
                         f"Current: {len(entries)} entries. Please simplify your schedule.")
    return entries


def _in_range(minutes: int, entry: dict) -> bool:
    start = entry["startHour"] * 60 + entry["startMinute"]
    end = entry["endHour"] * 60 + entry["endMinute"]
    if entry["isOvernight"]:
        return minutes >= start or minutes <= end
    return start <= minutes <= end


def evaluate(schedule_string: object, now: datetime, time_zone: str) -> float:
    entries = parse_schedule(schedule_string)
    minutes = get_zoned_minute_of_day(now, time_zone)
    for entry in entries:
        if _in_range(minutes, entry):
            return entry["outputValue"]
    raise ValueError(f"No matching time range found for current time: {_format_time(minutes // 60, minutes % 60)}\n"
                     "Suggestion: Add 'default: <value>' as last line to provide a fallback")
