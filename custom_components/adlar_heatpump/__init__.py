"""Adlar Castra Heatpump — port van de Homey-app naar Home Assistant."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from typing import Any

import aiohttp
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_DRIVER,
    CONF_HOST,
    DOMAIN,
    DRIVER_TUYA,
    PLATFORMS,
    TUYA_CREDENTIALS,
    connection_id,
    modbus_title,
)
from .driver_registry import Driver, driver_of
from .entity import async_migrate_entity_ids, device_info
from .flows import flow_registry
from .homey.device import HomeyDevice
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1
# Capability-waarden gaan hooguit eens per minuut naar schijf: ze veranderen bij elke poll, en bij unload en bij het
# stoppen van Home Assistant volgt toch een laatste schrijfactie.
VALUES_SAVE_DELAY_S = 60
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


@dataclass
class RuntimeData:
    device: HomeyDevice
    store: Store
    driver: Driver
    values_store: Store
    init_task: asyncio.Task | None = None


type AdlarConfigEntry = ConfigEntry[RuntimeData]


def build_settings(entry: ConfigEntry) -> dict:
    """Homey-instellingen van het device: standaardwaarden van de driver, data (koppelen) en opties (later
    gewijzigd). De driver zelf is geen instelling."""
    data = {key: value for key, value in entry.data.items() if key != CONF_DRIVER}
    return {**driver_of(entry).setting_defaults, **data, **entry.options}


def _follow_host_in_title(hass: HomeAssistant, entry: ConfigEntry, previous_host: str) -> None:
    """Het IP-adres in de naam volgt de instelling, zolang de naam nog die van het koppelen is.

    Een zelf gekozen naam blijft staan: alleen de letterlijke naam met het vorige adres wordt vervangen. De entity_id's
    hangen niet van de naam af.
    """
    driver = driver_of(entry)
    if driver.key == DRIVER_TUYA or entry.title != modbus_title(driver.key, previous_host):
        return
    title = modbus_title(driver.key, build_settings(entry)[CONF_HOST])
    if title != entry.title:
        hass.config_entries.async_update_entry(entry, title=title)
        # Home Assistant leest de naam van het apparaat anders pas bij de volgende start
        dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, **device_info(entry))


def _follow_connection_in_id(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Het id volgt het adres en Unit ID (of het apparaat-ID van Tuya), zodat dezelfde warmtepomp niet twee keer te
    koppelen is en het oude adres vrijkomt.

    Het apparaat in Home Assistant hangt aan dit id en gaat mee; anders ontstaat een tweede apparaat en raken ruimte,
    eigen naam en automatiseringen hun apparaat kwijt.
    """
    new_id = connection_id(driver_of(entry).key, build_settings(entry))
    if new_id == entry.unique_id:
        return
    if hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, new_id) is not None:
        _LOGGER.warning("%s: deze warmtepomp is twee keer gekoppeld; verwijder een van de twee koppelingen",
                        entry.title)
        return
    registry = dr.async_get(hass)
    device = registry.async_get_device(identifiers=device_info(entry)["identifiers"])
    hass.config_entries.async_update_entry(entry, unique_id=new_id)
    if device is not None:
        registry.async_update_device(device.id, new_identifiers=device_info(entry)["identifiers"])


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """De acties (de routes van het Homey-expertdashboard) horen bij de koppeling, niet bij één warmtepomp."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: AdlarConfigEntry) -> bool:
    driver = driver_of(entry)
    # Verbinding gewijzigd met een versie die het id nog niet liet meegaan (0.2.0 en eerder)
    _follow_connection_in_id(hass, entry)
    if CONF_HOST in entry.data:
        # Adres gewijzigd met een versie die de naam nog niet liet meegaan (0.2.0 en eerder)
        _follow_host_in_title(hass, entry, entry.data[CONF_HOST])
    store: Store = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}")
    data = await store.async_load() or {}
    if driver.key == DRIVER_TUYA and not data.get("device_id"):
        # Het koppelen in Homey zet de inloggegevens ook in de store van het device (driver.ts, list_devices)
        data.update({key: entry.data[key] for key in TUYA_CREDENTIALS if key in entry.data})

    values_store: Store = Store(hass, STORE_VERSION, values_store_key(entry.entry_id))
    capability_values = await values_store.async_load() or {}

    device = driver.device_class(
        name=entry.title,
        settings=build_settings(entry),
        store=data,
        save_store=lambda values: store.async_delay_save(lambda: values, 5),
        get_timezone=lambda: str(hass.config.time_zone),
        get_language=lambda: hass.config.language,
        # Bij het eerste opstarten: de capabilities van het koppelen in Homey (driver.compose.json)
        initial_capabilities=driver.initial_capabilities,
        capability_values=capability_values,
    )
    entry.runtime_data = RuntimeData(device=device, store=store, driver=driver, values_store=values_store)
    _save_values_periodically(device, values_store)
    _connect_homey_layer(hass, entry, device)

    async_migrate_entity_ids(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Homey onInit wacht op de eerste verbinding (met 5 s wachttijd); hier op de achtergrond,
    # zodat het opstarten van Home Assistant er niet op wacht.
    entry.runtime_data.init_task = entry.async_create_background_task(
        hass, device.on_init(), f"{DOMAIN} on_init {entry.entry_id}")
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    async def stop_device(_event: Event) -> None:
        # Home Assistant laadt config entries bij het stoppen niet uit. De apps bewaren een deel van hun gegevens pas in
        # onUninit, zoals de metingen van de COP-optimalisatie. Tijdens het opstarten kan het terugzetten nog bezig
        # zijn: dan blijft de opgeslagen stand staan, zodat een lege hem niet overschrijft.
        init_task = entry.runtime_data.init_task
        if init_task is None or init_task.done():
            await _async_stop_device(entry.runtime_data)

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop_device))
    return True


def values_store_key(entry_id: str) -> str:
    return f"{DOMAIN}.{entry_id}.values"


def _save_values_periodically(device: HomeyDevice, values_store: Store) -> None:
    """Na een wijziging één schrijfactie over VALUES_SAVE_DELAY_S, met de waarden van dat moment. Zonder de vlag zou
    elke poll de geplande schrijfactie opnieuw uitstellen."""
    pending = False

    def snapshot() -> dict[str, Any]:
        nonlocal pending
        pending = False
        return device.capability_values

    def changed() -> None:
        nonlocal pending
        if not pending:
            pending = True
            values_store.async_delay_save(snapshot, VALUES_SAVE_DELAY_S)

    device.on_values_changed = changed


def _connect_homey_layer(hass: HomeAssistant, entry: AdlarConfigEntry, device: HomeyDevice) -> None:
    """De delen van de Homey-API die Home Assistant zelf levert: HTTP, meldingen, het bewaren van instellingen en de
    flows (automatiseringen met een apparaattrigger van deze warmtepomp)."""
    session = async_get_clientsession(hass)

    async def fetch_json(url: str, timeout_ms: float) -> Any:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout_ms / 1000)) as response:
            if response.status >= 400:
                raise RuntimeError(f"HTTP {response.status}: {response.reason}")
            return await response.json(content_type=None)

    async def create_notification(options: dict[str, Any]) -> None:
        persistent_notification.async_create(hass, str(options.get("excerpt", "")), title=entry.title)

    async def persist_settings(values: dict[str, Any]) -> None:
        # setSettings door de app: in de opties bewaren. De update-listener vindt daarna geen verschil met de
        # instellingen van het device, dus er volgt geen onSettings (zoals in Homey).
        hass.config_entries.async_update_entry(entry, options={**entry.options, **values})

    device.homey.flow.registry = flow_registry(hass, entry.entry_id)
    device.homey.fetch_json = fetch_json
    device.homey.notifications.on_create = create_notification
    device.persist_settings = persist_settings


async def _async_options_updated(hass: HomeAssistant, entry: AdlarConfigEntry) -> None:
    """Gewijzigde opties: zoals Homey bij het bewaren van de instellingen onSettings met de gewijzigde sleutels.

    Verbinding en pollen herstarten daar de coördinator; de rest gaat zonder herstart naar de services. Weigert
    onSettings de waarden, dan gaan de opties terug naar de waarden van het device (Homey bewaart ze dan niet).
    """
    runtime = entry.runtime_data
    if runtime.init_task and not runtime.init_task.done():
        with contextlib.suppress(Exception):
            await asyncio.shield(runtime.init_task)
    device = runtime.device
    new_settings = build_settings(entry)
    previous_host = device.get_settings().get(CONF_HOST)
    try:
        changed = await device.apply_settings(new_settings)
    except Exception as err:  # noqa: BLE001 - onSettings gooit gewone fouten, zoals in Homey
        _LOGGER.error("%s: instellingen niet toegepast: %s", entry.title, err)
        old = device.get_settings()
        revert = {key: old.get(key) for key, value in new_settings.items() if old.get(key) != value}
        hass.config_entries.async_update_entry(entry, options={**entry.options, **revert})
        return
    if changed:
        _LOGGER.debug("%s: instellingen toegepast: %s", entry.title, changed)
    _follow_connection_in_id(hass, entry)
    if CONF_HOST in changed:
        _follow_host_in_title(hass, entry, previous_host)
    device.set_name(entry.title)


async def async_unload_entry(hass: HomeAssistant, entry: AdlarConfigEntry) -> bool:
    runtime = entry.runtime_data
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unloaded:
        return False
    await _async_stop_device(runtime)
    return True


async def _async_stop_device(runtime: RuntimeData) -> None:
    """Homey onUninit: de gegevens bewaren en de verbinding en timers stoppen."""
    if runtime.init_task and not runtime.init_task.done():
        runtime.init_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await runtime.init_task
    await runtime.device.on_uninit()
    await runtime.device.shutdown()
    await runtime.store.async_save(runtime.device.store_data)
    runtime.device.on_values_changed = None
    await runtime.values_store.async_save(runtime.device.capability_values)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Device verwijderd (Homey onDeleted): de store weg."""
    await Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}").async_remove()
    await Store(hass, STORE_VERSION, values_store_key(entry.entry_id)).async_remove()
