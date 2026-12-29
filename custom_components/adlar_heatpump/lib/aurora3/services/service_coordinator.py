"""Port van lib/aurora3/services/service-coordinator.ts: subklasse van de Modbus-port met de verschillen van de
hoofdrepo (tests/test_aurora3_shared_sources.py):
  - De services van Aurora III (protocol, adaptieve regeling, flowkaarten, triggers, gezondheid, verbinding) en
    `timeoutMs` uit de configuratie; geen basislijn van bewaakte registers.
  - Interne stroom: spanning × stroom (`derivedPowerKw`), alleen met beide meetwaarden en een spanning boven 0.
  - Adaptieve regeling: altijd het verwarmingssetpoint 4-2107; de stooklijn van de warmtepomp is de uitkomst van de
    klimaatcurve (Reg 67); ontdooien en tapwater pauzeren de integrator. Geen DIY-stooklijn.
  - Een 'medium'-momentopname (instellingen, storingen, effectieve modus) werkt capabilities, triggers en dashboard
    bij, maar telt niet als geslaagde snelle poll; geen 24-uurs ontdooitellers.
  - De zichtbare verbindingsstatus begint als verbroken en wordt alleen bij een wijziging opnieuw gezet.
  - Bediening met `set_feature`, FC04 met `read_input_register`; geen stooklijnen, gebruikersmodus en parameterbanken
    (de verbindingsservice van Aurora III geeft daarvoor een fout).
  - De actuele momentopname komt van de verbindingsservice.
Anders dan de hoofdrepo, waar de stooklijn van de warmtepomp daardoor nooit als gelezen geldt:
de slow-groep geeft geen momentopname, dus wordt het lezen ervan hier bij `poll-group-succeeded` genoteerd.
"""
from __future__ import annotations

from typing import Any

from ...modbus.services.external_data_actions import ExternalDataActions
from ...modbus.services.service_coordinator import ServiceCoordinator as _ModbusServiceCoordinator
from ...shared import node_compat
from ...shared.node_compat import now_ms
from ..protocol.adlar3_modbus_registers import CONTROL_REGISTERS
from ..protocol.adlar3_modbus_service import (
    Adlar3ModbusConfig,
    Adlar3ModbusService,
    DataSnapshot,
    DiagnosticsSnapshot,
)
from ..protocol.modbus_runtime_service import DeviceFeature
from ..protocol.modbus_tcp_service import ModbusTcpConfig
from .adaptive_control_service import AdaptiveControlService
from .building_insights_service import BuildingInsightsService
from .capability_health_service import CapabilityHealthService
from .energy_tracking_service import EnergyTrackingService
from .flow_card_manager_service import FlowCardManagerService
from .modbus_connection_service import ModbusConnectionConfig, ModbusConnectionService
from .snapshot_trigger_service import SnapshotTriggerService


