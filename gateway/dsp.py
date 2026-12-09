"""Sample rate conversion between the radio (8 kHz) and the mesh's Opus streams (48 kHz), and levels."""
from __future__ import annotations

import numpy as np

MESH_RATE = 48000
MESH_FRAME = 960      # 20 ms at 48 kHz
RADIO_FRAME = 160     # 20 ms at 8 kHz
FACTOR = 6


def _lowpass(taps: int = 95, cutoff_hz: float = 3600.0, rate: float = MESH_RATE) -> np.ndarray:
    """Windowed-sinc low-pass FIR (Blackman), unity gain at DC."""
    n = np.arange(taps) - (taps - 1) / 2
    h = np.sinc(2 * cutoff_hz / rate * n) * np.blackman(taps)
    return (h / h.sum()).astype(np.float32)


_H = _lowpass()


class _Fir:
    """Streaming FIR: keeps the tail of the last block so blocks join without clicks."""

    def __init__(self, h: np.ndarray):
        self.h = h
        self.hist = np.zeros(len(h) - 1, dtype=np.float32)

    def run(self, x: np.ndarray) -> np.ndarray:
        buf = np.concatenate([self.hist, x.astype(np.float32)])
        self.hist = buf[-(len(self.h) - 1):]
        return np.convolve(buf, self.h, mode="valid")

    def reset(self):
        self.hist[:] = 0


class Down:
    """48 kHz -> 8 kHz, 960 -> 160 samples per 20 ms."""

    def __init__(self):
        self.fir = _Fir(_H)

    def __call__(self, x: np.ndarray) -> np.ndarray:
        y = self.fir.run(x)[::FACTOR]
        return np.clip(np.round(y), -32768, 32767).astype(np.int16)

    def reset(self):
        self.fir.reset()


class Up:
    """8 kHz -> 48 kHz, 160 -> 960 samples per 20 ms."""

    def __init__(self):
        self.fir = _Fir(_H * FACTOR)

    def __call__(self, x: np.ndarray) -> np.ndarray:
        z = np.zeros(len(x) * FACTOR, dtype=np.float32)
        z[::FACTOR] = x
        return np.clip(np.round(self.fir.run(z)), -32768, 32767).astype(np.int16)

    def reset(self):
        self.fir.reset()


def level_db(f: np.ndarray) -> float:
    """RMS level in dBFS."""
    if len(f) == 0:
        return -120.0
    rms = float(np.sqrt(np.mean(np.square(f.astype(np.float32)))))
    return 20 * np.log10(max(rms, 1e-3) / 32768.0)


def gain(f: np.ndarray, db: float) -> np.ndarray:
    if not db:
        return f
    return np.clip(f.astype(np.float32) * (10 ** (db / 20)), -32768, 32767).astype(np.int16)


def tone(hz: float, ms: float, level: float, rate: int = MESH_RATE) -> np.ndarray:
    n = int(rate * ms / 1000)
    t = np.arange(n) / rate
    return (np.sin(2 * np.pi * hz * t) * level * 32767).astype(np.int16)


def frames_of(x: np.ndarray, size: int) -> list:
    out = []
    for i in range(0, len(x), size):
        f = x[i:i + size]
        if len(f) < size:
            f = np.concatenate([f, np.zeros(size - len(f), dtype=np.int16)])
        out.append(f)
    return out
