"""Port van lib/aurora3/protocol/adlar3-modbus-service.ts — Adlar Castra Aurora III, Modbus Service.

De Aurora III leest sensoren en status met FC04 (input registers) en schrijft instelwaarden met FC03/FC06 (holding
registers). Schrijfacties die in de registerkaart als risico voor hardwareverificatie gemarkeerd zijn, blokkeert deze
service bewust. Veldnamen van de momentopnamen zijn die van de hoofdrepo.
"""
# ruff: noqa: N815 — veldnamen zoals in de hoofdrepo
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from ...modbus.protocol.modbus_tcp_service import AdaptivePolling
from ...shared.adaptive.setpoint_range import WaterTempLimits, plausible_heating_limits
from ...shared.js_compat import js_round, js_str, js_to_fixed, js_to_fixed_str, js_truthy
from ...shared.node_compat import EventEmitter, TimerProvider, now_ms
from .adlar3_modbus_registers import (
    CONFIG_REGISTERS,
    CONTROL_REGISTERS,
    EFFECTIVE_MODE_BITS,
    FUNCTION_A_BITS,
    LIMIT_REGISTERS,
    REFRIGERANT_R290,
    SENSOR_REGISTERS,
    STATUS_BITS,
    HvacMode,
    SilentMode,
    ZoneControl,
    decode_code_bits,
    decode_s16,
    decode_silent_mode,
    encode_silent_mode,
    set_bit_flag,
    status_bit_set,
)
from .modbus_runtime_service import DeviceFeature
from .modbus_tcp_service import (
    ModbusResponseStats,
    ModbusTcpConfig,
    ModbusTcpService,
    PollBlock,
    PollGroup,
    RegisterChangeEntry,
    RegisterChangeLogMode,
)

TemperatureRegisterScale = Literal["x10"]

TEMP_MULTIPLY = 0.1
MIN_COP_POWER_KW = 0.10
MIN_COP_DELTA_T_C = 0.5
# Onder dit debiet is het thermisch vermogen uit ΔT niet zinvol (uitgebreide HA-YAML: 0,3 m³/h).
MIN_THERMAL_FLOW_M3H = 0.3
# Plausibel venster voor de limietregisters 10–31 voordat ze een schrijfactie begrenzen.
LIMIT_PLAUSIBLE_MIN_C = -30
LIMIT_PLAUSIBLE_MAX_C = 100
MAX_VALID_COP = 15.0


def _block(start: int, count: int, label: str, fc: str, optional: bool = False) -> PollBlock:
    block: PollBlock = {"start": start, "count": count, "label": label, "fc": fc}  # type: ignore[typeddict-item]
    if optional:
        block["optional"] = True
    return block


ADLAR3_POLL_SUPERFAST_DEF = {
    "name": "superfast", "interval": 5_000,
    "reads": [
        _block(38, 2, "AIII status 3-38..3-39", "input"),
        _block(42, 2, "AIII return/supply temps 3-42..3-43", "input"),
        _block(64, 1, "AIII water flow 3-64", "input"),
        _block(79, 1, "AIII compressor actual freq 3-79", "input"),
    ],
}

ADLAR3_POLL_FAST_DEF = {
    "name": "fast", "interval": 10_000,
    "reads": [
        _block(40, 17, "AIII temperatures 3-40..3-56", "input"),
        _block(62, 3, "AIII pump/flow 3-62..3-64", "input"),
        _block(70, 10, "AIII compressor/electric 3-70..3-79", "input"),
        _block(80, 2, "AIII outputs 3-80..3-81", "input"),
    ],
}

ADLAR3_POLL_MEDIUM_DEF = {
    "name": "medium", "interval": 30_000,
    "reads": [
        _block(9, 1, "AIII effective mode 3-9", "input", optional=True),
        _block(60, 2, "AIII pressures 3-60..3-61", "input", optional=True),
        _block(86, 18, "AIII pressure/fault/opmode 3-86..3-103", "input", optional=True),
        _block(2100, 15, "AIII controls 4-2100..4-2114", "holding"),
    ],
}

ADLAR3_POLL_SLOW_DEF = {
    "name": "slow", "interval": 300_000,
    "reads": [
        _block(10, 22, "AIII limits 3-10..3-31", "input", optional=True),
        # De stooklijnsetpoints volgen de buitentemperatuur en worden daarom hier opnieuw gelezen.
        _block(66, 4, "AIII climate curve outputs 3-66..3-69", "input", optional=True),
    ],
}

