"""The radio's codeplug: zones and channels, read from the radio by TFTP (codeplug.bin) and decoded.

codeplug.bin is the open-firmware CPS image (RadioFoundry docs/spec/tftp.md 3, open-firmware-cps.md 7): 716,384
bytes, file offset = the STM32 wire address (EEPROM image at 0, flash image at +0x20000). Zone indexes and positions
follow the firmware's own rules (core/codeplug/codeplug.c), so a zone / position here is what the radio's
`select?zone=Z&pos=P` means:

- a zone slot counts when its bit in the zone bitmap is set and its name's first byte is neither 0x00 nor 0xFF,
  numbered in slot order; with no such slot the radio has one virtual zone, "All channels" (every channel in use);
- a zone's positions skip channel numbers whose record isn't in use (the first 0 ends the list).
"""
from __future__ import annotations

import socket
import struct

IMAGE_SIZE = 0xAEE60
FLASH = 0x20000                    # flash image offset in the file

CH_SIZE = 56
BANK0_BITMAP = 0x3780              # channels 1-128: bitmap + records at 0x3790
BANK_N_BITMAP = 0x7B1B0 + FLASH    # channels 129-1024: 7 banks of bitmap (16) + 128 records
BANK_STRIDE = 16 + 128 * CH_SIZE
CHANNELS_MAX = 1024
ZONE_BITMAP = 0x8010
ZONE_DATA = 0x8030
ZONE_LAYOUT = 0x806F
ZONE_SLOTS = 68
CONTACT_BASE = 0x87620 + FLASH
CONTACT_SIZE = 24
CONTACTS_MAX = 1024
POWER_QDMR = {1: "Min", 3: "Low", 6: "Mid", 9: "High", 10: "Max"}


# ---------------------------------------------------------------- TFTP (RFC 1350, read, octet)

def tftp_read(host: str, name: str = "codeplug.bin", port: int = 69, timeout: float = 2.0, retries: int = 5) -> bytes:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        rrq = struct.pack(">H", 1) + name.encode() + b"\0octet\0"
        s.sendto(rrq, (host, port))
        out = bytearray()
        expect = 1
        peer = None
        last = rrq
        tries = 0
        while True:
            try:
                pkt, addr = s.recvfrom(4 + 1024)
            except socket.timeout:
                tries += 1
                if tries > retries:
                    raise TimeoutError(f"TFTP {name} from {host}: no answer")
                s.sendto(last, peer or (host, port))
                continue
            if peer is None:
                peer = addr
            elif addr != peer:
                continue
            op = struct.unpack(">H", pkt[:2])[0]
            if op == 5:
                code = struct.unpack(">H", pkt[2:4])[0]
                raise OSError(f"TFTP {name}: error {code}: {pkt[4:].split(b'\\0')[0].decode('latin-1')}")
            if op != 3:
                continue
            block = struct.unpack(">H", pkt[2:4])[0]
            if block == expect & 0xFFFF:
                out += pkt[4:]
                last = struct.pack(">HH", 4, block)
                s.sendto(last, peer)
                tries = 0
                expect += 1
                if len(pkt) - 4 < 512:
                    return bytes(out)
            elif block == (expect - 1) & 0xFFFF:
                s.sendto(struct.pack(">HH", 4, block), peer)   # our ACK was lost
    finally:
        s.close()


# ---------------------------------------------------------------- decoding

def _bcd_le(b: bytes) -> int | None:
    v = 0
    for byte in reversed(b):
        hi, lo = byte >> 4, byte & 15
        if hi > 9 or lo > 9:
            return None
        v = v * 100 + hi * 10 + lo
    return v


def _bcd_be(b: bytes) -> int | None:
    v = 0
    for byte in b:
        hi, lo = byte >> 4, byte & 15
        if hi > 9 or lo > 9:
            return None
        v = v * 100 + hi * 10 + lo
    return v


def _name(b: bytes) -> str:
    return b.split(b"\xff")[0].split(b"\0")[0].decode("ascii", "replace").strip()


def _tone(v: int) -> str:
    if v in (0, 0xFFFF):
        return ""
    if v & 0x8000:
        return f"D{v & 0x3FFF:03X}{'I' if v & 0x4000 else 'N'}"
    t = _bcd_be(struct.pack(">H", v))
    return f"{t / 10:.1f}" if t else ""


def channel_addr(n: int) -> tuple:
    """(bitmap address, record address) of channel n (1-1024) in the file."""
    i = n - 1
    bank = i // 128
    bitmap = BANK0_BITMAP if bank == 0 else BANK_N_BITMAP + (bank - 1) * BANK_STRIDE
    return bitmap, bitmap + 16 + (i % 128) * CH_SIZE


