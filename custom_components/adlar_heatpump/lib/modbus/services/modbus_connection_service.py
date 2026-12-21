"""Port van lib/modbus/services/modbus-connection-service.ts.

ModbusConnectionService omhult een runtime-service en geeft de ServiceCoordinator een eenvoudige interface.
De concrete service komt uit de fabriek create_service, zodat deze service los staat van de Adlar-registerset.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from ...shared.node_compat import EventEmitter, TimerProvider
from ..protocol.adlar2_modbus_service import Adlar2ModbusService, DataSnapshot
from ..protocol.adlar_modbus_registers import TemperatureRegisterScale
from ..protocol.modbus_tcp_service import RegisterChangeEntry, RegisterChangeLogMode
from ..protocol.parameter_bank_service import ParameterBankRange, parameter_bank_word

# Wachttijd voor de eerste verbinding na het starten (hoofdrepo: vast 5 s)
INITIAL_CONNECT_DELAY_MS = 5_000
# Wachttijd voor een nieuwe poging na een mislukte eerste verbinding (hoofdrepo: vast 30 s)
CONNECT_RETRY_DELAY_MS = 30_000


@dataclass
class ModbusConnectionConfig:
    host: str
    port: int | None = None
    unitId: int | None = None  # noqa: N815
    pollSuperfastMs: int | None = None  # noqa: N815
    pollSuperfastAdaptive: bool | None = None  # noqa: N815
    pollSuperfastAdaptiveMs: int | None = None  # noqa: N815
    pollFastMs: int | None = None  # noqa: N815
    pollMediumMs: int | None = None  # noqa: N815
    pollSlowMs: int | None = None  # noqa: N815


class ModbusConnectionService(EventEmitter):
    # Logregel bij de eerste wachttijd (lib/aurora3/services/modbus_connection_service.py zet die van Aurora III)
    initial_delay_message = "ModbusConnectionService: Wachten 5s voor initiële verbinding..."

    def __init__(
        self,
        *,
        device: Any,
        create_service: Callable[[ModbusConnectionConfig, TimerProvider], Adlar2ModbusService],
        on_data: Callable[[DataSnapshot], None],
        on_connected: Callable[[], None],
        on_disconnected: Callable[[str], None],
        on_error: Callable[[Exception, str], None],
        on_poll_group_succeeded: Callable[[str], None] | None = None,
        logger: Callable[..., None] | None = None,
    ) -> None:
        super().__init__()
        self._device = device
        self._logger = logger or (lambda *args: None)
        self._create_service = create_service
        self._on_data = on_data
        self._on_connected = on_connected
        self._on_disconnected = on_disconnected
        self._on_error = on_error
        self._on_poll_group_succeeded = on_poll_group_succeeded
        self._service: Adlar2ModbusService | None = None
        self._connected = False
        self._retry_timer: Any = None
        self._last_config: ModbusConnectionConfig | None = None
        self._reconnecting = False
        self._first_connect = True
        self._initial_delay_done = False

    async def connect(self, config: ModbusConnectionConfig) -> None:
        """Verbind met het Modbus-apparaat met de gegeven configuratie."""
        homey = self._device.homey
        self._last_config = config
        self._logger("ModbusConnectionService: Connecting to", config.host)

        if self._retry_timer:
            homey.clear_timeout(self._retry_timer)
            self._retry_timer = None

        if self._service:
            old_service = self._service
            self._service = None
            self._connected = False
            try:
                await old_service.destroy()
            except Exception as err:  # noqa: BLE001
                self._logger("ModbusConnectionService: Error destroying previous service before reconnect:", str(err))

        service = self._create_service(config, homey.timer_provider)
        self._service = service

        def on_connected() -> None:
            if self._service is not service:
                return
            self._connected = True
            self._logger("ModbusConnectionService: Connected")
            stagger_ms = 300 if self._first_connect else 0
            self._first_connect = False
            service.start_polling(
                superfast=config.pollSuperfastMs if config.pollSuperfastMs is not None else 5_000,
                superfastAdaptive=config.pollSuperfastAdaptive if config.pollSuperfastAdaptive is not None else True,
                superfastAdaptiveMs=config.pollSuperfastAdaptiveMs if config.pollSuperfastAdaptiveMs is not None else 2_000,
                fast=config.pollFastMs if config.pollFastMs is not None else 10_000,
                medium=config.pollMediumMs if config.pollMediumMs is not None else 30_000,
                slow=config.pollSlowMs if config.pollSlowMs is not None else 300_000,
                staggerMs=stagger_ms,
            )
            self._on_connected()

        def on_disconnected(reason: str) -> None:
            if self._service is not service:
                return
            self._connected = False
            self._logger("ModbusConnectionService: Disconnected:", reason)
            self._on_disconnected(reason)

        def on_reconnecting(attempt: int, delay_ms: int) -> None:
            if self._service is not service:
                return
            self._logger(f"ModbusConnectionService: Reconnect attempt #{attempt} in {delay_ms}ms")

        def on_data(snapshot: DataSnapshot) -> None:
            if self._service is not service:
                return
            self._on_data(snapshot)

        def on_error(err: Exception, ctx: str) -> None:
            if self._service is not service:
                return
            self._logger(f"ModbusConnectionService: Error [{ctx}]:", str(err))
            self._on_error(err, ctx)

        def on_poll_group_succeeded(group_name: str) -> None:
            if self._service is not service:
                return
            if self._on_poll_group_succeeded:
                self._on_poll_group_succeeded(group_name)

        service.on("connected", on_connected)
        service.on("disconnected", on_disconnected)
        service.on("reconnecting", on_reconnecting)
        service.on("data", on_data)
        service.on("error", on_error)
        service.on("poll-group-succeeded", on_poll_group_succeeded)

        if not self._initial_delay_done:
            self._initial_delay_done = True
            self._logger(self.initial_delay_message)
            waiter: asyncio.Future = asyncio.get_running_loop().create_future()
            homey.set_timeout(lambda: waiter.done() or waiter.set_result(None), INITIAL_CONNECT_DELAY_MS)
            await waiter

        try:
            await service.connect()
        except Exception as err:  # noqa: BLE001
            self._logger("ModbusConnectionService: Initial connect failed, will retry in 30s:", str(err))
            if self._service is service:
                self._service = None
                self._connected = False
            try:
                await service.destroy()
            except Exception as destroy_err:  # noqa: BLE001
                self._logger("ModbusConnectionService: Error destroying failed service:", str(destroy_err))

            def retry() -> None:
                self._retry_timer = None
                homey.spawn(self.connect(config))

            self._retry_timer = homey.set_timeout(retry, CONNECT_RETRY_DELAY_MS)

    async def force_reconnect(self, reason: str) -> None:
        if not self._last_config:
            self._logger("ModbusConnectionService: Cannot force reconnect without previous config")
            return
        if self._reconnecting:
            self._logger("ModbusConnectionService: Force reconnect already in progress")
            return
        self._reconnecting = True
        self._logger(f"ModbusConnectionService: Force reconnect ({reason})")
        if self._retry_timer:
            self._device.homey.clear_timeout(self._retry_timer)
            self._retry_timer = None
        old_service = self._service
        self._service = None
        self._connected = False
        try:
            if old_service:
                await old_service.destroy()
            await self.connect(self._last_config)
        finally:
            self._reconnecting = False

    def _require(self, message: str = "Not connected") -> Adlar2ModbusService:
        if not self._service:
            raise ConnectionError(message)
        return self._service

    async def set_temperature(self, type_: Literal["heating", "cooling", "dhw", "floor", "indoor"], value: float) -> None:
        await self._require().set_temperature(type_, value)  # type: ignore[arg-type]

    async def set_main_switch(self, value: bool) -> None:
        await self._require().set_main_switch(value)

    async def set_mode(self, mode: int) -> None:
        await self._require().set_mode(mode)

    async def set_heating_curve(self, curve: int) -> None:
        await self._require().set_heating_curve(curve)

    async def set_hot_water_curve(self, curve: int) -> None:
        await self._require().set_hot_water_curve(curve)

    async def set_cooling_curve(self, curve: int) -> None:
        await self._require().set_cooling_curve(curve)

    async def set_floor_heating_curve(self, curve: int) -> None:
        await self._require().set_floor_heating_curve(curve)

    async def set_diy_heating_curve(self, k: float, b: float) -> None:
        await self._require().set_diy_heating_curve(k, b)

    async def set_user_mode(self, mode: Literal[0, 1, 2]) -> None:
        await self._require().set_user_mode(mode)

    def is_device_connected(self) -> bool:
        return self._connected

    def get_diagnostics(self) -> dict[str, Any]:
        return {"connected": self._connected, "hasService": self._service is not None,
                "hasRetryTimer": self._retry_timer is not None}

    def get_snapshot(self) -> DataSnapshot | None:
        return self._service.get_snapshot() if self._service else None

    def set_external_flow(self, lpm: float | None) -> None:
        if self._service:
            self._service.set_external_flow(lpm)

    def get_temperature_scale(self) -> TemperatureRegisterScale:
        return self._service.active_temperature_scale if self._service else "x1"

    def get_change_log(self, mode: RegisterChangeLogMode | None = None) -> dict[int, RegisterChangeEntry]:
        if not self._service:
            return {}
        return self._service.get_change_log(mode) if mode else self._service.get_change_log()

    async def read_parameter_bank_words(self, start: int, count: int) -> list[int]:
        return await self._require("Niet verbonden").read_parameter_bank_words(start, count)

    def get_parameter_ranges(self) -> list[ParameterBankRange]:
        return self._service.get_parameter_ranges() if self._service else []

    async def read_parameter_ranges(self, addresses: list[int], refresh: bool = False) -> list[ParameterBankRange]:
        return await self._require("Niet verbonden").read_parameter_ranges(addresses, refresh)

    def get_response_stats(self) -> dict:
        stats = getattr(self._service, "get_response_stats", None) if self._service else None
        if stats:
            return stats()
        return {"mismatches": 0, "lastMismatch": None, "unconfirmed": 0, "lastUnconfirmed": None}

    def get_register_cache(self) -> dict[int, int]:
        return self._service.get_register_cache() if self._service else {}

    async def read_register(self, addr: int) -> int:
        """FC03 — lees één holding register."""
        return await self._require("Niet verbonden").read_register(addr)

    async def read_coil(self, addr: int) -> int:
        """FC01 — lees één coil; 1 (aan) of 0 (uit)."""
        return await self._require("Niet verbonden").read_coil(addr)

    async def write_raw(self, addr: int, raw_value: int, is_coil: bool) -> None:
        """FC06 of FC05 — schrijf één register of coil met de ruwe waarde."""
        if not is_coil and self._service and parameter_bank_word(addr):
            raise PermissionError(self._device.homey.__("modbusParameterBanks.readOnly"))
        service = self._require("Niet verbonden")
        if is_coil:
            await service.write_coil(addr, raw_value == 1)
        else:
            await service.write_register(addr, raw_value)

    async def destroy(self) -> None:
        """Ruim de service en alle middelen op."""
        self._logger("ModbusConnectionService: Destroying")
        if self._retry_timer:
            self._device.homey.clear_timeout(self._retry_timer)
            self._retry_timer = None
        if self._service:
            await self._service.destroy()
            self._service = None
        self._connected = False
        self.remove_all_listeners()
        self._logger("ModbusConnectionService: Destroyed")
