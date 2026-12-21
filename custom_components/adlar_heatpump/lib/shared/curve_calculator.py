"""Port van lib/shared/curve-calculator.ts: een waarde uit regels als ``< 0 : 45, < 10 : 40, default : 35``."""
from __future__ import annotations

import math
import re

from .js_compat import js_parse_float, js_str

MAX_CURVE_ENTRIES = 50
SUPPORTED_OPERATORS = (">", ">=", "<", "<=", "==", "!=")
ENTRY_PATTERN = re.compile(r"^([><=!]+)?\s*(-?[\d.]+)$", re.ASCII)


def parse_curve(curve_string: object) -> list[dict]:
    if not curve_string or not isinstance(curve_string, str):
        raise ValueError("Curve definition must be a non-empty string")
    trimmed = curve_string.strip()
    if trimmed == "":
        raise ValueError("Curve definition cannot be empty")
    entries: list[dict] = []
    for i, raw in enumerate(re.split(r"[\n,]+", trimmed)):
        line = raw.strip()
        if not line:
            continue
        line_number = i + 1
        parts = line.split(":")
        if len(parts) != 2:
            raise ValueError(f"Invalid curve syntax at line {line_number}: '{line}'\n"
                             "Expected format: '[operator] threshold : value' or 'default : value'")
        condition, value_part = parts[0].strip(), parts[1].strip()
        output = js_parse_float(value_part)
        if math.isnan(output):
            raise ValueError(f"Invalid output value at line {line_number}: '{value_part}'\n"
                             "Output value must be a valid number")
        if condition.lower() == "default" or condition == "*":
            entries.append({"operator": "default", "outputValue": output, "lineNumber": line_number})
            continue
        match = ENTRY_PATTERN.match(condition)
        if not match:
            raise ValueError(f"Invalid condition syntax at line {line_number}: '{condition}'\n"
                             "Expected format: '[operator] number' (e.g., '> 10', '<= 5', '15')")
        operator = match.group(1) or ">="
        threshold = js_parse_float(match.group(2))
        if math.isnan(threshold):
            raise ValueError(f"Invalid threshold value at line {line_number}: '{match.group(2)}'")
        if operator != ">=" and operator not in SUPPORTED_OPERATORS:
            raise ValueError(f"Unsupported operator at line {line_number}: '{operator}'\n"
                             f"Supported operators: {', '.join(SUPPORTED_OPERATORS)}")
        entries.append({"operator": operator, "threshold": threshold, "outputValue": output,
                        "lineNumber": line_number})
    if not entries:
        raise ValueError("Curve definition must contain at least one valid entry")
    if len(entries) > MAX_CURVE_ENTRIES:
        raise ValueError(f"Curve definition exceeds maximum allowed entries ({MAX_CURVE_ENTRIES}).\n"
                         f"Current: {len(entries)} entries. Please simplify your curve.")
    return entries


def evaluate(input_value: object, curve_string: object) -> float:
    if not isinstance(input_value, (int, float)) or isinstance(input_value, bool) or input_value != input_value:
        raise ValueError("Input value must be a valid number")
    for entry in parse_curve(curve_string):
        operator = entry["operator"]
        if operator == "default":
            return entry["outputValue"]
        threshold = entry["threshold"]
        matches = {
            ">": input_value > threshold, ">=": input_value >= threshold, "<": input_value < threshold,
            "<=": input_value <= threshold, "==": input_value == threshold, "!=": input_value != threshold,
        }[operator]
        if matches:
            return entry["outputValue"]
    raise ValueError(f"No matching curve condition found for input value: {js_str(input_value)}\n"
                     "Suggestion: Add 'default : <value>' as last line to provide a fallback")
