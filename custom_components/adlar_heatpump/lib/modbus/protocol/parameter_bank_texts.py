"""Port van lib/modbus/protocol/parameter-bank-texts.ts: teksten van de grenswaardenbanken per taal."""
from __future__ import annotations

from .locales_data import LOCALES


def pick_language(accept_language: str | None = "en") -> str:
    """Eerste taal uit een Accept-Language-achtige tekst die de app kent, anders Engels."""
    for tag in (accept_language or "en").split(","):
        language = tag.split(";")[0].strip().lower().split("-")[0]
        if language in LOCALES:
            return language
    return "en"


def parameter_bank_texts(accept_language: str | None = "en") -> dict[str, str]:
    return LOCALES[pick_language(accept_language)]["modbusParameterBanks"]
