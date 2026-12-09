"""USRP voice protocol, as RadioFoundry speaks it (docs/spec/usb-audio.md 4.2, core/usbaudio/usrp.h).

A datagram is a 32-byte header ("USRP", sequence, memory, keyup, talkgroup, type, mpxid, reserved; words big
endian) and, for voice, 160 samples of 8 kHz 16-bit PCM (20 ms, little endian) or 160 bytes of mu-law.
The radio listens on UDP 34001 and sends to the host's 32001. Keyup is PTT towards the radio (the radio
transmits while the host keeps sending keyup frames; 300 ms without one unkeys it) and COS from the radio
(its squelch is open or a DMR call is playing).
"""
from __future__ import annotations

import struct

import numpy as np

RADIO_PORT = 34001
LOCAL_PORT = 32001
SAMPLES = 160          # 20 ms at 8 kHz
RATE = 8000
HEADER = 32

TYPE_VOICE = 0
TYPE_DTMF = 1
TYPE_TEXT = 2
TYPE_PING = 3
TYPE_ULAW = 6


class Frame:
    __slots__ = ("seq", "keyup", "type", "pcm")

    def __init__(self, seq: int, keyup: bool, typ: int, pcm):
        self.seq, self.keyup, self.type, self.pcm = seq, keyup, typ, pcm


def pack(seq: int, keyup: bool, typ: int = TYPE_VOICE, pcm: np.ndarray | None = None) -> bytes:
    hdr = b"USRP" + struct.pack(">IIIIIII", seq & 0xFFFFFFFF, 0, 1 if keyup else 0, 0, typ, 0, 0)
    if typ == TYPE_VOICE:
        if pcm is None:
            pcm = np.zeros(SAMPLES, dtype=np.int16)
        return hdr + pcm.astype("<i2").tobytes()
    return hdr


def parse(b: bytes) -> Frame | None:
    if len(b) < HEADER or b[:4] != b"USRP":
        return None
    seq, _mem, keyup, _tg, typ = struct.unpack(">IIIII", b[4:24])
    body = b[HEADER:]
    pcm = None
    if typ == TYPE_VOICE and len(body) == 2 * SAMPLES:
        pcm = np.frombuffer(body, dtype="<i2").astype(np.int16)
    elif typ == TYPE_ULAW and len(body) == SAMPLES:
        pcm = ulaw_decode(np.frombuffer(body, dtype=np.uint8))
    return Frame(seq, keyup != 0, typ, pcm)


def ulaw_decode(codes: np.ndarray) -> np.ndarray:
    c = (~codes.astype(np.int32)) & 0xFF
    seg = (c >> 4) & 7
    mag = (((c & 0x0F) << 3) + 132) << seg
    mag = mag - 132
    return np.where(c & 0x80, -mag, mag).astype(np.int16)