class ServiceCoordinator(_ModbusServiceCoordinator):
    def _initialize_services(self) -> None:
        self.logger("ServiceCoordinator: Initializing services")
        self._visible_connection_connected = False
        self._heating_limits: Any = None  # verwarmingsgrenzen van zone 1 uit de laatste momentopname
        self._curve_heating_setpoint: float | None = None  # uitkomst van de klimaatcurve, Reg 67
        self._curve_polled = False  # de slow-groep (Reg 3-66..3-69) is sinds de start gelezen
        self._integral_pause: str | None = None  # ontdooien of tapwater pauzeert de integrator

        def create_service(config: ModbusConnectionConfig, timer_provider: Any) -> Adlar3ModbusService:
            timeout = getattr(config, "timeoutMs", None)
            return Adlar3ModbusService(Adlar3ModbusConfig(
                transport=ModbusTcpConfig(
                    host=config.host,
                    port=config.port if config.port is not None else 502,
                    unitId=config.unitId if config.unitId is not None else 1,
                    timeoutMs=timeout if timeout is not None else 10_000,
                    batchDelayMs=90,
                    maxReconnects=0,
                ),
                timerProvider=timer_provider,
            ))

        def read_internal_power() -> dict | None:
            snapshot = self.get_current_snapshot()
            timestamp = self._last_successful_fast_poll_at
            if (not snapshot or not timestamp or not snapshot.sensors.get("acVoltage")
                    or not snapshot.sensors.get("acCurrent")):
                return None
            value = snapshot.power.derivedPowerKw * 1000
            return {"value": value, "timestamp": timestamp} if snapshot.power.inputVoltageV > 0 else None

        self.capability_health = CapabilityHealthService({"device": self.device, "logger": self.logger})
        self.energy_tracking = EnergyTrackingService(device=self.device, logger=self.logger,
                                                     read_internal_power=read_internal_power)
        self.adaptive_control = AdaptiveControlService({
            "device": self.device, "logger": self.logger,
            "resolveActiveSetpoint": self._resolve_adaptive_setpoint,
            "resolveHeatPumpCurve": self._resolve_heat_pump_curve,
            "resolvePauseReason": lambda: self._integral_pause,
        })
        self.energy_tracking.set_energy_price_optimizer(self.adaptive_control.get_energy_optimizer())
        self.building_insights = BuildingInsightsService({
            "device": self.device,
            "buildingModelService": self.adaptive_control.get_building_model_service(),
            "adaptiveControlService": self.adaptive_control,
            "logger": self.logger,
        })
        self.flow_card_manager = FlowCardManagerService({
            "device": self.device, "logger": self.logger, "buildingInsightsService": self.building_insights,
        })
        self.snapshot_trigger = SnapshotTriggerService()
        # De invoerhandlers zijn in beide drivers gelijk
        self.external_data_actions = ExternalDataActions(
            self.device, self.logger,
            on_external_power_data=self.energy_tracking.receive_external_power_data,
            on_external_prices_data=self.adaptive_control.receive_external_prices_data,
        )

        self.modbus_connection = ModbusConnectionService(
            device=self.device,
            logger=self.logger,
            create_service=create_service,
            on_data=self._handle_modbus_data,
            on_connected=self._handle_connected,
            on_disconnected=self._handle_disconnected,
            on_error=self._handle_error,
            on_poll_group_succeeded=self._on_poll_group_succeeded,
        )

        self.service_health["modbus"] = False
        self.logger("ServiceCoordinator: Services created")

        def on_external_flow(lpm: float) -> None:
            self.modbus_connection.set_external_flow(lpm)

        self._on_external_flow = on_external_flow
        self.device.on("external-data:flow", on_external_flow)

        # Meteen, zoals in de hoofdrepo: na het afsluiten zou een wachtende taak opnieuw timers starten
        def update_flow_cards(_event: Any = None) -> None:
            node_compat.spawn(self.flow_card_manager.update_flow_cards(),
                              lambda err: self.logger("ServiceCoordinator: updateFlowCards after health change failed",
                                                      err), eager=True)

        self._on_health_changed = update_flow_cards
        self.device.on("capability:health-degraded", update_flow_cards)
        self.device.on("capability:health-recovered", update_flow_cards)

    async def _start_defrost24h(self) -> None:
        """Aurora III heeft geen 24-uurs ontdooitellers."""

    # ── Adaptieve regeling ─────────────────────────────────────────────────────

    def _resolve_adaptive_setpoint(self) -> dict:
        """Altijd het verwarmingssetpoint van zone 1 (4-2107 via target_temperature), binnen het registerbereik.
        Aurora III heeft geen apart vloerverwarmingssetpoint; target_temperature.floor is de ruimtetemperatuur."""
        reg = CONTROL_REGISTERS["zone1HeatingSetTemp"]
        low, high = reg.get("min"), reg.get("max")
        return {"capability": "target_temperature", "min": low if low is not None else 18,
                "max": high if high is not None else 50, "label": "Aurora III heating setpoint 4-2107",
                "heatPumpLimits": self._heating_limits}

    def _resolve_heat_pump_curve(self, _outdoor_temp: float | None = None) -> Any:
        """Reg 67, of 'pending' tot de slow-groep na een start gelezen is; daarna is een ontbrekende Reg 67 None."""
        return self._curve_heating_setpoint if self._curve_polled else "pending"

    def get_diy_app_curve(self) -> None:
        """Aurora III heeft geen DIY-stooklijn."""
        return None

    # ── Data handlers ──────────────────────────────────────────────────────────

    def _handle_medium_snapshot(self, snapshot: DataSnapshot) -> None:
        """Instellingen, storingen en effectieve modus: capabilities, triggers en dashboard, maar niet de gezondheid
        van de snelle poll, de energiemeting of het leren van ontdooicycli."""
        apply = getattr(self.device, "apply_modbus_snapshot", None)
        if callable(apply):
            apply(snapshot)
        trigger_flow_card = getattr(self.device, "trigger_flow_card", None)
        if callable(trigger_flow_card):
            self.snapshot_trigger.detect(snapshot, lambda card_id, tokens, state: node_compat.spawn(
                trigger_flow_card(card_id, tokens, state)))
        self.capability_health.update_capability_health("onoff", snapshot.control.on)
        snapshot.diagnostics = self._diagnostics()
        if self.on_snapshot:
            self.on_snapshot(snapshot)

    def _diagnostics(self) -> DiagnosticsSnapshot:
        return DiagnosticsSnapshot(
            connectionQuality=self._connection_quality,
            consecutiveFastPollFailures=self._consecutive_fast_poll_failures,
            consecutiveSuperfastPollFailures=self._consecutive_superfast_poll_failures,
            lastSuccessfulFastPollAt=self._last_successful_fast_poll_at,
            lastErrorContext=self._last_error_context,
        )

    def _handle_modbus_data(self, snapshot: DataSnapshot) -> None:
        self._heating_limits = snapshot.control.heatingLimits
        self._curve_heating_setpoint = snapshot.control.curveHeatingSetpointC
        if snapshot.sourcePollGroup == "slow":
            self._curve_polled = True
        if snapshot.status.defrosting:
            self._integral_pause = "defrost"
        else:
            self._integral_pause = "dhw" if snapshot.status.dhwActive else None
        if snapshot.sourcePollGroup == "medium":
            self._handle_medium_snapshot(snapshot)
            return

        self._last_successful_fast_poll_at = now_ms()
        self._consecutive_fast_poll_failures = 0
        self._consecutive_superfast_poll_failures = 0

        if self._degraded_since_timer:
            self._homey.clear_timeout(self._degraded_since_timer)
            self._degraded_since_timer = None

        if self._structurally_unsupported_fast:
            self._structurally_unsupported_fast = False
            if self._connection_quality == "online":
                self.device.set_available()

        # Een geldige snapshot bewijst dat Modbus weer antwoordt: beschikbaarheid herstellen vóór de
        # capability-writes, ook na offline door een poll-timeout.
        if self._connection_quality != "online" or not self._visible_connection_connected:
            self._mark_poll_recovered_online()

        apply = getattr(self.device, "apply_modbus_snapshot", None)
        if callable(apply):
            apply(snapshot)

        trigger_flow_card = getattr(self.device, "trigger_flow_card", None)
        if callable(trigger_flow_card):
            self.snapshot_trigger.detect(snapshot, lambda card_id, tokens, state: node_compat.spawn(
                trigger_flow_card(card_id, tokens, state)))

        outlet = snapshot.sensors.get("aanvoerTA")
        self.capability_health.update_capability_health("measure_temperature.outlet",
                                                         outlet.value if outlet is not None else None)
        self.capability_health.update_capability_health("measure_power", snapshot.power.derivedPowerKw * 1000)
        self.capability_health.update_capability_health("onoff", snapshot.control.on)

        node_compat.spawn(self.energy_tracking.update_intelligent_power_measurement(),
                          lambda err: self.logger("ServiceCoordinator: EnergyTracking update failed", err),
                          eager=True)

        defrosting = snapshot.status.defrosting
        if defrosting and not self._prev_defrosting:
            self._defrost_started_at = now_ms()
        elif not defrosting and self._prev_defrosting and self._defrost_started_at is not None:
            duration_sec = (now_ms() - self._defrost_started_at) / 1000
            ambient = snapshot.sensors.get("ambientT4")
            outdoor_temp = ambient.value if ambient is not None and ambient.value is not None \
                else self.device.get_outdoor_temperature_with_fallback()
            self._defrost_started_at = None
            if outdoor_temp is not None:  # zonder buitentemperatuur valt er niets van deze ontdooiing te leren
                node_compat.spawn(self.adaptive_control.on_defrost_complete(outdoor_temp, duration_sec),
                                  lambda err: self.logger("ServiceCoordinator: onDefrostComplete failed", err))
        self._prev_defrosting = defrosting

        snapshot.diagnostics = self._diagnostics()
        if self.on_snapshot:
            self.on_snapshot(snapshot)

    def _on_poll_group_succeeded(self, group_name: str) -> None:
        if group_name == "slow":
            # Port: de slow-groep geeft geen momentopname; Reg 67 komt uit de cache van de verbindingsservice
            self._curve_polled = True
            snapshot = self.get_current_snapshot()
            if snapshot is not None:
                self._curve_heating_setpoint = snapshot.control.curveHeatingSetpointC
        super()._on_poll_group_succeeded(group_name)

    # ── Verbindingsstatus ──────────────────────────────────────────────────────

    def _set_connection_quality(self, quality: Any) -> None:
        changed = self._connection_quality != quality
        super()._set_connection_quality(quality)
        if changed and quality == "online" and not self._visible_connection_connected:
            self._set_connection_capabilities(True, None)

    def _mark_poll_recovered_online(self) -> None:
        self._consecutive_fast_poll_failures = 0
        self._consecutive_superfast_poll_failures = 0
        self._consecutive_non_fast_required_failures = 0
        self._error_count_by_context.clear()

        self._set_connection_quality("online")
        if not self._visible_connection_connected:
            self._set_connection_capabilities(True, None)

        if not self._structurally_unsupported_fast:
            self.device.set_available()
            self.device.set_warning(None)
        node_compat.spawn(self.energy_tracking.set_connection_state(True), lambda err: self.logger(
            "ServiceCoordinator: setConnectionState(true) after poll recovery failed", err))
        self.adaptive_control.on_connection_restored()

    # ── Publieke API ───────────────────────────────────────────────────────────

    async def set_feature(self, feature: DeviceFeature, value: float) -> None:
        await self.modbus_connection.set_feature(feature, value)

    async def read_input_register(self, addr: int) -> int:
        return await self.modbus_connection.read_input_register(addr)

    def get_current_snapshot(self) -> DataSnapshot | None:
        return self.modbus_connection.get_snapshot()


__all__ = ["ServiceCoordinator"]
