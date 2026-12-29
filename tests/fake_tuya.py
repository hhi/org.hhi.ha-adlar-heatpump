"""Een Tuya-warmtepomp (protocol 3.3) als echte TCP-server op localhost, voor tests zonder warmtepomp.

Berichten worden in- en uitgepakt met de hulpfuncties van tinytuya zelf (`pack_message`, `unpack_message`,
`AESCipher`). De server antwoordt op DPS opvragen (10), schrijven (7: lege bevestiging en daarna een
statusbericht 8 met de nieuwe waarden) en heartbeat (9). Voor de tests:

- `push(dps)` stuurt een statusbericht zonder aanvraag, zoals de warmtepomp bij een wijziging doet;
- `silent = True` laat de verbinding open maar beantwoordt niets meer (een "zombie");
- `drop()` verbreekt alle verbindingen;
- `refuse = True` sluit nieuwe verbindingen meteen.
"""
from __future__ import annotations

import asyncio
import json
import struct
import time
from typing import Any

from tinytuya.core import AESCipher, TuyaMessage, pack_message, parse_header, unpack_message
from tinytuya.core import header as H

DEVICE_ID = "bf0123456789abcdefgh"
LOCAL_KEY = "0123456789abcdef"
CONTROL, STATUS, HEART_BEAT, DP_QUERY = 7, 8, 9, 10


class FakeTuyaDevice:
    def __init__(self, dps: dict[str, Any] | None = None) -> None:
        self.dps: dict[str, Any] = dict(dps or {"1": True, "4": 45, "104": 25000})
        self.received: list[tuple[int, Any]] = []
        self.silent = False
        self.refuse = False
        self.connections = 0
        self.port = 0
        self._server: asyncio.base_events.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._seqno = 1
        self._cipher = AESCipher(LOCAL_KEY.encode())

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self.drop()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    @property
    def open_connections(self) -> int:
        return len(self._writers)

    def drop(self) -> None:
        for writer in list(self._writers):
            writer.close()
        self._writers.clear()

    def push(self, dps: dict[str, Any]) -> None:
        self.dps.update(dps)
        for writer in list(self._writers):
            self._send(writer, STATUS, self._status_payload(dps))

    # ── Protocol ───────────────────────────────────────────────────────────

    def _encrypt(self, data: dict[str, Any], with_header: bool) -> bytes:
        payload = self._cipher.encrypt(json.dumps(data, separators=(",", ":")).encode(), False)
        return H.PROTOCOL_33_HEADER + payload if with_header else payload

    def _decrypt(self, payload: bytes) -> Any:
        if not payload:
            return None
        if payload.startswith(H.PROTOCOL_VERSION_BYTES_33):
            payload = payload[len(H.PROTOCOL_33_HEADER):]
        # De hartslag van tuyapi is versleutelde lege tekst
        text = self._cipher.decrypt(payload, False, decode_text=False)
        return json.loads(text) if text else None

    def _status_payload(self, dps: dict[str, Any]) -> bytes:
        return self._encrypt({"devId": DEVICE_ID, "dps": dps, "t": int(time.time())}, with_header=True)

    def _send(self, writer: asyncio.StreamWriter, cmd: int, payload: bytes) -> None:
        # Van apparaat naar client: eerst een retourcode (0), dan de inhoud
        message = TuyaMessage(self._seqno, cmd, 0, struct.pack(">I", 0) + payload, 0, True, H.PREFIX_55AA_VALUE)
        self._seqno += 1
        writer.write(pack_message(message))

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        if self.refuse:
            writer.close()
            return
        self._writers.add(writer)
        try:
            while True:
                head = await reader.readexactly(16)
                header = parse_header(head)
                data = head + await reader.readexactly(header.total_length - len(head))
                message = unpack_message(data, header=header, no_retcode=True)
                body = self._decrypt(message.payload)
                self.received.append((message.cmd, body))
                if self.silent:
                    continue
                if message.cmd == DP_QUERY:
                    self._send(writer, DP_QUERY, self._encrypt({"devId": DEVICE_ID, "dps": self.dps}, False))
                elif message.cmd == CONTROL:
                    changed = {str(key): value for key, value in (body or {}).get("dps", {}).items()}
                    self.dps.update(changed)
                    self._send(writer, CONTROL, b"")
                    self._send(writer, STATUS, self._status_payload(changed))
                elif message.cmd == HEART_BEAT:
                    self._send(writer, HEART_BEAT, b"")
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, ValueError):
            # ValueError: niet te ontsleutelen (verkeerde sleutel); de verbinding gaat dicht, zoals bij een echte
            pass
        finally:
            self._writers.discard(writer)
            writer.close()
