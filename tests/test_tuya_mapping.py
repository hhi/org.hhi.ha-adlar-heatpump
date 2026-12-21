"""Port van test/unit/dps-scale.test.js: de schaalfactoren volgen het Tuya-DP-model van de warmtepomp."""
from __future__ import annotations

from custom_components.adlar_heatpump.lib.tuya.definitions.adlar_mapping import DPS_SCALES, transform_dps_value
from custom_components.adlar_heatpump.lib.tuya.definitions.adlar_mapping_data import DP_MODEL_SCALES


def test_dps_scales_match_the_scale_of_every_dp_in_the_tuya_dp_model():
    assert DP_MODEL_SCALES, "geen schaalfactoren in het DP-model gevonden"
    assert DPS_SCALES == DP_MODEL_SCALES


def test_voltage_raw_2305_is_230_5_v_on_all_three_phases():
    for dp in (103, 111, 112):
        assert transform_dps_value(dp, 2305) == 230.5


def test_current_power_and_energy_keep_their_scale():
    assert transform_dps_value(102, 10500) == 10.5
    assert transform_dps_value(104, 25000) == 2500
    assert transform_dps_value(105, 12345) == 123.45


def test_non_numbers_pass_through():
    # Zoals typeof !== 'number' in de hoofdrepo: ook een boolean blijft ongewijzigd
    assert transform_dps_value(1, True) is True
    assert transform_dps_value(104, "25000") == "25000"
