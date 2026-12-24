"""Port van lib/modbus/services/modbus-cop-service.ts: COP per snapshot, gemiddelden en SCOP voor de Modbus-driver."""
from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from copy import deepcopy
from typing import Any

from ...shared import node_compat
from ...shared.cop_diagnostics import describe_cop
from ...shared.js_compat import js_number, js_to_fixed
from ...shared.services.cop_calculator import COPCalculator
from ...shared.services.rolling_cop_calculator import RollingCOPCalculator, to_cop_sample
from ...shared.utils.cop_method_display import format_cop_method_display
from ..constants_data import DEVICE_CONSTANTS
from .scop_calculator import SCOPCalculator

CapabilitySetter = Callable[[str, Any], None]

COP_CAPABILITY_UPDATE_INTERVAL_MS = 5 * 60 * 1000
MIN_ROLLING_GAP_MS = 60 * 1000
SCOP_MEASUREMENT_INTERVAL_MS = 60 * 60 * 1000
SINGLE_PHASE_POWER_MODULE = 1
THREE_PHASE_POWER_MODULE = 2

SCOP_SUPPORTED_METHODS = frozenset({
    "direct_thermal", "power_module", "power_estimation", "refrigerant_circuit", "carnot_estimation",
    "valve_correlation", "temperature_difference",
})


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _first_positive(*values: Any) -> float | None:
    return next((v for v in values if v is not None and _finite(v) and v > 0), None)


def _first_defined(*values: Any) -> float | None:
    return next((v for v in values if v is not None and _finite(v)), None)


def _sensor(snap: Any, key: str) -> float | None:
    sensor = snap.sensors.get(key)
    return sensor.value if sensor is not None else None


class _RollingDevice:
    """Het `device`-object dat de rolling-COP-calculator krijgt voor flowkaarten."""

    def __init__(self, service: ModbusCOPService) -> None:
        self._service = service

    async def trigger_flow_card(self, card_id: str, tokens: dict, state: dict | None = None) -> None:
        await self._service._trigger_flow_card(card_id, tokens, state)

    def get_capability_value(self, capability: str) -> Any:
        return self._service.device.get_capability_value(capability)


