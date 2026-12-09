"""RadioFoundry debug link (docs/spec/debuglink.md): a framed request/reply protocol on the radio's USB serial
port, or on UDP 3334 at the radio's address once it's a network adapter (USB network or PPP).

Frame: A5 5A, command (replies: command | 0x80), sequence, payload length u16 LE, payload,
CRC-16/CCITT-FALSE u16 LE over command..payload. Reply payloads start with a status byte (0 = ok).

The gateway uses three requests: switch the radio to USB network mode (RADIO op 25), the caller of the
DMR call being received (GET_VIEW 3 "dmr_call") and USRP counters (GET_VIEW 18).
"""
from __future__ import annotations

import socket
import struct
import threading
import time

CMD_VERSION = 0x02
CMD_GET_VIEW = 0x09
CMD_RADIO = 0x0A
CMD_ERROR = 0xFF
UDP_PORT = 3334

VIEW_DMR_CALL = 3
VIEW_USRP = 18
RADIO_OP_USB_NETWORK = 25

STATUS = {0: "ok", 1: "unknown command", 2: "bad argument", 3: "busy", 4: "unavailable", 5: "bad CRC",
          6: "request too long", 7: "refused"}


class DebugLinkError(Exception):
    pass


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def encode(cmd: int, seq: int, payload: bytes = b"") -> bytes:
    body = bytes([cmd, seq]) + struct.pack("<H", len(payload)) + payload
    return b"\xA5\x5A" + body + struct.pack("<H", crc16(body))


def decode(buf: bytearray) -> list:
    """Pulls complete, valid frames (cmd, seq, payload) out of buf (consumed in place)."""
    out = []
    i = 0
    while i + 8 <= len(buf):
        if buf[i] != 0xA5 or buf[i + 1] != 0x5A:
            i += 1
            continue
        n = struct.unpack_from("<H", buf, i + 4)[0]
        if n > 1100:
            i += 1
            continue
        end = i + 8 + n
        if end > len(buf):
            break
        if struct.unpack_from("<H", buf, i + 6 + n)[0] == crc16(bytes(buf[i + 2:i + 6 + n])):
            out.append((buf[i + 2], buf[i + 3], bytes(buf[i + 6:i + 6 + n])))
            i = end
        else:
            i += 1
    del buf[:i]
    return out


def parse_kv(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        k, sep, v = line.partition("=")
        if sep:
            out[k.strip()] = v.strip()
    return out


class Client:
    """Request/reply over a transport with send(bytes) and recv(timeout) -> bytes."""

    def __init__(self, send, recv, timeout: float = 1.0):
        self._send, self._recv, self.timeout = send, recv, timeout
        self.seq = 0
        self.lock = threading.Lock()

    def request(self, cmd: int, payload: bytes = b"", timeout: float | None = None) -> bytes:
        with self.lock:
            self.seq = (self.seq + 1) & 0xFF
            seq = self.seq
            self._send(encode(cmd, seq, payload))
            buf = bytearray()
            end = time.monotonic() + (timeout or self.timeout)
            while time.monotonic() < end:
                data = self._recv(max(0.01, end - time.monotonic()))
                if not data:
                    continue
                buf += data
                for c, s, p in decode(buf):
                    if s != seq or (c != (cmd | 0x80) and c != CMD_ERROR):
                        continue
                    if not p:
                        raise DebugLinkError("empty reply")
                    if p[0] != 0:
                        raise DebugLinkError(STATUS.get(p[0], f"status {p[0]}"))
                    return p[1:]
            raise DebugLinkError("no answer")

    def view(self, section: int, timeout: float | None = None) -> dict:
        r = self.request(CMD_GET_VIEW, bytes([section]), timeout)
        if len(r) < 5:
            raise DebugLinkError("short view reply")
        return parse_kv(r[5:].decode("utf-8", "replace"))

    def radio(self, op: int, *args: int):
        self.request(CMD_RADIO, bytes([op, *args]))


def udp_client(radio_ip: str, port: int = UDP_PORT, timeout: float = 1.0) -> Client:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.connect((radio_ip, port))

    def recv(t):
        s.settimeout(t)
        try:
            return s.recv(2048)
        except (socket.timeout, ConnectionRefusedError, OSError):
            return b""
    c = Client(s.send, recv, timeout)
    c.sock = s
    return c


def serial_client(port: str, baud: int = 115200, timeout: float = 1.0) -> Client:
    import serial  # pyserial
    sp = serial.Serial(port, baud, timeout=0.05)
    sp.reset_input_buffer()

    def recv(t):
        sp.timeout = min(t, 0.1)
        return sp.read(512)
    c = Client(sp.write, recv, timeout)
    c.serial = sp
    return c


def caller_from_view(kv: dict) -> str | None:
    """The DMR caller of the call being received, as a short label, from the dmr_call view."""
    try:
        src = int(kv.get("call.src", "0") or 0)
    except ValueError:
        src = 0
    if not src:
        return None
    alias = (kv.get("call.alias") or "").strip()
    name = (kv.get("call.src_name") or "").strip()
    label = alias or name
    return f"{label} ({src})" if label else f"ID {src}"
