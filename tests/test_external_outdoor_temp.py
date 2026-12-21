"""Port van test/unit/external-outdoor-temp.test.js: versheid van externe waarden en het tijdstip van de externe
buitentemperatuur na een herstart (Modbus; de Tuya-delen van de hoofdrepo-test vervallen)."""
from __future__ import annotations

import math

from custom_components.adlar_heatpump.drivers.intelligent_heatpump_modbus.device import AdlarModbusDevice
from custom_components.adlar_heatpump.lib.shared import node_compat
from custom_components.adlar_heatpump.lib.shared.utils.external_value_age import is_external_value_fresh

HOUR = 60 * 60 * 1000


def test_a_value_within_the_ttl_is_fresh_an_older_one_is_stale():
    now = 10 * HOUR
    assert is_external_value_fresh(now - 59 * 60 * 1000, now, HOUR) is True
    assert is_external_value_fresh(now - HOUR, now, HOUR) is True
    assert is_external_value_fresh(now - HOUR - 1, now, HOUR) is False


def test_a_missing_or_invalid_timestamp_counts_as_stale():
    now = node_compat.now_ms()
    for bad in (None, "123", math.nan):
        assert is_external_value_fresh(bad, now, HOUR) is False


def device(store: dict) -> AdlarModbusDevice:
    return AdlarModbusDevice(name="Heat pump", settings={}, store=store, save_store=lambda _s: None,
                             get_timezone=lambda: "UTC", initial_capabilities=[])


def test_after_a_restart_the_outdoor_temperature_ttl_uses_the_stored_timestamp():
    stored = node_compat.now_ms() - 3 * HOUR
    assert device({"external_outdoor_temp_timestamp": stored})._get_external_data_timestamp(
        "adlar_external_ambient") == stored


def test_a_flow_update_in_this_session_has_priority_over_the_stored_timestamp():
    now = node_compat.now_ms()
    dev = device({"external_outdoor_temp_timestamp": now - 3 * HOUR})
    dev.external_data_timestamps["adlar_external_ambient"] = now
    assert dev._get_external_data_timestamp("adlar_external_ambient") == now


def test_other_external_values_without_a_flow_update_count_as_stale():
    dev = device({"external_outdoor_temp_timestamp": node_compat.now_ms()})
    assert dev._get_external_data_timestamp("adlar_external_flow") == 0
