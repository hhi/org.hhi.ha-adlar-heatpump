"""Hulpmiddelen voor de geporte tests van de adaptieve regeling: een echt HomeyDevice (de vertaallaag) als apparaat.

De hoofdrepo bouwt per test een nagemaakt `this` of device-object; hier draait de service op hetzelfde device als in
Home Assistant, met de standaardinstellingen van de driver.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from custom_components.adlar_heatpump.drivers.intelligent_heatpump_modbus.device import DRIVER_COMPOSE_CAPABILITIES
from custom_components.adlar_heatpump.homey.device import HomeyDevice
from custom_components.adlar_heatpump.lib.modbus.services.adaptive_control_service import AdaptiveControlService
from custom_components.adlar_heatpump.settings_data import SETTING_DEFAULTS


class TestDevice(HomeyDevice):
    """HomeyDevice met de capabilities van de Modbus-driver; logregels in ``logs``."""

    __test__ = False

    def __init__(self, settings: dict | None = None, store: dict | None = None,
                 capabilities: list[str] | None = None, with_defaults: bool = True,
                 timezone: str = "Europe/Amsterdam") -> None:
        """``with_defaults=False``: alleen de opgegeven instellingen, zoals de nagemaakte devices van de hoofdrepo."""
        base = SETTING_DEFAULTS if with_defaults else {}
        super().__init__(name="test", settings={**base, **(settings or {})}, store=dict(store or {}),
                         save_store=lambda _values: None, get_timezone=lambda: timezone,
                         initial_capabilities=list(DRIVER_COMPOSE_CAPABILITIES if capabilities is None
                                                   else capabilities), get_language=lambda: "en")
        self.logs: list[str] = []
        self.coordinator: Any = None
        # Wat de tests van de hoofdrepo met nagemaakte objecten opvangen: triggers, meldingen en geschreven waarden
        self.triggers: list[dict] = []
        self.notifications: list[str] = []
        self.writes: list[tuple[str, Any]] = []
        flow = self.homey.flow
        original_card = flow.get_device_trigger_card
        seen: set[str] = set()

        def get_card(card_id: str):
            card = original_card(card_id)
            if card_id not in seen:
                seen.add(card_id)
                card.add_trigger_listener(lambda _device, tokens, state: self.triggers.append(
                    {"id": card_id, "tokens": tokens, "state": state}))
            return card

        flow.get_device_trigger_card = get_card

        async def notify(options: dict) -> None:
            self.notifications.append(options.get("excerpt"))

        self.homey.notifications.on_create = notify

    def set_capability_value(self, capability: str, value: Any) -> None:
        self.writes.append((capability, value))
        super().set_capability_value(capability, value)

    def log(self, *args: Any) -> None:
        self.logs.append(" ".join(str(a) for a in args))

    def get_outdoor_temperature_with_fallback(self) -> float | None:
        temp = self.get_capability_value("adlar_external_ambient")
        return self.get_capability_value("measure_temperature.ambient") if temp is None else temp


def make_service(device: TestDevice | None = None, **config: Any) -> AdaptiveControlService:
    device = device or TestDevice()
    logs = device.logs
    return AdaptiveControlService({"device": device, "logger": lambda *a: logs.append(" ".join(map(str, a))),
                                   **config})


def building_device(store: dict | None = None, settings: dict | None = None, indoor: float = 20.1,
                    staleness: str = "fresh", power_w: float = 1200, outdoor: float = 5,
                    values: dict | None = None) -> TestDevice:
    """Het device van de gebouwmodeltests van de hoofdrepo (mockDevice): verwarmen, geen ontdooiing, COP 3,5, de
    externe binnentemperatuur en het vermogen via een nagemaakte coördinator, en geen capabilities."""
    device = TestDevice({"building_model_enabled": True, "building_model_forgetting_factor": 0.999,
                         **(settings or {})}, store=store, capabilities=[], with_defaults=False)
    device._store = store if store is not None else device._store  # dezelfde dict, zoals `store` in de hoofdrepo
    device._values.update({"adlar_mode": "1", "adlar_state_defrost_state": False, "adlar_cop": 3.5, **(values or {})})
    external = SimpleNamespace(get_indoor_temperature=lambda: indoor, get_indoor_staleness=lambda: staleness)
    device.coordinator = SimpleNamespace(
        get_adaptive_control=lambda: SimpleNamespace(get_external_temperature_service=lambda: external),
        get_energy_tracking=lambda: SimpleNamespace(get_current_power_measurement=lambda: {"value": power_w}))
    device.get_outdoor_temperature_with_fallback = lambda: outdoor
    return device


def make_building_model(device: TestDevice, **config: Any):
    from custom_components.adlar_heatpump.lib.modbus.services.building_model_service import BuildingModelService

    logs = device.logs
    return BuildingModelService({"device": device, "buildingProfile": "average",
                                 "logger": lambda *a: logs.append(" ".join(map(str, a))), **config})