def channel_used(img: bytes, n: int) -> bool:
    if not 1 <= n <= CHANNELS_MAX:
        return False
    bitmap, _ = channel_addr(n)
    i = (n - 1) % 128
    return bool(img[bitmap + i // 8] & (1 << (i % 8)))


def contact(img: bytes, idx: int) -> dict | None:
    if not 1 <= idx <= CONTACTS_MAX:
        return None
    a = CONTACT_BASE + CONTACT_SIZE * (idx - 1)
    rec = img[a:a + CONTACT_SIZE]
    if len(rec) < CONTACT_SIZE or rec[0] == 0xFF or rec[0x14] == 0xFF:
        return None
    return {"name": _name(rec[:16]), "id": _bcd_be(rec[0x10:0x14]) or 0,
            "type": {0: "group", 1: "private", 2: "all"}.get(rec[0x14], "group")}


def channel(img: bytes, n: int) -> dict:
    _, a = channel_addr(n)
    r = img[a:a + CH_SIZE]
    rx, tx = _bcd_le(r[0x10:0x14]), _bcd_le(r[0x14:0x18])
    dmr = r[0x18] == 1
    ch = {
        "number": n,
        "name": _name(r[:16]) or f"Channel {n}",
        "rx_hz": rx * 10 if rx else 0,
        "tx_hz": tx * 10 if tx else 0,
        "mode": "dmr" if dmr else "fm",
        "power": "Master" if r[0x19] == 0 else POWER_QDMR.get(r[0x19], f"Level {r[0x19]}"),
        "rx_only": bool(r[0x33] & 0x04),
    }
    if dmr:
        ch["color_code"] = r[0x2C] & 0x0F
        ch["timeslot"] = 2 if r[0x31] & 0x40 else 1
        c = contact(img, struct.unpack("<H", r[0x2E:0x30])[0])
        if c:
            ch["contact"] = c
    else:
        ch["bw"] = "25" if r[0x33] & 0x02 else "12.5"
        ch["rx_tone"] = _tone(struct.unpack("<H", r[0x20:0x22])[0])
        ch["tx_tone"] = _tone(struct.unpack("<H", r[0x22:0x24])[0])
    return ch


def parse(img: bytes) -> dict:
    """{"zones": [{"index", "name", "channels": [channel dict with "pos"]}], "channel_count"} as the radio sees it."""
    if len(img) < 0xB000:
        raise ValueError(f"codeplug image too short ({len(img)} bytes)")
    img = bytes(img).ljust(IMAGE_SIZE, b"\xff")
    used = [n for n in range(1, CHANNELS_MAX + 1) if channel_used(img, n)]
    usedset = set(used)
    cache: dict = {}

    def ch(n):
        if n not in cache:
            cache[n] = channel(img, n)
        return cache[n]

    per = 80 if img[ZONE_LAYOUT] <= 0x04 else 16
    size = 16 + 2 * per
    zones = []
    for slot in range(ZONE_SLOTS):
        if not img[ZONE_BITMAP + slot // 8] & (1 << (slot % 8)):
            continue
        base = ZONE_DATA + slot * size
        if img[base] in (0x00, 0xFF):
            continue
        members = []
        for k in range(per):
            n = struct.unpack("<H", img[base + 16 + 2 * k:base + 18 + 2 * k])[0]
            if n == 0:
                break
            if n in usedset:
                members.append(n)
        zones.append({"index": len(zones), "slot": slot, "name": _name(img[base:base + 16]), "members": members})
    if not zones and used:
        zones = [{"index": 0, "slot": None, "name": "All channels", "members": used[:80], "virtual": True}]
    for z in zones:
        z["channels"] = [dict(ch(n), pos=p) for p, n in enumerate(z.pop("members"))]
    return {"zones": zones, "channel_count": len(used)}


# ---------------------------------------------------------------- building (tests and tools)

def _bcd_freq(hz: int) -> bytes:
    v = hz // 10
    digits = f"{v:08d}"
    return bytes(int(digits[i:i + 2], 16) for i in (6, 4, 2, 0))


def build_image(channels: list, zones: list, contacts: list) -> bytes:
    """A codeplug image: channels [{number, name, rx_hz, tx_hz, mode, color_code, timeslot, contact (index)}],
    zones [(name, [numbers])], contacts [(name, id, type)]."""
    img = bytearray(b"\xff" * IMAGE_SIZE)
    for b in range(8):    # bitmaps clear
        bm = BANK0_BITMAP if b == 0 else BANK_N_BITMAP + (b - 1) * BANK_STRIDE
        img[bm:bm + 16] = bytes(16)
    for c in channels:
        n = c["number"]
        bm, a = channel_addr(n)
        i = (n - 1) % 128
        img[bm + i // 8] |= 1 << (i % 8)
        rec = bytearray(b"\x00" * CH_SIZE)
        nm = c["name"].encode()[:16]
        rec[0:16] = nm + b"\xff" * (16 - len(nm))
        rec[0x10:0x14] = _bcd_freq(c["rx_hz"])
        rec[0x14:0x18] = _bcd_freq(c.get("tx_hz", c["rx_hz"]))
        rec[0x18] = 1 if c.get("mode") == "dmr" else 0
        rec[0x19] = c.get("power", 9)
        rec[0x20:0x24] = b"\xff\xff\xff\xff"
        rec[0x2C] = c.get("color_code", 1)
        rec[0x2E:0x30] = struct.pack("<H", c.get("contact", 0))
        rec[0x31] = 0x40 if c.get("timeslot") == 2 else 0
        img[a:a + CH_SIZE] = rec
    img[ZONE_BITMAP:ZONE_BITMAP + 0x20] = bytes(0x20)
    for slot, (name, nums) in enumerate(zones):
        img[ZONE_BITMAP + slot // 8] |= 1 << (slot % 8)
        base = ZONE_DATA + slot * 0xB0
        nm = name.encode()[:16]
        img[base:base + 16] = nm + b"\xff" * (16 - len(nm))
        lst = list(nums)[:80] + [0] * (80 - min(80, len(nums)))
        img[base + 16:base + 16 + 160] = struct.pack("<80H", *lst)
    if not zones:
        img[ZONE_LAYOUT] = 0x00
    for k, (name, cid, typ) in enumerate(contacts):
        a = CONTACT_BASE + CONTACT_SIZE * k
        nm = name.encode()[:16]
        digits = f"{cid:08d}"
        img[a:a + CONTACT_SIZE] = (nm + b"\xff" * (16 - len(nm)) + bytes(int(digits[i:i + 2], 16) for i in (0, 2, 4, 6))
                                   + bytes([{"group": 0, "private": 1, "all": 2}[typ], 0, 0, 0xFF]))
    return bytes(img)
