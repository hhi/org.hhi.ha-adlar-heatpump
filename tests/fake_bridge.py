"""Een Modbus TCP-bridge op localhost die op frameniveau antwoordt, als de FakeBridge in de unit tests van de
hoofdrepo (modbus-response-mismatch, modbus-confirmed-read, modbus-write-origin).

Hij beantwoordt FC01/FC03/FC04 uit ``values`` en stuurt schrijfacties terug als echo. ``answers`` zijn FC03-antwoorden
die eerst worden uitgedeeld, en ``override(request)`` kan elk ander antwoord geven: zo gedraagt hij zich als een
gateway die een antwoord aan het verkeerde verzoek koppelt.
"""
from __future__ import annotations

import asyncio
import struct
from collections.abc import Callable


def register_response(request: bytes, values: list[int]) -> bytes:
    """FC03/FC04-antwoord met deze registerwaarden, wat er ook gevraagd was."""
    body = bytes([request[7], len(values) * 2]) + b"".join(struct.pack(">H", v) for v in values)
    return request[0:4] + struct.pack(">H", len(body) + 1) + request[6:7] + body


def coil_response(request: bytes, data: list[int]) -> bytes:
    """FC01-antwoord met deze databytes."""
    body = bytes([request[7], len(data)]) + bytes(data)
    return request[0:4] + struct.pack(">H", len(body) + 1) + request[6:7] + body


def changed_echo(request: bytes, *, address: int | None = None, value: int | None = None) -> bytes:
    """Echo van een schrijfverzoek met een ander adres en/of een andere waarde."""
    response = bytearray(request)
    if address is not None:
        response[8:10] = struct.pack(">H", address)
    if value is not None:
        response[10:12] = struct.pack(">H", value)
    return bytes(response)


class FakeBridge:
    def __init__(self) -> None:
        self.values: dict[int, int] = {}
        self.answers: list[list[int]] = []
        self.reads = 0
        self.on_read: Callable[[int], None] | None = None
        self.override: Callable[[bytes], bytes | None] | None = None
        self.port = 0
        self._server: asyncio.Server | None = None
        self._writers: list[asyncio.StreamWriter] = []

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for writer in self._writers:
            writer.close()
        if self._server:
            self._server.close()
            await self._server.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.append(writer)
        try:
            while True:
                header = await reader.readexactly(7)
                length = struct.unpack(">H", header[4:6])[0]
                request = header + await reader.readexactly(length - 1)
                writer.write(self.reply(request))
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass

    def reply(self, request: bytes) -> bytes:
        fc = request[7]
        start = struct.unpack(">H", request[8:10])[0]
        if fc == 3:
            self.reads += 1
            if self.on_read:
                self.on_read(self.reads)
        custom = self.override(request) if self.override else None
        if custom:
            return custom
        if fc in (3, 4):
            count = struct.unpack(">H", request[10:12])[0]
            values = self.answers.pop(0) if fc == 3 and self.answers else [
                self.values.get(start + i, 0) for i in range(count)]
            return register_response(request, values)
        if fc == 1:
            return coil_response(request, [1 if self.values.get(start) else 0])
        if fc == 6:
            self.values[start] = struct.unpack(">H", request[10:12])[0]
        return request
