"""Vertaallaag: de Homey-device-API op Home Assistant.

De geporte driver (drivers/...) roept dezelfde methoden aan als in de Homey-app. Deze laag vertaalt ze:

| Homey                         | Home Assistant                                              |
|-------------------------------|-------------------------------------------------------------|
| capabilities + setCapabilityValue | waarden hier; entiteiten luisteren mee (entity.py)      |
| waarden over een herstart     | eigen Store per config entry (`capability_values`)           |
| addCapability/removeCapability| entiteit toevoegen of uit het entiteitenregister halen       |
| getSettings/getSetting        | data + opties van de config entry, met de Homey-standaarden  |
| getStoreValue/setStoreValue   | helpers.storage.Store per config entry                       |
| homey.setTimeout/setInterval  | loop.call_later; bij unload allemaal opgeruimd               |
| homey.clock.getTimezone       | tijdzone van Home Assistant                                  |
| setAvailable/setUnavailable   | beschikbaarheid van alle entiteiten                          |
| setWarning                    | waarschuwing in het log (één keer per wijziging)             |
| homey.__                      | teksten uit locales van de hoofdrepo, in de taal van HA      |
| homey.flow: triggerkaarten    | apparaattriggers (device_trigger.py), per flow gefilterd     |
| homey.flow: voorwaardekaarten | apparaatvoorwaarden (device_condition.py), synchroon         |
| homey.flow: actiekaarten      | acties van de koppeling (services.py), tokens als antwoord   |

Verschillen met Homey: setCapabilityValue is synchroon (Homey: een promise die meestal met .catch(() => {})
wordt genegeerd). homey.__ kent alleen de secties die tools/generate_locales.py meeneemt.
"""
from __future__ import annotations

import asyncio
import copy
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ..lib.modbus.protocol.locales_data import LOCALES
from ..lib.shared.node_compat import AsyncioTimerProvider, EventEmitter, spawn

_LOGGER = logging.getLogger(__package__.rsplit(".", 1)[0])

CAPABILITIES_STORE_KEY = "__capabilities"


class HomeyTimers(AsyncioTimerProvider):
    """Timers zoals homey.setTimeout: houdt de handles bij, zodat unload ze allemaal stopt."""

    def __init__(self) -> None:
        self._timeouts: set[asyncio.TimerHandle] = set()
        self._intervals: list[dict] = []

    def set_timeout(self, fn: Callable[[], Any], ms: float) -> asyncio.TimerHandle:
        holder: dict[str, asyncio.TimerHandle] = {}

        def run() -> None:
            self._timeouts.discard(holder["handle"])
            fn()

        holder["handle"] = super().set_timeout(run, ms)
        self._timeouts.add(holder["handle"])
        return holder["handle"]

    def clear_timeout(self, handle: asyncio.TimerHandle | None) -> None:
        if handle is not None:
            self._timeouts.discard(handle)
        super().clear_timeout(handle)

    def set_interval(self, fn: Callable[[], Any], ms: float) -> dict:
        handle = super().set_interval(fn, ms)
        self._intervals.append(handle)
        return handle

    def clear_interval(self, handle: dict | None) -> None:
        if handle in self._intervals:
            self._intervals.remove(handle)
        super().clear_interval(handle)

    def clear_all(self) -> None:
        for handle in list(self._timeouts):
            super().clear_timeout(handle)
        self._timeouts.clear()
        for interval in list(self._intervals):
            super().clear_interval(interval)
        self._intervals.clear()


class HomeyClock:
    def __init__(self, get_timezone: Callable[[], str]) -> None:
        self._get_timezone = get_timezone

    def get_timezone(self) -> str:
        return self._get_timezone()


def translate(language: str, key: str, tokens: dict | None = None) -> str:
    """Homey's `__(key, tokens)`: tekst in de taal, anders Engels, anders de sleutel zelf; ``__naam__`` wordt het token."""
    text = key
    for lang in (language, "en"):
        node: Any = LOCALES.get(lang)
        for part in key.split("."):
            node = node.get(part) if isinstance(node, dict) else None
        if isinstance(node, str):
            text = node
            break
    for name, value in (tokens or {}).items():
        text = text.replace(f"__{name}__", str(value))
    return text


