"""Koppelt `CompressorCounters` aan een device: capabilities, opslag en de herhaalde bijwerking.

Alle drivers gebruiken deze klasse. De Modbus-drivers geven de compressorstand bij elke momentopname door, Tuya bij elke
wijziging en elke 30 seconden.

De startwaarden (wat de warmtepomp vóór deze koppeling al deed) zijn instellingen. Ze komen er alleen bij in de getoonde
totalen; de eigen telling in de store blijft los, zodat een startwaarde altijd nog te corrigeren is.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .. import node_compat
from ..compressor_counters import DEFAULT_MAX_GAP_MS, CompressorCounters
from ..js_compat import js_is_finite_number, js_round

STORE_KEY = "compressor_counters"
# De 24-uurswaarden lopen ook zonder metingen door; de standen gaan hiermee ook geregeld naar de store
REFRESH_INTERVAL_MS = 5 * 60 * 1000

STARTS_TOTAL = "adlar_compressor_starts_total"
STARTS_24H = "adlar_compressor_starts_24h"
HOURS_TOTAL = "adlar_compressor_hours_total"
AVERAGE_RUN_24H = "adlar_compressor_average_run_24h"
HEAT_TOTAL = "adlar_heat_total"
# Instellingen met de startwaarden (own_settings.py)
STARTS_BEFORE = "compressor_starts_before"
HOURS_BEFORE = "compressor_hours_before"
CAPABILITIES = (STARTS_TOTAL, STARTS_24H, HOURS_TOTAL, AVERAGE_RUN_24H, HEAT_TOTAL)


class CompressorTracker:
    def __init__(self, device: Any) -> None:
        self._device = device
        self.counters = CompressorCounters()
        self._interval: Any = None
        self._remove_settings_listener: Callable[[], None] | None = None

    async def start(self) -> None:
        for capability in CAPABILITIES:
            if not self._device.has_capability(capability):
                await self._device.add_capability(capability)
        self.counters = CompressorCounters.restore(self._device.get_store_value(STORE_KEY), node_compat.now_ms())
        self._update()
        self._remove_settings_listener = self._device.add_settings_listener(self._update)
        self._interval = self._device.homey.set_interval(self._refresh, REFRESH_INTERVAL_MS)

    async def stop(self) -> None:
        if self._interval is None:
            return  # niet gestart: de opgeslagen stand niet overschrijven
        self._device.homey.clear_interval(self._interval)
        self._interval = None
        if self._remove_settings_listener is not None:
            self._remove_settings_listener()
            self._remove_settings_listener = None
        await self._save()

    def observe(self, compressor_on: bool, defrosting: bool, max_gap_ms: float = DEFAULT_MAX_GAP_MS) -> None:
        if self._interval is None:
            return
        starts = self.counters.starts
        self.counters.observe(compressor_on, defrosting, node_compat.now_ms(), max_gap_ms)
        self._update()
        if self.counters.starts != starts:
            self._save_in_background()

    def add_heat(self, heat_wh: float) -> None:
        if self._interval is not None:
            self.counters.add_heat(heat_wh)

    def _refresh(self) -> None:
        self._update()
        self._save_in_background()

    def _update(self) -> None:
        stats = self.counters.get_stats(node_compat.now_ms())
        average, heat = stats["averageRunMinutes"], stats["heatKwh"]
        for capability, value in (
                (STARTS_TOTAL, stats["starts"] + int(self._start_value(STARTS_BEFORE))),
                (STARTS_24H, stats["starts24h"]),
                (HOURS_TOTAL, js_round((stats["runtimeHours"] + self._start_value(HOURS_BEFORE)) * 10) / 10),
                (AVERAGE_RUN_24H, None if average is None else js_round(average)),
                (HEAT_TOTAL, None if heat is None else js_round(heat * 10) / 10)):
            if self._device.has_capability(capability):
                self._device.set_capability_value(capability, value)

    def _start_value(self, setting: str) -> float:
        value = self._device.get_setting(setting)
        return value if js_is_finite_number(value) else 0

    async def _save(self) -> None:
        await self._device.set_store_value(STORE_KEY, self.counters.export_data())

    def _save_in_background(self) -> None:
        node_compat.spawn(self._save(), lambda err: self._device.error("Failed to save compressor counters:", err),
                          eager=True)
