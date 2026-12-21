"""Gesimuleerde huizen van de hoofdrepo-tests (zelfde toevalsgenerator, dus dezelfde reeksen als in JavaScript)."""
from __future__ import annotations

import math

from custom_components.adlar_heatpump.lib.shared.js_compat import js_round


def _imul(a: int, b: int) -> int:
    """``Math.imul``: 32-bits vermenigvuldiging met teken."""
    result = (a * b) & 0xFFFFFFFF
    return result - 0x100000000 if result & 0x80000000 else result


def mulberry32(seed: int):
    state = [seed & 0xFFFFFFFF]

    def rnd() -> float:
        state[0] = (state[0] + 0x6D2B79F5) & 0xFFFFFFFF
        t = state[0]
        t = _imul(t ^ (t >> 15), t | 1) & 0xFFFFFFFF
        t ^= (t + _imul(t ^ (t >> 7), t | 61)) & 0xFFFFFFFF
        t &= 0xFFFFFFFF
        return ((t ^ (t >> 14)) & 0xFFFFFFFF) / 4294967296

    return rnd


def emitter_house(t0: int, days: float, lag_min: float, seed: int = 7) -> list[dict]:
    """1R1C-huis (C 20, UA 0,14) met een modulerende warmtepomp en een eerste-orde afgiftesysteem
    (emitter-delay.test.js)."""
    rnd = mulberry32(seed)
    samples = []
    t_in, integ, emitter, drift, cloud = 21.6, 0.8, 0.8, 0.0, 0.5
    for m in range(int(days * 1440) + 1):
        h = (m / 60) % 24
        if m % 60 == 0:
            drift = 0.97 * drift + (rnd() - 0.5) * 0.5
        if m % 1440 == 0:
            cloud = 0.1 + 0.9 * rnd()
        t_out = 10 + drift * 2 + 3 * math.sin((2 * math.pi * (h - 9)) / 24)
        solar = 450 * cloud * math.sin((math.pi * (h - 8)) / 9) if 8 < h < 17 else 0
        err = 21.6 - t_in
        integ = max(0, min(6, integ + (err * 1.5) / 120))
        p = max(0, min(6, 3 * err + integ))
        emitter += (p - emitter) / max(1, lag_min)
        if m % 5 == 0:
            samples.append({"timestamp": t0 + m * 60000, "tIndoor": js_round(t_in * 10) / 10, "tOutdoor": t_out,
                            "pHeating": p, "solarRadiation": solar})
        t_in += ((emitter + 0.14 * (t_out - t_in) + solar / 1000 + 0.35) / 20) / 60
    return samples
