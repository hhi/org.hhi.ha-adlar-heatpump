"""Gedrag van JavaScript dat Python anders doet, zodat ports dezelfde uitkomst geven als de hoofdrepo."""
from __future__ import annotations

import math


def js_round(value: float) -> int:
    """``Math.round``: .5 naar boven (richting +∞), niet naar even zoals Python ``round``.

    Infinity en NaN blijven wat ze zijn, zoals in JavaScript.
    """
    if not math.isfinite(value):
        return value  # type: ignore[return-value]
    return math.floor(value + 0.5)


def js_to_fixed(value: float, digits: int) -> float:
    """``+value.toFixed(digits)``: afronden op de exacte waarde, .5 van nul af (JavaScript), als getal terug."""
    from decimal import ROUND_HALF_UP, Decimal

    if value != value or value in (float("inf"), float("-inf")):
        return value
    return float(Decimal(value).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))


def js_to_fixed_str(value: float, digits: int) -> str:
    """``value.toFixed(digits)`` als tekst."""
    from decimal import ROUND_HALF_UP, Decimal

    if value != value:
        return "NaN"
    if value in (float("inf"), float("-inf")):
        return "Infinity" if value > 0 else "-Infinity"

    return str(Decimal(value).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))


def js_truthy(value: object) -> bool:
    """JavaScript-waarheid: undefined/null, 0, NaN, '' en false zijn onwaar."""
    if value is None or value is False:
        return False
    if isinstance(value, (int, float)):
        return value == value and value != 0
    if isinstance(value, str):
        return value != ""
    return True


def js_or(value, default):
    """`value || default` in JavaScript."""
    return value if js_truthy(value) else default


def js_str(value: object) -> str:
    """Een getal zoals JavaScript het in een template string zet (40.0 → '40', 0.1 → '0.1')."""
    if value is None:
        return "undefined"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value:
            return "NaN"
        if value in (float("inf"), float("-inf")):
            return "Infinity" if value > 0 else "-Infinity"
        if value.is_integer() and abs(value) < 1e21:
            return str(int(value))
        text = repr(value)
        if "e" in text:
            mantissa, exponent = text.split("e")
            exp = int(exponent)
            if -7 < exp < 21:
                from decimal import Decimal
                return format(Decimal(text), "f")
            return f"{mantissa}e{'+' if exp > 0 else '-'}{abs(exp)}"
        return text
    return str(value)


def js_is_number(value: object) -> bool:
    """typeof value === 'number' (bool is in JavaScript geen getal)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def js_is_finite_number(value: object) -> bool:
    """typeof value === 'number' && Number.isFinite(value)."""
    return js_is_number(value) and math.isfinite(value)  # type: ignore[arg-type]


def js_number(value: object) -> float:
    """``Number(value)``: None (null) en '' worden 0, true 1, een tekst het getal of NaN."""
    if value is None or value is False:
        return 0
    if value is True:
        return 1
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text == "":
            return 0
        if text.lstrip("+-") == "Infinity":
            return -math.inf if text.startswith("-") else math.inf
        if "_" in text or text.lower().lstrip("+-").startswith(("inf", "nan")):
            return math.nan
        try:
            return int(text, 0) if text[:2].lower() in ("0x", "0o", "0b") else float(text)
        except ValueError:
            return math.nan
    return math.nan


def js_parse_int(text: object) -> float:
    """``parseInt(text, 10)``: het gehele getal aan het begin (na witruimte), anders NaN."""
    import re

    match = re.match(r"\s*([+-]?\d+)", str(text))
    return int(match.group(1)) if match else math.nan


def js_parse_float(text: object) -> float:
    """``parseFloat(text)``: het getal aan het begin (na witruimte, ook ``Infinity`` en een exponent), anders NaN."""
    import re

    match = re.match(r"\s*([+-]?(?:Infinity|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?))", str(text), re.ASCII)
    if not match:
        return math.nan
    number = match.group(1)
    if number.lstrip("+-") == "Infinity":
        return -math.inf if number.startswith("-") else math.inf
    return float(number)


def js_object_entries(obj: dict) -> list[tuple[str, object]]:
    """``Object.entries(obj)``: eerst de sleutels die een array-index zijn, oplopend; daarna de rest op volgorde."""
    def is_index(key: str) -> bool:
        return key.isdigit() and (key == "0" or not key.startswith("0")) and int(key) < 2**32 - 1

    indexed = sorted((k for k in obj if is_index(str(k))), key=lambda k: int(k))
    return [(str(k), obj[k]) for k in indexed] + [(str(k), v) for k, v in obj.items() if not is_index(str(k))]


def js_json_stringify(value: object, indent: int = 0) -> str:
    """``JSON.stringify(value)``: compact, getallen zoals JavaScript (20.0 → 20), NaN en Infinity als null.

    Sleutels met waarde ``JS_UNDEFINED`` worden weggelaten, zoals JavaScript een eigenschap met ``undefined`` overslaat.
    ``indent`` > 0 geeft ``JSON.stringify(value, null, indent)``: elke waarde op een eigen regel, lege lijsten en
    objecten als ``[]`` en ``{}``.
    """
    import json

    def encode(item: object, level: int) -> str:
        if item is None:
            return "null"
        if isinstance(item, bool):
            return "true" if item else "false"
        if isinstance(item, (int, float)):
            return js_str(item) if math.isfinite(item) else "null"
        if isinstance(item, str):
            return json.dumps(item, ensure_ascii=False)
        if isinstance(item, dict):
            parts = [f"{json.dumps(str(k), ensure_ascii=False)}:{' ' if indent else ''}{encode(v, level + 1)}"
                     for k, v in item.items() if v is not JS_UNDEFINED]
            return wrap("{", parts, "}", level)
        if isinstance(item, (list, tuple)):
            return wrap("[", ["null" if v is JS_UNDEFINED else encode(v, level + 1) for v in item], "]", level)
        raise TypeError(f"Niet naar JSON te zetten: {type(item).__name__}")

    def wrap(open_: str, parts: list[str], close: str, level: int) -> str:
        if not indent or not parts:
            return open_ + ",".join(parts) + close
        inner = "\n" + " " * (indent * (level + 1))
        return open_ + inner + ("," + inner).join(parts) + "\n" + " " * (indent * level) + close

    return encode(value, 0)


class _Undefined:
    def __repr__(self) -> str:
        return "undefined"


JS_UNDEFINED = _Undefined()
"""``undefined`` waar het verschil met ``null`` telt (bijv. een weggelaten eigenschap in JSON)."""
