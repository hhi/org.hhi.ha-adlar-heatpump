"""Melding 26: een gemist antwoord van de warmtepomp geeft geen foutregel met berichten van andere apparaten meer, en
pas een gewone waarschuwing als het aanhoudt."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest
from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ModbusIOException

from custom_components.adlar_heatpump.lib.aurora3.services.service_coordinator import ServiceCoordinator as Coordinator3
from custom_components.adlar_heatpump.lib.modbus.protocol import timeout_watch
from custom_components.adlar_heatpump.lib.modbus.protocol.modbus_tcp_service import (
    ModbusBlockError,
    ModbusTcpConfig,
    ModbusTcpService,
    PollGroup,
)
from custom_components.adlar_heatpump.lib.modbus.protocol.timeout_watch import THRESHOLD, WINDOW_MS, TimeoutWatch
from custom_components.adlar_heatpump.lib.modbus.services.service_coordinator import ServiceCoordinator as Coordinator2

from .fake_adlar import RecordingTimers
from .fake_bridge import FakeBridge

PYMODBUS = "pymodbus.logging"


class _Logs(logging.Handler):
    """Logopvang los van pytest: GitHub draait de tests met ``-p no:logging``, en dan bestaat ``caplog`` niet."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def logs():
    handler, loggers = _Logs(), (logging.getLogger(), logging.getLogger(PYMODBUS))
    levels = [logger.level for logger in loggers]
    loggers[0].addHandler(handler)
    loggers[0].setLevel(logging.WARNING)
    yield handler
    loggers[0].removeHandler(handler)
    for logger, level in zip(loggers, levels):
        logger.setLevel(level)


@pytest.fixture
async def silent(socket_enabled):
    """Een warmtepomp die wel verbindt, maar nooit antwoordt."""
    bridge = FakeBridge()
    bridge.reply = lambda _request: b""  # type: ignore[method-assign]
    await bridge.start()
    yield bridge
    await bridge.stop()


async def _service(bridge: FakeBridge) -> ModbusTcpService:
    service = ModbusTcpService(ModbusTcpConfig(host="127.0.0.1", port=bridge.port, timeoutMs=100, batchDelayMs=0,
                                               timerProvider=RecordingTimers()))
    await service.connect()
    return service


async def _other_integration(port: int) -> None:
    """Een andere Modbus-integratie in dezelfde Home Assistant, met een apparaat dat ook niet antwoordt."""
    client = AsyncModbusTcpClient("127.0.0.1", port=port, timeout=0.1, retries=0)
    await client.connect()
    try:
        with pytest.raises(ModbusIOException):
            await client.read_holding_registers(37007, count=2, device_id=1)
    finally:
        client.close()


def _pymodbus_errors(logs) -> list[str]:
    return [r.getMessage() for r in logs.records if r.name == PYMODBUS and r.levelno >= logging.ERROR]


async def test_a_missed_answer_is_a_block_error_without_an_error_line_of_pymodbus(silent, logs):
    service = await _service(silent)
    errors: list = []
    service.on("error", lambda err, _ctx: errors.append(err))
    try:
        await service._run_poll_group(PollGroup("medium", 1000, [{"start": 0x40, "count": 2}]))
    finally:
        await service.destroy()
    assert [(e.code, e.block_start) for e in errors] == [("timeout", 0x40)]
    assert logs.records == []


async def test_the_error_line_of_another_integration_stays_also_at_the_same_moment(silent, logs):
    service = await _service(silent)

    async def ours() -> None:
        with pytest.raises(TimeoutError):
            await service.read_holding_registers(0x40, 2)

    try:
        await asyncio.gather(ours(), _other_integration(silent.port))
        assert len(_pymodbus_errors(logs)) == 1
        await ours()
        assert len(_pymodbus_errors(logs)) == 1
    finally:
        await service.destroy()


async def test_with_pymodbus_on_debug_our_line_stays(silent, logs):
    logging.getLogger(PYMODBUS).setLevel(logging.DEBUG)
    service = await _service(silent)
    try:
        with pytest.raises(TimeoutError):
            await service.read_holding_registers(0x40, 2)
    finally:
        await service.destroy()
    assert any("No response received" in line for line in _pymodbus_errors(logs))


def test_warns_once_when_it_persists_and_again_after_a_good_quarter():
    watch = TimeoutWatch()
    assert [watch.missed(0x40, i * 1000) for i in range(THRESHOLD + 5)] == [False] * (THRESHOLD - 1) + [True] + [False] * 5
    later = WINDOW_MS + THRESHOLD * 1000 + 5000
    assert [watch.missed(0x40, later + i) for i in range(THRESHOLD)] == [False] * (THRESHOLD - 1) + [True]


def test_a_few_missed_answers_spread_over_the_day_never_warn():
    watch = TimeoutWatch()
    assert not any(watch.missed(0x40, i * WINDOW_MS // (THRESHOLD - 1)) for i in range(200))


def test_a_pump_that_never_answers_one_block_warns_only_once():
    watch = TimeoutWatch()
    assert sum(watch.missed(0x40, i * 40_000) for i in range(5000)) == 1


@pytest.mark.parametrize("language", list(timeout_watch._TEXTS))
def test_the_message_names_the_registers_and_no_other_device(language):
    watch = TimeoutWatch()
    for i in range(THRESHOLD):
        watch.missed(0x100 if i % 3 == 0 else 0x40, i)
    text = watch.message(language)
    assert str(THRESHOLD) in text and text.endswith("register 0x0040 (6×), register 0x0100 (4×).")
    assert ">>>>>" not in text and "{" not in text


@pytest.mark.parametrize("cls", [Coordinator2, Coordinator3])
def test_both_modbus_drivers_warn_with_the_name_of_the_device(cls):
    coordinator, warnings = cls.__new__(cls), []
    coordinator.logger = lambda *_args: None
    coordinator.warn = lambda *args: warnings.append(" ".join(map(str, args)))
    coordinator.device = SimpleNamespace(get_name=lambda: "Pomp", homey=SimpleNamespace(get_language=lambda: "nl"))
    coordinator._timeout_watch = TimeoutWatch()
    coordinator._error_count_by_context = {}
    for code in ["timeout"] * (THRESHOLD - 1) + ["unsupported"] * 20:
        coordinator._handle_error(ModbusBlockError("x", code, 0x40, "slow", True), "poll:slow:block:0x40")
    assert warnings == []
    for _ in range(THRESHOLD):
        coordinator._handle_error(ModbusBlockError("x", "timeout", 0x40, "slow", True), "poll:slow:block:0x40")
    assert len(warnings) == 1
    assert warnings[0].startswith(f"Pomp: De warmtepomp antwoordde het afgelopen kwartier {THRESHOLD} keer niet op tijd.")
