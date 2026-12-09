"""Audio I/O for the radio interface.

The gateway works in 48 kHz mono 16-bit, 20 ms frames (960 samples). The ALSA backend opens the
USB sound card of the radio cable (through PortAudio) and resamples if the card can't do 48 kHz.
The test backend replaces the card with queues, for automated tests without hardware.
"""
from __future__ import annotations

import logging
import queue
import threading
import time

import numpy as np

log = logging.getLogger("gateway.audio")

RATE = 48000
FRAME = 960  # 20 ms
FRAME_S = FRAME / RATE


def resample(x: np.ndarray, src: int, dst: int) -> np.ndarray:
    """Linear resampling of one block (good enough for voice through a radio)."""
    if src == dst or len(x) == 0:
        return x
    n = max(1, int(round(len(x) * dst / src)))
    t = np.linspace(0, len(x) - 1, n)
    return np.interp(t, np.arange(len(x)), x.astype(np.float32)).astype(x.dtype)


class Backend:
    """on_input(frame int16[960]) is called every 20 ms from an audio thread; pull() is called
    every 20 ms for the next output frame (int16[960])."""

    def __init__(self, on_input, pull):
        self.on_input, self.pull = on_input, pull

    def start(self):
        raise NotImplementedError

    def stop(self):
        pass

    def describe(self) -> str:
        return ""


class SoundDeviceBackend(Backend):
    def __init__(self, on_input, pull, device: str = "auto"):
        super().__init__(on_input, pull)
        import sounddevice as sd  # needs PortAudio
        self.sd = sd
        self.device_spec = device
        self.in_dev = self.out_dev = None
        self.in_rate = self.out_rate = RATE
        self.streams = []
        self._in_buf = np.zeros(0, dtype=np.int16)
        self._out_buf = np.zeros(0, dtype=np.int16)
        self._lock = threading.Lock()

    def list_devices(self) -> list:
        out = []
        for i, d in enumerate(self.sd.query_devices()):
            out.append((i, d["name"], d["max_input_channels"], d["max_output_channels"],
                        int(d["default_samplerate"])))
        return out

    def _pick(self):
        devs = self.list_devices()
        for i, name, ins, outs, rate in devs:
            log.info("audio device %d: %s (in %d, out %d, %d Hz)", i, name, ins, outs, rate)
        spec = (self.device_spec or "auto").strip()
        if spec.isdigit():
            i = int(spec)
            return i, i
        if spec.lower() not in ("auto", "default", ""):
            ins = [d for d in devs if spec.lower() in d[1].lower() and d[2] > 0]
            outs = [d for d in devs if spec.lower() in d[1].lower() and d[3] > 0]
            if not ins or not outs:
                raise SystemExit(f"AUDIO_DEVICE {spec!r}: no matching device with both input and output "
                                 f"(see the device list above)")
            return ins[0][0], outs[0][0]
        if spec.lower() == "default":
            return None, None
        # auto: the USB sound card (the radio cable), else the system default
        usb = [d for d in devs if "usb" in d[1].lower() and d[2] > 0 and d[3] > 0]
        if usb:
            return usb[0][0], usb[0][0]
        usb_in = [d for d in devs if "usb" in d[1].lower() and d[2] > 0]
        usb_out = [d for d in devs if "usb" in d[1].lower() and d[3] > 0]
        if usb_in and usb_out:
            return usb_in[0][0], usb_out[0][0]
        log.warning("no USB audio device found: using the default device (set AUDIO_DEVICE to choose)")
        return None, None

    def _rate(self, dev, kind: str) -> int:
        check = self.sd.check_input_settings if kind == "in" else self.sd.check_output_settings
        for r in (RATE, 44100, 32000, 16000, 8000):
            try:
                check(device=dev, samplerate=r, channels=1, dtype="int16")
                return r
            except Exception:
                continue
        raise SystemExit(f"audio device {dev}: no usable sample rate for {kind}put")

    def start(self):
        self._in_buf = np.zeros(0, dtype=np.int16)
        self._out_buf = np.zeros(0, dtype=np.int16)
        try:
            self.sd._terminate()   # rescan devices (the card may have been replugged)
            self.sd._initialize()
        except Exception:
            pass
        self.in_dev, self.out_dev = self._pick()
        self.in_rate = self._rate(self.in_dev, "in")
        self.out_rate = self._rate(self.out_dev, "out")
        in_block = int(round(FRAME * self.in_rate / RATE))
        out_block = int(round(FRAME * self.out_rate / RATE))

        def in_cb(data, frames, t, status):
            x = data[:, 0].copy()
            if self.in_rate != RATE:
                x = resample(x, self.in_rate, RATE)
            self._in_buf = np.concatenate([self._in_buf, x])
            while len(self._in_buf) >= FRAME:
                f, self._in_buf = self._in_buf[:FRAME], self._in_buf[FRAME:]
                try:
                    self.on_input(f)
                except Exception as e:  # never kill the audio thread
                    log.error("input handler: %r", e)

        def out_cb(out, frames, t, status):
            while len(self._out_buf) < frames:
                try:
                    f = self.pull()
                except Exception as e:
                    log.error("output handler: %r", e)
                    f = None
                if f is None:
                    f = np.zeros(FRAME, dtype=np.int16)
                if self.out_rate != RATE:
                    f = resample(f, RATE, self.out_rate)
                self._out_buf = np.concatenate([self._out_buf, f])
            out[:, 0] = self._out_buf[:frames]
            self._out_buf = self._out_buf[frames:]

        i = self.sd.InputStream(device=self.in_dev, samplerate=self.in_rate, channels=1, dtype="int16",
                                blocksize=in_block, callback=in_cb, latency="low")
        o = self.sd.OutputStream(device=self.out_dev, samplerate=self.out_rate, channels=1, dtype="int16",
                                 blocksize=out_block, callback=out_cb, latency="low")
        i.start()
        o.start()
        self.streams = [i, o]
        log.info("audio: %s", self.describe())

    def describe(self) -> str:
        def name(d):
            if d is None:
                return "default device"
            return self.sd.query_devices(d)["name"]
        return (f"input {name(self.in_dev)} at {self.in_rate} Hz, output {name(self.out_dev)} at "
                f"{self.out_rate} Hz")

    def stop(self):
        for s in self.streams:
            try:
                s.stop()
                s.close()
            except Exception:
                pass


