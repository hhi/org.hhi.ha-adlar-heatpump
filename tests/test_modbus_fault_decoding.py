"""Port van test/unit/modbus-fault-decoding.test.js: registers 0x0002–0x0009 en leesbare omschrijvingen."""
from __future__ import annotations

from custom_components.adlar_heatpump.lib.modbus.protocol.adlar2_modbus_service import (
    Adlar2ModbusConfig,
    Adlar2ModbusService,
)
from custom_components.adlar_heatpump.lib.modbus.protocol.adlar_modbus_registers import decode_faults, describe_fault
from custom_components.adlar_heatpump.lib.modbus.protocol.modbus_tcp_service import ModbusTcpConfig


def test_decode_faults_reads_the_three_global_fault_registers():
    assert decode_faults(0x0001, 0x8000, 0x0002) == ["F1.WRONG_PHASE", "F2.LOW_WATER_FLOW", "F3.EXPANSION_BOARD_COMM"]


def test_decode_faults_also_reads_the_system_1_compressor_and_drive_registers():
    assert decode_faults(0, 0, 0, 0x0001, 0x0010, 0x0001, 0x0004, 0x0002) == [
        "SYS1_F1.HIGH_PRESSURE_SWITCH",
        "SYS1_F2.COMP_DRIVE_BOARD_COMM",
        "SYS1_D1.IPM_OVERCURRENT",
        "SYS1_D2.PIM_OVERHEAT",
        "SYS1_D3.COMPRESSOR_MISSING_PHASE",
    ]


def test_decode_faults_without_system_1_values_reports_only_the_global_registers():
    assert decode_faults(0, 0, 0) == []
    assert decode_faults(0x0002, 0, 0) == ["F1.LACK_OF_PHASE"]


def test_describe_fault_turns_the_bit_name_into_readable_text():
    assert describe_fault("F1.WRONG_PHASE") == "Wrong phase"
    assert describe_fault("SYS1_D1.IPM_OVERCURRENT") == "IPM overcurrent"
    assert describe_fault("SYS1_D2.AC_INPUT_OVERCURRENT") == "AC input overcurrent"
    assert describe_fault("F3.PLATE_HX_TEMP") == "Plate HX temp"


async def test_snapshot_reads_the_system_1_registers():
    """Aanvulling in de port: de snapshot geeft 0x0005–0x0009 door (adlar2-modbus-service)."""
    service = Adlar2ModbusService(Adlar2ModbusConfig(transport=ModbusTcpConfig(host="127.0.0.1")))
    service.tcp.cache.update({0x0002: 0x0001, 0x0007: 0x0001})
    assert service.get_snapshot().status.activeFaults == ["F1.WRONG_PHASE", "SYS1_D1.IPM_OVERCURRENT"]
