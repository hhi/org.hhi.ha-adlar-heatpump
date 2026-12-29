"""Port van lib/modbus/services/service-coordinator.ts: verbinding, data, verbindingskwaliteit, energiemeting,
adaptieve regeling, gebouwinzichten, capability-gezondheid en flowkaarten.

Niet geport: SettingsManagerService (doet in de hoofdrepo niets). De invoerhandlers van FlowCardManagerService zijn
acties, zie external_data_actions.py.
"""
from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from ...shared.defrost_24h_counter import Defrost24hCounter
from ...shared import node_compat
from ...shared.node_compat import now_ms
from ...shared.utils.time_format import format_day_month_time, next_local_midnight
from ..protocol.adlar2_modbus_service import (
    Adlar2ModbusConfig,
    Adlar2ModbusService,
    DataSnapshot,
    DiagnosticsSnapshot,
)
from ..protocol.adlar_modbus_registers import TemperatureRegisterScale
from ..protocol.modbus_tcp_service import (
    ModbusBlockError,
    ModbusResponseMismatchError,
    ModbusResponseStats,
    ModbusTcpConfig,
    RegisterChangeEntry,
    RegisterChangeLogMode,
)
from ..protocol.timeout_watch import TimeoutWatch
from ..protocol.watched_registers import ADLAR2_WATCHED_BASELINE_STORE_KEY
from ..protocol.parameter_bank_service import ParameterBankRange
from ...shared.adaptive.positional_pi_controller import diy_curve_to_app_curve
from ...shared.utils.external_value_age import is_external_value_fresh
from ..protocol.adlar_enum_mappers import mode_to_space_setpoint_target
from ..protocol.adlar_modbus_registers import CONTROL_REGISTERS
from .adaptive_control_service import AdaptiveControlService
from .building_insights_service import BuildingInsightsService
from .capability_health_service import CapabilityHealthService
from .energy_tracking_service import EnergyTrackingService
from .external_data_actions import ExternalDataActions
from .flow_card_manager_service import FlowCardManagerService
from .modbus_connection_service import ModbusConnectionConfig, ModbusConnectionService
from .snapshot_trigger_service import SnapshotTriggerService

# Store-sleutel van de 24-uursontdooigeschiedenis (zelfde sleutel als de Tuya-driver)
DEFROST_24H_STORE_KEY = "defrost_24h_history"

ConnectionQuality = Literal["online", "degraded", "offline"]

DEGRADED_TO_OFFLINE_MS = 10 * 60 * 1000  # 10 minuten


@dataclass
class ServiceInitializationResult:
    success: bool = True
    failedServices: list[str] = field(default_factory=list)  # noqa: N815
    errors: list[Exception] = field(default_factory=list)