class TestBackend(Backend):
    """No hardware: frames written to `inject` are 'heard from the radio'; output frames are
    collected in `played` (with a timestamp), in real time."""

    def __init__(self, on_input, pull):
        super().__init__(on_input, pull)
        self.inject: queue.Queue = queue.Queue()
        self.played: list = []
        self.running = False

    def start(self):
        self.running = True
        threading.Thread(target=self._run, name="test-audio", daemon=True).start()

    def _run(self):
        nxt = time.monotonic()
        silence = np.zeros(FRAME, dtype=np.int16)
        while self.running:
            try:
                f = self.inject.get_nowait()
            except queue.Empty:
                f = silence
            self.on_input(f)
            out = self.pull()
            self.played.append((time.monotonic(), out if out is not None else silence))
            if len(self.played) > 3000:
                del self.played[:1000]
            nxt += FRAME_S
            time.sleep(max(0.0, nxt - time.monotonic()))

    def stop(self):
        self.running = False

    def describe(self) -> str:
        return "test backend (no hardware)"


def tone(hz: float, ms: float, level: float) -> np.ndarray:
    """Sine tone as int16, with 5 ms fades."""
    n = int(RATE * ms / 1000)
    if n <= 0:
        return np.zeros(0, dtype=np.int16)
    t = np.arange(n) / RATE
    w = np.sin(2 * np.pi * hz * t) * level if hz > 0 else np.zeros(n)
    k = min(n // 2, int(RATE * 0.005))
    if k:
        env = np.ones(n)
        env[:k] = np.linspace(0, 1, k)
        env[-k:] = np.linspace(1, 0, k)
        w = w * env
    return (w * 32767).astype(np.int16)


def frames_of(x: np.ndarray) -> list:
    """Split int16 audio into 960-sample frames (last one padded)."""
    out = []
    for i in range(0, len(x), FRAME):
        f = x[i:i + FRAME]
        if len(f) < FRAME:
            f = np.concatenate([f, np.zeros(FRAME - len(f), dtype=np.int16)])
        out.append(f)
    return out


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