ADLAR3_POLL_ONCE_DEF = {
    "name": "once", "interval": 0,
    "reads": [
        _block(0, 10, "AIII config 3-0..3-9", "input"),
        _block(34, 4, "AIII zone terminal types 3-34..3-37", "input"),
    ],
}

# (sleutel, registerdefinitie, met teken)
SENSOR_DESCRIPTORS: tuple[tuple[str, dict, bool], ...] = (
    ("roomTemp", SENSOR_REGISTERS["roomTemperature"], True),
    ("totalOutlet", SENSOR_REGISTERS["totalLeavingWaterTemp"], True),
    ("retourTE1", SENSOR_REGISTERS["inletWaterTemp"], True),
    ("aanvoerTA", SENSOR_REGISTERS["outletWaterTemp"], True),
    ("bufferTankTemp", SENSOR_REGISTERS["bufferTankLowerTemp"], True),
    ("dhwTankTemp", SENSOR_REGISTERS["dhwTankTemp"], True),
    ("zone2Temp", SENSOR_REGISTERS["zone2MixingInletTemp"], True),
    ("outerCoilT3", SENSOR_REGISTERS["outdoorCoilTemp"], True),
    ("ambientT4", SENSOR_REGISTERS["ambientTemp"], True),
    ("suctionTH", SENSOR_REGISTERS["suctionTemp"], True),
    ("dischargeTP", SENSOR_REGISTERS["dischargeTemp"], True),
    ("pumpPwm", SENSOR_REGISTERS["pumpPwmOutput"], False),
    ("waterFlow", SENSOR_REGISTERS["waterFlow"], False),
    ("eevStep", SENSOR_REGISTERS["mainEevOpenDegree"], False),
    ("eviStep", SENSOR_REGISTERS["auxEevOpenDegree"], False),
    ("fanSpeed", SENSOR_REGISTERS["fanSpeed"], False),
    ("mainPumpState", SENSOR_REGISTERS["mainPumpStatus"], False),
    ("fourWayValveState", SENSOR_REGISTERS["fourWayValveStatus"], False),
    ("acVoltage", SENSOR_REGISTERS["acInputVoltage"], False),
    ("acCurrent", SENSOR_REGISTERS["acInputCurrent"], False),
    ("compPhaseI", SENSOR_REGISTERS["compressorCurrent"], False),
    ("compTargetFreq", SENSOR_REGISTERS["compressorTargetFreq"], False),
    ("compRunningFreq", SENSOR_REGISTERS["compressorRunningFreq"], False),
    ("highPressure", SENSOR_REGISTERS["highPressure"], False),
    ("lowPressure", SENSOR_REGISTERS["lowPressure"], False),
)


@dataclass
class SensorValue:
    address: int
    raw: int
    value: float
    unit: str
    label: str
    # Snelste poll-groep die dit register leest, bijv. 'fast'.
    pollGroup: str


@dataclass
class StatusSnapshot:
    running: bool
    waiting: bool
    defrosting: bool
    antifreeze: bool
    sterilization: bool
    compressorOn: bool
    # Reg 9 bit 2: de unit verwarmt nu tapwater.
    dhwActive: bool
    oilReturn: bool
    activeFaults: list[str]


@dataclass
class ControlSnapshot:
    # Ruimteverwarming/-koeling aan: Reg 2101 ≠ 0 (valt terug op Reg 2100 ≠ 0 zolang 2101 niet gelezen is).
    on: bool
    # Ruwe waarde van Reg 2101, zie ZoneControl.
    zoneControl: int
    mode: int
    modeName: str
    heatingSetpointC: float
    coolingSetpointC: float
    dhwSetpointC: float
    # Toegestaan tapwaterbereik: actieve limieten Reg 15..14 als plausibel, anders het vaste bereik.
    dhwSetpointRange: dict
    floorSetpointC: float
    # Verwarmingsgrenzen zone 1, Reg 13..12; None als niet gelezen of niet plausibel.
    heatingLimits: WaterTempLimits | None
    # Stooklijnsetpoint verwarming zone 1, Reg 67 (schaal niet geverifieerd); None als niet gelezen.
    curveHeatingSetpointC: float | None
    # Reg 2102 = 1.
    dhwEnabled: bool
    # Reg 2103 bits 4-5, zie SilentMode.
    silentMode: int
    # Stille modus niveau 2 alleen voor R290-units (Reg 7); False zolang Reg 7 onbekend is.
    silentLevel2Allowed: bool
    # Reg 2103 bit 3.
    backupHeaterForced: bool
    # Reg 2103 bit 6.
    disinfectionEnabled: bool


