"""Port van drivers/intelligent-heatpump-modbus/device.ts — verbinden, metingen en bediening.

Vervallen: live-widget (geen Homey-widget), dashboard-callbacks en dashboard_port (geen Homey-dashboard; de
P/L-parameters zijn acties, zie services.py), info-instellingen en log_level (HA toont en regelt dat zelf).

Anders dan in Homey: de migratie v3.11.0 van de prijsdrempels. Die houdt bestaande Homey-apparaten op de vaste drempels
van vóór 3.11.0; de port kent zulke apparaten niet, dus elk apparaat begint zoals een nieuw gekoppeld Homey-apparaat
met de automatische drempels.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from ...homey.capabilities_data import CAPABILITIES
from ...homey.device import HomeyDevice, SettingsError
from ...homey.own_capabilities import OWN_AURORA2_CAPABILITIES
from ...lib.modbus.protocol.adlar2_modbus_service import DataSnapshot
from ...lib.modbus.protocol.adlar_enum_mappers import (
    backwater_mode_to_enum_id,
    enum_id_to_heating_curve,
    enum_id_to_hot_water_curve,
    heating_curve_to_enum_id,
    hot_water_curve_to_enum_id,
    user_mode_to_work_mode_id,
    work_mode_id_to_user_mode,
)
from ...lib.modbus.protocol.adlar_modbus_registers import P_PARAMETERS, describe_fault
from ...lib.modbus.protocol.write_origin import with_default_write_origin, with_write_origin
from ...lib.modbus.constants_data import DEVICE_CONSTANTS
from ...lib.modbus.services.modbus_connection_service import ModbusConnectionConfig
from ...lib.modbus.services.modbus_cop_service import ModbusCOPService
from ...lib.modbus.services.register_actions import RegisterActions
from ...lib.modbus.services.service_coordinator import ServiceCoordinator
from ...lib.shared import node_compat
from ...lib.shared.adaptive.building_model_learner import BuildingModelLearner
from ...lib.shared.adaptive.price_threshold_mode_migration import (
    PRICE_THRESHOLD_MIGRATION_FLAG,
    use_auto_thresholds_for_new_device,
)
from ...lib.shared.adaptive.setpoint_range import (
    SETPOINT_RANGE_MIN_GAP,
    is_setpoint_range_valid,
    resolve_max_setpoint,
)
from ...lib.shared.js_compat import js_to_fixed_str
from ...lib.shared.compressor_counters import DEFAULT_MAX_GAP_MS
from ...lib.shared.services.compressor_tracker import CompressorTracker
from ...lib.shared.services.oil_return_tracker import OIL_RETURN_STATE, OilReturnTracker, add_oil_return_capability
from ...lib.shared.services.rolling_cop_calculator import RollingCOPCalculator
from ...lib.shared.services.water_heat import HeatMeter, add_water_heat_capabilities, update_water_heat
from ...lib.shared.power_threshold_monitor import register_power_threshold_trigger

INTERNAL_POWER_CAPABILITIES = [cap for cap, entry in CAPABILITIES.items() if entry["internalPower"]]
DRIVER_COMPOSE_CAPABILITIES = [cap for cap, entry in CAPABILITIES.items() if not entry["internalPower"]]


EXTERNAL_DATA_TTL_MS = DEVICE_CONSTANTS["EXTERNAL_DATA_TTL_MS"]

# Instellingen waarbij onSettings de coördinator herstart (verbinding en pollen)
CONNECTION_KEYS = ("modbus_host", "modbus_port", "modbus_unit_id", "poll_superfast_s", "poll_superfast_adaptive",
                   "poll_fast_s", "poll_medium_s", "poll_slow_s")


class AdlarModbusDevice(HomeyDevice):
    coordinator: ServiceCoordinator | None = None
    cop_service: ModbusCOPService | None = None

    # Per driver (drivers/intelligent_heatpump_aurora3/device.py zet die van Aurora III)
    coordinator_class: type = ServiceCoordinator
    cop_service_class: type = ModbusCOPService
    driver_compose_capabilities: list[str] = DRIVER_COMPOSE_CAPABILITIES
    internal_power_capabilities: list[str] = INTERNAL_POWER_CAPABILITIES
    own_capabilities: tuple[str, ...] = tuple(OWN_AURORA2_CAPABILITIES)
    connection_keys: tuple[str, ...] = CONNECTION_KEYS
    external_data_ttl_ms: int = EXTERNAL_DATA_TTL_MS

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        # Tijdstip van de laatste externe waarde per capability (flowkaarten, fase 6)
        self.external_data_timestamps: dict[str, int] = {}
        self.compressor_tracker = CompressorTracker(self)
        self.heat_meter = HeatMeter(self.compressor_tracker.add_heat)
        self.oil_return_tracker = OilReturnTracker(
            show=self._show_oil_return,
            trigger=lambda card_id: self.homey.spawn(self.trigger_flow_card(card_id, {})))

    # ── Levensloop ─────────────────────────────────────────────────────────────

    async def on_init(self) -> None:
        settings = self.get_settings()
        self.log("Device initializing:", self.get_name())

        # Migratie v3.6.2 (R25): vóór de services starten, zodat de learner de nieuwe waarde krijgt
        await self._migrate_forgetting_factor()
        # Prijsdrempels: zie de docstring van deze module
        await self._use_auto_price_thresholds_once()

        await self._ensure_capabilities()
        await self._apply_power_capabilities(settings.get("enable_power_measurements", True))

        self._init_cop_calculators()
        await self._restore_cop_data()
        await self.compressor_tracker.start()
        await add_water_heat_capabilities(self)
        await add_oil_return_capability(self)

        # app.ts registerCustomCards: in de vertaallaag heeft elk device een eigen homey.flow
        register_power_threshold_trigger(self.homey.flow)

        await self._start_coordinator(settings)

    async def _start_coordinator(self, settings: dict[str, Any]) -> None:
        self.coordinator = self.coordinator_class(device=self, logger=self.log, warn=self.warn)
        self._register_capability_listeners()

        await self.coordinator.initialize(self._connection_config(settings))

    def _connection_config(self, settings: dict[str, Any]) -> Any:
        return ModbusConnectionConfig(**connection_fields(settings))

    async def _restart_coordinator(self, settings: dict[str, Any]) -> None:
        await self._destroy_coordinator()
        await self._start_coordinator(settings)

    def validate_settings(self, new_settings: dict[str, Any], changed_keys: list[str]) -> None:
        # Een maximale watertemperatuur die niet minstens SETPOINT_RANGE_MIN_GAP boven de minimale ligt, weigeren
        if "adaptive_min_setpoint" in changed_keys or "adaptive_max_setpoint" in changed_keys:
            min_setpoint = _or(new_settings.get("adaptive_min_setpoint"), 18)
            max_setpoint = resolve_max_setpoint(new_settings.get("adaptive_max_setpoint"),
                                                DEVICE_CONSTANTS["ADAPTIVE_MAX_SETPOINT"])
            if not is_setpoint_range_valid(min_setpoint, max_setpoint):
                self._reject_settings("adaptive_setpoint_range", {"gap": SETPOINT_RANGE_MIN_GAP})

        # G16: de DIY-stooklijn moet gelezen zijn en in de app-stooklijn passen voordat ze de twee velden vult
        if "adaptive_curve_fixed" in changed_keys and new_settings.get("adaptive_curve_fixed") == "diy":
            diy_curve = self.coordinator.get_diy_app_curve() if self.coordinator else "pending"
            if diy_curve == "pending":
                self._reject_settings("diy_curve_not_read")
            if not diy_curve:
                self._reject_settings("diy_curve_unusable")

    def _reject_settings(self, key: str, tokens: dict | None = None) -> None:
        raise SettingsError(key, self.homey.__(f"errors.{key}", tokens), tokens)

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
            coordinator = self.coordinator
            await with_write_origin("settings", lambda: coordinator.on_settings({}, new_settings, changed_keys))

        if "enable_power_measurements" in changed_keys:
            await self._apply_power_capabilities(_or(new_settings.get("enable_power_measurements"), True))

    async def _use_auto_price_thresholds_once(self) -> None:
        """Wat Homey in onAdded doet (v3.11.0), hier één keer per apparaat, vóór de services starten."""
        if self.get_store_value(PRICE_THRESHOLD_MIGRATION_FLAG):
            return
        try:
            await use_auto_thresholds_for_new_device(self)
            self.log("New device: automatic price thresholds")
        except Exception as err:  # noqa: BLE001
            self.warn("Failed to set automatic price thresholds:", err)

    async def _migrate_forgetting_factor(self) -> None:
        """Migratie v3.6.2 (R25): een vergeetfactor buiten 0,9985–0,9995 blokkeert elke wijziging van de instellingen."""
        stored = self.get_setting("building_model_forgetting_factor")
        replacement = BuildingModelLearner.forgetting_factor_migration(stored)
        if replacement is None:
            return
        try:
            await self.set_settings({"building_model_forgetting_factor": replacement})
            self.log(f"Migration v3.6.2: forgetting factor {stored} set to {replacement}")
        except Exception as err:  # noqa: BLE001
            self.warn("Migration v3.6.2: failed to update the forgetting factor:", err)

    async def on_uninit(self) -> None:
        self.log("Device uninitializing")
        await self._save_cop_data()
        await self.compressor_tracker.stop()
        await self._destroy_coordinator()
        self._destroy_cop_calculators()

    async def _apply_power_capabilities(self, enabled: bool) -> None:
        for cap in self.internal_power_capabilities:
            if enabled and not self.has_capability(cap):
                await self.add_capability(cap)
                self.log(f"Added capability: {cap}")
            elif not enabled and self.has_capability(cap):
                await self.remove_capability(cap)
                self.log(f"Removed capability: {cap}")

    async def _ensure_capabilities(self) -> None:
        for capability in (*self.driver_compose_capabilities, *self.own_capabilities):
            if not self.has_capability(capability):
                await self.add_capability(capability)
                self.log(f"Migration: added missing capability {capability}")

    async def _destroy_coordinator(self) -> None:
        if self.coordinator:
            await self.coordinator.destroy()
            self.coordinator = None

    # ── Snapshot → capabilities (aangeroepen door de ServiceCoordinator) ───────

    def _register_capability_listeners(self) -> None:
        async def onoff(value: bool) -> None:
            self.log("Set onoff:", value)
            if not self.coordinator:
                return
            await self.coordinator.set_main_switch(value)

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

        async def adlar_mode(value: str) -> None:
            self.log("Set mode:", value)
            if not self.coordinator:
                return
            await self.coordinator.set_mode(int(value, 10))

        async def heating_curve(value: str) -> None:
            self.log("Set heating curve:", value)
            if not self.coordinator:
                return
            await self.coordinator.set_heating_curve(enum_id_to_heating_curve(value))

        async def work_mode(value: str) -> None:
            self.log("Set work mode:", value)
            if not self.coordinator:
                return
            await self.coordinator.set_user_mode(work_mode_id_to_user_mode(value))

        async def hot_water_curve(value: str) -> None:
            self.log("Set hot water curve:", value)
            if not self.coordinator:
                return
            await self.coordinator.set_hot_water_curve(enum_id_to_hot_water_curve(value))

        async def water_control(value: str) -> None:
            self.log("Set water control (P116):", value)
            if not self.coordinator:
                raise ConnectionError("Not connected")
            await self.coordinator.write_raw(P_PARAMETERS["P116_tempControlMode"]["address"], int(value, 10), False)

        # Schrijfacties vanuit een capability-listener zijn 'capability', tenzij een flow ze startte.
        def register(capability: str, listener: Callable[[Any], Awaitable[None]]) -> None:
            async def run(value: Any) -> None:
                await with_default_write_origin("capability", lambda: listener(value))

            self.register_capability_listener(capability, run)

        register("onoff", onoff)
        register("target_temperature", target_temperature)
        register("target_temperature.indoor", target_temperature_indoor)
        register("target_temperature.cooling", target_temperature_cooling)
        register("target_temperature.dhw", target_temperature_dhw)
        register("target_temperature.floor", target_temperature_floor)
        register("adlar_mode", adlar_mode)
        register("adlar_enum_countdown_set", heating_curve)
        register("adlar_enum_work_mode_modbus", work_mode)
        register("adlar_enum_capacity_set_modbus", hot_water_curve)
        register("adlar_water_control", water_control)

    # ── Dashboardroutes als acties (Homey: _registerDashboardCallbacks) ──────────

    def register_actions(self) -> RegisterActions:
        """De lees- en schrijfroutes van het Homey-dashboard, met dezelfde callbacks naar de coordinator."""

        def coordinator() -> ServiceCoordinator:
            if not self.coordinator:
                raise ConnectionError("Niet verbonden")
            return self.coordinator

        async def read_register(addr: int, is_coil: bool) -> int:
            if is_coil:
                return await coordinator().read_coil(addr)
            return await coordinator().read_register(addr)

        def temperature_scale() -> str:
            return coordinator().get_temperature_scale()

        return RegisterActions(
            read_register=read_register,
            write_expert=lambda addr, raw, is_coil: with_write_origin(
                "dashboard", lambda: coordinator().write_raw(addr, raw, is_coil)),
            set_diy_heating_curve=lambda k, b: with_write_origin(
                "dashboard", lambda: coordinator().set_diy_heating_curve(k, b)),
            get_temperature_scale=temperature_scale,
            read_parameter_ranges=lambda addresses, refresh: coordinator().read_parameter_ranges(addresses, refresh),
            get_parameter_ranges=lambda: self.coordinator.get_parameter_ranges() if self.coordinator else [],
            read_parameter_bank_words=lambda start, count: coordinator().read_parameter_bank_words(start, count),
            get_change_log=lambda mode: coordinator().get_change_log(mode),
            get_response_stats=lambda: coordinator().get_response_stats(),
            get_register_cache=lambda: coordinator().get_register_cache(),
            logger=self.log,
        )

    # ── Olieretour ─────────────────────────────────────────────────────────────

    def _show_oil_return(self, active: bool) -> None:
        if self.has_capability(OIL_RETURN_STATE):
            self.set_capability_value(OIL_RETURN_STATE, active)

    def _oil_return_max_gap_ms(self) -> float:
        """Een langer polling-interval dan gewoon is geen gat in de metingen."""
        interval_s = min(_or(self.get_setting("poll_superfast_s"), 5), _or(self.get_setting("poll_fast_s"), 10))
        return max(DEFAULT_MAX_GAP_MS, 3 * 1000 * interval_s)

    def _observe_oil_return(self, snap: DataSnapshot) -> None:
        # Alleen polls die het statusregister opnieuw lezen: een waarde uit de cache mag geen tweede meting zijn
        if snap.sourcePollGroup in ("superfast", "fast"):
            self.oil_return_tracker.observe(snap.status.oilReturn, self._oil_return_max_gap_ms())

    def apply_modbus_snapshot(self, snap: DataSnapshot) -> None:
        source = snap.sourcePollGroup
        sync_all = source is None or source == "manual"

        def from_(*groups: str) -> bool:
            return sync_all or (source is not None and source in groups)

        def set_(cap: str, val: Any) -> None:
            # Homey weigert undefined (bijv. een sensor die niet gelezen is): de oude waarde blijft staan.
            if val is not None and self.has_capability(cap):
                self.set_capability_value(cap, val)

        s = snap.sensors

        def value(key: str) -> float | None:
            sensor = s.get(key)
            return sensor.value if sensor else None

        # Bediening
        if from_("medium"):
            set_("onoff", snap.control.on)
            set_("target_temperature", snap.control.heatingSetpointC)
            set_("target_temperature.cooling", snap.control.coolingSetpointC)
            set_("target_temperature.dhw", snap.control.dhwSetpointC)
            set_("target_temperature.floor", snap.control.floorSetpointC)
            set_("adlar_mode", str(snap.control.mode))
            set_("adlar_enum_countdown_set", heating_curve_to_enum_id(snap.control.heatingCurve))
            set_("adlar_enum_work_mode_modbus", user_mode_to_work_mode_id(snap.control.userMode))
            set_("adlar_enum_capacity_set_modbus", hot_water_curve_to_enum_id(snap.control.hotWaterCurve))
            set_("adlar_state_backwater_modbus", backwater_mode_to_enum_id(snap.control.backwaterMode))

        # P116 zit in de pollgroep slow; medium toont een waarde die elders in de koppeling geschreven is (zelfde cache)
        if from_("medium", "slow") and snap.control.tempControlMode is not None:
            set_("adlar_water_control", str(snap.control.tempControlMode))

        # Status
        if from_("superfast", "fast"):
            set_("adlar_defrosting", snap.status.defrosting)
            set_("adlar_running", snap.status.running)
            set_("adlar_antifreeze", snap.status.antifreeze)
            set_("adlar_sterilization", snap.status.sterilization)
            set_("adlar_fault_shutdown", snap.status.faultShutdown)
            set_("adlar_state_compressor_state", snap.status.compressorOn)
            set_("adlar_state_defrost_state", snap.status.defrosting)
        self._observe_oil_return(snap)

        if from_("medium"):
            set_("alarm_generic", len(snap.status.activeFaults) > 0)

        # Eén keer per verbinding gelezen, maar die pollgroep meldt niets als een ander blok erin mislukt.
        # De groep "medium" komt terug, dus de versies verschijnen dan alsnog.
        if from_("once", "medium") and snap.version.programVersion:
            set_("adlar_firmware_mcu", snap.version.programVersion)

        if from_("once", "medium") and snap.version.protocolVersionFormatted:
            set_("adlar_protocol_version", snap.version.protocolVersionFormatted)

        # Temperaturen
        if from_("superfast", "fast"):
            set_("measure_temperature.outlet", value("outletT7"))
            set_("measure_temperature.inlet", value("inletT6"))
        if from_("fast"):
            set_("measure_temperature.ambient", value("ambientT1"))
            set_("measure_temperature.outer_coil", value("outerCoilT2"))
            set_("measure_temperature.inner_coil", value("innerCoilT3"))
            set_("measure_temperature.suction", value("suctionT4"))
            set_("measure_temperature.exhaust", value("exhaustT5"))
            set_("measure_temperature.dhw", value("dhwTankTemp"))
            set_("measure_temperature.econ_in", value("econInT8"))
            set_("measure_temperature.econ_out", value("econOutT9"))
            set_("measure_temperature.hp_sat", value("hpSatTemp"))
            set_("measure_temperature.lp_sat", value("lpSatTemp"))
            set_("measure_temperature.ipm", value("ipmTemp"))
            set_("measure_temperature.plate_hx", value("plateHxTemp"))
            set_("measure_temperature.dhw_return", value("dhwReturnTemp"))
        if from_("medium"):
            set_("measure_temperature.buffer_tank", value("bufferTankTemp"))
            set_("measure_temperature.total_outlet", value("totalOutlet"))
            set_("measure_temperature.zone1_mix", value("zone1MixTemp"))
            set_("measure_temperature.zone2", value("zone2Temp"))

        # Vermogen: measure_power en meter_power zijn van de EnergyTrackingService.
        if from_("fast"):
            set_("measure_voltage", snap.power.inputVoltageV)
            set_("measure_current", snap.power.inputCurrentA)

        # COP. De COP-service zet bewust ook null (geen geldige COP); dat is iets anders dan een
        # ontbrekende waarde, die Homey weigert.
        if from_("superfast", "fast") and self.cop_service:
            def set_null_allowed(cap: str, val: Any) -> None:
                if self.has_capability(cap):
                    self.set_capability_value(cap, val)

            self.cop_service.process_snapshot(snap, set_null_allowed)
            self.compressor_tracker.observe(snap.status.compressorOn, snap.status.defrosting,
                                            self.cop_service.max_gap_ms())
            update_water_heat(self, self.cop_service.device_data(snap), snap.status.compressorOn,
                              self.cop_service.max_gap_ms())

        # Mechanische sensoren
        if from_("superfast", "fast"):
            set_("measure_frequency.compressor_freq", value("compRunningFreq"))
            set_("measure_frequency.comp_target_freq", value("compTargetFreq"))
            set_("adlar_pump_pwm", value("pumpPwm"))
            set_("measure_water", value("waterFlow"))
        if from_("fast"):
            set_("adlar_fan_speed", value("fanSpeed"))
            set_("adlar_eev_step", value("eevStep"))
            set_("adlar_evi_step", value("eviStep"))
        # TTL-bewaking van adlar_external_flow (voor de COP-berekening, niet voor measure_water)
        if from_("superfast", "fast") and self.has_capability("adlar_external_flow"):
            if self.get_capability_value("adlar_external_flow") is not None:
                ts = self.external_data_timestamps.get("adlar_external_flow", 0)
                if node_compat.now_ms() - ts > EXTERNAL_DATA_TTL_MS:
                    self.set_capability_value("adlar_external_flow", None)
                    self.external_data_timestamps.pop("adlar_external_flow", None)
                    self.log("External flow expired (TTL 1h), COP reverts to Modbus flow sensor")
        # TTL-bewaking van adlar_external_ambient (voor COP en adaptieve regeling, niet voor measure_temperature.ambient)
        if from_("fast") and self.has_capability("adlar_external_ambient"):
            if self.get_capability_value("adlar_external_ambient") is not None:
                ts = self._get_external_data_timestamp("adlar_external_ambient")
                if node_compat.now_ms() - ts > EXTERNAL_DATA_TTL_MS:
                    self.set_capability_value("adlar_external_ambient", None)
                    self.external_data_timestamps.pop("adlar_external_ambient", None)
                    self.log("External ambient expired (TTL 1h), COP/adaptive control reverts to Modbus T1 sensor")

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
            set_("adlar_fault_1", any(f.startswith("F1.") for f in faults))
            set_("adlar_fault_2", any(f.startswith("F2.") for f in faults))
            set_("adlar_fault_3", any(f.startswith("F3.") or f.startswith("SYS1_") for f in faults))
            set_("adlar_fault_active",
                 "; ".join(describe_fault(f) for f in faults) if faults else "")

        # Parameters van de DIY-stooklijn
        if from_("medium") and snap.diy:
            set_("heating_curve_slope", snap.diy.slopeK)
            set_("heating_curve_intercept", snap.diy.interceptB)
            # k×(T+15)+b uitgeschreven als k×T + (k×15+b), zoals de formule in de Tuya-app
            effective_intercept = snap.diy.slopeK * 15 + snap.diy.interceptB
            set_("heating_curve_formula",
                 f"{js_to_fixed_str(snap.diy.slopeK, 1)} × T + {js_to_fixed_str(effective_intercept, 1)}")
            set_("heating_curve_ref_outdoor", -7)
            set_("heating_curve_ref_temp", snap.diy.calcSetpoint(-7))

    # ── COP ────────────────────────────────────────────────────────────────────

    def _init_cop_calculators(self) -> None:
        def fresh(cap: str) -> bool:
            timestamp = self._get_external_data_timestamp(cap)
            return timestamp > 0 and node_compat.now_ms() - timestamp <= self.external_data_ttl_ms

        self.cop_service = self.cop_service_class(device=self, is_external_capability_fresh=fresh, logger=self.log)
        self.log("COP service initialized")

    def _destroy_cop_calculators(self) -> None:
        if self.cop_service:
            self.cop_service.destroy()
            self.cop_service = None

    async def _restore_cop_data(self) -> None:
        if self.cop_service:
            await self.cop_service.restore()

    async def _save_cop_data(self) -> None:
        if self.cop_service:
            await self.cop_service.save()

    def get_rolling_cop_calculator(self) -> RollingCOPCalculator | None:
        return self.cop_service.get_rolling_cop_calculator() if self.cop_service else None

    def _get_external_data_timestamp(self, external_cap: str) -> int:
        """Na een herstart is de tabel leeg; voor de buitentemperatuur staat het tijdstip nog in de store."""
        ts = self.external_data_timestamps.get(external_cap)
        if ts is not None:
            return ts
        if external_cap == "adlar_external_ambient":
            stored = self.get_store_value("external_outdoor_temp_timestamp")
            if isinstance(stored, (int, float)) and not isinstance(stored, bool) and stored == stored \
                    and stored not in (float("inf"), float("-inf")):
                return stored
        return 0

    def register_external_data_received(self, external_cap: str) -> None:
        self.external_data_timestamps[external_cap] = node_compat.now_ms()

    def get_outdoor_temperature_with_fallback(self) -> float | None:
        """Buitentemperatuur: de externe (actie), anders de sensor van de warmtepomp."""
        temp = self.get_capability_value("adlar_external_ambient")
        if temp is None:
            temp = self.get_capability_value("measure_temperature.ambient")
        return temp

    async def trigger_flow_card(self, card_id: str, tokens: dict, state: dict | None = None) -> None:
        try:
            card = self.homey.flow.get_device_trigger_card(card_id)
            await card.trigger(self, tokens, state or {})
            self.log("triggerFlowCard:", card_id, tokens)
        except Exception as err:  # noqa: BLE001
            self.log("triggerFlowCard failed:", card_id, str(err))


def connection_fields(settings: dict[str, Any]) -> dict[str, Any]:
    """De verbinding en het pollen uit de instellingen, zoals onInit ze aan de coördinator geeft."""
    return {
        "host": settings["modbus_host"],
        "port": _or(settings.get("modbus_port"), 502),
        "unitId": _or(settings.get("modbus_unit_id"), 1),
        "pollSuperfastMs": _or(settings.get("poll_superfast_s"), 5) * 1000,
        "pollSuperfastAdaptive": _or(settings.get("poll_superfast_adaptive"), True),
        "pollSuperfastAdaptiveMs": 2_000,
        "pollFastMs": _or(settings.get("poll_fast_s"), 10) * 1000,
        "pollMediumMs": _or(settings.get("poll_medium_s"), 30) * 1000,
        "pollSlowMs": _or(settings.get("poll_slow_s"), 300) * 1000,
    }


def _num(value: float) -> str:
    """Een getal zoals JavaScript het in een template string zet (40.0 → '40')."""
    return str(int(value)) if float(value).is_integer() else str(value)


def _or(value: Any, default: Any) -> Any:
    """``value ?? default``."""
    return default if value is None else value
