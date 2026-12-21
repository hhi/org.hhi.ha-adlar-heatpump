"""Rooktest van het Tuya-device (drivers/intelligent-heat-pump/device.ts) tegen de nep-warmtepomp op localhost."""
from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from custom_components.adlar_heatpump.drivers.intelligent_heat_pump.device import (
    DRIVER_CAPABILITIES,
    SETTABLE_CAPABILITIES,
    AdlarTuyaDevice,
)
from custom_components.adlar_heatpump.lib.tuya.services import tuya_connection_service as module
from custom_components.adlar_heatpump.lib.tuya.services.tuya_connection_service import TuyaConnectionService
from custom_components.adlar_heatpump.lib.tuya.tuya_link import TuyaLink

from .fake_tuya import DEVICE_ID, LOCAL_KEY, FakeTuyaDevice


@pytest.fixture
async def fake(socket_enabled):
    device = FakeTuyaDevice({"1": True, "2": "heating_mode", "4": 45, "21": 32, "22": 30, "26": 5, "104": 25000})
    await device.start()
    yield device
    await device.stop()


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(TuyaConnectionService, "STARTUP_DELAY_MS", 0)
    monkeypatch.setitem(module.DC, "CONNECTION_ATTEMPT_TIMEOUT_MS", 2000)
    monkeypatch.setattr(TuyaLink, "SOCKET_TIMEOUT_S", 1.0)


def make_device(fake: FakeTuyaDevice, store: dict | None = None, settings: dict | None = None) -> AdlarTuyaDevice:
    device = AdlarTuyaDevice(
        name="Warmtepomp", settings=settings or {}, save_store=lambda _s: None, get_timezone=lambda: "UTC",
        store=store if store is not None else {"device_id": DEVICE_ID, "local_key": LOCAL_KEY,
                                               "ip_address": "127.0.0.1", "protocol_version": "3.3"},
        initial_capabilities=DRIVER_CAPABILITIES)
    device.create_link = lambda **kwargs: TuyaLink(port=fake.port, **kwargs)
    return device


async def until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("voorwaarde niet bereikt")
        await asyncio.sleep(0.02)


def test_capability_table_of_the_tuya_driver():
    assert len(DRIVER_CAPABILITIES) == 106  # 103 uit driver.compose.json + 3 diagnose-capabilities
    assert "adlar_connection_diagnostics" in DRIVER_CAPABILITIES
    assert set(SETTABLE_CAPABILITIES) >= {"onoff", "target_temperature", "target_temperature.indoor",
                                          "adlar_enum_mode", "adlar_hotwater"}


async def test_device_reads_the_heat_pump_and_writes_a_setpoint(fake, fast):
    device = make_device(fake)
    await device.on_init()
    try:
        assert device.available
        await until(lambda: device.get_capability_value("target_temperature") == 45)
        assert device.get_capability_value("onoff") is True
        assert device.get_capability_value("measure_temperature.temp_top") == 32
        assert device.get_capability_value("adlar_connection_status")

        await device.trigger_capability_listener("target_temperature", 50.4)  # afgerond, zoals in Homey
        assert fake.dps["4"] == 50
        fake.push({"4": 48})  # een wijziging op de warmtepomp zelf
        await until(lambda: device.get_capability_value("target_temperature") == 48)

        with pytest.raises(RuntimeError):
            await device.trigger_capability_listener("adlar_hotwater", 90)
        # Zonder adaptieve regeling geen gewenste binnentemperatuur, zoals in Homey
        assert not device.has_capability("target_temperature.indoor")
    finally:
        await device.on_deleted()
        await device.shutdown()  # zoals async_unload_entry: daarna de timers van de vertaallaag
    await until(lambda: fake.open_connections == 0)


async def test_missing_credentials_make_the_device_unavailable(fake):
    device = make_device(fake, store={})
    await device.on_init()
    assert not device.available
    assert device.coordinator is None
    await device.on_uninit()
    await device.shutdown()


async def test_optional_capabilities_follow_the_settings(fake, fast):
    device = make_device(fake, settings={"enable_power_measurements": False, "enable_curve_controls": True,
                                         "cop_calculation_enabled": False})
    await device.on_init()
    try:
        assert not device.has_capability("measure_power")
        assert not device.has_capability("adlar_cop")
        assert device.has_capability("adlar_enum_capacity_set")
        assert not device.has_capability("adlar_simulated_target")  # adaptieve regeling staat uit

        await device.on_settings({"enable_power_measurements": False}, {"enable_power_measurements": True},
                                 ["enable_power_measurements"])
        assert device.has_capability("measure_power")
    finally:
        await device.on_deleted()
        await device.shutdown()  # zoals async_unload_entry: daarna de timers van de vertaallaag


async def test_compressor_state_follows_the_frequency(fake, fast):
    """DPS 27 kan `true` blijven bij stilstand; de frequentie (DPS 20) zegt of de compressor draait."""
    fake.dps.update({"20": 0, "27": True})
    device = make_device(fake)

    def compressor() -> bool | None:
        return device.get_capability_value("adlar_state_compressor_state")

    await device.on_init()
    try:
        await until(lambda: device.get_capability_value("measure_frequency.compressor_strength") == 0)
        assert compressor() is False
        fake.push({"20": 45})  # de warmtepomp stuurt alleen de frequentie
        await until(lambda: compressor() is True)
        fake.push({"20": 0})
        await until(lambda: compressor() is False)
        fake.push({"27": True, "4": 47})
        await until(lambda: device.get_capability_value("target_temperature") == 47)
        assert compressor() is False
    finally:
        await device.on_deleted()
        await device.shutdown()


async def test_compressor_state_without_a_frequency_uses_dps_27(fake, fast):
    fake.dps["27"] = True
    device = make_device(fake)
    await device.on_init()
    try:
        await until(lambda: device.get_capability_value("adlar_state_compressor_state") is True)
        fake.push({"27": False})
        await until(lambda: device.get_capability_value("adlar_state_compressor_state") is False)
    finally:
        await device.on_deleted()
        await device.shutdown()


async def test_building_model_learns_while_the_compressor_is_off(fake, fast):
    """Bij stilstand is er geen COP; het gebouwmodel leert dan van het afkoelen in plaats van te blokkeren."""
    fake.dps.update({"20": 0, "27": True})
    device = make_device(fake, settings={"building_model_enabled": True})
    await device.on_init()
    try:
        await until(lambda: device.get_capability_value("measure_frequency.compressor_strength") == 0)
        adaptive = device.coordinator.get_adaptive_control()
        model = adaptive.get_building_model_service()
        await adaptive.get_external_temperature_service().receive_external_temperature(21.5)
        await device.coordinator.get_energy_tracking().receive_external_power_data(11)
        before = model.get_learner().get_state()["sampleCount"]
        await model.collect_and_learn()
        assert (await model.get_diagnostic_status())["blockingReasonKey"] is None
        assert model.get_learner().get_state()["sampleCount"] == before + 1
    finally:
        await device.on_deleted()
        await device.shutdown()
