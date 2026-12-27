"""Port van lib/modbus/protocol/adlar2-modbus-service.ts — Adlar Castra Aurora II, Modbus Service v3.

Runtime-service bovenop ModbusTcpService. Registermetadata, schaalfactoren, bereiken, poll groups en
decodeerhulpen komen uit adlar_modbus_registers. Veldnamen van de momentopnamen zijn die van de hoofdrepo.
"""
# ruff: noqa: N815 — veldnamen zoals in de hoofdrepo
from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from ...shared.adaptive.setpoint_range import WaterTempLimits, plausible_heating_limits
from ...shared.js_compat import js_round, js_to_fixed, js_to_fixed_str
from ...shared.node_compat import EventEmitter, TimerProvider, now_ms, spawn
from .adlar_modbus_registers import (
    ADLAR2_TEMPERATURE_REGISTER_ADDRESSES,
    COIL_ADDRESSES,
    CONTROL_REGISTERS,
    L_PARAMETERS,
    MODE_OPTIONS,
    P_PARAMETERS,
    POLL_GROUP_FAST,
    POLL_GROUP_MEDIUM,
    POLL_GROUP_ONCE,
    POLL_GROUP_SLOW,
    POLL_GROUP_SUPERFAST,
    SENSOR_REGISTERS,
    STATUS_1_BITS,
    STATUS_2_BITS,
    STATUS_REGISTER_MAP,
    VERSION_REGISTERS,
    TemperatureRegisterScale,
    calculate_diy_curve_temp,
    decode_faults,
    encode_temperature_raw,
    interpolate_calibration,
    protocol_supports_coils,
    resolve_temperature_scale,
    scale_register_value,
    validate_refrigerant,
)
from .modbus_tcp_service import (
    AdaptivePolling,
    ModbusResponseStats,
    ModbusTcpConfig,
    ModbusTcpService,
    PollBlock,
    PollGroup,
    RegisterChangeEntry,
    RegisterChangeLogMode,
    WatchedRegisterConfig,
)
from .watched_registers import ADLAR2_CONFIRMED_REGISTERS, ADLAR2_WATCHED_SETTING_REGISTERS
from .parameter_bank_service import (
    PARAMETER_LIMIT_BANKS,
    ParameterBankRange,
    ParameterBankService,
    parameter_bank_word,
    valid_parameter_bank_read,
)

WATER_THERMAL_FACTOR = 4.186 / 60
MIN_COP_POWER_KW = 0.10
MIN_COP_DELTA_T_C = 0.5
MAX_VALID_COP = 15.0

COMP_TARGET_FREQ_DEF = {
    "address": STATUS_REGISTER_MAP["compressorTargetFreq1"]["address"],
    "name": "Compressor Target Frequency", "unit": "Hz", "multiply": 1,
}

# (key, definitie, signed)
SENSOR_DESCRIPTORS: tuple[tuple[str, dict, bool], ...] = (
    ("compRunningFreq", SENSOR_REGISTERS["compressorRunningFreq"], False),
    ("compTargetFreq", COMP_TARGET_FREQ_DEF, False),
    ("fanSpeed", SENSOR_REGISTERS["fanRunningSpeed"], False),
    ("eevStep", SENSOR_REGISTERS["eevOpenStep"], False),
    ("eviStep", SENSOR_REGISTERS["eviValveOpenStep"], False),
    ("pumpPwm", SENSOR_REGISTERS["waterPumpSpeedPWM"], False),
    ("waterFlow", SENSOR_REGISTERS["waterFlow"], False),
    ("acVoltage", SENSOR_REGISTERS["acInputVoltage"], False),
    ("acCurrent", SENSOR_REGISTERS["acInputCurrent"], False),
    ("compPhaseI", SENSOR_REGISTERS["compressorPhaseCurrent"], False),
    ("unitVoltage", SENSOR_REGISTERS["deviceInputVoltage"], False),
    ("unitCurrent", SENSOR_REGISTERS["deviceInputCurrent"], False),
    ("unitPower", SENSOR_REGISTERS["deviceInputPower"], False),
    ("totalEnergy", SENSOR_REGISTERS["totalEnergyConsumption"], False),
    ("ipmTemp", SENSOR_REGISTERS["compressorIpmTemp"], True),
    ("hpSatTemp", SENSOR_REGISTERS["highPressureSatTemp"], True),
    ("lpSatTemp", SENSOR_REGISTERS["lowPressureSatTemp"], True),
    ("ambientT1", SENSOR_REGISTERS["ambientTempT1"], True),
    ("outerCoilT2", SENSOR_REGISTERS["outerCoilTempT2"], True),
    ("innerCoilT3", SENSOR_REGISTERS["innerCoilTempT3"], True),
    ("suctionT4", SENSOR_REGISTERS["suctionTempT4"], True),
    ("exhaustT5", SENSOR_REGISTERS["exhaustTempT5"], True),
    ("inletT6", SENSOR_REGISTERS["waterInletTempT6"], True),
    ("outletT7", SENSOR_REGISTERS["waterOutletTempT7"], True),
    ("econInT8", SENSOR_REGISTERS["economizerInletT8"], True),
    ("econOutT9", SENSOR_REGISTERS["economizerOutletT9"], True),
    ("dhwTankTemp", SENSOR_REGISTERS["waterTankTemp"], True),
    ("plateHxTemp", SENSOR_REGISTERS["plateHxExhaustTemp"], True),
    ("dhwReturnTemp", SENSOR_REGISTERS["dhwReturnWaterTemp"], True),
    ("bufferTankTemp", SENSOR_REGISTERS["bufferTankTemp"], True),
    ("totalOutlet", SENSOR_REGISTERS["totalWaterOutletTemp"], True),
    ("zone1MixTemp", SENSOR_REGISTERS["zone1MixingTemp"], True),
    ("zone2Temp", SENSOR_REGISTERS["zone2Temp"], True),
    ("bPhaseVoltage", SENSOR_REGISTERS["bPhaseVoltage"], False),
    ("bPhaseCurrent", SENSOR_REGISTERS["bPhaseCurrent"], False),
    ("cPhaseVoltage", SENSOR_REGISTERS["cPhaseVoltage"], False),
    ("cPhaseCurrent", SENSOR_REGISTERS["cPhaseCurrent"], False),
)


