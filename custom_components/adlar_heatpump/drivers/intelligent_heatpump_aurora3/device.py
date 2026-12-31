"""Port van drivers/intelligent-heatpump-aurora3/device.ts: subklasse van het Modbus-device met de verschillen van de
hoofdrepo.

- De services van Aurora III (lib/aurora3) en `timeoutMs` uit de instelling `modbus_timeout_s`, die ook de
  coördinator herstart.
- Bediening: aan/uit alleen met de instelling `experimental_zone_onoff` (zoneregister 4-2101); tapwaterfunctie,
  stille modus en geforceerde bijverwarming via `set_feature` (stille modus niveau 2 alleen bij R290); bedrijfsmodus
  `adlar_mode_aurora3`. Geen stooklijnen, werkmodus en DIY-stooklijn, en geen herkomst van schrijfacties.
- De momentopname: de sensoren van Aurora III (TA, TE1, T4, T3, TH, TP), hoge en lage druk, debiet in m³/h omgezet
  naar L/min, storing en uitschakeling bij storing uit de storingsregisters (medium), de storingscodes zelf als tekst.
- Een waarschuwing, één keer per start, als registers 74/75 (spanning en stroom) 0 geven terwijl de compressor
  draait.
- Een mislukte flowtrigger is een waarschuwing.

De lees- en schrijfroutes van het dashboard zijn acties (lib/aurora3/services/register_actions.py).

Vervallen, zoals bij het Modbus-device: live-widget, de pagina's van het dashboard en zijn poort, info-instellingen, log_level, het
verwijderen van oude capabilities (`measure_temperature`, `adlar_water_flow`: de port kent geen oudere apparaten)
en de logregel met de inhoud van de store bij het starten.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from ...lib.aurora3.constants_data import DEVICE_CONSTANTS
from ...lib.aurora3.protocol.adlar3_modbus_service import DataSnapshot
from ...lib.aurora3.services.modbus_connection_service import ModbusConnectionConfig
from ...lib.aurora3.services.modbus_cop_service import ModbusCOPService
from ...lib.aurora3.services.register_actions import Aurora3RegisterActions
from ...lib.aurora3.services.service_coordinator import ServiceCoordinator
from ...lib.shared import node_compat
from ...lib.shared.adaptive.setpoint_range import (
    SETPOINT_RANGE_MIN_GAP,
    is_setpoint_range_valid,
    resolve_max_setpoint,
)
from ...lib.shared.compressor_counters import DEFAULT_MAX_GAP_MS
from ...lib.shared.services.water_heat import update_water_heat
from ..intelligent_heatpump_modbus.device import AdlarModbusDevice, _num, _or, connection_fields
from .capabilities_data import CAPABILITIES

EXTERNAL_DATA_TTL_MS = DEVICE_CONSTANTS["EXTERNAL_DATA_TTL_MS"]

# Aantal snelle polls met draaiende compressor en spanning of stroom 0 vóór de waarschuwing (≈5 min bij 10 s)
INTERNAL_POWER_ZERO_SAMPLES = 30

CONNECTION_KEYS = ("modbus_host", "modbus_port", "modbus_unit_id", "modbus_timeout_s", "poll_superfast_s",
                   "poll_superfast_adaptive", "poll_fast_s", "poll_medium_s", "poll_slow_s")


class AdlarAurora3Device(AdlarModbusDevice):
    coordinator: ServiceCoordinator | None = None

    coordinator_class = ServiceCoordinator
    cop_service_class = ModbusCOPService
    driver_compose_capabilities = [cap for cap, entry in CAPABILITIES.items() if not entry["internalPower"]]
    internal_power_capabilities = [cap for cap, entry in CAPABILITIES.items() if entry["internalPower"]]
    own_capabilities = ()  # P116 bestaat alleen op Aurora I/II
    connection_keys = CONNECTION_KEYS
    external_data_ttl_ms = EXTERNAL_DATA_TTL_MS

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.internal_power_zero_samples = 0
        self.internal_power_zero_logged = False

    # ── Levensloop ─────────────────────────────────────────────────────────────

    def _connection_config(self, settings: dict[str, Any]) -> ModbusConnectionConfig:
        return ModbusConnectionConfig(**connection_fields(settings),
                                      timeoutMs=_or(settings.get("modbus_timeout_s"), 10) * 1000)

    def validate_settings(self, new_settings: dict[str, Any], changed_keys: list[str]) -> None:
        # Een maximale watertemperatuur die niet minstens SETPOINT_RANGE_MIN_GAP boven de minimale ligt, weigeren
        if "adaptive_min_setpoint" in changed_keys or "adaptive_max_setpoint" in changed_keys:
            min_setpoint = _or(new_settings.get("adaptive_min_setpoint"), 18)
            max_setpoint = resolve_max_setpoint(new_settings.get("adaptive_max_setpoint"),
                                                DEVICE_CONSTANTS["ADAPTIVE_MAX_SETPOINT"])
            if not is_setpoint_range_valid(min_setpoint, max_setpoint):
                self._reject_settings("adaptive_setpoint_range", {"gap": SETPOINT_RANGE_MIN_GAP})

    async def on_settings(self, old_settings: dict[str, Any], new_settings: dict[str, Any],
                          changed_keys: list[str]) -> None:
        self.log("Settings changed:", changed_keys)
        self.validate_settings(new_settings, changed_keys)

        # Verbinding of pollen gewijzigd: de coördinator herstarten, vóór de services de rest verwerken. De
        # nieuwe coördinator begint met de bewaarde instellingen, en Homey bewaart deze pas na on_settings
        if any(key in self.connection_keys for key in changed_keys):
            self.log("Connection settings changed — restarting coordinator")
            await self._restart_coordinator(new_settings)

        if self.coordinator:
            await self.coordinator.on_settings({}, new_settings, changed_keys)

        if "enable_power_measurements" in changed_keys:
            await self._apply_power_capabilities(_or(new_settings.get("enable_power_measurements"), True))

    # ── Bediening ──────────────────────────────────────────────────────────────

    def _register_capability_listeners(self) -> None:
        async def onoff(value: bool) -> None:
            self.log("Set onoff:", value)
            # Het schrijven van zoneregister 2101 wacht nog op bevestiging op echte installaties
            if self.get_setting("experimental_zone_onoff") is not True:
                raise ValueError(self.homey.__("errors.zone_onoff_disabled"))
            if not self.coordinator:
                return
            await self.coordinator.set_main_switch(value)

        async def dhw_enabled(value: bool) -> None:
            self.log("Set DHW function:", value)
            if not self.coordinator:
                return
            await self.coordinator.set_feature("dhw_enabled", 1 if value else 0)

        async def silent_mode(value: str) -> None:
            self.log("Set silent mode:", value)
            if not self.coordinator:
                return
            # Officiële registerkaart: stille modus niveau 2 alleen bij R290-warmtepompen (Reg 7)
            snapshot = self.coordinator.get_current_snapshot()
            if value == "2" and (snapshot is None or snapshot.control.silentLevel2Allowed is not True):
                raise ValueError(self.homey.__("errors.silent_level2_r290_only"))
            await self.coordinator.set_feature("silent_mode", int(value, 10))

        async def backup_heater_forced(value: bool) -> None:
            self.log("Set forced backup heater:", value)
            if not self.coordinator:
                return
            await self.coordinator.set_feature("backup_heater_forced", 1 if value else 0)

        async def target_temperature(value: float) -> None:
            self.log("Set heating setpoint:", value)
            if value < 15 or value > 60:
                raise ValueError(f"Heating setpoint {_num(value)}°C outside supported range 15-60°C")
            if not self.coordinator:
                return
            await self.coordinator.set_temperature("heating", value)

        async def target_temperature_indoor(value: float) -> None:
            self.log("Set desired indoor temperature for adaptive control:", value)
            if value < 15 or value > 25:
                raise ValueError(f"Desired indoor temperature {_num(value)}°C outside supported range 15-25°C")

        async def target_temperature_cooling(value: float) -> None:
            self.log("Set cooling setpoint:", value)
            if value < 7 or value > 25:
                raise ValueError(f"Cooling setpoint {_num(value)}°C outside supported range 7-25°C")
            if not self.coordinator:
                return
            await self.coordinator.set_temperature("cooling", value)

        async def target_temperature_dhw(value: float) -> None:
            self.log("Set DHW setpoint:", value)
            if value < 20 or value > 75:
                raise ValueError(f"DHW setpoint {_num(value)}°C outside supported range 20-75°C")
            if not self.coordinator:
                return
            await self.coordinator.set_temperature("dhw", value)

        async def target_temperature_floor(value: float) -> None:
            self.log("Set floor heating setpoint:", value)
            if value < 20 or value > 60:
                raise ValueError(f"Floor heating setpoint {_num(value)}°C outside supported range 20-60°C")
            if not self.coordinator:
                return
            await self.coordinator.set_temperature("floor", value)

        async def mode(value: str) -> None:
            self.log("Set mode:", value)
            if not self.coordinator:
                return
            await self.coordinator.set_mode(int(value, 10))

        listeners: dict[str, Callable[[Any], Awaitable[None]]] = {
            "onoff": onoff,
            "adlar_dhw_enabled": dhw_enabled,
            "adlar_silent_mode": silent_mode,
            "adlar_backup_heater_forced": backup_heater_forced,
            "target_temperature": target_temperature,
            "target_temperature.indoor": target_temperature_indoor,
            "target_temperature.cooling": target_temperature_cooling,
            "target_temperature.dhw": target_temperature_dhw,
            "target_temperature.floor": target_temperature_floor,
            "adlar_mode_aurora3": mode,
        }
        for capability, listener in listeners.items():
            self.register_capability_listener(capability, listener)

    # ── Dashboardroutes als acties (Homey: _registerDashboardCallbacks) ──────────

    def register_actions(self) -> Aurora3RegisterActions:
        """De lees- en schrijfroutes van het Homey-dashboard van Aurora III, met dezelfde callbacks."""

        def coordinator() -> ServiceCoordinator:
            if not self.coordinator:
                raise ConnectionError("Niet verbonden")
            return self.coordinator

        async def read_register(addr: int, is_coil: bool, is_input: bool) -> int:
            if is_coil:
                return await coordinator().read_coil(addr)
            if is_input:
                return await coordinator().read_input_register(addr)
            return await coordinator().read_register(addr)

        return Aurora3RegisterActions(
            read_register=read_register,
            write_expert=lambda addr, raw, is_coil: coordinator().write_raw(addr, raw, is_coil),
            get_temperature_scale=lambda: coordinator().get_temperature_scale(),
            get_change_log=lambda mode=None: coordinator().get_change_log(mode),
            get_response_stats=lambda: coordinator().get_response_stats(),
            get_register_cache=lambda: coordinator().get_register_cache(),
        )

    # ── Momentopname → capabilities (aangeroepen door de ServiceCoordinator) ───

    def _oil_return_max_gap_ms(self) -> float:
        return max(DEFAULT_MAX_GAP_MS, 3 * 1000 * _or(self.get_setting("poll_superfast_s"), 5))

    def _observe_oil_return(self, snap: DataSnapshot) -> None:
        # Bij Aurora III leest alleen de superfast-poll het statusregister (38)
        if snap.sourcePollGroup == "superfast":
            self.oil_return_tracker.observe(snap.status.oilReturn, self._oil_return_max_gap_ms())

    def apply_modbus_snapshot(self, snap: DataSnapshot) -> None:
        source = snap.sourcePollGroup
        sync_all = source is None or source == "manual"

        def from_(*groups: str) -> bool:
            return sync_all or (source is not None and source in groups)

        def set_(cap: str, val: Any) -> None:
            # Homey weigert undefined (een sensor die niet gelezen is): de oude waarde blijft staan.
            if val is not None and self.has_capability(cap):
                self.set_capability_value(cap, val)

        def set_null_allowed(cap: str, val: Any) -> None:
            # De COP-service zet bewust ook null (geen geldige COP)
            if self.has_capability(cap):
                self.set_capability_value(cap, val)

        s = snap.sensors

        def value(key: str) -> float | None:
            sensor = s.get(key)
            return sensor.value if sensor else None

        def flow_liters_per_minute() -> float | None:
            flow = s.get("waterFlow")
            if flow is None or flow.value is None:
                return None
            return (flow.value * 1000) / 60 if flow.unit == "m³/h" else flow.value

        def clear_if_stale(external_cap: str) -> None:
            """Wist de externe waarde na de TTL, zodat de COP-berekening terugvalt op Modbus."""
            if not self.has_capability(external_cap) or self.get_capability_value(external_cap) is None:
                return
            ts = self._get_external_data_timestamp(external_cap)
            if node_compat.now_ms() - ts > EXTERNAL_DATA_TTL_MS:
                self.set_capability_value(external_cap, None)
                self.external_data_timestamps.pop(external_cap, None)
                self.log(f"External value for {external_cap} expired (TTL 1h)")

        # Bediening
        if from_("medium"):
            set_("onoff", snap.control.on)
            set_("target_temperature", snap.control.heatingSetpointC)
            set_("target_temperature.cooling", snap.control.coolingSetpointC)
            set_("target_temperature.dhw", snap.control.dhwSetpointC)
            set_("target_temperature.floor", snap.control.floorSetpointC)
            set_("adlar_mode_aurora3", str(snap.control.mode))
            set_("adlar_dhw_enabled", snap.control.dhwEnabled)
            set_("adlar_silent_mode", str(snap.control.silentMode))
            set_("adlar_backup_heater_forced", snap.control.backupHeaterForced)
            set_("adlar_disinfection_enabled", snap.control.disinfectionEnabled)
            set_("adlar_dhw_active", snap.status.dhwActive)

        # Status
        if from_("superfast", "fast"):
            set_("adlar_defrosting", snap.status.defrosting)
            set_("adlar_running", snap.status.running)
            set_("adlar_compressor_on", snap.status.compressorOn)
            set_("adlar_antifreeze", snap.status.antifreeze)
            set_("adlar_sterilization", snap.status.sterilization)
            set_("adlar_state_compressor_state", snap.status.compressorOn)
            set_("adlar_state_defrost_state", snap.status.defrosting)
        self._observe_oil_return(snap)

        # De storingsregisters (90-101) worden alleen bij de medium-poll gelezen
        if from_("medium"):
            set_("adlar_fault_shutdown", len(snap.status.activeFaults) > 0)
            set_("alarm_generic", len(snap.status.activeFaults) > 0)

        # Temperaturen
        if from_("superfast", "fast"):
            set_("measure_temperature.outlet", value("aanvoerTA"))
            set_("measure_temperature.inlet", value("retourTE1"))
        if from_("fast"):
            set_("measure_temperature.ambient", value("ambientT4"))
            set_("measure_temperature.outer_coil", value("outerCoilT3"))
            set_("measure_temperature.suction", value("suctionTH"))
            set_("measure_temperature.exhaust", value("dischargeTP"))
            set_("measure_temperature.dhw", value("dhwTankTemp"))
            set_("adlar_high_pressure", value("highPressure"))
            set_("adlar_low_pressure", value("lowPressure"))
        if from_("medium"):
            set_("measure_temperature.buffer_tank", value("bufferTankTemp"))
            set_("measure_temperature.total_outlet", value("totalOutlet"))
            set_("measure_temperature.zone2", value("zone2Temp"))

        # Vermogen: measure_power en meter_power zijn van de EnergyTrackingService
        if from_("fast"):
            self._check_internal_power_registers(snap)
            set_("measure_voltage", snap.power.inputVoltageV)
            set_("measure_current", snap.power.inputCurrentA)

        # COP
        if from_("superfast", "fast") and self.cop_service:
            self.cop_service.process_snapshot(snap, set_null_allowed)
            self.compressor_tracker.observe(snap.status.compressorOn, snap.status.defrosting,
                                            self.cop_service.max_gap_ms())
            update_water_heat(self, self.cop_service.device_data(snap), snap.status.compressorOn,
                              self.cop_service.max_gap_ms())
        if from_("fast"):
            clear_if_stale("adlar_external_ambient")

        # Mechanische sensoren
        if from_("superfast", "fast"):
            set_("measure_frequency.compressor_freq", value("compRunningFreq"))
            set_("measure_frequency.comp_target_freq", value("compTargetFreq"))
            set_("adlar_pump_pwm", value("pumpPwm"))
            set_("measure_water", flow_liters_per_minute())
        if from_("fast"):
            set_("adlar_fan_speed", value("fanSpeed"))
            set_("adlar_eev_step", value("eevStep"))
            set_("adlar_evi_step", value("eviStep"))
        if from_("superfast", "fast"):
            clear_if_stale("adlar_external_flow")

        # Extra stromen
        if from_("fast"):
            set_("measure_current.comp_phase", value("compPhaseI"))
        if from_("medium"):
            set_("measure_current.b_phase", value("bPhaseCurrent"))
            set_("measure_current.c_phase", value("cPhaseCurrent"))

        # Storingsregisters samengevat
        if from_("medium"):
            faults = snap.status.activeFaults
            set_("adlar_fault", len(faults))
            set_("adlar_fault_active", "; ".join(faults) if faults else "")

    def _check_internal_power_registers(self, snap: DataSnapshot) -> None:
        """Sommige firmware geeft 0 in registers 74/75 (spanning en stroom), waardoor measure_power 0 W blijft.
        Eén keer per start melden, zodat de gebruiker een externe vermogensmeting kan gebruiken."""
        if self.internal_power_zero_logged or not snap.status.compressorOn:
            return
        if snap.power.inputVoltageV > 0 and snap.power.inputCurrentA > 0:
            self.internal_power_zero_samples = 0
            return
        self.internal_power_zero_samples += 1
        if self.internal_power_zero_samples >= INTERNAL_POWER_ZERO_SAMPLES:
            self.internal_power_zero_logged = True
            self.warn(
                f"Registers 74/75 report {_num(snap.power.inputVoltageV)} V / {_num(snap.power.inputCurrentA)} A "
                "while the compressor runs. This firmware does not report input power; use the \"Send power data "
                "to heat pump\" flow card for COP and energy.")

    async def trigger_flow_card(self, card_id: str, tokens: dict, state: dict | None = None) -> None:
        try:
            card = self.homey.flow.get_device_trigger_card(card_id)
            await card.trigger(self, tokens, state or {})
            self.log("triggerFlowCard:", card_id, tokens)
        except Exception as err:  # noqa: BLE001
            self.warn("triggerFlowCard failed:", card_id, str(err))
