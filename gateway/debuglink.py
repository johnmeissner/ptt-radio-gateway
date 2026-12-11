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

VIEW_CORE = 0
VIEW_CHANNEL = 1
VIEW_DMR = 2
VIEW_DMR_CALL = 3
VIEW_HOTSPOT = 5
VIEW_USRP = 18
VIEW_CRASH = 21
VIEW_RESET = 23

# RADIO operations (docs/spec/debuglink.md 3.8): queued to the radio core as the UI sends them
RADIO_OP_ZONE_POS = 2        # pos u16
RADIO_OP_ZONE = 3            # index u16
RADIO_OP_VFO = 4             # on u8
RADIO_OP_VFO_SET = 5         # hz u32
RADIO_OP_POWER = 7           # dir i8
RADIO_OP_SQUELCH = 8         # dir i8
RADIO_OP_HOTSPOT_EXIT = 14  # leave MMDVM hotspot mode
RADIO_OP_DMR_TARGET = 15     # target u32: ID / talkgroup in bits 23:0, bit 24 private call
RADIO_OP_DMR_CALL_BACK = 17
RADIO_OP_DMR_TARGET_CLEAR = 18
RADIO_OP_USB_NETWORK = 25
RADIO_OP_VOLUME = 30         # step u8 (0-16), 0xFF back to the knob
RADIO_OP_MODE_CC_TS = 31     # mode u8 (0 FM, 1 DMR, 0xFF keep), cc u8 (0-15, 0xFF keep), ts u8 (1/2, 0 keep)
RADIO_OP_VFO_COPY = 32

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

    def radio_raw(self, op: int, payload: bytes = b""):
        """A RADIO op with packed arguments (little endian, as the debug link's)."""
        self.request(CMD_RADIO, bytes([op]) + payload)
        time.sleep(0.03)    # the radio takes one RADIO request per 20 ms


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


# ---------------------------------------------------------------- DMR / channel settings

def radio_settings(c: Client) -> dict:
    """What the radio is on now: mode, color code, timeslot, talk target, channel / VFO, power, volume."""
    core = c.view(VIEW_CORE)
    dmr = c.view(VIEW_DMR)
    ch = c.view(VIEW_CHANNEL)
    num = lambda v: int(v) if str(v).lstrip("-").isdigit() else v
    out = {
        "mode": core.get("mode"),
        "vfo": core.get("vfo") == "1",
        "zone": core.get("zone_name"),
        "channel": core.get("channel_name"),
        "channel_number": num(core.get("channel_number", "")),
        "rx_hz": num(core.get("rx_hz", "0")),
        "tx_hz": num(core.get("tx_hz", "0")),
        "power": core.get("power_name") or core.get("power"),
        "temporary": core.get("temporary") == "1",
        "squelch": num(core.get("squelch", "")),
        "dmr": dmr.get("dmr.built") != "0",
        "own_id": num(dmr.get("dmr.own_id", "0")),
        "color_code": num(dmr.get("dmr.cc", "")),
        "timeslot": num(dmr.get("dmr.ts", "")),
        "talk_target": num(dmr.get("dmr.target_id", "0")),
        "talk_private": dmr.get("dmr.target_private") == "1",
        "talk_target_name": dmr.get("dmr.target_name") or "",
        "talk_target_manual": dmr.get("dmr.target_manual") == "1",
        "channel_color_code": num(ch.get("ch.color_code", "")),
        "channel_timeslot": num(ch.get("ch.timeslot", "")),
        "channel_contact": ch.get("ch.contact"),
    }
    return out


def set_dmr(c: Client, mode: str | None = None, color_code: int | None = None, timeslot: int | None = None,
            talkgroup: int | None = None, private: bool = False):
    """Mode / color code / timeslot (op 31) and the talk target (op 15). On a channel these are temporary
    changes (until the channel changes); in the VFO they are the VFO's own settings."""
    if mode is not None or color_code is not None or timeslot is not None:
        m = {"fm": 0, "dmr": 1}.get((mode or "").lower(), 0xFF) if mode is not None else 0xFF
        if mode is not None and m == 0xFF:
            raise ValueError("mode: fm or dmr")
        cc = 0xFF if color_code is None else int(color_code)
        if not 0 <= cc <= 15 and cc != 0xFF:
            raise ValueError("color code: 0 to 15")
        ts = 0 if timeslot is None else int(timeslot)
        if ts not in (0, 1, 2):
            raise ValueError("timeslot: 1 or 2")
        c.radio_raw(RADIO_OP_MODE_CC_TS, bytes([m, cc, ts]))
    if talkgroup is not None:
        tg = int(talkgroup)
        if not 1 <= tg <= 0xFFFFFF:
            raise ValueError("talkgroup / ID: 1 to 16777215")
        c.radio_raw(RADIO_OP_DMR_TARGET, struct.pack("<I", tg | (1 << 24 if private else 0)))


def hotspot_state(c: Client) -> dict:
    """MMDVM hotspot mode (a hotspot program such as MMDVMHost / Pi-Star / WPSD drives the radio over its serial
    port). While it runs, the radio refuses gateway audio (USRP), channel, zone and frequency changes."""
    kv = c.view(VIEW_HOTSPOT)
    num = lambda v: int(v) if str(v).lstrip("-").isdigit() else 0
    on = kv.get("hostlink") == "hotspot" or kv.get("hs.running") == "1"
    return {
        "active": on,
        "transmitting": kv.get("hs.transmitting") == "1",
        "receiving": kv.get("hs.receiving") == "1",
        "rx_hz": num(kv.get("hs.rx_hz")),
        "tx_hz": num(kv.get("hs.tx_hz")),
        "color_code": num(kv.get("hs.cc")) if on else None,
        "src": num(kv.get("hs.src")),
        "dst": num(kv.get("hs.dst")),
        "group": kv.get("hs.group") == "1",
        "from_net": kv.get("hs.from_net") == "1",
        "left": kv.get("hostlink.left") or "",
    }


def restart_report(c: Client) -> dict:
    """Why the radio last started, and the crash record it kept (crash-log.md): reset.cause is power / software /
    watchdog / brownout / pin / warm / unknown; crash.kind 1 fault, 2 stack overflow, 3 out of heap, 4 assert,
    5 hang, 6 stall."""
    out = {}
    try:
        r = c.view(VIEW_RESET)
        out["cause"] = r.get("reset.cause", "")
        out["last_uptime_s"] = round(int(r.get("reset.uptime_ms", "0") or 0) / 1000)
    except (DebugLinkError, ValueError):
        pass
    try:
        k = c.view(VIEW_CRASH)
        if k.get("crash.valid") == "1":
            kinds = {"1": "fault", "2": "stack overflow", "3": "out of heap", "4": "assert", "5": "hang", "6": "stall"}
            out["crash"] = {"kind": kinds.get(k.get("crash.kind", ""), k.get("crash.kind", "")),
                            "task": k.get("crash.task", ""), "pc": k.get("crash.pc", ""), "cause": k.get("crash.cause", ""),
                            "count": k.get("crash.count", ""), "build": k.get("crash.build", "")}
    except (DebugLinkError, ValueError):
        pass
    return out