@dataclass
class PowerSnapshot:
    inputCurrentA: float
    inputVoltageV: float
    derivedPowerKw: float


@dataclass
class CopSnapshot:
    # Geleverd verwarmings- of koelvermogen; 0 bij stilstand, ontdooien of te laag debiet.
    thermalPowerKw: float
    thermalMode: Literal["heating", "cooling", "idle"]
    electricalPowerKw: float
    cop: float
    deltaTc: float
    flowLpm: float
    ambientTempC: float
    valid: bool
    reason: str | None = None


@dataclass
class DiyHeatingCurve:
    active: bool
    slopeK: float
    interceptB: float
    calcSetpoint: Callable[[float], float]


@dataclass
class DiagnosticsSnapshot:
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
    sensors: dict[str, SensorValue]
    diy: DiyHeatingCurve | None = None
    diagnostics: DiagnosticsSnapshot | None = None


@dataclass
class Adlar3ModbusConfig:
    transport: ModbusTcpConfig
    timerProvider: TimerProvider | None = None


SetpointType = Literal["heating", "cooling", "dhw", "floor", "indoor"]

SETPOINT_DEFINITIONS: dict[str, dict] = {
    "heating": CONTROL_REGISTERS["zone1HeatingSetTemp"],
    "cooling": CONTROL_REGISTERS["zone1CoolingSetTemp"],
    "dhw": CONTROL_REGISTERS["dhwSetTemp"],
    "indoor": CONTROL_REGISTERS["roomTempSetTemp"],
}

# Alle poll-groepen, snelste eerst. Eén bron voor de runtime en de dashboards.
ADLAR3_POLL_GROUP_DEFINITIONS: tuple[dict, ...] = (
    ADLAR3_POLL_SUPERFAST_DEF,
    ADLAR3_POLL_FAST_DEF,
    ADLAR3_POLL_MEDIUM_DEF,
    ADLAR3_POLL_SLOW_DEF,
    ADLAR3_POLL_ONCE_DEF,
)


def poll_groups_for_address(address: int, fc: Literal["input", "holding"]) -> list[str]:
    """Namen van de poll-groepen die ``address`` met functiecode ``fc`` lezen, snelste eerst."""
    return [group["name"] for group in ADLAR3_POLL_GROUP_DEFINITIONS
            if any(read.get("fc", "holding") == fc and read["start"] <= address < read["start"] + read["count"]
                   for read in group["reads"])]


# Setpointtypen waarvan het schrijfbereik de actieve limietregisters van de regelaar volgt.
DYNAMIC_LIMITS: dict[str, dict[str, int]] = {
    "dhw": {"upper": LIMIT_REGISTERS["dhwUpperLimit"]["address"], "lower": LIMIT_REGISTERS["dhwLowerLimit"]["address"]},
    "indoor": {"upper": LIMIT_REGISTERS["roomTempUpperLimit"]["address"],
               "lower": LIMIT_REGISTERS["roomTempLowerLimit"]["address"]},
}


def to_runtime_poll_group(definition: dict, extra_blocks: tuple[PollBlock, ...] = ()) -> PollGroup:
    return PollGroup(
        name=definition["name"], intervalMs=definition["interval"],
        blocks=[dict(b) for b in extra_blocks] + [dict(b) for b in definition["reads"]],  # type: ignore[misc]
    )


ADLAR3_POLL_SUPERFAST = to_runtime_poll_group(ADLAR3_POLL_SUPERFAST_DEF)
ADLAR3_POLL_FAST = to_runtime_poll_group(ADLAR3_POLL_FAST_DEF)
ADLAR3_POLL_MEDIUM = to_runtime_poll_group(ADLAR3_POLL_MEDIUM_DEF)
ADLAR3_POLL_SLOW = to_runtime_poll_group(ADLAR3_POLL_SLOW_DEF)
ADLAR3_POLL_ONCE = to_runtime_poll_group(ADLAR3_POLL_ONCE_DEF)


def mode_name(mode: int) -> str:
    if mode in (HvacMode["Off"], HvacMode["Cool"], HvacMode["Heat"], HvacMode["Auto"]):
        return HvacMode[mode]
    return f"Mode({mode})"


def assert_range(definition: dict, value: float) -> None:
    unit = definition.get("unit") or ""
    if definition.get("min") is not None and value < definition["min"]:
        raise ValueError(f"{definition['name']} {js_str(value)}{unit} buiten bereik >= {js_str(definition['min'])}{unit}")
    if definition.get("max") is not None and value > definition["max"]:
        raise ValueError(f"{definition['name']} {js_str(value)}{unit} buiten bereik <= {js_str(definition['max'])}{unit}")