class ModbusCOPService:
    # Per driver: lib/aurora3/services/modbus_cop_service.py zet de SCOP-calculator en methoden van Aurora III
    scop_calculator_class: type = SCOPCalculator
    scop_supported_methods: frozenset[str] = SCOP_SUPPORTED_METHODS

    def __init__(self, *, device: Any, is_external_capability_fresh: Callable[[str], bool] | None = None,
                 logger: Callable[..., None] | None = None,
                 on_heat: Callable[[float], None] | None = None) -> None:
        self.device = device
        self._is_external_capability_fresh = is_external_capability_fresh or (lambda _cap: True)
        self._logger = logger or (lambda *args: None)
        self.rolling_cop = RollingCOPCalculator({"logger": self._logger, "device": _RollingDevice(self),
                                                 "onHeat": on_heat})
        self.scop_calc = self.scop_calculator_class(device)
        self._last_capability_update_ms = 0
        self._last_scop_measurement_ms = 0
        self._diagnostic: dict | None = None
        self._store_lock = asyncio.Lock()
        self._stopped = False

    def get_cop_diagnostic(self) -> dict | None:
        return self._diagnostic

    def get_rolling_cop_calculator(self) -> RollingCOPCalculator:
        return self.rolling_cop

    async def restore(self) -> None:
        try:
            rolling = self.device.get_store_value("rolling_cop_data")
            if rolling:
                self.rolling_cop.import_data(rolling)
                self._logger("Restored rolling COP data")
            scop = self.device.get_store_value("scop_data")
            if scop:
                self.scop_calc.import_data(scop)
                self._logger("Restored SCOP data")
        except Exception as err:  # noqa: BLE001
            self._logger("Failed to restore COP data:", str(err))

    async def save(self) -> None:
        await self._save_series(rolling=True, scop=True)

    async def _save_series(self, *, rolling: bool, scop: bool) -> None:
        # Eén schrijver tegelijk, ook als het Homey SDK-verzoek wacht of de app nu stopt.
        async with self._store_lock:
            if self._stopped:
                return
            snapshots = {}
            if rolling:
                snapshots["rolling_cop_data"] = self.rolling_cop.export_data()
            if scop:
                snapshots["scop_data"] = deepcopy(self.scop_calc.export_data())
            for key, snapshot in snapshots.items():
                try:
                    await self.device.set_store_value(key, snapshot)
                except Exception as err:  # noqa: BLE001
                    self._logger(f"Failed to save {key}:", str(err))

    def destroy(self) -> None:
        self._stopped = True
        self.rolling_cop.destroy()
        self.scop_calc.destroy()

    def process_snapshot(self, snap: Any, set_value: CapabilitySetter) -> None:
        data = self._gather_device_data_sources(snap)
        translate = self.device.homey.__
        # Een expliciete nul van een externe meter mag niet terugvallen op een interne schatting.
        if data.get("electricalPower") == 0:
            self._diagnostic = describe_cop({"cop": 0, "method": "insufficient_data", "isOutlier": False}, data)
            set_value("adlar_cop", None)
            set_value("adlar_cop_method", format_cop_method_display(
                {"cop": 0, "method": "insufficient_data", "confidence": "low", "isOutlier": False}, translate))
            self._add_rolling_sample(None)
            self._maybe_update_rolling_cop_capabilities(set_value)
            return
        max_cop = self.device.get_setting("cop_max_threshold")
        valid_max = isinstance(max_cop, (int, float)) and not isinstance(max_cop, bool) and 4 <= max_cop <= 12
        result = COPCalculator.calculate_cop(data, {
            "enableOutlierDetection": True,
            "customOutlierThresholds": {
                "minCOP": DEVICE_CONSTANTS["MIN_VALID_COP"],
                "maxCOP": max_cop if valid_max else DEVICE_CONSTANTS["MAX_VALID_COP"],
            },
        })
        self._diagnostic = describe_cop(result, data)
        self._add_rolling_sample(to_cop_sample(result, data))
        method_display = format_cop_method_display(result, translate)
        if result["cop"] > 0 and not result["isOutlier"]:
            set_value("adlar_cop", js_to_fixed(result["cop"], 2))
            set_value("adlar_cop_method", method_display)
            self._add_scop_measurement(result, data, snap)
        else:
            set_value("adlar_cop", self._diagnostic["acceptedCOP"])
            set_value("adlar_cop_method", method_display)
        self._maybe_update_rolling_cop_capabilities(set_value)

    def _gather_device_data_sources(self, snap: Any) -> dict:
        fresh = self._is_external_capability_fresh
        external_power = self._number_capability("adlar_external_power") if fresh("adlar_external_power") else None
        external_flow = self._number_capability("adlar_external_flow") if fresh("adlar_external_flow") else None
        external_ambient = self._number_capability("adlar_external_ambient")
        unit_power = _sensor(snap, "unitPower")
        internal_power_w = _first_positive(
            snap.power.inputPowerKw * 1000,
            snap.power.derivedPowerKw * 1000,
            unit_power * 1000 if unit_power is not None else None,
        )
        voltage_a = _first_positive(_sensor(snap, "unitVoltage"), _sensor(snap, "acVoltage"))
        current_a = _first_positive(_sensor(snap, "unitCurrent"), _sensor(snap, "acCurrent"))
        voltage_b = _first_positive(_sensor(snap, "bPhaseVoltage"))
        current_b = _first_positive(_sensor(snap, "bPhaseCurrent"))
        voltage_c = _first_positive(_sensor(snap, "cPhaseVoltage"))
        current_c = _first_positive(_sensor(snap, "cPhaseCurrent"))
        return {
            "electricalPower": external_power if external_power is not None and external_power >= 0
            else internal_power_w,
            "waterFlowRate": _first_positive(external_flow, _sensor(snap, "waterFlow")),
            "inletTemperature": _sensor(snap, "inletT6"),
            "outletTemperature": _sensor(snap, "outletT7"),
            "compressorFrequency": _sensor(snap, "compRunningFreq"),
            "ambientTemperature": _first_defined(external_ambient, _sensor(snap, "ambientT1")),
            "fanMotorFrequency": _sensor(snap, "fanSpeed"),
            "highPressureTemperature": _sensor(snap, "hpSatTemp"),
            "lowPressureTemperature": _sensor(snap, "lpSatTemp"),
            "suctionTemperature": _sensor(snap, "suctionT4"),
            "dischargeTemperature": _sensor(snap, "exhaustT5"),
            "economizerInletTemperature": _sensor(snap, "econInT8"),
            "economizerOutletTemperature": _sensor(snap, "econOutT9"),
            "eevPulseSteps": _sensor(snap, "eevStep"),
            "eviPulseSteps": _sensor(snap, "eviStep"),
            "powerModuleType": self._infer_power_module_type(internal_power_w, voltage_b, current_b, voltage_c,
                                                             current_c),
            "voltageA": voltage_a, "currentA": current_a,
            "voltageB": voltage_b, "currentB": current_b,
            "voltageC": voltage_c, "currentC": current_c,
            "internalPower": internal_power_w,
            "isDefrosting": snap.status.defrosting,
            "systemMode": snap.control.modeName,
        }

    def device_data(self, snap: Any) -> dict:
        """De meetwaarden van de COP-berekening; ook als die uit staat."""
        return self._gather_device_data_sources(snap)

    def max_gap_ms(self) -> float:
        """Een meting telt tot de volgende; een langer interval dat de gebruiker instelt is geen gat."""
        interval = js_number(self.device.get_setting("poll_superfast_s"))
        return max(MIN_ROLLING_GAP_MS, interval * 2000 if interval > 0 else 0)

    def _add_rolling_sample(self, sample: dict | None) -> None:
        self.rolling_cop.add_sample(sample, self.max_gap_ms())

    def _add_scop_measurement(self, result: dict, data: dict, snap: Any) -> None:
        now = node_compat.now_ms()
        if result["method"] not in self.scop_supported_methods \
                or now - self._last_scop_measurement_ms < SCOP_MEASUREMENT_INTERVAL_MS:
            return
        self._last_scop_measurement_ms = now
        ambient = data.get("ambientTemperature")
        freq = _sensor(snap, "compRunningFreq")
        if self.scop_calc.add_cop_measurement({
            "cop": result["cop"], "method": result["method"], "timestamp": now,
            "ambientTemperature": 0 if ambient is None else ambient,
            "loadRatio": min(1, (0 if freq is None else freq) / 60), "confidence": result["confidence"],
        }):
            self._save_in_background(rolling=False, scop=True)

    def _save_in_background(self, *, rolling: bool, scop: bool) -> None:
        # De app kan onverwacht stoppen: de gemiddelden gaan elke 5 minuten naar de store, SCOP per nieuwe meting
        node_compat.spawn(self._save_series(rolling=rolling, scop=scop),
                          lambda err: self._logger("Failed to save COP data:", str(err)), eager=True)

    def _maybe_update_rolling_cop_capabilities(self, set_value: CapabilitySetter) -> None:
        now = node_compat.now_ms()
        if now - self._last_capability_update_ms < COP_CAPABILITY_UPDATE_INTERVAL_MS:
            return
        self._last_capability_update_ms = now
        # Een gemiddelde dat er (nog) niet is, is onbekend en niet de laatst bekende waarde
        averages = {"daily": self.rolling_cop.get_daily_cop(), "weekly": self.rolling_cop.get_weekly_cop(),
                    "monthly": self.rolling_cop.get_monthly_cop()}
        cops = {period: average["averageCOP"] if average else None for period, average in averages.items()}
        trend = self.rolling_cop.get_trend_analysis()
        for period, cop in cops.items():
            set_value(f"adlar_cop_{period}", cop)
        set_value("adlar_cop_trend", trend["trend"] if trend else None)
        self.rolling_cop.check_and_trigger_trend_change(trend)
        self.rolling_cop.check_and_trigger_cop_changes(cops["daily"], cops["monthly"])
        if self.rolling_cop.has_unsaved_data():
            self._save_in_background(rolling=True, scop=False)
        scop = self.scop_calc.calculate_scop()
        if scop:
            set_value("adlar_scop", js_to_fixed(scop["scop"], 2))
            set_value("adlar_scop_quality", scop["dataQuality"])

    @staticmethod
    def _infer_power_module_type(internal_power_w: float | None, voltage_b: float | None, current_b: float | None,
                                 voltage_c: float | None, current_c: float | None) -> int:
        if voltage_b and current_b and voltage_c and current_c:
            return THREE_PHASE_POWER_MODULE
        if internal_power_w and internal_power_w > 0:
            return SINGLE_PHASE_POWER_MODULE
        return 0

    def _number_capability(self, capability: str) -> float | None:
        if not self.device.has_capability(capability):
            return None
        value = self.device.get_capability_value(capability)
        return value if _finite(value) else None

    async def _trigger_flow_card(self, card_id: str, tokens: dict, state: dict | None = None) -> None:
        trigger = getattr(self.device, "trigger_flow_card", None)
        if callable(trigger):
            await trigger(card_id, tokens, state)
