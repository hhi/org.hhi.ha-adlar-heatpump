"""De controles van de dashboardroutes (dashboard-service.ts), zonder Home Assistant en zonder warmtepomp."""
from __future__ import annotations

import pytest

from custom_components.adlar_heatpump.lib.modbus.services.register_actions import (
    RegisterActionError,
    RegisterActions,
)


def actions(**overrides):
    writes: list = []
    reads: dict = {0x0301: 45, 0x0050: 0xFFFB}

    async def read_register(addr, is_coil):
        if addr not in reads:
            raise ConnectionError("Niet verbonden")
        return reads[addr]

    async def write_expert(addr, raw, is_coil):
        writes.append((addr, raw, is_coil))

    callbacks = {"read_register": read_register, "write_expert": write_expert,
                 "get_temperature_scale": lambda: "x1", **overrides}
    return RegisterActions(**callbacks), writes


async def expect(status: int, coro):
    with pytest.raises(RegisterActionError) as err:
        await coro
    assert err.value.status == status
    return str(err.value)


async def test_expert_write_rules():
    api, writes = actions()
    assert await expect(400, api.write_register(True, 1)) == "Verplicht veld: address (number 0–65535)"
    assert await expect(400, api.write_register(0x10000, 1)) == "Verplicht veld: address (number 0–65535)"
    assert await expect(400, api.write_register(0x0301, "1")) == "Verplicht veld: rawValue (number)"
    await expect(403, api.write_register(0x0309, 1))
    await expect(403, api.write_register(0x032F, 1))   # geen bekend bedieningsregister
    await expect(403, api.write_register(0x05FF, 1))   # P-maximumbank
    assert await expect(400, api.write_register(0x1000, 2, True)) == "Coil waarde moet 0 of 1 zijn"
    await api.write_register(0x0301, -5)
    await api.write_register(0x0301, 40.5)             # Math.round(40.5) = 41
    await api.write_register(0x1000, 1, True)
    assert writes == [(0x0301, 0xFFFB, False), (0x0301, 41, False), (0x1000, 1, True)]


async def test_expert_read_scales_and_reports_not_connected():
    api, _ = actions()
    assert await api.read_register(0x0301) == {"ok": True, "rawValue": 45, "wireRawValue": 45, "scaledValue": 45}
    result = await api.read_register(0x0050, multiply=0.1)
    assert result["wireRawValue"] == 0xFFFB
    assert await expect(503, api.read_register(0x0999)) == "Niet verbonden"


async def test_missing_callbacks_are_unavailable():
    api = RegisterActions()
    assert await expect(503, api.read_register(1)) == "Lees-callback niet beschikbaar"
    assert await expect(503, api.write_register(1, 1)) == "Expert schrijf-callback niet beschikbaar"
    assert await expect(503, api.set_diy_curve(-0.5, 55)) == "DIY stooklijn callback niet beschikbaar"
    await expect(503, api.read_parameter_ranges([0x0811]))
    await expect(503, api.read_parameter_bank_block(0x0840, 1))
    assert api.get_parameter_ranges()["supported"] is False


async def test_parameter_range_and_bank_block_validation():
    async def ranges(addresses, refresh):
        return [{"address": a, "status": "available"} for a in addresses]

    async def words(start, count):
        return [0] * count

    api, _ = actions(read_parameter_ranges=ranges, read_parameter_bank_words=words)
    await expect(400, api.read_parameter_ranges([]))
    await expect(400, api.read_parameter_ranges([0x0301]))           # geen P- of L-parameter
    await expect(400, api.read_parameter_ranges([0x0811] * 33))
    await expect(400, api.read_parameter_ranges([0x0838]))           # in een bank, maar geen bekend register
    assert (await api.read_parameter_ranges([0x0811]))["ranges"][0]["address"] == 0x0811
    await expect(400, api.read_parameter_bank_block(0x0840, 33))
    await expect(400, api.read_parameter_bank_block(0x0870, 32))      # loopt over de bank heen
    assert (await api.read_parameter_bank_block(0x0840, 2))["words"] == [0, 0]


async def test_diy_curve_limits():
    written: list = []

    async def diy(k, b):
        written.append((k, b))

    api, _ = actions(set_diy_heating_curve=diy)
    assert await expect(400, api.set_diy_curve(float("nan"), 55)) == "Verplicht veld: slope (number, bijv. -0.5)"
    assert await expect(400, api.set_diy_curve(0.1, 55)) == "slope buiten bereik: min=-5.0, max=0.0"
    assert await expect(400, api.set_diy_curve(-0.5, 81)) == "intercept buiten bereik: min=30, max=80"
    await api.set_diy_curve(-0.5, 55)
    assert written == [(-0.5, 55)]