class ServiceCoordinator:
    def __init__(self, *, device: Any, logger: Callable[..., None] | None = None,
                 warn: Callable[..., None] | None = None,
                 on_snapshot: Callable[[DataSnapshot], None] | None = None) -> None:
        self.device = device
        self.logger = logger or (lambda *args: None)
        # Waarschuwingen (niveau WARN), zoals een verworpen Modbus-antwoord
        self.warn = warn or self.logger
        self.is_initialized = False
        self.on_snapshot = on_snapshot

        self.service_health: dict[str, bool] = {}
        self._last_disconnect_count_ms = 0
        self._visible_connection_connected = True
        self._health_check_interval: Any = None
        self._disconnect_status_timer: Any = None
        self._disconnect_daily_reset_timer: Any = None
        self._prev_defrosting = False
        self._defrost_started_at: int | None = None
        # v3.7.1 (R17): voortschrijdende 24-uurstellers (adlar_defrost_count_24h / adlar_defrost_minutes_24h)
        self.defrost24h = Defrost24hCounter()
        self._defrost24h_interval: Any = None

        # Toestandsmachine van de verbindingskwaliteit
        self._connection_quality: ConnectionQuality = "offline"
        self._last_successful_fast_poll_at: int | None = None
        self._consecutive_fast_poll_failures = 0
        self._consecutive_superfast_poll_failures = 0
        self._consecutive_non_fast_required_failures = 0
        self._structurally_unsupported_fast = False
        self._degraded_since_timer: Any = None
        self._last_error_context: str | None = None
        self._error_count_by_context: dict[str, int] = {}
        self._timeout_watch = TimeoutWatch()
        self._latest_snapshot: DataSnapshot | None = None
        self._diy_polled = False  # de medium-groep (DIY-curve L27–L29) is sinds de start gelezen

        self._initialize_services()

    @property
    def _homey(self) -> Any:
        return self.device.homey

    def _initialize_services(self) -> None:
        self.logger("ServiceCoordinator: Initializing services")

        def create_service(config: ModbusConnectionConfig, timer_provider: Any) -> Adlar2ModbusService:
            return Adlar2ModbusService(Adlar2ModbusConfig(
                transport=ModbusTcpConfig(
                    host=config.host,
                    port=config.port if config.port is not None else 502,
                    unitId=config.unitId if config.unitId is not None else 1,
                    timeoutMs=10_000,
                    batchDelayMs=90,
                    maxReconnects=0,
                ),
                timerProvider=timer_provider,
                watchedBaseline=(load_baseline, save_baseline),
            ))

        def load_baseline() -> Any:
            return self.device.get_store_value(ADLAR2_WATCHED_BASELINE_STORE_KEY)

        def save_baseline(baseline: dict) -> None:
            def failed(err: BaseException) -> None:
                self.logger("ServiceCoordinator: Saving watched register baseline failed (non-critical)", str(err))

            node_compat.spawn(self.device.set_store_value(ADLAR2_WATCHED_BASELINE_STORE_KEY, baseline), failed)

        def read_internal_power() -> dict | None:
            snapshot = self.get_current_snapshot()
            timestamp = self._last_successful_fast_poll_at
            if not snapshot or not timestamp:
                return None
            value = snapshot.power.inputPowerKw * 1000
            sensors = snapshot.sensors

            def reading(key: str) -> float | None:
                sensor = sensors.get(key)
                return sensor.value if sensor is not None else None

            ac_v, ac_a = reading("acVoltage"), reading("acCurrent")
            unit_v, unit_a = reading("unitVoltage"), reading("unitCurrent")
            zero_measured = ((ac_v is not None and ac_v > 0 and ac_a == 0)
                             or (unit_v is not None and unit_v > 0 and unit_a == 0))
            return {"value": value, "timestamp": timestamp} if value > 0 or zero_measured else None

        self.capability_health = CapabilityHealthService({"device": self.device, "logger": self.logger})
        self.energy_tracking = EnergyTrackingService(device=self.device, logger=self.logger,
                                                     read_internal_power=read_internal_power)

        self.adaptive_control = AdaptiveControlService({
            "device": self.device, "logger": self.logger,
            "resolveActiveSetpoint": self._resolve_adaptive_setpoint,
            "resolveHeatPumpCurve": self._resolve_heat_pump_curve,
            "resolveDiyAppCurve": self.get_diy_app_curve,
            "resolvePauseReason": lambda: ("defrost" if self._latest_snapshot and self._latest_snapshot.status.defrosting
                                           else None),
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

        # Externe doorstroming (actie) naar de COP-berekening van de Modbus-service
        def on_external_flow(lpm: float) -> None:
            self.modbus_connection.set_external_flow(lpm)

        self._on_external_flow = on_external_flow
        self.device.on("external-data:flow", on_external_flow)

        # Een capability die niet meer of weer wel gezond is: de flowkaarten opnieuw registreren
        # Meteen, zoals in de hoofdrepo: na het afsluiten zou een wachtende taak opnieuw timers starten
        def update_flow_cards(_event: Any = None) -> None:
            node_compat.spawn(self.flow_card_manager.update_flow_cards(),
                              lambda err: self.logger("ServiceCoordinator: updateFlowCards after health change failed",
                                                      err), eager=True)

        self._on_health_changed = update_flow_cards
        self.device.on("capability:health-degraded", update_flow_cards)
        self.device.on("capability:health-recovered", update_flow_cards)

    async def initialize(self, config: ModbusConnectionConfig) -> ServiceInitializationResult:
        """Start de runtime-services en verbind met het Modbus-apparaat."""
        self.logger("ServiceCoordinator: Starting initialization")
        result = ServiceInitializationResult()
        try:
            self.capability_health.start()
            self.logger("ServiceCoordinator: CapabilityHealth started")

            await self.energy_tracking.initialize()
            self.logger("ServiceCoordinator: EnergyTracking initialized")

            await self.flow_card_manager.initialize()
            self.logger("ServiceCoordinator: FlowCardManager initialized")

            # Niet kritiek: een fout houdt het device niet tegen
            try:
                await self.adaptive_control.initialize()
                self.service_health["adaptive"] = True
                self.logger("ServiceCoordinator: AdaptiveControl initialized")
            except Exception as err:  # noqa: BLE001
                self.logger("ServiceCoordinator: AdaptiveControl init failed (non-critical)", err)
                result.failedServices.append("adaptive")
                result.errors.append(err)

            # Niet kritiek: vraagt gegevens van het gebouwmodel
            try:
                await self.building_insights.initialize()
                self.logger("ServiceCoordinator: BuildingInsights initialized")
            except Exception as err:  # noqa: BLE001
                self.logger("ServiceCoordinator: BuildingInsights init failed (non-critical)", err)
                result.failedServices.append("buildingInsights")
                result.errors.append(err)

            await self._restore_external_inputs()
            self.logger("ServiceCoordinator: External inputs restored")

            # Modbus als laatste verbinden (faalt het vaakst tijdelijk)
            try:
                await self.modbus_connection.connect(config)
                self.service_health["modbus"] = True
                self.logger("ServiceCoordinator: ModbusConnection initialized")
            except Exception as err:  # noqa: BLE001
                self.logger("ServiceCoordinator: Modbus connect failed (will retry)", err)
                result.failedServices.append("modbus")
                result.errors.append(err)
                self.service_health["modbus"] = False

            self._start_health_monitoring()
            await self._start_defrost24h()
            self.is_initialized = True
            self.logger("ServiceCoordinator: Initialization complete", {"failedServices": result.failedServices})
        except Exception as err:  # noqa: BLE001
            self.logger("ServiceCoordinator: Critical initialization error", err)
            result.success = False
            result.errors.append(err)
        return result

    async def _start_defrost24h(self) -> None:
        if not self.device.has_capability("adlar_defrost_count_24h") and not self.device.has_capability(
                "adlar_defrost_minutes_24h"):
            return
        self.defrost24h = Defrost24hCounter.restore(self.device.get_store_value(DEFROST_24H_STORE_KEY))
        self._update_defrost24h_capabilities()
        self._defrost24h_interval = self._homey.set_interval(self._update_defrost24h_capabilities, 30 * 60 * 1000)

    def _record_defrost24h(self, duration_sec: float) -> None:
        self.defrost24h.record(duration_sec)
        self._homey.spawn(self.device.set_store_value(DEFROST_24H_STORE_KEY, self.defrost24h.get_events()))
        self._update_defrost24h_capabilities()

    def _update_defrost24h_capabilities(self) -> None:
        stats = self.defrost24h.get_stats()
        for capability, value in (("adlar_defrost_count_24h", stats["count"]),
                                  ("adlar_defrost_minutes_24h", stats["minutes"])):
            if self.device.has_capability(capability):
                self.device.set_capability_value(capability, value)

    def _start_health_monitoring(self) -> None:
        self._schedule_daily_disconnect_reset()

        def check() -> None:
            modbus_healthy = self.modbus_connection.is_device_connected()
            if self.service_health.get("modbus") != modbus_healthy:
                self.service_health["modbus"] = modbus_healthy
                self.logger(f"ServiceCoordinator: modbus health → {modbus_healthy}")
                self.device.emit("service:health-changed",
                                 {"health": dict(self.service_health), "timestamp": now_ms()})

        self._health_check_interval = self._homey.set_interval(check, 60_000)

    def _schedule_daily_disconnect_reset(self, from_: datetime | None = None) -> None:
        """Zet de dagelijkse verbrekingsteller om lokale middernacht op 0."""
        if self._disconnect_daily_reset_timer:
            self._homey.clear_timeout(self._disconnect_daily_reset_timer)
        midnight = next_local_midnight(from_ or datetime.now(UTC), self._homey.clock.get_timezone())
        ms_until_midnight = max(0, midnight.timestamp() * 1000 - now_ms())

        def reset() -> None:
            self._disconnect_daily_reset_timer = None
            if self.device.has_capability("adlar_daily_disconnect_count"):
                self.device.set_capability_value("adlar_daily_disconnect_count", 0)
                self.logger("ServiceCoordinator: Daily disconnect count reset at midnight")
            # Plan vanaf deze middernacht, zodat een paar ms te vroeg afgaan niet dezelfde middernacht kiest
            self._schedule_daily_disconnect_reset(midnight)

        self._disconnect_daily_reset_timer = self._homey.set_timeout(reset, ms_until_midnight)

    # ── Data handlers ──────────────────────────────────────────────────────────

    def _handle_modbus_data(self, snapshot: DataSnapshot) -> None:
        source_poll_group = snapshot.sourcePollGroup or "fast"

        # Geslaagde fast/superfast poll registreren
        if source_poll_group in ("fast", "superfast"):
            self._last_successful_fast_poll_at = now_ms()
            self._consecutive_fast_poll_failures = 0
            if source_poll_group == "superfast":
                self._consecutive_superfast_poll_failures = 0

            # Degraded-naar-offline-timer annuleren bij een geslaagde FAST poll
            if self._degraded_since_timer:
                self._homey.clear_timeout(self._degraded_since_timer)
                self._degraded_since_timer = None

            # Structurele vlag terugzetten als FAST nu wel slaagt
            if self._structurally_unsupported_fast:
                self._structurally_unsupported_fast = False
                if self._connection_quality == "online":
                    self.device.set_available()

            # Een geldige fast/superfast-snapshot bewijst dat Modbus weer antwoordt:
            # beschikbaarheid herstellen vóór de capability-writes, ook na offline door een poll-timeout.
            if self._connection_quality != "online" or not self._visible_connection_connected:
                self._mark_poll_recovered_online()

        # Snapshot naar het apparaat voor de capabilities
        apply = getattr(self.device, "apply_modbus_snapshot", None)
        if callable(apply):
            apply(snapshot)

        # Wijzigingen in de momentopname naar de triggerkaarten
        trigger_flow_card = getattr(self.device, "trigger_flow_card", None)
        if callable(trigger_flow_card):
            self.snapshot_trigger.detect(snapshot, lambda card_id, tokens, state: node_compat.spawn(
                trigger_flow_card(card_id, tokens, state)))

        # Gezondheid van de belangrijkste sensoren
        outlet = snapshot.sensors.get("outletT7")
        self.capability_health.update_capability_health("measure_temperature.outlet",
                                                         outlet.value if outlet is not None else None)
        self.capability_health.update_capability_health("measure_power", snapshot.power.inputPowerKw * 1000)
        self.capability_health.update_capability_health("onoff", snapshot.control.on)

        # Energiemeting bijwerken
        # Zoals in de hoofdrepo leest de meting meteen (vóór de await) wat er nu is: de vorige snapshot.
        node_compat.spawn(self.energy_tracking.update_intelligent_power_measurement(),
                          lambda err: self.logger("ServiceCoordinator: EnergyTracking update failed", err),
                          eager=True)

        # Einde van een ontdooicyclus (true → false)
        defrosting = snapshot.status.defrosting
        if defrosting and not self._prev_defrosting:
            self._defrost_started_at = now_ms()
        elif not defrosting and self._prev_defrosting and self._defrost_started_at is not None:
            duration_sec = (now_ms() - self._defrost_started_at) / 1000
            self._defrost_started_at = None
            self._record_defrost24h(duration_sec)
            ambient = snapshot.sensors.get("ambientT1")
            outdoor_temp = ambient.value if ambient is not None and ambient.value is not None \
                else self.device.get_outdoor_temperature_with_fallback()
            if outdoor_temp is not None:  # zonder buitentemperatuur valt er niets van deze ontdooiing te leren
                node_compat.spawn(self.adaptive_control.on_defrost_complete(outdoor_temp, duration_sec),
                                  lambda err: self.logger("ServiceCoordinator: onDefrostComplete failed", err))
        self._prev_defrosting = defrosting

        # Diagnostics aan de snapshot toevoegen voordat die doorgaat
        snapshot.diagnostics = DiagnosticsSnapshot(
            connectionQuality=self._connection_quality,
            consecutiveFastPollFailures=self._consecutive_fast_poll_failures,
            consecutiveSuperfastPollFailures=self._consecutive_superfast_poll_failures,
            lastSuccessfulFastPollAt=self._last_successful_fast_poll_at,
            lastErrorContext=self._last_error_context,
        )
        self._latest_snapshot = snapshot
        if source_poll_group == "medium":
            self._diy_polled = True

        if self.on_snapshot:
            self.on_snapshot(snapshot)

    def _handle_connected(self) -> None:
        self.logger("ServiceCoordinator: Modbus connected")
        self.service_health["modbus"] = True

        # Statusupdate na verbreken annuleren als de verbinding binnen de wachttijd terug is
        if self._disconnect_status_timer:
            self._homey.clear_timeout(self._disconnect_status_timer)
            self._disconnect_status_timer = None
            self.logger("ServiceCoordinator: Disconnect status timer cancelled (reconnected in time)")

        # Alleen een TCP-verbinding bewijst niet dat Modbus gezond is: zichtbaar herstel pas bij een
        # geldige snapshot.
        self._consecutive_fast_poll_failures = 0
        self._consecutive_superfast_poll_failures = 0
        self._consecutive_non_fast_required_failures = 0
        self._error_count_by_context.clear()

    def _handle_disconnected(self, reason: str) -> None:
        self.logger("ServiceCoordinator: Modbus disconnected:", reason)
        self.service_health["modbus"] = False
        # Non-fast-teller terug bij verbreken; _structurally_unsupported_fast blijft staan
        self._consecutive_non_fast_required_failures = 0
        # Direct offline (de wachttijd bepaalt wat zichtbaar wordt)
        self._set_connection_quality("offline")
        node_compat.spawn(self.energy_tracking.set_connection_state(False),
                          lambda err: self.logger("ServiceCoordinator: setConnectionState(false) failed", err))

        # Zichtbare status pas na 1 minuut — korte onderbrekingen blijven onzichtbaar
        if self._disconnect_status_timer:
            self._homey.clear_timeout(self._disconnect_status_timer)

        def grace_elapsed() -> None:
            self._disconnect_status_timer = None
            self.logger("ServiceCoordinator: Disconnect grace period elapsed, updating status")
            was_visible_connected = self._visible_connection_connected
            self._set_connection_capabilities(False, reason)
            if was_visible_connected:
                self._increment_daily_disconnect_count()
            # Pas na de wachttijd onbeschikbaar
            self.device.set_unavailable("Modbus-verbinding verbroken")

        self._disconnect_status_timer = self._homey.set_timeout(grace_elapsed, 60_000)

    def _set_connection_capabilities(self, connected: bool, reason: str | None) -> None:
        self._visible_connection_connected = connected
        timestamp = format_day_month_time(datetime.now(UTC), self._homey.clock.get_timezone())
        status = f"Connected: {timestamp}" if connected else (
            f"Disconnected: {timestamp}{f' ({reason})' if reason else ''}")
        if self.device.has_capability("adlar_connection_active"):
            self.device.set_capability_value("adlar_connection_active", connected)
        if self.device.has_capability("adlar_connection_status"):
            self.device.set_capability_value("adlar_connection_status", status)

    def _increment_daily_disconnect_count(self) -> None:
        if not self.device.has_capability("adlar_daily_disconnect_count"):
            return
        now = now_ms()
        if now - self._last_disconnect_count_ms < 60_000:
            return
        self._last_disconnect_count_ms = now
        current = self.device.get_capability_value("adlar_daily_disconnect_count") or 0
        self.device.set_capability_value("adlar_daily_disconnect_count", current + 1)

    def _handle_error(self, err: Exception, context: str) -> None:
        self.logger(f"ServiceCoordinator: Modbus error [{context}]:", str(err))
        if isinstance(err, ModbusResponseMismatchError) or (isinstance(err, ModbusBlockError)
                                                              and err.code == "mismatch"):
            self.warn(f"ServiceCoordinator: Modbus response rejected [{context}]:", str(err))
        elif (isinstance(err, ModbusBlockError) and err.code == "timeout"
              and self._timeout_watch.missed(err.block_start, now_ms())):
            self.warn(f"{self.device.get_name()}: {self._timeout_watch.message(self._homey.get_language())}")

        # Foutindeling en tellers
        self._last_error_context = context
        self._error_count_by_context[context] = self._error_count_by_context.get(context, 0) + 1

        # Fouten buiten een blok (socket, FC06, FC05) — oude route
        if not isinstance(err, ModbusBlockError):
            if context.startswith("poll:superfast"):
                # Superfast is een extra: fouten worden gelogd maar tellen niet voor de verbindingskwaliteit
                self._consecutive_superfast_poll_failures += 1
                self.logger("ServiceCoordinator: Superfast poll failure (no quality impact): "
                            f"{self._consecutive_superfast_poll_failures}")
            elif context.startswith("poll:fast") or context.startswith("fc03"):
                self._consecutive_fast_poll_failures += 1
                self.logger(f"ServiceCoordinator: Fast poll failures: {self._consecutive_fast_poll_failures}")
                self._evaluate_connection_quality()
            return

        code, group_name, optional = err.code, err.group_name, err.optional

        # Optionele fouten raken de kwaliteit niet
        if optional:
            return

        if code == "unsupported" and group_name in ("fast", "superfast"):
            # Structureel stil: het verplichte FAST-blok bestaat niet op deze variant
            if not self._structurally_unsupported_fast:
                self._structurally_unsupported_fast = True
                self.logger(f"ServiceCoordinator: {group_name.upper()} required block unsupported — "
                            "device structurally silent")
                self.device.set_warning(f"{group_name.upper()} required block unsupported — no data")
            return  # geen kwaliteitsteller — geen verbindingsprobleem

        if code == "unsupported":
            return  # non-fast unsupported: geen effect op de kwaliteit

        if group_name == "superfast":
            self._consecutive_superfast_poll_failures += 1
            self.logger("ServiceCoordinator: Superfast poll failure (no quality impact): "
                        f"{self._consecutive_superfast_poll_failures}")
        elif group_name == "fast":
            self._consecutive_fast_poll_failures += 1
            self.logger(f"ServiceCoordinator: Fast poll failures: {self._consecutive_fast_poll_failures}")
            self._evaluate_connection_quality()
        else:
            self._consecutive_non_fast_required_failures += 1
            self.logger("ServiceCoordinator: Non-fast required failures: "
                        f"{self._consecutive_non_fast_required_failures}")
            self._evaluate_non_fast_connection_quality()

    def _evaluate_connection_quality(self) -> None:
        """Moet de verbindingskwaliteit naar degraded."""
        fast_degraded_threshold = 5
        superfast_degraded_threshold = 10
        if self._connection_quality == "online" and (
                self._consecutive_fast_poll_failures >= fast_degraded_threshold
                or self._consecutive_superfast_poll_failures >= superfast_degraded_threshold):
            self._set_connection_quality("degraded")

    def _on_poll_group_succeeded(self, group_name: str) -> None:
        """Non-fast-teller terug bij een geslaagde non-fast poll."""
        if group_name in ("fast", "superfast"):
            return  # die gebruiken het data-event
        self._consecutive_non_fast_required_failures = 0
        self.logger(f"ServiceCoordinator: Poll group succeeded: {group_name} — non-fast teller gereset")
        if (self._connection_quality == "degraded" and self._consecutive_fast_poll_failures == 0
                and self._consecutive_superfast_poll_failures == 0):
            self._set_connection_quality("online")

    def _evaluate_non_fast_connection_quality(self) -> None:
        """Degraderen non-fast-fouten de kwaliteit."""
        non_fast_degraded_threshold = 6
        if (self._connection_quality == "online"
                and self._consecutive_non_fast_required_failures >= non_fast_degraded_threshold):
            self._set_connection_quality("degraded")

    def _set_connection_quality(self, quality: ConnectionQuality) -> None:
        """Verbindingskwaliteit instellen en koppelen aan de apparaatstatus."""
        if self._connection_quality == quality:
            return
        self.logger(f"ServiceCoordinator: Connection quality: {self._connection_quality} → {quality}")
        self._connection_quality = quality

        # Degraded-naar-offline-timer starten of annuleren
        if quality == "degraded":
            if not self._degraded_since_timer:
                def degraded_timeout() -> None:
                    self._degraded_since_timer = None
                    self.logger("ServiceCoordinator: Degraded timeout — setting offline")
                    self._set_connection_quality("offline")
                    self._mark_poll_timeout_offline()

                self._degraded_since_timer = self._homey.set_timeout(degraded_timeout, DEGRADED_TO_OFFLINE_MS)
        elif self._degraded_since_timer:
            self._homey.clear_timeout(self._degraded_since_timer)
            self._degraded_since_timer = None

        if quality == "online":
            # De structurele waarschuwing gaat voor een schone online-status
            if self._structurally_unsupported_fast:
                self.device.set_warning("FAST required block unsupported — no data")
            else:
                self.device.set_available()
                self.device.set_warning(None)
        elif quality == "degraded":
            self.device.set_warning("Gedeeltelijke Modbus-communicatiefout — data kan verouderd zijn")
        # 'offline' loopt via _disconnect_status_timer, behalve bij een poll-timeout zonder verbreken.

    def _mark_poll_timeout_offline(self) -> None:
        was_visibly_connected = self._visible_connection_connected
        self._set_connection_capabilities(False, "poll timeout")
        if was_visibly_connected:
            self._increment_daily_disconnect_count()
        self.device.set_unavailable("Modbus reageert niet op polling")
        self._homey.spawn(self.modbus_connection.force_reconnect("poll timeout"))

    def _mark_poll_recovered_online(self) -> None:
        self._consecutive_fast_poll_failures = 0
        self._consecutive_superfast_poll_failures = 0
        self._consecutive_non_fast_required_failures = 0
        self._error_count_by_context.clear()

        self._set_connection_quality("online")
        # Na een herstart begint de zichtbaarheidsvlag op true terwijl de status nog offline kan zijn:
        # bij bewezen herstel gelijktrekken.
        self._set_connection_capabilities(True, None)

        if not self._structurally_unsupported_fast:
            self.device.set_available()
            self.device.set_warning(None)
        node_compat.spawn(self.energy_tracking.set_connection_state(True), lambda err: self.logger(
            "ServiceCoordinator: setConnectionState(true) after poll recovery failed", err))
        self.adaptive_control.on_connection_restored()

    # ── Publieke API ───────────────────────────────────────────────────────────

    async def set_temperature(self, type_: str, value: float) -> None:
        await self.modbus_connection.set_temperature(type_, value)  # type: ignore[arg-type]

    async def set_main_switch(self, value: bool) -> None:
        await self.modbus_connection.set_main_switch(value)

    async def set_mode(self, mode: int) -> None:
        await self.modbus_connection.set_mode(mode)

    async def set_heating_curve(self, curve: int) -> None:
        await self.modbus_connection.set_heating_curve(curve)

    async def set_hot_water_curve(self, curve: int) -> None:
        await self.modbus_connection.set_hot_water_curve(curve)

    async def set_cooling_curve(self, curve: int) -> None:
        await self.modbus_connection.set_cooling_curve(curve)

    async def set_floor_heating_curve(self, curve: int) -> None:
        await self.modbus_connection.set_floor_heating_curve(curve)

    async def set_diy_heating_curve(self, k: float, b: float) -> None:
        await self.modbus_connection.set_diy_heating_curve(k, b)

    async def set_user_mode(self, mode: Literal[0, 1, 2]) -> None:
        await self.modbus_connection.set_user_mode(mode)

    def is_connected(self) -> bool:
        return self.modbus_connection.is_device_connected()

    def get_temperature_scale(self) -> TemperatureRegisterScale:
        return self.modbus_connection.get_temperature_scale()

    async def on_settings(self, old_settings: dict, new_settings: dict, changed_keys: list[str]) -> None:
        """Gewijzigde instellingen naar de services (SettingsManagerService logt in de hoofdrepo alleen)."""
        if self.energy_tracking:
            await self.energy_tracking.on_settings(old_settings, new_settings, changed_keys)
        if self.adaptive_control:
            await self.adaptive_control.on_settings(old_settings, new_settings, changed_keys)

            # Ander gebouwprofiel: zachte reset van het gebouwmodel, na adaptive_control.on_settings, zodat een reset
            # in dezelfde wijziging gevolgd wordt door het nieuwe profiel
            if "building_profile" in changed_keys:
                new_profile = new_settings.get("building_profile")
                try:
                    await self.adaptive_control.get_building_model_service().soft_reset(new_profile)
                    self.logger("ServiceCoordinator: Building model soft-reset for new profile:", new_profile)
                except Exception as err:  # noqa: BLE001
                    self.logger("ServiceCoordinator: Building model soft-reset failed (non-critical)", err)
        if self.building_insights:
            # Beoordeelt opnieuw zodra de instellingen bewaard zijn: een verouderd advies "wijzig naar X" maakt dan plaats
            # voor de controle van het nieuwe profiel
            try:
                await self.building_insights.on_settings_changed(new_settings)
            except Exception as err:  # noqa: BLE001
                self.logger("ServiceCoordinator: BuildingInsights settings update failed (non-critical)", err)

    def get_rolling_cop_calculator(self) -> Any:
        getter = getattr(self.device, "get_rolling_cop_calculator", None)
        return getter() if callable(getter) else None

    async def update_flow_cards(self) -> None:
        capabilities = await self.capability_health.detect_capabilities_with_data()
        await self.flow_card_manager.update_flow_cards(capabilities)

    def get_flow_card_manager(self) -> FlowCardManagerService:
        return self.flow_card_manager

    def get_adaptive_control(self) -> AdaptiveControlService:
        return self.adaptive_control

    def get_building_insights(self) -> BuildingInsightsService:
        return self.building_insights

    def _resolve_adaptive_setpoint(self) -> dict | None:
        """Water-setpoint van de adaptieve regeling per stand (0x0304): verwarmen 0x0301, vloer 0x0303, anders None."""
        raw = self.device.get_capability_value("adlar_mode")
        try:
            mode = float(raw)
        except (TypeError, ValueError):
            return None
        if raw is None or not math.isfinite(mode):
            return None
        target = mode_to_space_setpoint_target(int(mode)) if mode.is_integer() else None
        limits = self._latest_snapshot.control.heatingLimits if self._latest_snapshot else None
        if target == "heating":
            reg = CONTROL_REGISTERS["tempSetHeating"]
            return {"capability": "target_temperature", "min": reg["min"], "max": reg["max"],
                    "label": "heating setpoint 0x0301", "heatPumpLimits": limits}
        if target == "floor":
            reg = CONTROL_REGISTERS["tempSetFloorHeating"]
            return {"capability": "target_temperature.floor", "min": reg["min"], "max": reg["max"],
                    "label": "floor heating setpoint 0x0303", "heatPumpLimits": limits}
        return None

    def _resolve_heat_pump_curve(self, outdoor_temp: float | None) -> Any:
        """De DIY-stooklijn bij T1 (of de buitentemperatuur van de app); 'pending' tot de DIY-registers gelezen zijn."""
        diy = self._latest_snapshot.diy if self._latest_snapshot else None
        if not diy and not self._diy_polled:
            return "pending"
        if not diy or not diy.active or not (diy.slopeK < 0):
            return None
        sensor = self._latest_snapshot.sensors.get("ambientT1")
        ambient = sensor.value if sensor is not None and sensor.value is not None else outdoor_temp
        return diy.calcSetpoint(ambient) if ambient is not None else None

    def get_diy_app_curve(self) -> Any:
        diy = self._latest_snapshot.diy if self._latest_snapshot else None
        if not diy:
            return None if self._diy_polled else "pending"
        return diy_curve_to_app_curve(diy.slopeK, diy.interceptB)

    async def _restore_external_inputs(self) -> None:
        """Externe invoer uit de opslag terug in de capabilities; buitentemperatuur alleen als jonger dan 4 uur."""
        device = self.device
        outdoor = device.get_store_value("external_outdoor_temp")
        outdoor_ts = device.get_store_value("external_outdoor_temp_timestamp")
        if isinstance(outdoor, (int, float)) and not isinstance(outdoor, bool):
            if is_external_value_fresh(outdoor_ts, now_ms(), 4 * 60 * 60 * 1000):
                if device.has_capability("adlar_external_ambient"):
                    device.set_capability_value("adlar_external_ambient", outdoor)
                self.logger(f"ServiceCoordinator: Restored external outdoor temp: {outdoor}°C")
            else:
                self.logger("ServiceCoordinator: External outdoor temp too old — skipped")
        for key, capability in (("external_wind_speed", "adlar_external_wind_speed"),
                                ("external_solar_power", "adlar_external_solar_power"),
                                ("external_solar_radiation", "adlar_external_solar_radiation")):
            value = device.get_store_value(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if device.has_capability(capability):
                    device.set_capability_value(capability, value)
                self.logger(f"ServiceCoordinator: Restored {key}: {value}")

    def get_energy_tracking(self) -> EnergyTrackingService:
        return self.energy_tracking

    def get_current_snapshot(self) -> DataSnapshot | None:
        return self._latest_snapshot

    def get_change_log(self, mode: RegisterChangeLogMode | None = None) -> dict[int, RegisterChangeEntry]:
        return self.modbus_connection.get_change_log(mode)

    async def read_parameter_bank_words(self, start: int, count: int) -> list[int]:
        return await self.modbus_connection.read_parameter_bank_words(start, count)

    def get_parameter_ranges(self) -> list[ParameterBankRange]:
        return self.modbus_connection.get_parameter_ranges()

    async def read_parameter_ranges(self, addresses: list[int], refresh: bool = False) -> list[ParameterBankRange]:
        return await self.modbus_connection.read_parameter_ranges(addresses, refresh)

    def get_response_stats(self) -> ModbusResponseStats:
        return self.modbus_connection.get_response_stats()

    def get_register_cache(self) -> dict[int, int]:
        return self.modbus_connection.get_register_cache()

    async def read_register(self, addr: int) -> int:
        return await self.modbus_connection.read_register(addr)

    async def read_coil(self, addr: int) -> int:
        return await self.modbus_connection.read_coil(addr)

    async def write_raw(self, addr: int, raw_value: int, is_coil: bool) -> None:
        await self.modbus_connection.write_raw(addr, raw_value, is_coil)

    def get_service_health(self) -> dict[str, bool]:
        return dict(self.service_health)

    def get_service_diagnostics(self) -> dict[str, Any]:
        return {
            "coordinator": {"initialized": self.is_initialized, "serviceHealth": dict(self.service_health)},
            "modbus": self.modbus_connection.get_diagnostics(),
            "capabilityHealth": self.capability_health.generate_diagnostics_report(),
            "connectionQuality": self._connection_quality,
        }

    # ── Opruimen ───────────────────────────────────────────────────────────────

    async def destroy(self) -> None:
        self.logger("ServiceCoordinator: Destroying")
        self.device.off("external-data:flow", self._on_external_flow)
        self.device.off("capability:health-degraded", self._on_health_changed)
        self.device.off("capability:health-recovered", self._on_health_changed)
        if self._health_check_interval:
            self._homey.clear_interval(self._health_check_interval)
            self._health_check_interval = None
        if self._defrost24h_interval:
            self._homey.clear_interval(self._defrost24h_interval)
            self._defrost24h_interval = None
        for attr in ("_disconnect_status_timer", "_disconnect_daily_reset_timer", "_degraded_since_timer"):
            handle = getattr(self, attr)
            if handle:
                self._homey.clear_timeout(handle)
                setattr(self, attr, None)
        try:
            self.capability_health.destroy()
            self.energy_tracking.destroy()
            self.flow_card_manager.destroy()
            await self.building_insights.destroy()
            try:
                await self.adaptive_control.save_energy_optimizer_state()
            except Exception as err:  # noqa: BLE001
                self.logger("ServiceCoordinator: saveEnergyOptimizerState failed", err)
            await self.adaptive_control.destroy()
            await self.modbus_connection.destroy()
        except Exception as err:  # noqa: BLE001
            self.logger("ServiceCoordinator: Error during cleanup", err)
        self.service_health.clear()
        self.is_initialized = False
        self.logger("ServiceCoordinator: Destroyed")
