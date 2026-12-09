"""KISS framing and AX.25 UI frames <-> TNC2 text ("N0CALL-9>APRS,WIDE1-1*:info"), for the radio's TNC."""
from __future__ import annotations

FEND, FESC, TFEND, TFESC = 0xC0, 0xDB, 0xDC, 0xDD


def kiss_encode(frame: bytes, port: int = 0) -> bytes:
    out = bytearray([FEND, (port & 0x0F) << 4])
    for b in frame:
        if b == FEND:
            out += bytes([FESC, TFEND])
        elif b == FESC:
            out += bytes([FESC, TFESC])
        else:
            out.append(b)
    out.append(FEND)
    return bytes(out)


class KissDecoder:
    """Feeds bytes, returns complete KISS frames as (type byte, data)."""

    def __init__(self):
        self.buf = bytearray()
        self.esc = False
        self.inframe = False

    def feed(self, data: bytes) -> list:
        out = []
        for b in data:
            if b == FEND:
                if self.inframe and self.buf:
                    out.append((self.buf[0], bytes(self.buf[1:])))
                self.buf = bytearray()
                self.inframe = True
                self.esc = False
            elif not self.inframe:
                continue
            elif self.esc:
                self.buf.append(FEND if b == TFEND else FESC if b == TFESC else b)
                self.esc = False
            elif b == FESC:
                self.esc = True
            else:
                self.buf.append(b)
                if len(self.buf) > 4096:
                    self.buf = bytearray()
                    self.inframe = False
        return out


def _addr_decode(b: bytes) -> tuple:
    call = "".join(chr(c >> 1) for c in b[:6]).strip()
    ssid = (b[6] >> 1) & 0x0F
    return (f"{call}-{ssid}" if ssid else call), bool(b[6] & 0x80), bool(b[6] & 0x01)


def _addr_encode(text: str, last: bool, h: bool = False) -> bytes:
    call, _, ssid = text.upper().partition("-")
    if not call or len(call) > 6 or not call.isalnum():
        raise ValueError(f"bad callsign {text!r}")
    n = int(ssid) if ssid else 0
    if not 0 <= n <= 15:
        raise ValueError(f"bad SSID in {text!r}")
    return bytes((ord(c) << 1) for c in call.ljust(6)) + bytes([0x60 | (n << 1) | (0x80 if h else 0) | (1 if last else 0)])


def ax25_to_tnc2(frame: bytes) -> str | None:
    """A UI frame as TNC2 text, or None if it isn't one."""
    addrs = []
    i = 0
    while i + 7 <= len(frame):
        a = _addr_decode(frame[i:i + 7])
        addrs.append(a)
        i += 7
        if a[2]:
            break
        if len(addrs) > 10:
            return None
    if len(addrs) < 2 or i + 2 > len(frame) or frame[i] != 0x03:
        return None
    info = frame[i + 2:].decode("latin-1")
    digis = []
    last_h = max((k for k, a in enumerate(addrs[2:]) if a[1]), default=-1)
    for k, a in enumerate(addrs[2:]):
        digis.append(a[0] + ("*" if k == last_h else ""))
    return f"{addrs[1][0]}>{addrs[0][0]}" + "".join("," + d for d in digis) + ":" + info


def tnc2_to_ax25(line: str) -> bytes:
    """TNC2 text -> UI frame (control 0x03, PID 0xF0)."""
    head, sep, info = line.partition(":")
    if not sep:
        raise ValueError("TNC2 line needs SRC>DST[,PATH]:info")
    src, sep, rest = head.partition(">")
    if not sep:
        raise ValueError("TNC2 line needs SRC>DST")
    parts = [p.strip() for p in rest.split(",") if p.strip()]
    if not parts or len(parts) > 9:
        raise ValueError("TNC2 line needs a destination and at most 8 digipeaters")
    dst, digis = parts[0], parts[1:]
    out = _addr_encode(dst, False) + _addr_encode(src.strip(), not digis)
    for k, d in enumerate(digis):
        h = d.endswith("*")
        out += _addr_encode(d.rstrip("*"), k == len(digis) - 1, h)
    return out + b"\x03\xF0" + info.encode("latin-1", "replace")