@dataclass
class SensorValue:
    address: int
    raw: int
    value: float
    unit: str
    label: str


@dataclass
class StatusSnapshot:
    running: bool
    waiting: bool
    defrosting: bool
    antifreeze: bool
    sterilization: bool
    compressorOn: bool
    faultAlarm: bool
    faultShutdown: bool
    oilReturn: bool
    activeFaults: list[str]


@dataclass
class ControlSnapshot:
    on: bool
    mode: int
    modeName: str
    userMode: int
    heatingSetpointC: float
    coolingSetpointC: float
    dhwSetpointC: float
    floorSetpointC: float
    heatingCurve: int
    hotWaterCurve: int
    backwaterMode: int
    protocolVersion: int
    coilsAvailable: bool
    tempControlMode: int | None
    acReturnDiffC: float | None
    floorReturnDiffC: float | None
    dhwReturnDiffC: float | None
    hotWaterHeatSourceReturnDiffC: float | None
    heatingHeatSourceReturnDiffC: float | None
    # Actieve verwarmingsgrenzen 0x00FB..0x00FA van de regelaar; None als niet gelezen of niet plausibel.
    heatingLimits: WaterTempLimits | None


PowerSource = Literal["unit-direct", "unit-derived", "ac-derived", "none"]


@dataclass
class PowerSnapshot:
    inputPowerKw: float
    inputCurrentA: float
    inputVoltageV: float
    totalEnergyKwh: int
    derivedPowerKw: float
    # Ruwe backupwaarden van de AC-sensoren (0x0044 / 0x0045)
    acVoltageV: float
    acCurrentA: float
    powerSource: PowerSource


@dataclass
class CopSnapshot:
    thermalPowerKw: float
    electricalPowerKw: float
    cop: float
    deltaTc: float
    flowLpm: float
    ambientTempC: float
    valid: bool
    reason: str | None = None


@dataclass
class VersionSnapshot:
    programVersionRaw: int | None
    programVersion: str | None
    deviceToolingNo: int | None
    productType: int | None
    productTypeId: int | None
    protocolVersion: int | None
    protocolVersionFormatted: str | None


@dataclass
class DiyHeatingCurve:
    active: bool
    slopeK: float
    interceptB: float
    calcSetpoint: Callable[[float], float]


@dataclass
class DiagnosticsSnapshot:
    """Diagnostics die de ServiceCoordinator na het maken van de momentopname toevoegt."""
    connectionQuality: Literal["online", "degraded", "offline"]
    consecutiveFastPollFailures: int
    consecutiveSuperfastPollFailures: int
    lastSuccessfulFastPollAt: int | None
    lastErrorContext: str | None


SourcePollGroup = Literal["superfast", "fast", "medium", "slow", "once", "manual"]


@dataclass
class DataSnapshot:
    ts: int
    sourcePollGroup: SourcePollGroup | None
    status: StatusSnapshot
    control: ControlSnapshot
    power: PowerSnapshot
    cop: CopSnapshot
    version: VersionSnapshot
    sensors: dict[str, SensorValue]
    diy: DiyHeatingCurve | None = None
    diagnostics: DiagnosticsSnapshot | None = None  # gezet door de ServiceCoordinator


SetpointType = Literal["heating", "cooling", "dhw", "floor"]
FreqZone = Literal["above0", "neg7to0", "below7"]

SETPOINT_DEFINITIONS: dict[str, dict] = {
    "heating": CONTROL_REGISTERS["tempSetHeating"],
    "cooling": CONTROL_REGISTERS["tempSetCooling"],
    "dhw": CONTROL_REGISTERS["tempSetHotWater"],
    "floor": CONTROL_REGISTERS["tempSetFloorHeating"],
}

HEATING_MIN_FREQ_DEFINITIONS: dict[str, dict] = {
    "above0": P_PARAMETERS["P57_heatingMinFreq_above0"],
    "neg7to0": P_PARAMETERS["P58_heatingMinFreq_neg10to0"],
    "below7": P_PARAMETERS["P59_heatingMinFreq_below10"],
}


@dataclass
class Adlar2ModbusConfig:
    transport: ModbusTcpConfig
    # Optionele timer-facade (in Home Assistant: de timers van de vertaallaag)
    timerProvider: TimerProvider | None = None
    # Schaalfactor voor temperatuurregisters. Standaard 'x1'.
    temperatureRegisterScale: TemperatureRegisterScale | None = None
    # Opslag van de laatst geziene waarden van bewaakte instelregisters (herkomst van wijzigingen):
    # (loadBaseline, saveBaseline)
    watchedBaseline: tuple[Any, Any] | None = None


