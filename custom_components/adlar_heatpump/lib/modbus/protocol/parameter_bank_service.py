"""Port van lib/modbus/protocol/parameter-bank-service.ts — min/max-banken van de P- en L-parameters (alleen lezen)."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Literal, TypedDict

from ...shared.node_compat import now_ms


class ParameterBankRange(TypedDict, total=False):
    address: int
    minAddress: int
    maxAddress: int
    status: Literal["available", "partial", "unavailable", "invalid"]
    minRaw: int | None
    maxRaw: int | None
    min: int | None
    max: int | None
    readAt: int


PARAMETER_LIMIT_BANKS = (
    {"id": "pMax", "start": 0x0400, "count": 512, "parameterStart": 0x0100, "kind": "P", "role": "max"},
    {"id": "pMin", "start": 0x0600, "count": 512, "parameterStart": 0x0100, "kind": "P", "role": "min"},
    {"id": "lMax", "start": 0x0840, "count": 64, "parameterStart": 0x0800, "kind": "L", "role": "max"},
    {"id": "lMin", "start": 0x0880, "count": 64, "parameterStart": 0x0800, "kind": "L", "role": "min"},
)


def parameter_bank_word(address: int) -> dict | None:
    if not isinstance(address, int):
        return None
    for bank in PARAMETER_LIMIT_BANKS:
        if bank["start"] <= address < bank["start"] + bank["count"]:
            return {"parameterAddress": bank["parameterStart"] + address - bank["start"], "role": bank["role"]}
    return None


def valid_parameter_bank_read(start: int, count: int) -> bool:
    return (isinstance(start, int) and isinstance(count, int) and 0 < count <= 32
            and any(start >= b["start"] and start + count <= b["start"] + b["count"] for b in PARAMETER_LIMIT_BANKS))


def parameter_bank_addresses(address: int) -> dict | None:
    if not isinstance(address, int):
        return None
    if 0x0100 <= address <= 0x02FF:
        return {"minAddress": address + 0x0500, "maxAddress": address + 0x0300}
    if 0x0800 <= address <= 0x083F:
        return {"minAddress": address + 0x0080, "maxAddress": address + 0x0040}
    return None


def _decode_bank_word(raw: int) -> int:
    return raw - 0x10000 if raw > 0x7FFF else raw


class ParameterBankService:
    """Per verbinding, op aanvraag, alleen-lezen metadata. Geen polltimers of schrijfbeleid."""

    def __init__(self, read_words: Callable[[int, int], Awaitable[list[int]]]) -> None:
        self._read_words = read_words
        self._cache: dict[int, ParameterBankRange] = {}
        self._words: dict[int, int] = {}
        self._pending: asyncio.Future | None = None
        self._generation = 0

    def clear(self) -> None:
        self._generation += 1
        self._cache.clear()
        self._words.clear()

    def get_ranges(self) -> list[ParameterBankRange]:
        return [dict(entry) for entry in self._cache.values()]  # type: ignore[misc]

    def observe_word(self, address: int, raw: int) -> None:
        """Een directe lezing van een van beide banken vult dezelfde cache per verbinding."""
        word = parameter_bank_word(address)
        if not word:
            return
        self._words[address] = raw
        pair = parameter_bank_addresses(word["parameterAddress"])
        min_raw = self._words.get(pair["minAddress"])
        max_raw = self._words.get(pair["maxAddress"])
        if min_raw is not None and max_raw is not None:
            self._set_range(word["parameterAddress"], min_raw, max_raw)
        else:
            self._cache[word["parameterAddress"]] = {
                "address": word["parameterAddress"], **pair, "status": "partial",
                "minRaw": min_raw, "maxRaw": max_raw,
                "min": None if min_raw is None else _decode_bank_word(min_raw),
                "max": None if max_raw is None else _decode_bank_word(max_raw),
                "readAt": now_ms(),
            }

    def invalidate_words(self, start: int, count: int) -> None:
        for index in range(count):
            word = parameter_bank_word(start + index)
            if word:
                self._mark_unavailable(word["parameterAddress"])

    def _mark_unavailable(self, address: int) -> None:
        pair = parameter_bank_addresses(address)
        self._words.pop(pair["minAddress"], None)
        self._words.pop(pair["maxAddress"], None)
        self._cache[address] = {"address": address, **pair, "status": "unavailable", "readAt": now_ms()}

    async def read_ranges(self, addresses: list[int], refresh: bool = False) -> list[ParameterBankRange]:
        requested = sorted(set(addresses))
        if not requested or len(requested) > 32 or any(not parameter_bank_addresses(a) for a in requested):
            raise ValueError("Invalid parameter bank addresses")
        generation = self._generation
        previous = self._pending

        async def work() -> None:
            if previous is not None:
                try:
                    await previous
                except Exception:  # noqa: BLE001 — zoals .catch(() => {})
                    pass
            self._assert_generation(generation)
            missing = [a for a in requested
                       if refresh or a not in self._cache or self._cache[a].get("status") == "partial"]
            # Alleen aaneengesloten bereiken lezen; gaten en de P/L-grens beginnen een nieuwe groep.
            while missing:
                group = [missing.pop(0)]
                while missing and missing[0] == group[-1] + 1 and len(group) < 32:
                    group.append(missing.pop(0))
                readable = await self._read_group(group, generation)
                if not readable:
                    for address in missing:
                        self._mark_unavailable(address)
                    break

        task = asyncio.ensure_future(work())
        self._pending = task
        await task
        self._assert_generation(generation)
        return [dict(self._cache[address]) for address in requested]  # type: ignore[misc]

    def _assert_generation(self, generation: int) -> None:
        if generation != self._generation:
            raise ConnectionError("Modbus session closed")

    async def _read_group(self, addresses: list[int], generation: int) -> bool:
        first = parameter_bank_addresses(addresses[0])
        try:
            minima = await self._read_words(first["minAddress"], len(addresses))
            self._assert_generation(generation)
            maxima = await self._read_words(first["maxAddress"], len(addresses))
            self._assert_generation(generation)
            if len(minima) != len(addresses) or len(maxima) != len(addresses):
                raise ValueError("Incomplete parameter bank response")
        except Exception:  # noqa: BLE001
            self._assert_generation(generation)
            for address in addresses:
                self._mark_unavailable(address)
            return False
        for i, address in enumerate(addresses):
            pair = parameter_bank_addresses(address)
            self._words[pair["minAddress"]] = minima[i]
            self._words[pair["maxAddress"]] = maxima[i]
            self._set_range(address, minima[i], maxima[i])
        return True

    def _set_range(self, address: int, min_raw: int, max_raw: int) -> None:
        min_value = _decode_bank_word(min_raw)
        max_value = _decode_bank_word(max_raw)
        valid_words = all(isinstance(v, int) and 0 <= v <= 0xFFFF for v in (min_raw, max_raw))
        self._cache[address] = {
            "address": address, **parameter_bank_addresses(address),
            "status": "available" if valid_words and min_value <= max_value else "invalid",
            "minRaw": min_raw, "maxRaw": max_raw, "min": min_value, "max": max_value, "readAt": now_ms(),
        }
