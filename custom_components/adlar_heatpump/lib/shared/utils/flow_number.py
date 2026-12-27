"""Een getal uit een tekstveld van een actie. Port van lib/shared/utils/flow-number.ts (3.18.0).

Een sjabloon levert een getal of een tekst met een punt. Wie zelf typt, kan een komma gebruiken ("21,5"); ``parseFloat``
zou dat afkappen tot 21.
"""
from __future__ import annotations

from ..js_compat import js_parse_float


def parse_flow_number(value: float | str) -> float:
    return js_parse_float(value.replace(",", ".", 1)) if isinstance(value, str) else float(value)
