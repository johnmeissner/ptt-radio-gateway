"""Minimal RFC 6455 WebSocket framing (server side for browsers, client side for the radio)."""
from __future__ import annotations

import base64
import hashlib
import os
import socket
import struct

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
TEXT, BINARY, CLOSE, PING, PONG = 0x1, 0x2, 0x8, 0x9, 0xA


def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()


def _read_exact(sock: socket.socket, n: int) -> bytes:
    b = bytearray()
    while len(b) < n:
        chunk = sock.recv(n - len(b))
        if not chunk:
            raise ConnectionError("closed")
        b += chunk
    return bytes(b)


def read_frame(sock: socket.socket, max_len: int = 1 << 20) -> tuple:
    """(opcode, payload). Fragmented messages are joined."""
    data = b""
    first_op = None
    while True:
        b0, b1 = _read_exact(sock, 2)
        fin, op = b0 & 0x80, b0 & 0x0F
        n = b1 & 0x7F
        if n == 126:
            n = struct.unpack(">H", _read_exact(sock, 2))[0]
        elif n == 127:
            n = struct.unpack(">Q", _read_exact(sock, 8))[0]
        if n > max_len:
            raise ConnectionError("frame too big")
        mask = _read_exact(sock, 4) if b1 & 0x80 else None
        p = _read_exact(sock, n)
        if mask:
            p = bytes(c ^ mask[i & 3] for i, c in enumerate(p))
        if op >= 0x8:            # control frames may interleave
            return op, p
        if first_op is None:
            first_op = op
        data += p
        if fin:
            return first_op, data


def frame(op: int, payload: bytes, mask: bool = False) -> bytes:
    n = len(payload)
    hdr = bytearray([0x80 | op])
    mbit = 0x80 if mask else 0
    if n < 126:
        hdr.append(mbit | n)
    elif n < 65536:
        hdr += bytes([mbit | 126]) + struct.pack(">H", n)
    else:
        hdr += bytes([mbit | 127]) + struct.pack(">Q", n)
    if mask:
        m = os.urandom(4)
        return bytes(hdr) + m + bytes(c ^ m[i & 3] for i, c in enumerate(payload))
    return bytes(hdr) + payload


def client_connect(host: str, port: int, path: str = "/ws", timeout: float = 5.0, headers: dict | None = None,
                   host_header: str | None = None) -> socket.socket:
    """Opens a client WebSocket as the radio expects it: Host and Origin are the radio's own address."""
    s = socket.create_connection((host, port), timeout=timeout)
    key = base64.b64encode(os.urandom(16)).decode()
    hh = host_header or host
    extra = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
    req = (f"GET {path} HTTP/1.1\r\nHost: {hh}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nOrigin: http://{hh}\r\n{extra}\r\n")
    s.sendall(req.encode())
    head = b""
    while b"\r\n\r\n" not in head:
        c = s.recv(1)
        if not c:
            raise ConnectionError("radio closed the WebSocket handshake")
        head += c
        if len(head) > 4096:
            raise ConnectionError("bad handshake")
    status = head.split(b"\r\n", 1)[0].decode("latin-1")
    if " 101 " not in status + " ":
        raise ConnectionError(f"radio refused the web control connection: {status}")
    if accept_key(key).encode() not in head:
        raise ConnectionError("bad Sec-WebSocket-Accept from the radio")
    s.settimeout(None)
    return s