def encode_temperature_raw(temp_c: float) -> int:
    return js_round(temp_c * 10)


def clone_poll_group(group: PollGroup, interval_ms: int) -> PollGroup:
    return PollGroup(name=group.name, intervalMs=interval_ms, blocks=[dict(b) for b in group.blocks])  # type: ignore[misc]


ERROR_CODE_REGISTERS = tuple(SENSOR_REGISTERS[f"errorCodes_E{lo:02d}_E{lo + 15:02d}"] for lo in range(1, 97, 16))
PROTECTION_CODE_REGISTERS = tuple(SENSOR_REGISTERS[f"protectionCodes_P{lo:02d}_P{lo + 15:02d}"]
                                  for lo in range(1, 97, 16))


class Adlar3ModbusService(EventEmitter):
    def __init__(self, config: Adlar3ModbusConfig) -> None:
        super().__init__()
        self.external_flow_lpm: float | None = None
        self.last_faults: list[str] = []
        self.has_base_snapshot = False
        # Laatste waarde ≠ 0 van Reg 2101; teruggezet bij weer inschakelen.
        self.last_zone_control_on: int | None = None

        transport = config.transport
        transport.timerProvider = config.timerProvider
        self.tcp = ModbusTcpService(transport)

        self.tcp.on("disconnected", lambda reason: self.emit("disconnected", reason))
        self.tcp.on("reconnecting", lambda attempt, delay_ms: self.emit("reconnecting", attempt, delay_ms))
        self.tcp.on("error", lambda err, ctx: self.emit("error", err, ctx))
        self.tcp.on("connected", lambda: self.emit("connected"))

        def on_poll_complete(group_name: str) -> None:
            if group_name == ADLAR3_POLL_FAST.name:
                self.has_base_snapshot = True
                snapshot = self._build_snapshot("fast")
                self.emit("data", snapshot)
                self._check_faults(snapshot.status.activeFaults)
            elif group_name == ADLAR3_POLL_SUPERFAST.name:
                if self.has_base_snapshot:
                    snapshot = self._build_snapshot("superfast")
                    self.emit("data", snapshot)
                    self._check_faults(snapshot.status.activeFaults)
            else:
                self.emit("poll-group-succeeded", group_name)
                self._emit_medium_snapshot(group_name)

        def on_poll_partial(group_name: str) -> None:
            if group_name != ADLAR3_POLL_FAST.name:
                self.emit("poll-group-succeeded", group_name)
                self._emit_medium_snapshot(group_name)

        self.tcp.on("poll-complete", on_poll_complete)
        self.tcp.on("poll-partial", on_poll_partial)

    def _emit_medium_snapshot(self, group_name: str) -> None:
        """Instellingen (4-2100..2114), storingen (3-90..101) en de effectieve modus (3-9) leest alleen de
        medium-groep. Een 'medium'-momentopname laat het apparaat die waarden overnemen."""
        if group_name != ADLAR3_POLL_MEDIUM.name or not self.has_base_snapshot:
            return
        snapshot = self._build_snapshot("medium")
        self.emit("data", snapshot)
        self._check_faults(snapshot.status.activeFaults)

    @property
    def connected(self) -> bool:
        return self.tcp.connected

    @property
    def stats(self):
        return self.tcp.stats

    @property
    def active_temperature_scale(self) -> TemperatureRegisterScale:
        return "x10"

    async def connect(self) -> None:
        await self.tcp.connect()

    def start_polling(self, superfast: int | None = None, superfastAdaptive: bool | None = None,  # noqa: N803
                      superfastAdaptiveMs: int | None = None, fast: int | None = None,  # noqa: N803
                      medium: int | None = None, slow: int | None = None, staggerMs: int | None = None) -> None:  # noqa: N803
        self.has_base_snapshot = False
        superfast_interval = superfast if superfast is not None else ADLAR3_POLL_SUPERFAST.intervalMs
        superfast_group = clone_poll_group(ADLAR3_POLL_SUPERFAST, superfast_interval)
        superfast_group.adaptive = AdaptivePolling(
            enabled=superfastAdaptive if superfastAdaptive is not None else True,
            activeIntervalMs=superfastAdaptiveMs if superfastAdaptiveMs is not None else 2_000,
            idleIntervalMs=superfast_interval,
        )
        self.tcp.start_polling([
            clone_poll_group(ADLAR3_POLL_ONCE, ADLAR3_POLL_ONCE.intervalMs),
            superfast_group,
            clone_poll_group(ADLAR3_POLL_FAST, fast if fast is not None else ADLAR3_POLL_FAST.intervalMs),
            clone_poll_group(ADLAR3_POLL_MEDIUM, medium if medium is not None else ADLAR3_POLL_MEDIUM.intervalMs),
            clone_poll_group(ADLAR3_POLL_SLOW, slow if slow is not None else ADLAR3_POLL_SLOW.intervalMs),
        ], staggerMs if staggerMs is not None else 0)

    def stop_polling(self) -> None:
        self.tcp.stop_polling()

    async def disconnect(self) -> None:
        await self.tcp.disconnect()

    async def destroy(self) -> None:
        self.remove_all_listeners()
        await self.tcp.destroy()

    def get_snapshot(self) -> DataSnapshot:
        return self._build_snapshot("manual")

    def get_register_cache(self) -> dict[int, int]:
        return self.tcp.get_register_cache()

    async def read_register(self, addr: int) -> int:
        await self.tcp.read_holding_registers(addr, 1, "expert-read")
        return self.tcp.s16(addr)

    async def read_input_register(self, addr: int) -> int:
        await self.tcp.read_input_registers(addr, 1, "expert-read")
        return self.tcp.s16(addr)

    async def read_coil(self, *_args) -> int:
        raise RuntimeError("Aurora III ondersteunt geen bekende coil-acties in deze app.")

    async def write_register(self, addr: int, value: int) -> None:
        if addr == CONTROL_REGISTERS["zone1AutoHeatingSetTemp"]["address"]:
            raise RuntimeError("Schrijven naar Aurora III register 2109 is geblokkeerd: schaalfactor is nog niet "
                               "hardware-bevestigd.")
        for type_, definition in SETPOINT_DEFINITIONS.items():
            if definition["address"] == addr and type_ in DYNAMIC_LIMITS:
                self._assert_setpoint_allowed(type_, definition, decode_s16(value & 0xFFFF) * TEMP_MULTIPLY)
        await self.tcp.write_single_register(addr, value)

    async def write_coil(self, *_args) -> None:
        raise RuntimeError("Aurora III ondersteunt geen bekende coil-acties in deze app.")

    async def set_main_switch(self, value: bool) -> None:
        """Ruimteverwarming/-koeling aan/uit via zoneregeling Reg 2101.

        Uit schrijft 0; aan zet de laatste waarde ≠ 0 terug, of zone 1 / beide zones afhankelijk van Reg 2. Het
        apparaat roept dit alleen aan als de instelling experimental_zone_onoff aan staat.
        """
        addr = CONTROL_REGISTERS["hvacZoneControlMode"]["address"]
        if not value:
            await self.tcp.write_single_register(addr, ZoneControl["AllOff"])
            return
        two_zones = self.tcp.u16(CONFIG_REGISTERS["zoneControlModeWithoutThermostat"]["address"]) == 1
        if self.last_zone_control_on is not None:
            on_value = self.last_zone_control_on
        else:
            on_value = ZoneControl["AllOn"] if two_zones else ZoneControl["Zone1On"]
        await self.tcp.write_single_register(addr, on_value)

    async def set_feature(self, feature: DeviceFeature, value: float) -> None:
        if feature == "dhw_enabled":
            await self.tcp.write_single_register(CONTROL_REGISTERS["dhwOnOff"]["address"], 1 if js_truthy(value) else 0)
            return
        if feature == "silent_mode":
            if value not in (SilentMode["Off"], SilentMode["Level1"], SilentMode["Level2"]):
                raise ValueError(f"Aurora III stille modus {js_str(value)} is niet vrijgegeven voor schrijven.")
            if value == SilentMode["Level2"] and not self._is_r290():
                raise ValueError("Stille modus niveau 2 is alleen beschikbaar voor R290-warmtepompen (register 3-7).")
            await self._update_function_a(lambda raw: encode_silent_mode(raw, int(value)))
            return
        if feature == "backup_heater_forced":
            await self._update_function_a(
                lambda raw: set_bit_flag(raw, FUNCTION_A_BITS["FORCED_BACKUP_HEATER"], value != 0))
            return
        raise ValueError(f"Onbekende Aurora III functie: {feature}")

    def _is_r290(self) -> bool:
        """Reg 7 meldt R290-koudemiddel. Onbekend (nog niet gelezen) telt als geen R290."""
        addr = CONFIG_REGISTERS["refrigerantType"]["address"]
        return self.tcp.has(addr) and self.tcp.u16(addr) == REFRIGERANT_R290

    async def _update_function_a(self, update: Callable[[int], int]) -> None:
        """Lezen-wijzigen-schrijven van Reg 2103: altijd eerst opnieuw lezen, zodat bits die op de unit veranderd
        zijn behouden blijven."""
        addr = CONTROL_REGISTERS["additionalFunctionA"]["address"]
        await self.tcp.read_holding_registers(addr, 1, "expert-read")
        current = self.tcp.u16(addr)
        next_value = update(current)
        if next_value != current:
            await self.tcp.write_single_register(addr, next_value)

    async def set_mode(self, mode: int) -> None:
        if mode not in (HvacMode["Cool"], HvacMode["Heat"], HvacMode["Auto"]):
            raise ValueError(f"Aurora III mode {mode} is niet vrijgegeven voor schrijven.")
        await self.tcp.write_single_register(CONTROL_REGISTERS["hvacMode"]["address"], mode)

    async def set_temperature(self, type_: SetpointType, temp_c: float) -> None:
        definition = SETPOINT_DEFINITIONS.get(type_)
        if not definition:
            raise ValueError(f"Aurora III setpoint '{type_}' is niet beschikbaar of niet veilig vrijgegeven.")
        self._assert_setpoint_allowed(type_, definition, temp_c)
        await self.tcp.write_single_register(definition["address"], encode_temperature_raw(temp_c))

    def _assert_setpoint_allowed(self, type_: str, definition: dict, temp_c: float) -> None:
        """Begrens een setpoint met de actieve limieten van de regelaar (Reg 14/15 voor tapwater, 30/31 voor de
        kamer) als die gelezen en plausibel zijn; anders met het vaste registerbereik."""
        limits = self._active_limits(type_)
        if not limits:
            assert_range(definition, temp_c)
            return
        if temp_c < limits["min"] or temp_c > limits["max"]:
            unit = definition.get("unit") or ""
            raise ValueError(f"{definition['name']} {js_str(temp_c)}{unit} buiten actief bereik "
                             f"{js_str(limits['min'])}–{js_str(limits['max'])}{unit} (limietregisters warmtepomp)")

    def _active_limits(self, type_: str) -> dict | None:
        regs = DYNAMIC_LIMITS.get(type_)
        if not regs or not self.tcp.has(regs["upper"]) or not self.tcp.has(regs["lower"]):
            return None
        max_c = decode_s16(self.tcp.u16(regs["upper"])) * TEMP_MULTIPLY
        min_c = decode_s16(self.tcp.u16(regs["lower"])) * TEMP_MULTIPLY
        plausible = min_c < max_c and min_c >= LIMIT_PLAUSIBLE_MIN_C and max_c <= LIMIT_PLAUSIBLE_MAX_C
        return {"min": js_to_fixed(min_c, 1), "max": js_to_fixed(max_c, 1)} if plausible else None

    def _heating_limits(self) -> WaterTempLimits | None:
        """Verwarmingsgrenzen zone 1 (Reg 13..12): buitengrens voor het adaptieve advies, niet voor schrijven."""
        upper = LIMIT_REGISTERS["zone1HeatingUpperLimit"]["address"]
        lower = LIMIT_REGISTERS["zone1HeatingLowerLimit"]["address"]
        if not self.tcp.has(upper) or not self.tcp.has(lower):
            return None
        return plausible_heating_limits(decode_s16(self.tcp.u16(lower)) * TEMP_MULTIPLY,
                                        decode_s16(self.tcp.u16(upper)) * TEMP_MULTIPLY)

    def set_external_flow(self, lpm: float | None) -> None:
        self.external_flow_lpm = lpm

    def get_change_log(self, mode: RegisterChangeLogMode = "poll") -> dict[int, RegisterChangeEntry]:
        return self.tcp.get_change_log(mode)

    def get_response_stats(self) -> ModbusResponseStats:
        return self.tcp.get_response_stats()

    def _build_snapshot(self, source_poll_group: SourcePollGroup | None = None) -> DataSnapshot:
        return DataSnapshot(
            ts=now_ms(), sourcePollGroup=source_poll_group, status=self._build_status(),
            control=self._build_control(), power=self._build_power(), cop=self._build_cop(),
            sensors=self._build_sensors(),
        )

    def _build_status(self) -> StatusSnapshot:
        reg38 = self.tcp.u16(SENSOR_REGISTERS["systemStatus"]["address"])
        comp_freq = self._read_scaled_value(SENSOR_REGISTERS["compressorRunningFreq"])
        active_faults = self._decode_faults()
        return StatusSnapshot(
            running=comp_freq > 0 or self.tcp.u16(SENSOR_REGISTERS["mainPumpStatus"]["address"]) == 1,
            waiting=comp_freq == 0 and self.tcp.has(SENSOR_REGISTERS["systemStatus"]["address"]),
            defrosting=status_bit_set(reg38, STATUS_BITS["DEFROST"]),
            antifreeze=status_bit_set(reg38, STATUS_BITS["ANTI_FREEZING"]),
            sterilization=status_bit_set(reg38, STATUS_BITS["DISINFECTION"]),
            compressorOn=comp_freq > 0,
            dhwActive=(self.tcp.u16(CONFIG_REGISTERS["effectiveMode"]["address"]) & EFFECTIVE_MODE_BITS["DHW"]) != 0,
            oilReturn=status_bit_set(reg38, STATUS_BITS["OIL_RETURN"]),
            activeFaults=active_faults,
        )

    def _build_control(self) -> ControlSnapshot:
        mode = self.tcp.u16(CONTROL_REGISTERS["hvacMode"]["address"])
        zone_addr = CONTROL_REGISTERS["hvacZoneControlMode"]["address"]
        zone_control = self.tcp.u16(zone_addr)
        if zone_control != ZoneControl["AllOff"]:
            self.last_zone_control_on = zone_control
        function_a = self.tcp.u16(CONTROL_REGISTERS["additionalFunctionA"]["address"])
        dhw_def = CONTROL_REGISTERS["dhwSetTemp"]
        curve_def = SENSOR_REGISTERS["zone1CurveHeatingSetTemp"]
        return ControlSnapshot(
            on=zone_control != ZoneControl["AllOff"] if self.tcp.has(zone_addr) else mode != HvacMode["Off"],
            zoneControl=zone_control,
            mode=mode,
            modeName=mode_name(mode),
            heatingSetpointC=self._read_scaled_value(CONTROL_REGISTERS["zone1HeatingSetTemp"], True),
            coolingSetpointC=self._read_scaled_value(CONTROL_REGISTERS["zone1CoolingSetTemp"], True),
            dhwSetpointC=self._read_scaled_value(dhw_def, True),
            dhwSetpointRange=self._active_limits("dhw") or {
                "min": dhw_def.get("min") if dhw_def.get("min") is not None else 0,
                "max": dhw_def.get("max") if dhw_def.get("max") is not None else 0,
            },
            floorSetpointC=self._read_scaled_value(CONTROL_REGISTERS["roomTempSetTemp"], True),
            heatingLimits=self._heating_limits(),
            curveHeatingSetpointC=(self._read_scaled_value(curve_def, True)
                                   if self.tcp.has(curve_def["address"]) else None),
            dhwEnabled=self.tcp.u16(CONTROL_REGISTERS["dhwOnOff"]["address"]) == 1,
            silentMode=decode_silent_mode(function_a),
            silentLevel2Allowed=self._is_r290(),
            backupHeaterForced=(function_a & FUNCTION_A_BITS["FORCED_BACKUP_HEATER"]) != 0,
            disinfectionEnabled=(function_a & FUNCTION_A_BITS["DISINFECTION_ENABLED"]) != 0,
        )

    def _build_power(self) -> PowerSnapshot:
        input_voltage_v = self._read_scaled_value(SENSOR_REGISTERS["acInputVoltage"])
        input_current_a = self._read_scaled_value(SENSOR_REGISTERS["acInputCurrent"])
        return PowerSnapshot(inputCurrentA=input_current_a, inputVoltageV=input_voltage_v,
                             derivedPowerKw=(input_voltage_v * input_current_a) / 1000)

    def _build_cop(self) -> CopSnapshot:
        aanvoer_temp = self._read_scaled_value(SENSOR_REGISTERS["outletWaterTemp"], True)
        retour_temp = self._read_scaled_value(SENSOR_REGISTERS["inletWaterTemp"], True)
        ambient_temp = self._read_scaled_value(SENSOR_REGISTERS["ambientTemp"], True)
        delta_t = aanvoer_temp - retour_temp
        internal_flow_m3h = self._read_scaled_value(SENSOR_REGISTERS["waterFlow"])
        flow_m3h = ((self.external_flow_lpm * 60) / 1000
                    if self.external_flow_lpm is not None and self.external_flow_lpm > 0 else internal_flow_m3h)
        compressor_on = self._read_scaled_value(SENSOR_REGISTERS["compressorRunningFreq"]) > 0
        defrosting = status_bit_set(self.tcp.u16(SENSOR_REGISTERS["systemStatus"]["address"]), STATUS_BITS["DEFROST"])
        exchanging = compressor_on and not defrosting and flow_m3h >= MIN_THERMAL_FLOW_M3H
        thermal_mode: Literal["heating", "cooling", "idle"] = "idle"
        if exchanging and delta_t >= MIN_COP_DELTA_T_C:
            thermal_mode = "heating"
        elif exchanging and delta_t <= -MIN_COP_DELTA_T_C:
            thermal_mode = "cooling"
        thermal_power_kw = 0 if thermal_mode == "idle" else abs(delta_t) * flow_m3h * 1.163
        power = self._build_power()
        electrical_power_kw = power.derivedPowerKw

        def snap(cop: float, valid: bool, reason: str | None = None) -> CopSnapshot:
            return CopSnapshot(
                thermalPowerKw=js_to_fixed(thermal_power_kw, 3), thermalMode=thermal_mode,
                electricalPowerKw=js_to_fixed(electrical_power_kw, 3), cop=cop,
                deltaTc=js_to_fixed(delta_t, 1), flowLpm=js_to_fixed((flow_m3h * 1000) / 60, 2),
                ambientTempC=ambient_temp, valid=valid, reason=reason,
            )

        if compressor_on and (power.inputVoltageV == 0 or power.inputCurrentA == 0):
            return snap(0, False, "Registers 74/75 (AC-spanning/-stroom) geven 0 terwijl de compressor draait; "
                                  "gebruik een externe vermogensmeting.")
        if electrical_power_kw < MIN_COP_POWER_KW:
            return snap(0, False, "Elektrisch vermogen niet beschikbaar of te laag.")
        if defrosting:
            return snap(0, False, "Ontdooicyclus actief.")
        if flow_m3h < MIN_THERMAL_FLOW_M3H:
            return snap(0, False, f"Flow {js_to_fixed_str(flow_m3h, 2)} m³/h < {js_str(MIN_THERMAL_FLOW_M3H)} m³/h.")
        if thermal_mode != "heating":
            return snap(0, False, f"ΔT={js_to_fixed_str(delta_t, 1)}°C < {js_str(MIN_COP_DELTA_T_C)}°C.")
        return snap(js_to_fixed(min(thermal_power_kw / electrical_power_kw, MAX_VALID_COP), 2), True)

    def _build_sensors(self) -> dict[str, SensorValue]:
        sensors: dict[str, SensorValue] = {}
        for key, definition, signed in SENSOR_DESCRIPTORS:
            if not self.tcp.has(definition["address"]):
                continue
            groups = poll_groups_for_address(definition["address"], "input")
            sensors[key] = SensorValue(
                address=definition["address"], raw=self._read_raw_value(definition, signed),
                value=self._read_scaled_value(definition, signed), unit=definition.get("unit") or "",
                label=definition["name"], pollGroup=groups[0] if groups else "manual",
            )
        return sensors

    def _decode_faults(self) -> list[str]:
        """Storings- en beveiligingsregisters zijn bitvelden: bit n van het k-de register is code k*16+n+1."""
        def words(defs: tuple[dict, ...]) -> list[int]:
            return [self.tcp.u16(d["address"]) for d in defs]
        return [*decode_code_bits("E", words(ERROR_CODE_REGISTERS)),
                *decode_code_bits("P", words(PROTECTION_CODE_REGISTERS))]

    def _check_faults(self, current_faults: list[str]) -> None:
        previous_faults = set(self.last_faults)
        newly_active = [fault for fault in current_faults if fault not in previous_faults]
        if newly_active:
            self.emit("fault", current_faults)
        elif self.last_faults and not current_faults:
            self.emit("fault-cleared")
        self.last_faults = current_faults

    def _read_raw_value(self, definition: dict, signed: bool = False) -> int:
        raw = self.tcp.u16(definition["address"])
        return decode_s16(raw) if signed or definition.get("dataType") == "S16" else raw

    def _read_scaled_value(self, definition: dict, signed: bool = False) -> float:
        raw = self._read_raw_value(definition, signed)
        multiply = definition.get("multiply")
        if multiply is None:
            multiply = TEMP_MULTIPLY if definition.get("unit") == "°C" else 1
        return raw * multiply