def to_runtime_poll_group(definition: dict, extra_blocks: tuple[PollBlock, ...] = ()) -> PollGroup:
    return PollGroup(
        name=definition["name"], intervalMs=definition["interval"],
        blocks=[dict(b) for b in extra_blocks] + [dict(b) for b in definition["reads"]],  # type: ignore[misc]
    )


ADLAR2_POLL_SUPERFAST = to_runtime_poll_group(POLL_GROUP_SUPERFAST)
ADLAR2_POLL_FAST = to_runtime_poll_group(POLL_GROUP_FAST)
ADLAR2_POLL_MEDIUM = to_runtime_poll_group(POLL_GROUP_MEDIUM)
ADLAR2_POLL_SLOW = to_runtime_poll_group(POLL_GROUP_SLOW)
ADLAR2_POLL_ONCE = to_runtime_poll_group(POLL_GROUP_ONCE)


def mode_name(mode: int) -> str:
    return MODE_OPTIONS.get(mode, f"Mode({mode})")


def is_known_mode(mode: int) -> bool:
    return mode_name(mode) != f"Mode({mode})"


def _num(value: float) -> str:
    """Getal als tekst zoals JavaScript (``45`` in plaats van ``45.0``)."""
    return str(int(value)) if float(value).is_integer() else str(value)


def range_text(definition: dict) -> str:
    unit = definition.get("unit") or ""
    lo, hi = definition.get("min"), definition.get("max")
    if lo is not None and hi is not None:
        return f"[{_num(lo)}–{_num(hi)}]{unit}"
    if lo is not None:
        return f">= {_num(lo)}{unit}"
    if hi is not None:
        return f"<= {_num(hi)}{unit}"
    return ""


def assert_range(definition: dict, value: float) -> None:
    unit = definition.get("unit") or ""
    if definition.get("min") is not None and value < definition["min"]:
        raise ValueError(f"{definition['name']} {_num(value)}{unit} buiten bereik {range_text(definition)}")
    if definition.get("max") is not None and value > definition["max"]:
        raise ValueError(f"{definition['name']} {_num(value)}{unit} buiten bereik {range_text(definition)}")


def clone_poll_group(group: PollGroup, interval_ms: int) -> PollGroup:
    return PollGroup(name=group.name, intervalMs=interval_ms, blocks=[dict(b) for b in group.blocks])  # type: ignore[misc]


def format_packed_version(raw: int | None) -> str | None:
    if raw is None or raw <= 0:
        return None
    return f"v{raw // 100}.{(raw % 100) // 10}.{raw % 10}"


