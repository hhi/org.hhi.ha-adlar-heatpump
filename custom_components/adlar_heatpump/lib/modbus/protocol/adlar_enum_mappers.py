"""Port van lib/modbus/protocol/adlar-enum-mappers.ts — registerwaarden naar enum-id's en terug."""
from __future__ import annotations

from typing import Literal


def heating_curve_to_enum_id(raw: int) -> str:
    """heatingCurve (0x0314) → adlar_enum_countdown_set: 0 = OFF, 1-8 = H1-H8, 11-18 = L1-L8."""
    if raw == 0:
        return "OFF"
    if 1 <= raw <= 8:
        return f"H{raw}"
    if 11 <= raw <= 18:
        return f"L{raw - 10}"
    return "OFF"


def _parse_int(text: str) -> int:
    """parseInt(text, 10) voor de waarden die hier voorkomen; NaN wordt 0 (zoals || 0 elders)."""
    digits = ""
    for char in text:
        if not char.isdigit():
            break
        digits += char
    return int(digits) if digits else 0


def enum_id_to_heating_curve(enum_id: str) -> int:
    if enum_id == "OFF":
        return 0
    if enum_id.startswith("H"):
        return _parse_int(enum_id[1:])
    if enum_id.startswith("L"):
        return _parse_int(enum_id[1:]) + 10
    return 0


def user_mode_to_work_mode_id(raw: int) -> str:
    """Register 0x0307 (0=Standard, 1=High Power, 2=Silent) → adlar_enum_work_mode_modbus (ECO/Normal/Boost)."""
    if raw == 2:
        return "ECO"
    if raw == 1:
        return "Boost"
    return "Normal"


def work_mode_id_to_user_mode(enum_id: str) -> Literal[0, 1, 2]:
    if enum_id == "ECO":
        return 2
    if enum_id == "Boost":
        return 1
    return 0


def hot_water_curve_to_enum_id(raw: int) -> str:
    """Register 0x0315 (0=OFF, 1–4=H1–H4) → adlar_enum_capacity_set_modbus."""
    if 1 <= raw <= 4:
        return f"H{raw}"
    return "OFF"


def enum_id_to_hot_water_curve(enum_id: str) -> int:
    if enum_id.startswith("H"):
        return _parse_int(enum_id[1:])
    return 0


def backwater_mode_to_enum_id(raw: int) -> str:
    """Register L22 (0x080B) → adlar_state_backwater_modbus."""
    if raw == 1:
        return "continuous"
    if raw == 2:
        return "cycle"
    if raw == 3:
        return "temp_diff"
    return "disable"


SpaceSetpointTarget = Literal["heating", "cooling", "floor"]


def mode_to_space_setpoint_target(mode: int) -> SpaceSetpointTarget | None:
    """Register 0x0304 → het ruimte-setpoint waarop de pomp in die modus regelt (2 en 6: geen)."""
    if mode in (0, 4):
        return "cooling"
    if mode in (1, 5):
        return "heating"
    if mode in (3, 7):
        return "floor"
    return None