class SettingsError(Exception):
    """Een instelling die `onSettings` weigert (in Homey: een fout uit onSettings; de waarden worden niet bewaard).

    ``key`` is de sleutel onder ``errors`` in de locales van de hoofdrepo, ``tokens`` de waarden in de tekst.
    """

    def __init__(self, key: str, message: str, tokens: dict | None = None) -> None:
        super().__init__(message)
        self.key = key
        self.tokens = tokens or {}


@dataclass
class Flow:
    """Een flow met deze kaart: de velden (args) en wat er moet gebeuren als hij start (de tokens gaan mee)."""
    args: dict[str, Any]
    run: Callable[[dict], Any]


class FlowRegistry:
    """De flows per kaart-id. De HA-laag geeft elk device het register van zijn config entry, zodat automatiseringen
    zich al kunnen aanmelden voordat het device geladen is."""

    def __init__(self) -> None:
        self._flows: dict[str, list[Flow]] = {}
        self._listeners: list[Callable[[str], None]] = []

    def add(self, card_id: str, flow: Flow) -> Callable[[], None]:
        self._flows.setdefault(card_id, []).append(flow)
        self._changed(card_id)

        def remove() -> None:
            flows = self._flows.get(card_id, [])
            if flow in flows:
                flows.remove(flow)
                self._changed(card_id)

        return remove

    def on_change(self, listener: Callable[[str], None]) -> Callable[[], None]:
        """Na elke flow die erbij komt of verdwijnt, met de kaart-id."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener) if listener in self._listeners else None

    def _changed(self, card_id: str) -> None:
        for listener in list(self._listeners):
            listener(card_id)

    def flows(self, card_id: str) -> list[Flow]:
        return list(self._flows.get(card_id, []))


class FlowCardTriggerDevice(EventEmitter):
    """`homey.flow.getDeviceTriggerCard(id)`.

    `trigger` start, zoals Homey, elke flow met deze kaart waarvoor de run listener (met de velden van die flow en de
    state) true geeft; zonder run listener elke flow. `get_argument_values` geeft de velden van alle flows.
    """

    def __init__(self, card_id: str, registry: Callable[[], FlowRegistry]) -> None:
        super().__init__()
        self.id = card_id
        self._registry = registry
        self._run_listener: Callable[..., Awaitable[bool]] | None = None
        self._trigger_listeners: list[Callable[[Any, dict, dict], Any]] = []

    def register_run_listener(self, listener: Callable[..., Awaitable[bool]]) -> FlowCardTriggerDevice:
        self._run_listener = listener
        return self

    async def get_argument_values(self, device: Any) -> list[dict]:  # noqa: ARG002
        return [dict(flow.args) for flow in self._registry().flows(self.id)]

    def add_trigger_listener(self, listener: Callable[[Any, dict, dict], Any]) -> Callable[[], None]:
        """Voor tests: elke aanroep van `trigger`, los van flows."""
        self._trigger_listeners.append(listener)
        return lambda: self._trigger_listeners.remove(listener)

    async def trigger(self, device: Any, tokens: dict | None = None, state: dict | None = None) -> None:
        tokens, state = tokens or {}, state or {}
        for listener in list(self._trigger_listeners):
            result = listener(device, tokens, state)
            if asyncio.iscoroutine(result):
                await result
        for flow in self._registry().flows(self.id):
            if self._run_listener is not None:
                try:
                    if not await self._run_listener({**flow.args, "device": device}, state):
                        continue
                except Exception as err:  # noqa: BLE001 - Homey start de flow dan niet
                    _LOGGER.debug("Run listener van %s mislukt: %s", self.id, err)
                    continue
            flow.run(dict(tokens))


class FlowCardCondition:
    """`homey.flow.getConditionCard(id)`. De run listener is synchroon: Home Assistant controleert synchroon."""

    def __init__(self, card_id: str) -> None:
        self.id = card_id
        self._run_listener: Callable[[dict], bool] | None = None

    def register_run_listener(self, listener: Callable[[dict], bool]) -> FlowCardCondition:
        self._run_listener = listener
        return self

    def run(self, args: dict) -> bool:
        if self._run_listener is None:
            raise RuntimeError(f"Voorwaarde {self.id} is (nog) niet geregistreerd")
        return bool(self._run_listener(args))


class FlowCardAction:
    """`homey.flow.getActionCard(id)`: `run` geeft wat de run listener teruggeeft (de tokens van de kaart)."""

    def __init__(self, card_id: str) -> None:
        self.id = card_id
        self._run_listener: Callable[[dict], Awaitable[Any]] | None = None

    def register_run_listener(self, listener: Callable[[dict], Awaitable[Any]]) -> FlowCardAction:
        self._run_listener = listener
        return self

    async def run(self, args: dict) -> Any:
        if self._run_listener is None:
            raise RuntimeError(f"Actie {self.id} is (nog) niet geregistreerd")
        return await self._run_listener(args)


class HomeyFlow:
    """`homey.flow`: één kaart-object per id, zoals in Homey."""

    def __init__(self) -> None:
        self._trigger_cards: dict[str, FlowCardTriggerDevice] = {}
        self._condition_cards: dict[str, FlowCardCondition] = {}
        self._action_cards: dict[str, FlowCardAction] = {}
        self._unsubscribe: Callable[[], None] | None = None
        self.registry = FlowRegistry()

    @property
    def registry(self) -> FlowRegistry:
        return self._registry

    @registry.setter
    def registry(self, registry: FlowRegistry) -> None:
        """Zoals Homey: een kaart zendt 'update' uit als een flow met die kaart verandert (ook bij een nieuw register,
        waarvan de flows andere velden kunnen hebben)."""
        if self._unsubscribe:
            self._unsubscribe()
        self._registry = registry
        self._unsubscribe = registry.on_change(self._card_changed)
        for card in self._trigger_cards.values():
            card.emit("update")

    def _card_changed(self, card_id: str) -> None:
        card = self._trigger_cards.get(card_id)
        if card is not None:
            card.emit("update")

    def get_device_trigger_card(self, card_id: str) -> FlowCardTriggerDevice:
        card = self._trigger_cards.get(card_id)
        if card is None:
            card = self._trigger_cards[card_id] = FlowCardTriggerDevice(card_id, lambda: self.registry)
        return card

    def get_condition_card(self, card_id: str) -> FlowCardCondition:
        card = self._condition_cards.get(card_id)
        if card is None:
            card = self._condition_cards[card_id] = FlowCardCondition(card_id)
        return card

    def get_action_card(self, card_id: str) -> FlowCardAction:
        card = self._action_cards.get(card_id)
        if card is None:
            card = self._action_cards[card_id] = FlowCardAction(card_id)
        return card


class HomeyNotifications:
    """`homey.notifications`: de HA-laag zet ``on_create`` (een melding in Home Assistant); zonder die laag gelogd."""

    def __init__(self) -> None:
        self.on_create: Callable[[dict[str, Any]], Awaitable[None]] | None = None

    async def create_notification(self, options: dict[str, Any]) -> None:
        if self.on_create is None:
            _LOGGER.info("Melding: %s", options.get("excerpt"))
            return
        await self.on_create(options)


class Homey:
    """De `this.homey` van een Homey-device."""

    def __init__(self, get_timezone: Callable[[], str], get_language: Callable[[], str] | None = None) -> None:
        self.timer_provider = HomeyTimers()
        self.clock = HomeyClock(get_timezone)
        self.flow = HomeyFlow()
        self.notifications = HomeyNotifications()
        self._get_language = get_language or (lambda: "en")
        self._tasks: set[asyncio.Task] = set()
        # `fetch(url)` + `response.json()`: de HA-laag zet hier een functie die met de HTTP-sessie van Home Assistant
        # ophaalt (url, timeout in ms) en de JSON teruggeeft, of een fout gooit
        self.fetch_json: Callable[[str, float], Awaitable[Any]] | None = None

    def log(self, *args: Any) -> None:
        """`this.homey.log`: het log van de app."""
        _LOGGER.debug(" ".join(str(a) for a in args))

    def error(self, *args: Any) -> None:
        _LOGGER.error(" ".join(str(a) for a in args))

    def set_timeout(self, fn: Callable[[], Any], ms: float) -> Any:
        return self.timer_provider.set_timeout(fn, ms)

    def clear_timeout(self, handle: Any) -> None:
        self.timer_provider.clear_timeout(handle)

    def set_interval(self, fn: Callable[[], Any], ms: float) -> Any:
        return self.timer_provider.set_interval(fn, ms)

    def clear_interval(self, handle: Any) -> None:
        self.timer_provider.clear_interval(handle)

    def spawn(self, awaitable: Awaitable[Any]) -> asyncio.Task:
        """Een promise met .catch(() => {}): fouten gelogd, taak bij unload gestopt."""
        task = spawn(awaitable, lambda err: _LOGGER.debug("Taak mislukt: %s", err))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def __(self, key: str, tokens: dict | None = None) -> str:
        return translate(self.get_language(), key, tokens)

    def get_language(self) -> str:
        """`homey.i18n.getLanguage()`: de taal van Home Assistant, teruggebracht tot een taal van de app."""
        language = (self._get_language() or "en").lower().split("-")[0]
        return language if language in LOCALES else "en"

    async def shutdown(self) -> None:
        self.timer_provider.clear_all()
        tasks = [t for t in self._tasks if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


class HomeyDevice(EventEmitter):
    """Basis voor een geporte Homey-device-klasse."""

    def __init__(self, *, name: str, settings: dict[str, Any], store: dict[str, Any],
                 save_store: Callable[[dict[str, Any]], None], get_timezone: Callable[[], str],
                 initial_capabilities: list[str], get_language: Callable[[], str] | None = None,
                 capability_values: dict[str, Any] | None = None) -> None:
        super().__init__()
        self.homey = Homey(get_timezone, get_language)
        self._name = name
        self._settings = dict(settings)
        self._store = store
        self._save_store = save_store
        stored = store.get(CAPABILITIES_STORE_KEY)
        self._capabilities: list[str] = list(stored) if isinstance(stored, list) else list(initial_capabilities)
        # Homey bewaart capability-waarden over een herstart van de app; hier komen ze uit een eigen Store
        self._values: dict[str, Any] = {key: value for key, value in (capability_values or {}).items()
                                        if key in self._capabilities}
        self.on_values_changed: Callable[[], None] | None = None
        self._capability_options: dict[str, dict[str, Any]] = {}
        self.available = True
        self.unavailable_message: str | None = None
        self.warning: str | None = None
        # Luisteraars van de HA-laag
        self._value_listeners: dict[str, list[Callable[[], None]]] = {}
        self._availability_listeners: list[Callable[[], None]] = []
        self._capability_added_listeners: list[Callable[[str], None]] = []
        self._capability_removed_listeners: list[Callable[[str], None]] = []
        # registerCapabilityListener: wat er gebeurt als de gebruiker een capability zet
        self._capability_setters: dict[str, Callable[[Any], Awaitable[Any]]] = {}
        # setSettings door de app: de HA-laag schrijft de waarden naar de opties van de config entry
        self.persist_settings: Callable[[dict[str, Any]], Awaitable[None]] | None = None
        self._settings_listeners: list[Callable[[], None]] = []

    # ── Homey-API ──────────────────────────────────────────────────────────────

    def get_name(self) -> str:
        return self._name

    def set_name(self, name: str) -> None:
        """De gebruiker of de koppeling heeft het apparaat hernoemd; in Homey geeft getName dan de nieuwe naam."""
        self._name = name

    def get_settings(self) -> dict[str, Any]:
        return dict(self._settings)

    def get_setting(self, key: str) -> Any:
        return self._settings.get(key)

    async def set_settings(self, settings: dict[str, Any]) -> None:
        """`setSettings` door de app zelf. Zoals in Homey volgt er geen onSettings; de HA-laag bewaart de waarden via
        ``persist_settings`` in de opties van de config entry."""
        self._settings.update(settings)
        self._notify_settings()
        if self.persist_settings is not None:
            await self.persist_settings(dict(settings))

    def get_capabilities(self) -> list[str]:
        return list(self._capabilities)

    def has_capability(self, capability: str) -> bool:
        return capability in self._capabilities

    def get_capability_value(self, capability: str) -> Any:
        return self._values.get(capability)

    def set_capability_value(self, capability: str, value: Any) -> None:
        if capability not in self._capabilities:
            raise KeyError(f"Invalid Capability: {capability}")
        if self._values.get(capability) == value and capability in self._values:
            return
        self._values[capability] = value
        self._values_changed()
        for listener in self._value_listeners.get(capability, ()):
            listener()

    @property
    def capability_values(self) -> dict[str, Any]:
        """Alle capability-waarden, om over een herstart te bewaren."""
        return dict(self._values)

    def _values_changed(self) -> None:
        if self.on_values_changed is not None:
            self.on_values_changed()

    def get_capability_options(self, capability: str) -> dict[str, Any]:
        """`getCapabilityOptions`: de opties (zoals een dynamische titel) die de app gezet heeft."""
        if capability not in self._capabilities:
            raise KeyError(f"Invalid Capability: {capability}")
        return dict(self._capability_options.get(capability, {}))

    async def set_capability_options(self, capability: str, options: dict[str, Any]) -> None:
        if capability not in self._capabilities:
            raise KeyError(f"Invalid Capability: {capability}")
        self._capability_options[capability] = dict(options)
        for listener in self._value_listeners.get(capability, ()):
            listener()

    def register_capability_listener(self, capability: str, listener: Callable[[Any], Awaitable[Any]]) -> None:
        self._capability_setters[capability] = listener

    async def add_capability(self, capability: str) -> None:
        if capability in self._capabilities:
            return
        self._capabilities.append(capability)
        self._persist_capabilities()
        for listener in list(self._capability_added_listeners):
            listener(capability)

    async def remove_capability(self, capability: str) -> None:
        if capability not in self._capabilities:
            return
        self._capabilities.remove(capability)
        if self._values.pop(capability, None) is not None:
            self._values_changed()
        self._persist_capabilities()
        for listener in list(self._capability_removed_listeners):
            listener(capability)

    @property
    def store_data(self) -> dict[str, Any]:
        """Alle store-waarden, om bij het stoppen weg te schrijven."""
        return self._store

    def get_store_value(self, key: str) -> Any:
        return self._store.get(key)

    async def set_store_value(self, key: str, value: Any) -> None:
        # Homey slaat een kopie op; latere wijzigingen aan het object mogen de opslag niet veranderen
        self._store[key] = copy.deepcopy(value)
        self._save_store(self._store)

    async def unset_store_value(self, key: str) -> None:
        self._store.pop(key, None)
        self._save_store(self._store)

    def set_available(self) -> None:
        if self.available:
            return
        self.available = True
        self.unavailable_message = None
        self._notify_availability()

    def set_unavailable(self, message: str | None = None) -> None:
        if not self.available and self.unavailable_message == message:
            return
        self.available = False
        self.unavailable_message = message
        _LOGGER.warning("%s onbeschikbaar: %s", self._name, message)
        self._notify_availability()

    def set_warning(self, message: str | None) -> None:
        if message == self.warning:
            return
        self.warning = message
        if message:
            _LOGGER.warning("%s: %s", self._name, message)

    def log(self, *args: Any) -> None:
        _LOGGER.debug(" ".join(str(a) for a in args))

    def warn(self, *args: Any) -> None:
        """Logger.warn van de hoofdrepo: niveau WARN."""
        _LOGGER.warning(" ".join(str(a) for a in args))

    def error(self, *args: Any) -> None:
        _LOGGER.error(" ".join(str(a) for a in args))

    # ── Levensloop (in de driver te overschrijven) ─────────────────────────────

    async def on_init(self) -> None:
        """Homey onInit."""

    async def on_uninit(self) -> None:
        """Homey onUninit."""

    async def on_added(self) -> None:
        """Homey onAdded: na het koppelen, na onInit."""

    async def on_settings(self, old_settings: dict[str, Any], new_settings: dict[str, Any],
                          changed_keys: list[str]) -> None:
        """Homey onSettings: gooit een fout (SettingsError) als de nieuwe waarden niet bewaard mogen worden."""

    def validate_settings(self, new_settings: dict[str, Any], changed_keys: list[str]) -> None:
        """De controles van onSettings, los aan te roepen door het optiescherm; gooit een SettingsError."""

    async def shutdown(self) -> None:
        """Na on_uninit: timers en taken stoppen (Homey doet dat zelf bij het stoppen van een device)."""
        await self.homey.shutdown()

    # ── Voor de HA-laag ────────────────────────────────────────────────────────

    async def apply_settings(self, new_settings: dict[str, Any]) -> list[str]:
        """Gewijzigde opties van de config entry, zoals Homey bij het bewaren van de instellingen: eerst onSettings met
        de nieuwe waarden (getSettings geeft dan nog de oude), daarna pas bewaard. Gooit onSettings een fout, dan blijven
        de oude waarden staan en gaat de fout naar de aanroeper. Geeft de gewijzigde sleutels terug."""
        changed = [key for key, value in new_settings.items() if self._settings.get(key) != value]
        if not changed:
            return []
        await self.on_settings(dict(self._settings), dict(new_settings), changed)
        self._settings.update(new_settings)
        self._notify_settings()
        return changed

    def add_settings_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._settings_listeners.append(listener)
        return lambda: self._settings_listeners.remove(listener)

    def _notify_settings(self) -> None:
        for listener in list(self._settings_listeners):
            listener()

    async def trigger_capability_listener(self, capability: str, value: Any) -> None:
        """Zoals Homey bij een gebruikerswijziging: eerst de listener; lukt die, dan krijgt de capability de waarde.

        Gooit de listener een fout, dan blijft de oude waarde staan en gaat de fout naar de gebruiker.
        """
        if capability not in self._capabilities:
            raise KeyError(f"Invalid Capability: {capability}")
        listener = self._capability_setters.get(capability)
        if listener is None:
            raise PermissionError(f"Capability {capability} is not setable")
        await listener(value)
        self.set_capability_value(capability, value)

    def add_value_listener(self, capability: str, listener: Callable[[], None]) -> Callable[[], None]:
        self._value_listeners.setdefault(capability, []).append(listener)
        return lambda: self._value_listeners.get(capability, []).remove(listener)

    def add_availability_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._availability_listeners.append(listener)
        return lambda: self._availability_listeners.remove(listener)

    def add_capability_listeners(self, on_added: Callable[[str], None],
                                 on_removed: Callable[[str], None]) -> Callable[[], None]:
        self._capability_added_listeners.append(on_added)
        self._capability_removed_listeners.append(on_removed)

        def remove() -> None:
            self._capability_added_listeners.remove(on_added)
            self._capability_removed_listeners.remove(on_removed)

        return remove

    def _notify_availability(self) -> None:
        for listener in list(self._availability_listeners):
            listener()

    def _persist_capabilities(self) -> None:
        self._store[CAPABILITIES_STORE_KEY] = list(self._capabilities)
        self._save_store(self._store)