class Adlar2ModbusService(EventEmitter):
    def __init__(self, config: Adlar2ModbusConfig) -> None:
        super().__init__()
        self.temperature_register_scale: TemperatureRegisterScale = config.temperatureRegisterScale or "x1"
        # P119 en setpoint spreken elkaar tegen: temperatuurwaarden niet schrijven tot de volgende verbinding
        self.temperature_scale_conflict: str | None = None
        self.external_flow_lpm: float | None = None
        self.last_faults: list[str] = []
        self.has_base_snapshot = False
        self.lifecycle_generation = 0

        transport = config.transport
        transport.timerProvider = config.timerProvider
        load_baseline, save_baseline = config.watchedBaseline or (None, None)
        transport.watchedRegisters = WatchedRegisterConfig(
            addresses=ADLAR2_WATCHED_SETTING_REGISTERS, loadBaseline=load_baseline, saveBaseline=save_baseline)
        transport.confirmRegisters = ADLAR2_CONFIRMED_REGISTERS
        self.tcp = ModbusTcpService(transport)
        self.parameter_banks = ParameterBankService(self.tcp.read_holding_register_values)

        def on_disconnected(reason: str) -> None:
            self._clear_parameter_banks()
            self.lifecycle_generation += 1
            self.emit("disconnected", reason)

        self.tcp.on("disconnected", on_disconnected)
        self.tcp.on("reconnecting", lambda attempt, delay_ms: self.emit("reconnecting", attempt, delay_ms))
        self.tcp.on("error", lambda err, ctx: self.emit("error", err, ctx))

        def on_connected() -> None:
            self._clear_parameter_banks()
            generation = self.lifecycle_generation

            async def validate() -> None:
                try:
                    await self._run_init_validation(generation)
                except Exception as err:  # noqa: BLE001
                    if self.tcp.connected and generation == self.lifecycle_generation:
                        self.emit("error", err, "init-validation")
                    return
                if self.tcp.connected and generation == self.lifecycle_generation:
                    self.emit("connected")

            spawn(validate())

        self.tcp.on("connected", on_connected)

        def on_poll_complete(group_name: str) -> None:
            if group_name == ADLAR2_POLL_FAST.name:
                self.has_base_snapshot = True
                self._emit_snapshot(group_name)
            elif group_name == ADLAR2_POLL_SUPERFAST.name:
                if self.has_base_snapshot:
                    self._emit_snapshot(group_name)
            else:
                self._emit_snapshot(group_name)
                self.emit("poll-group-succeeded", group_name)

        def on_poll_partial(group_name: str) -> None:
            # FAST heeft geen optionele blokken; elders: required OK, optional gefaald → telt als succes.
            if group_name != ADLAR2_POLL_FAST.name:
                self._emit_snapshot(group_name)
                self.emit("poll-group-succeeded", group_name)

        self.tcp.on("poll-complete", on_poll_complete)
        self.tcp.on("poll-partial", on_poll_partial)

    def _emit_snapshot(self, group_name: str) -> None:
        snapshot = self._build_snapshot(group_name)  # type: ignore[arg-type]
        self.emit("data", snapshot)
        self._check_faults(snapshot.status.activeFaults)

    @property
    def connected(self) -> bool:
        return self.tcp.connected

    @property
    def stats(self):
        return self.tcp.stats

    async def connect(self) -> None:
        await self.tcp.connect()

    def start_polling(self, superfast: int | None = None, superfastAdaptive: bool | None = None,  # noqa: N803
                      superfastAdaptiveMs: int | None = None, fast: int | None = None,  # noqa: N803
                      medium: int | None = None, slow: int | None = None, staggerMs: int | None = None) -> None:  # noqa: N803
        self.has_base_snapshot = False
        superfast_interval = superfast if superfast is not None else ADLAR2_POLL_SUPERFAST.intervalMs
        superfast_group = clone_poll_group(ADLAR2_POLL_SUPERFAST, superfast_interval)
        superfast_group.adaptive = AdaptivePolling(
            enabled=superfastAdaptive if superfastAdaptive is not None else True,
            activeIntervalMs=superfastAdaptiveMs if superfastAdaptiveMs is not None else 2_000,
            idleIntervalMs=superfast_interval,
        )
        groups = [
            clone_poll_group(ADLAR2_POLL_ONCE, ADLAR2_POLL_ONCE.intervalMs),
            superfast_group,
            clone_poll_group(ADLAR2_POLL_FAST, fast if fast is not None else ADLAR2_POLL_FAST.intervalMs),
            clone_poll_group(ADLAR2_POLL_MEDIUM, medium if medium is not None else ADLAR2_POLL_MEDIUM.intervalMs),
            clone_poll_group(ADLAR2_POLL_SLOW, slow if slow is not None else ADLAR2_POLL_SLOW.intervalMs),
        ]
        self.tcp.start_polling(groups, staggerMs or 0)

    def stop_polling(self) -> None:
        self.tcp.stop_polling()

    async def disconnect(self) -> None:
        self._clear_parameter_banks()
        self.lifecycle_generation += 1
        await self.tcp.disconnect()

    async def destroy(self) -> None:
        self._clear_parameter_banks()
        self.lifecycle_generation += 1
        await self.tcp.destroy()
        self.remove_all_listeners()

    def get_change_log(self, mode: RegisterChangeLogMode = "poll") -> dict[int, RegisterChangeEntry]:
        return self.tcp.get_change_log(mode)

    def get_response_stats(self) -> ModbusResponseStats:
        return self.tcp.get_response_stats()

    def get_register_cache(self) -> dict[int, int]:
        return self.tcp.get_register_cache()

    def get_snapshot(self) -> DataSnapshot:
        return self._build_snapshot("manual")

    async def validate_refrigerant(self) -> dict:
        address = P_PARAMETERS["P119_refrigerantType"]["address"]
        await self.tcp.read_holding_registers(address, 1)
        result = validate_refrigerant(self.tcp.u16(address))
        return {"valid": result["valid"], "type": result["type"], "name": result["name"]}

    async def get_protocol_version(self) -> int:
        address = VERSION_REGISTERS["protocolVersion"]["address"]
        await self.tcp.read_holding_registers(address, 1)
        return self.tcp.u16(address)

    def _clear_parameter_banks(self) -> None:
        self.parameter_banks.clear()
        for bank in PARAMETER_LIMIT_BANKS:
            self.tcp.clear_register_cache(bank["start"], bank["count"])

    def get_parameter_ranges(self) -> list[ParameterBankRange]:
        return self.parameter_banks.get_ranges()

    async def read_parameter_ranges(self, addresses: list[int], refresh: bool = False) -> list[ParameterBankRange]:
        if not self.tcp.connected:
            raise ConnectionError("Niet verbonden")
        return await self.parameter_banks.read_ranges(addresses, refresh)

    async def read_parameter_bank_words(self, start: int, count: int) -> list[int]:
        if not valid_parameter_bank_read(start, count):
            raise ValueError("Invalid parameter bank read")
        generation = self.lifecycle_generation
        try:
            words = await self.tcp.read_holding_register_values(start, count)
            if generation != self.lifecycle_generation:
                raise ConnectionError("Modbus session closed")
            for index, raw in enumerate(words):
                self.parameter_banks.observe_word(start + index, raw)
            return words
        except Exception:
            if generation == self.lifecycle_generation:
                self.parameter_banks.invalidate_words(start, count)
            raise

    async def read_register(self, addr: int) -> int:
        if parameter_bank_word(addr):
            [word] = await self.read_parameter_bank_words(addr, 1)
            return word - 0x10000 if word > 0x7FFF else word
        generation = self.lifecycle_generation
        await self.tcp.read_holding_registers(addr, 1, "expert-read")
        if generation != self.lifecycle_generation:
            raise ConnectionError("Modbus session closed")
        self.parameter_banks.observe_word(addr, self.tcp.u16(addr))
        return self.tcp.s16(addr)

    async def write_register(self, addr: int, value: int) -> None:
        if parameter_bank_word(addr):
            raise PermissionError("Parameter limit banks are read-only")
        if addr in ADLAR2_TEMPERATURE_REGISTER_ADDRESSES:
            self._assert_temperature_writable()
        await self.tcp.write_single_register(addr, value)

    async def write_coil(self, addr: int, state: bool) -> None:
        await self.tcp.write_single_coil(addr, state)

    async def read_coil(self, addr: int) -> int:
        """FC01 — lees één coil; 1 (aan) of 0 (uit)."""
        return await self.tcp.read_single_coil(addr, "expert-read")

    async def set_main_switch(self, on: bool) -> None:
        await self.tcp.write_single_register(CONTROL_REGISTERS["mainSwitch"]["address"], 1 if on else 0)

    async def set_mode(self, mode: int) -> None:
        if not is_known_mode(mode):
            raise ValueError(f"Ongeldige mode {mode}")
        await self.tcp.write_single_register(CONTROL_REGISTERS["mode"]["address"], mode)

    def _assert_temperature_writable(self) -> None:
        """Weiger temperatuurwaarden schrijven zolang P119 en het setpoint elkaar tegenspreken."""
        if self.temperature_scale_conflict:
            raise PermissionError(f"Temperatuur schrijven geblokkeerd: {self.temperature_scale_conflict}")

    @property
    def temperature_scale_blocked(self) -> str | None:
        return self.temperature_scale_conflict

    async def set_temperature(self, type_: SetpointType, temp_c: float) -> None:
        self._assert_temperature_writable()
        definition = SETPOINT_DEFINITIONS[type_]
        assert_range(definition, temp_c)
        await self.tcp.write_single_register(
            definition["address"], encode_temperature_raw(temp_c, self.temperature_register_scale))

    async def _write_checked(self, definition: dict, value: int) -> None:
        assert_range(definition, value)
        await self.tcp.write_single_register(definition["address"], value)

    async def set_heating_curve(self, curve: int) -> None:
        await self._write_checked(CONTROL_REGISTERS["heatingCurve"], curve)

    async def set_hot_water_curve(self, curve: int) -> None:
        await self._write_checked(CONTROL_REGISTERS["hotWaterCurve"], curve)

    async def set_cooling_curve(self, curve: int) -> None:
        await self._write_checked(CONTROL_REGISTERS["coolingCurve"], curve)

    async def set_floor_heating_curve(self, curve: int) -> None:
        await self._write_checked(CONTROL_REGISTERS["floorHeatingCurve"], curve)

    async def set_user_mode(self, mode: Literal[0, 1, 2]) -> None:
        await self.tcp.write_single_register(CONTROL_REGISTERS["runningMode"]["address"], mode)

    async def set_powerful_mode(self, on: bool) -> None:
        await self._write_named_coil(COIL_ADDRESSES["powerfulMode"], on)

    async def set_silent_mode(self, on: bool) -> None:
        await self._write_named_coil(COIL_ADDRESSES["silentMode"], on)

    async def force_defrost(self) -> None:
        await self._write_named_coil(COIL_ADDRESSES["forceDefrost"], True)

    async def force_sterilization(self) -> None:
        await self._write_named_coil(COIL_ADDRESSES["forceSterilization"], True)

    async def set_heating_min_freq(self, zone: FreqZone, hz: int) -> None:
        await self._write_checked(HEATING_MIN_FREQ_DEFINITIONS[zone], hz)

    async def set_dhw_min_freq(self, hz: int) -> None:
        await self._write_checked(P_PARAMETERS["P63_hotWaterMinFreq_above0"], hz)

    async def set_pump_speeds(self, max_pct: int, const_pct: int) -> None:
        assert_range(P_PARAMETERS["P260_pumpMaxSpeed"], max_pct)
        assert_range(P_PARAMETERS["P261_pumpConstTempSpeed"], const_pct)
        await self.tcp.write_single_register(P_PARAMETERS["P260_pumpMaxSpeed"]["address"], max_pct)
        await self.tcp.write_single_register(P_PARAMETERS["P261_pumpConstTempSpeed"]["address"], const_pct)

    async def set_diy_heating_curve(self, k: float, b: float) -> None:
        self._assert_temperature_writable()
        raw_k = js_round(k * 10)
        assert_range(L_PARAMETERS["L28_heatingCurveCoeffK"], raw_k)
        assert_range(L_PARAMETERS["L29_heatingCurveConstantB"], b)
        await self.tcp.write_single_register(L_PARAMETERS["L27_heatingLowTempCurveDIY"]["address"], 0)
        await self.tcp.write_single_register(L_PARAMETERS["L28_heatingCurveCoeffK"]["address"], js_round(k * 10))
        await self.tcp.write_single_register(L_PARAMETERS["L29_heatingCurveConstantB"]["address"], js_round(b))

    async def disable_diy_heating_curve(self) -> None:
        await self.tcp.write_single_register(L_PARAMETERS["L27_heatingLowTempCurveDIY"]["address"], 1)

    def calc_diy_setpoint(self, k: float, b: float, ambient_c: float) -> float:
        return calculate_diy_curve_temp(k, b, ambient_c)

    async def set_flow_rate(self, lpm: int) -> None:
        await self._write_checked(L_PARAMETERS["L31_externalPumpFlowRate"], lpm)

    def set_external_flow(self, lpm: float | None) -> None:
        self.external_flow_lpm = lpm

    async def _run_init_validation(self, generation: int) -> None:
        def active() -> bool:
            return self.tcp.connected and generation == self.lifecycle_generation

        for block in ADLAR2_POLL_ONCE.blocks:
            if not active():
                return
            try:
                await self.tcp.read_holding_registers(block["start"], block["count"])
            except Exception:  # noqa: BLE001 — niet fataal: init leest zo veel mogelijk metadata vooraf in
                pass
        if not active():
            return
        refrigerant = await self.validate_refrigerant()
        if not active():
            return
        await self._detect_temperature_scale(refrigerant["type"])
        if not active():
            return
        if not refrigerant["valid"]:
            self.emit("error", ValueError(f"P119={refrigerant['type']} — onverwacht koelmiddel (verwacht 2=R32)"),
                      "validate:refrigerant")

    async def _detect_temperature_scale(self, p119: int | None) -> None:
        """Temperatuurschaal uit P119 en het verwarmingssetpoint (0x0301): R32 bepaalt x1 en het setpoint
        controleert; bij een ander koelmiddel beslist het setpoint. Bij een conflict blijft x1 staan voor
        het lezen en wordt het schrijven van temperaturen geblokkeerd tot de volgende verbinding."""
        address = CONTROL_REGISTERS["tempSetHeating"]["address"]
        setpoint_raw: int | None = None
        try:
            await self.tcp.read_holding_registers(address, 1)
            setpoint_raw = self.tcp.u16(address)
        except Exception:  # noqa: BLE001 — onleesbaar: P119 of de huidige schaal beslist
            pass
        decision = resolve_temperature_scale(p119, setpoint_raw, self.temperature_register_scale)
        self.temperature_register_scale = decision["scale"]
        self.temperature_scale_conflict = (
            f"P119={p119} (R32, hele graden) maar 0x0301={setpoint_raw} (tienden)" if decision["conflict"] else None
        )
        if decision["conflict"]:
            self.emit("error", ValueError(
                f"{self.temperature_scale_conflict} — temperatuurschaal x1, temperatuur schrijven geblokkeerd"),
                "validate:temperature-scale")
        elif decision["source"] == "unchanged" or (decision["source"] == "refrigerant" and not decision["setpointScale"]):
            shown = setpoint_raw if setpoint_raw is not None else "onleesbaar"
            self.emit("error", ValueError(
                f"0x0301={shown} — temperatuurschaal niet uit het setpoint te controleren, blijft {decision['scale']}"),
                "validate:temperature-scale")

    def _build_snapshot(self, source_poll_group: SourcePollGroup | None = None) -> DataSnapshot:
        return DataSnapshot(
            ts=now_ms(), sourcePollGroup=source_poll_group, status=self._build_status(),
            control=self._build_control(), power=self._build_power(), cop=self._build_cop(),
            version=self._build_version(), sensors=self._build_sensors(), diy=self._build_diy(),
        )

    def _build_status(self) -> StatusSnapshot:
        status1 = self.tcp.u16(STATUS_REGISTER_MAP["runningStatus1"]["address"])
        status2 = self.tcp.u16(STATUS_REGISTER_MAP["runningStatus2"]["address"])
        comp_freq = self._read_scaled_value(SENSOR_REGISTERS["compressorRunningFreq"])
        compressor_on = comp_freq > 0
        return StatusSnapshot(
            # R16: sommige firmware zet MACHINE_RUN (bit 14) nooit, ook niet met draaiende compressor.
            # Dan valt de status terug op de compressor, zodat hij bruikbaar blijft.
            running=bool(status1 & STATUS_1_BITS["MACHINE_RUN"]) or compressor_on,
            waiting=bool(status1 & STATUS_1_BITS["MACHINE_WAIT"]),
            defrosting=bool(status1 & STATUS_1_BITS["SYSTEM_DEFROST"]),
            antifreeze=bool(status1 & STATUS_1_BITS["PRIMARY_ANTIFREEZE"]) or bool(status1 & STATUS_1_BITS["SECONDARY_ANTIFREEZE"]),
            sterilization=bool(status2 & STATUS_2_BITS["HIGH_TEMP_STERILIZATION"]),
            compressorOn=compressor_on,
            faultAlarm=bool(status1 & STATUS_1_BITS["FAULT_ALARM"]),
            faultShutdown=bool(status1 & STATUS_1_BITS["FAULT_SHUTDOWN"]),
            oilReturn=bool(status1 & STATUS_1_BITS["SYSTEM_OIL_RETURN"]),
            activeFaults=decode_faults(
                self.tcp.u16(STATUS_REGISTER_MAP["faultState1"]["address"]),
                self.tcp.u16(STATUS_REGISTER_MAP["faultState2"]["address"]),
                self.tcp.u16(STATUS_REGISTER_MAP["faultState3"]["address"]),
                self.tcp.u16(STATUS_REGISTER_MAP["sys1FaultState1"]["address"]),
                self.tcp.u16(STATUS_REGISTER_MAP["sys1FaultState2"]["address"]),
                self.tcp.u16(STATUS_REGISTER_MAP["sys1DriveFault1"]["address"]),
                self.tcp.u16(STATUS_REGISTER_MAP["sys1DriveFault2"]["address"]),
                self.tcp.u16(STATUS_REGISTER_MAP["sys1DriveFault3"]["address"]),
            ),
        )

    def _build_control(self) -> ControlSnapshot:
        mode = self.tcp.u16(CONTROL_REGISTERS["mode"]["address"])
        # Terugvallen op None totdat het ONCE-blok gelezen is
        pv_address = VERSION_REGISTERS["protocolVersion"]["address"]
        protocol_version = self.tcp.u16(pv_address) if self.tcp.has(pv_address) else None

        def optional_scaled(definition: dict) -> float | None:
            return self._read_scaled_value(definition) if self.tcp.has(definition["address"]) else None

        def optional_u16(address: int) -> int | None:
            return self.tcp.u16(address) if self.tcp.has(address) else None

        backwater = L_PARAMETERS["L22_backwaterMode"]["address"]
        return ControlSnapshot(
            on=self.tcp.u16(CONTROL_REGISTERS["mainSwitch"]["address"]) == 1,
            mode=mode,
            modeName=mode_name(mode),
            userMode=self.tcp.u16(CONTROL_REGISTERS["runningMode"]["address"]),
            heatingSetpointC=self._read_scaled_value(CONTROL_REGISTERS["tempSetHeating"]),
            coolingSetpointC=self._read_scaled_value(CONTROL_REGISTERS["tempSetCooling"]),
            dhwSetpointC=self._read_scaled_value(CONTROL_REGISTERS["tempSetHotWater"]),
            floorSetpointC=self._read_scaled_value(CONTROL_REGISTERS["tempSetFloorHeating"]),
            heatingCurve=self.tcp.u16(CONTROL_REGISTERS["heatingCurve"]["address"]),
            hotWaterCurve=self.tcp.u16(CONTROL_REGISTERS["hotWaterCurve"]["address"]),
            backwaterMode=self.tcp.u16(backwater) if self.tcp.has(backwater) else 0,
            protocolVersion=protocol_version if protocol_version is not None else 0,
            coilsAvailable=protocol_version is not None and protocol_supports_coils(protocol_version),
            tempControlMode=optional_u16(P_PARAMETERS["P116_tempControlMode"]["address"]),
            acReturnDiffC=optional_scaled(P_PARAMETERS["P26_acReturnDiff"]),
            floorReturnDiffC=optional_scaled(P_PARAMETERS["P27_floorReturnDiff"]),
            dhwReturnDiffC=optional_scaled(P_PARAMETERS["P96_hotWaterReturnDiff"]),
            hotWaterHeatSourceReturnDiffC=optional_scaled(P_PARAMETERS["P151_returnDiffHwSource"]),
            heatingHeatSourceReturnDiffC=optional_scaled(P_PARAMETERS["P152_returnDiffHeatSource"]),
            heatingLimits=plausible_heating_limits(
                optional_scaled(SENSOR_REGISTERS["heatingTempLowerLimit"]),
                optional_scaled(SENSOR_REGISTERS["heatingTempUpperLimit"]),
            ),
        )

    def _build_power(self) -> PowerSnapshot:
        unit_voltage_v = self._read_scaled_value(SENSOR_REGISTERS["deviceInputVoltage"])
        unit_current_a = self._read_scaled_value(SENSOR_REGISTERS["deviceInputCurrent"])
        unit_power_kw = self._read_scaled_value(SENSOR_REGISTERS["deviceInputPower"])
        ac_voltage_v = self._read_scaled_value(SENSOR_REGISTERS["acInputVoltage"])
        ac_current_a = self._read_scaled_value(SENSOR_REGISTERS["acInputCurrent"])  # kalibratie al toegepast

        if unit_power_kw > 0:
            power_source: PowerSource = "unit-direct"
            input_power_kw = unit_power_kw
            input_voltage_v = unit_voltage_v if unit_voltage_v > 0 else ac_voltage_v
            input_current_a = unit_current_a if unit_current_a > 0 else ac_current_a
            derived_power_kw = unit_power_kw
        elif unit_voltage_v > 0 and unit_current_a > 0:
            power_source = "unit-derived"
            input_voltage_v, input_current_a = unit_voltage_v, unit_current_a
            derived_power_kw = (unit_voltage_v * unit_current_a) / 1000
            input_power_kw = derived_power_kw
        elif ac_voltage_v > 0 and ac_current_a > 0:
            power_source = "ac-derived"
            input_voltage_v, input_current_a = ac_voltage_v, ac_current_a
            derived_power_kw = (ac_voltage_v * ac_current_a) / 1000
            input_power_kw = derived_power_kw
        else:
            power_source = "none"
            input_power_kw = input_voltage_v = input_current_a = derived_power_kw = 0

        return PowerSnapshot(
            inputPowerKw=js_to_fixed(input_power_kw, 3),
            inputCurrentA=js_to_fixed(input_current_a, 2),
            inputVoltageV=js_to_fixed(input_voltage_v, 1),
            totalEnergyKwh=self.tcp.u16(SENSOR_REGISTERS["totalEnergyConsumption"]["address"]),
            derivedPowerKw=js_to_fixed(derived_power_kw, 3),
            acVoltageV=js_to_fixed(ac_voltage_v, 1),
            acCurrentA=js_to_fixed(ac_current_a, 2),
            powerSource=power_source,
        )

    @staticmethod
    def _first_positive(*values: float) -> float:
        return next((v for v in values if math.isfinite(v) and v > 0), 0)

    def _build_cop(self) -> CopSnapshot:
        inlet_temp = self._read_scaled_value(SENSOR_REGISTERS["waterInletTempT6"], True)
        outlet_temp = self._read_scaled_value(SENSOR_REGISTERS["waterOutletTempT7"], True)
        ambient_temp = self._read_scaled_value(SENSOR_REGISTERS["ambientTempT1"], True)
        delta_t = outlet_temp - inlet_temp

        raw_flow = self.tcp.u16(SENSOR_REGISTERS["waterFlow"]["address"])
        register_flow = raw_flow if raw_flow > 0 else 0
        flow = (self.external_flow_lpm if self.external_flow_lpm is not None and self.external_flow_lpm > 0
                else register_flow)
        thermal_power_kw = abs(delta_t) * flow * WATER_THERMAL_FACTOR

        power = self._build_power()
        electrical_power_kw = 0.0
        if power.inputPowerKw > MIN_COP_POWER_KW:
            electrical_power_kw = power.inputPowerKw
        elif power.derivedPowerKw > MIN_COP_POWER_KW:
            electrical_power_kw = power.derivedPowerKw

        base = {
            "thermalPowerKw": js_to_fixed(thermal_power_kw, 3),
            "electricalPowerKw": js_to_fixed(electrical_power_kw, 3),
            "deltaTc": js_to_fixed(delta_t, 1),
            "flowLpm": flow,
            "ambientTempC": ambient_temp,
        }
        if electrical_power_kw < MIN_COP_POWER_KW:
            return CopSnapshot(**base, cop=0, valid=False,
                               reason="Elektrisch vermogen niet beschikbaar (0x005C=0). Externe kWh meter aanbevolen.")
        if delta_t < MIN_COP_DELTA_T_C:
            return CopSnapshot(**base, cop=0, valid=False,
                               reason=f"ΔT={js_to_fixed_str(delta_t, 1)}°C < {MIN_COP_DELTA_T_C}°C — compressor inactief.")
        return CopSnapshot(**base, cop=js_to_fixed(min(thermal_power_kw / electrical_power_kw, MAX_VALID_COP), 2),
                           valid=True)

    def _build_version(self) -> VersionSnapshot:
        def opt(address: int) -> int | None:
            return self.tcp.u16(address) if self.tcp.has(address) else None

        program_version_raw = opt(VERSION_REGISTERS["programVersion"]["address"])
        protocol_version = opt(VERSION_REGISTERS["protocolVersion"]["address"])
        return VersionSnapshot(
            programVersionRaw=program_version_raw,
            programVersion=format_packed_version(program_version_raw),
            deviceToolingNo=opt(SENSOR_REGISTERS["deviceToolingNo"]["address"]),
            productType=opt(VERSION_REGISTERS["productType"]["address"]),
            productTypeId=opt(VERSION_REGISTERS["productTypeId"]["address"]),
            protocolVersion=protocol_version,
            protocolVersionFormatted=format_packed_version(protocol_version) if protocol_version is not None else None,
        )

    def _build_sensors(self) -> dict[str, SensorValue]:
        sensors: dict[str, SensorValue] = {}
        for key, definition, signed in SENSOR_DESCRIPTORS:
            if not self.tcp.has(definition["address"]):
                continue
            sensors[key] = SensorValue(
                address=definition["address"],
                raw=self._read_raw_value(definition, signed),
                value=self._read_scaled_value(definition, signed),
                unit=definition.get("unit") or "",
                label=definition["name"],
            )
        return sensors

    def _build_diy(self) -> DiyHeatingCurve | None:
        l27 = L_PARAMETERS["L27_heatingLowTempCurveDIY"]["address"]
        if not self.tcp.has(l27):
            return None
        active = self.tcp.u16(l27) == 0
        slope_k = self.tcp.s16(L_PARAMETERS["L28_heatingCurveCoeffK"]["address"]) / 10
        intercept_b = self.tcp.u16(L_PARAMETERS["L29_heatingCurveConstantB"]["address"])
        return DiyHeatingCurve(active=active, slopeK=slope_k, interceptB=intercept_b,
                               calcSetpoint=lambda ambient_c: calculate_diy_curve_temp(slope_k, intercept_b, ambient_c))

    def _check_faults(self, current_faults: list[str]) -> None:
        previous = set(self.last_faults)
        newly_active = [f for f in current_faults if f not in previous]
        if newly_active:
            self.emit("fault", current_faults)
        elif self.last_faults and not current_faults:
            self.emit("fault-cleared")
        self.last_faults = current_faults

    def _read_raw_value(self, definition: dict, signed: bool = False) -> int:
        return self.tcp.s16(definition["address"]) if signed else self.tcp.u16(definition["address"])

    @property
    def active_temperature_scale(self) -> TemperatureRegisterScale:
        return self.temperature_register_scale

    def _read_scaled_value(self, definition: dict, signed: bool = False) -> float:
        raw = self._read_raw_value(definition, signed)
        value = scale_register_value(definition["address"], raw, self.temperature_register_scale,
                                     definition.get("multiply", 1))
        if definition.get("calibrationCurve"):
            value = interpolate_calibration(value, list(definition["calibrationCurve"]))
        return value

    async def _write_named_coil(self, definition: dict, state: bool) -> None:
        # Expliciet weigeren als het ONCE-blok nog niet gelezen is
        pv_address = VERSION_REGISTERS["protocolVersion"]["address"]
        if not self.tcp.has(pv_address):
            raise PermissionError("Coil write geweigerd: protocol version nog niet gelezen (ONCE-blok ontbreekt).")
        protocol_version = self.tcp.u16(pv_address)
        if not protocol_supports_coils(protocol_version):
            raise PermissionError(f"FC05 coil vereist protocol >= 130, huidig: {protocol_version}.")
        await self.tcp.write_single_coil(definition["address"], state)
