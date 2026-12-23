"""Port van lib/tuya/services/service-coordinator.ts: start en verbindt de services van één Tuya-warmtepomp.

Niet geport, zoals bij Modbus: SettingsManagerService (logt in de hoofdrepo alleen) en
HeatingCurveVisualizationService (een Homey-afbeelding). Het device heet in de hoofdrepo `serviceCoordinator`;
in de port, zoals bij Modbus, `coordinator`.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ...shared import node_compat
from ...shared.error_types import CategorizedError
from ..definitions.adlar_mapping import ALL_ARRAYS_SWAPPED
from .adaptive_control_service import AdaptiveControlService
from .building_insights_service import BuildingInsightsService
from .capability_health_service import CapabilityHealthService
from .energy_tracking_service import EnergyTrackingService
from .flow_card_manager_service import FlowCardManagerService
from .tuya_connection_service import TuyaConnectionService

# Instellingen die het prestatierapport raken (v2.9.11)
REPORT_DOMAIN_KEYS = ("cop_calculation_enabled", "adaptive_control_enabled", "price_optimizer_enabled")


@dataclass
class ServiceInitializationResult:
    success: bool = True
    failedServices: list[str] = field(default_factory=list)  # noqa: N815
    errors: list[Exception] = field(default_factory=list)


class ServiceCoordinator:
    def __init__(self, *, device: Any, logger: Callable[..., None] | None = None,
                 on_dashboard_data: Callable[[dict], None] | None = None,
                 on_dashboard_connection: Callable[[bool], None] | None = None,
                 create_link: Callable[..., Any] | None = None) -> None:
        self.device = device
        self.logger = logger or (lambda *args: None)
        self._on_dashboard_data = on_dashboard_data
        self._on_dashboard_connection = on_dashboard_connection
        self._create_link = create_link
        self.is_initialized = False
        self.service_health: dict[str, bool] = {}
        self._health_check_interval: Any = None
        self._handlers: dict[str, Callable[..., None]] = {}

        self._initialize_services()
        self._setup_service_event_handlers()

    @property
    def _homey(self) -> Any:
        return self.device.homey

    # ── Aanmaken ───────────────────────────────────────────────────────────────

    def _initialize_services(self) -> None:
        self.logger("ServiceCoordinator: Initializing all services")
        options = {"device": self.device, "logger": self.logger}

        self.capability_health = CapabilityHealthService(options)

        def read_internal_power() -> dict | None:
            connection = getattr(self, "tuya_connection", None)
            timestamp = connection.get_last_data_received_at() if connection is not None else None
            value = (self.device.get_capability_value("measure_power.internal")
                     if self.device.has_capability("measure_power.internal") else None)
            is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
            return {"value": value, "timestamp": timestamp} if is_number and timestamp else None

        self.energy_tracking = EnergyTrackingService(device=self.device, logger=self.logger,
                                                     read_internal_power=read_internal_power)
        self.adaptive_control = AdaptiveControlService(dict(options))

        # Vóór het flowkaartbeheer, dat er de inzichtkaarten mee registreert
        self.building_insights = BuildingInsightsService({
            "device": self.device, "logger": self.logger,
            "buildingModelService": self.adaptive_control.get_building_model_service(),
            "adaptiveControlService": self.adaptive_control,
        })
        self.flow_card_manager = FlowCardManagerService({
            **options,
            "onExternalPowerData": self.energy_tracking.receive_external_power_data,
            "onExternalPricesData": self.adaptive_control.receive_external_prices_data,
            "buildingInsightsService": self.building_insights,
        })

        extra = {"create_link": self._create_link} if self._create_link else {}
        self.tuya_connection = TuyaConnectionService(
            device=self.device, logger=self.logger,
            on_data=self._handle_tuya_data, on_dp_refresh=self._handle_tuya_data,
            on_connected=self._handle_tuya_connected, on_disconnected=self._handle_tuya_disconnected,
            on_error=self._handle_tuya_error, **extra)

        self.service_health.update({"settings": True, "capability": True, "energy": True, "tuya": False,
                                    "flowcard": True, "adaptive": True, "heatingcurve": True, "insights": True})
        self.logger("ServiceCoordinator: All services initialized")

    def _setup_service_event_handlers(self) -> None:
        self.logger("ServiceCoordinator: Setting up inter-service event handlers")
        self._remove_event_handlers()

        # Meteen, zoals in de hoofdrepo: na het afsluiten zou een wachtende taak opnieuw timers starten
        def update_flow_cards(after: str) -> Callable[[dict], None]:
            def handler(event: dict) -> None:
                self.logger(f"ServiceCoordinator: Capability health {after}", event.get("capability"))
                node_compat.spawn(self.flow_card_manager.update_flow_cards(), lambda err: self.logger(
                    f"ServiceCoordinator: Error updating flow cards after health {after}", err), eager=True)
            return handler

        def health_report(report: Any) -> None:
            overall = report.get("overall") if isinstance(report, dict) else None
            self.logger("ServiceCoordinator: Health report generated", overall)

        self._handlers = {
            "capability:health-degraded": update_flow_cards("degraded"),
            "capability:health-recovered": update_flow_cards("recovered"),
            "capability:health-report": health_report,
            "energy:total-reset": lambda *_: self.logger("ServiceCoordinator: External energy total reset"),
            "energy:daily-reset": lambda *_: self.logger("ServiceCoordinator: External energy daily reset"),
            "diagnostics:capability-report": lambda diagnostics: self.logger(
                "ServiceCoordinator: Capability diagnostics report generated", diagnostics),
        }
        for event, handler in self._handlers.items():
            self.device.on(event, handler)
        self.logger("ServiceCoordinator: Inter-service event handlers configured (with cleanup refs)")

    def _remove_event_handlers(self) -> None:
        for event, handler in self._handlers.items():
            self.device.off(event, handler)
        self._handlers = {}

    # ── Starten ────────────────────────────────────────────────────────────────

    async def initialize(self, tuya_config: dict[str, Any]) -> ServiceInitializationResult:
        self.logger("ServiceCoordinator: Starting service initialization sequence")
        result = ServiceInitializationResult()
        try:
            self.capability_health.start()
            self.logger("ServiceCoordinator: Capability health service started")
            await self.energy_tracking.initialize()
            self.logger("ServiceCoordinator: Energy tracking service initialized")
            await self.flow_card_manager.initialize()
            self.logger("ServiceCoordinator: Flow card manager initialized")
            await self.adaptive_control.initialize()
            self.logger("ServiceCoordinator: Adaptive control service initialized")

            self.energy_tracking.set_energy_price_optimizer(self.adaptive_control.get_energy_optimizer())
            self.logger("ServiceCoordinator: EnergyPriceOptimizer injected into EnergyTrackingService")

            await self.building_insights.initialize()
            self.logger("ServiceCoordinator: Building insights service initialized")

            # De verbinding als laatste (faalt het vaakst)
            try:
                await self.tuya_connection.initialize(tuya_config)
                self.service_health["tuya"] = True
                self.logger("ServiceCoordinator: Tuya connection service initialized successfully")
            except Exception as err:  # noqa: BLE001
                self.logger("ServiceCoordinator: Tuya connection failed during initialization", err)
                result.failedServices.append("tuya")
                result.errors.append(err)
                self.service_health["tuya"] = False

            self._start_service_health_monitoring()
            self.is_initialized = True
            self.logger("ServiceCoordinator: Service initialization sequence completed", {
                "success": result.success, "failedServices": len(result.failedServices)})
        except Exception as err:  # noqa: BLE001
            self.logger("ServiceCoordinator: Critical error during service initialization", err)
            result.success = False
            result.errors.append(err)
        return result

    def _start_service_health_monitoring(self) -> None:
        self._health_check_interval = self._homey.set_interval(self._perform_service_health_check, 60000)
        self.logger("ServiceCoordinator: Service health monitoring started")

    def _perform_service_health_check(self) -> None:
        previous = dict(self.service_health)
        self.service_health["tuya"] = self.tuya_connection.is_device_connected()
        changed = False
        for service, healthy in self.service_health.items():
            if previous.get(service) != healthy:
                changed = True
                self.logger(f"ServiceCoordinator: Service {service} health changed to "
                            f"{'healthy' if healthy else 'unhealthy'}")
        if changed:
            self.device.emit("service:health-changed", {"health": dict(self.service_health),
                                                       "timestamp": node_compat.now_ms()})

    # ── Verbinding ─────────────────────────────────────────────────────────────

    def _handle_tuya_data(self, data: dict) -> None:
        dps = data.get("dps") if isinstance(data, dict) else None
        if not isinstance(dps, dict):
            self.logger("ServiceCoordinator: handleTuyaData received invalid dps, skipping processing", {"dps": dps})
            return
        if self._on_dashboard_data:
            self._on_dashboard_data(dps)
        self.logger("ServiceCoordinator: handleTuyaData called with DPS keys:", [str(key) for key in dps])

        update = getattr(self.device, "update_capabilities_from_dps", None)
        if callable(update):
            self.logger("ServiceCoordinator: Calling device.updateCapabilitiesFromDps()")
            update(dps)
        else:
            self.logger("ServiceCoordinator: WARNING - device.updateCapabilitiesFromDps not found or not a function",
                        {"deviceExists": self.device is not None, "updateFnType": type(update).__name__})

        for dps_id, value in dps.items():
            try:
                number = int(dps_id)
            except (TypeError, ValueError):
                continue
            capability = ALL_ARRAYS_SWAPPED.get(number)
            if capability:
                self.capability_health.update_capability_health(capability, value)

        node_compat.spawn(self.energy_tracking.update_intelligent_power_measurement(), lambda err: self.logger(
            "ServiceCoordinator: Error updating intelligent power measurement", err))

    def _set_energy_connection_state(self, connected: bool) -> None:
        node_compat.spawn(self.energy_tracking.set_connection_state(connected), lambda err: self.logger(
            "ServiceCoordinator: Failed to set energy tracking connection state:", err))

    def _handle_tuya_connected(self) -> None:
        if self._on_dashboard_connection:
            self._on_dashboard_connection(True)
        self.logger("ServiceCoordinator: Tuya device connected")
        self.service_health["tuya"] = True
        self._set_energy_connection_state(True)
        # Na herverbinden direct een regelcyclus in plaats van tot 5 minuten wachten
        self.adaptive_control.on_connection_restored()

    def _handle_tuya_disconnected(self) -> None:
        if self._on_dashboard_connection:
            self._on_dashboard_connection(False)
        self.logger("ServiceCoordinator: Tuya device disconnected")
        self.service_health["tuya"] = False
        self._set_energy_connection_state(False)

    def _handle_tuya_error(self, error: CategorizedError) -> None:
        self.logger("ServiceCoordinator: Tuya error received", error.user_message)
        if not error.recoverable:
            self.service_health["tuya"] = False

    # ── Toegang ────────────────────────────────────────────────────────────────

    def get_capability_health(self) -> CapabilityHealthService:
        return self.capability_health

    def get_energy_tracking(self) -> EnergyTrackingService:
        return self.energy_tracking

    def get_tuya_connection(self) -> TuyaConnectionService:
        return self.tuya_connection

    def get_flow_card_manager(self) -> FlowCardManagerService:
        return self.flow_card_manager

    def get_adaptive_control(self) -> AdaptiveControlService:
        return self.adaptive_control

    def get_building_insights(self) -> BuildingInsightsService:
        return self.building_insights

    def on_defrost_complete(self, outdoor_temp: float, duration_sec: float) -> None:
        """Ontdooicyclus voorbij (DPS 33 true → false): naar de DefrostLearner van de adaptieve regeling (v2.9.0)."""
        node_compat.spawn(self.adaptive_control.on_defrost_complete(outdoor_temp, duration_sec), lambda err: self.logger(
            "ServiceCoordinator: Failed to notify defrost complete", {"error": str(err)}))

    async def on_settings(self, old_settings: dict, new_settings: dict, changed_keys: list[str]) -> None:
        await self.energy_tracking.on_settings(old_settings, new_settings, changed_keys)

        # Niet kritiek: de andere instellingen worden toch bewaard
        try:
            await self.adaptive_control.on_settings(old_settings, new_settings, changed_keys)
        except Exception as err:  # noqa: BLE001
            self.logger("ServiceCoordinator: AdaptiveControl settings update failed (non-critical)", err)

        if "building_profile" in changed_keys:
            new_profile = new_settings.get("building_profile")
            try:
                await self.adaptive_control.get_building_model_service().soft_reset(new_profile)
                self.logger("ServiceCoordinator: Building model soft-reset for new profile:", new_profile)
                # Een verouderd advies "wijzig naar X" vervangen door de controle van het nieuwe profiel
                await self.building_insights.evaluate_insights()
                self.logger("ServiceCoordinator: Building insights re-evaluated after profile change")
            except Exception as err:  # noqa: BLE001
                self.logger("ServiceCoordinator: Building model soft-reset failed (non-critical)", err)

        try:
            await self.building_insights.on_settings_changed(new_settings)
        except Exception as err:  # noqa: BLE001
            self.logger("ServiceCoordinator: BuildingInsights settings update failed (non-critical)", err)

        if any(key in REPORT_DOMAIN_KEYS for key in changed_keys):
            try:
                await self.flow_card_manager.refresh_performance_report_silently()
            except Exception as err:  # noqa: BLE001
                self.logger("ServiceCoordinator: Performance report refresh after settings change failed "
                            "(non-critical)", err)

    async def update_flow_cards(self) -> None:
        capabilities = await self.capability_health.detect_capabilities_with_data()
        await self.flow_card_manager.update_flow_cards(capabilities)

    async def force_reconnection(self) -> None:
        self.logger("ServiceCoordinator: Forcing Tuya reconnection")
        try:
            await self.tuya_connection.force_reconnect()
            self.service_health["tuya"] = True
        except Exception as err:
            self.logger("ServiceCoordinator: Force reconnection failed", err)
            self.service_health["tuya"] = False
            raise

    async def receive_external_power_data(self, power_value: float) -> None:
        await self.energy_tracking.receive_external_power_data(power_value)

    def get_service_health(self) -> dict[str, bool]:
        return dict(self.service_health)

    def get_service_diagnostics(self) -> dict[str, Any]:
        return {
            "coordinator": {"initialized": self.is_initialized, "serviceHealth": dict(self.service_health),
                            "healthMonitoringActive": bool(self._health_check_interval)},
            "tuya": self.tuya_connection.get_diagnostics(),
            "capabilityHealth": self.capability_health.generate_diagnostics_report(),
        }

    # ── Opruimen ───────────────────────────────────────────────────────────────

    async def destroy(self) -> None:
        self.logger("ServiceCoordinator: Destroying service coordinator")
        if self._health_check_interval:
            self._homey.clear_interval(self._health_check_interval)
            self._health_check_interval = None
        try:
            self.capability_health.destroy()
            self.energy_tracking.destroy()
            await self.tuya_connection.destroy()
            self.flow_card_manager.destroy()
            await self.adaptive_control.destroy()  # bewaart de toestand van het gebouwmodel
            await self.building_insights.destroy()  # bewaart de inzichten (v2.5.0)
        except Exception as err:  # noqa: BLE001
            self.logger("ServiceCoordinator: Error during service cleanup", err)
        self._remove_event_handlers()
        self.service_health.clear()
        self.is_initialized = False
        self.logger("ServiceCoordinator: Service coordinator destroyed")
