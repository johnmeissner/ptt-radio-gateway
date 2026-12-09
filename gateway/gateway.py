"""Radio gateway: one Mesh PTT talkgroup <-> one two-way radio.

Mesh -> radio: voice in the talkgroup is decoded, mixed and played into the radio cable. The
APRS-K1 PRO keys the radio by itself when audio arrives (auto PTT), so a short lead-in tone is
played first to give the radio time to key up before the first word.

Radio -> mesh: the radio's speaker audio comes back through the cable. When its level stays above
RX_THRESHOLD_DB the gateway starts a transmission into the talkgroup (including a short pre-roll,
so the first syllable isn't lost) and ends it after RX_HANG_MS of quiet. Use the radio's squelch
so that it's silent between calls.

Half duplex: while the gateway is transmitting on the radio (and for TX_GUARD_MS after), the
radio's audio is ignored, so the gateway never hears itself.

The gateway is also a full mesh node: it relays for phones on the local network, as the Android
app does, so phones that can only reach the gateway still talk to everyone else.
"""
from __future__ import annotations

import collections
import json
import logging
import os
import queue
import signal
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

from . import __version__
from .audio import FRAME, RATE, SoundDeviceBackend, TestBackend, frames_of, gain, level_db, tone
from .config import Config

from mesh import Identity, Listener, MeshConfig, MeshKeys, MeshNode, ServerConfig, Talkgroup, Target  # noqa: E402

try:
    import opuslib
except Exception as e:  # libopus missing
    opuslib = None
    _OPUS_ERR = str(e)

log = logging.getLogger("gateway")

FRAMES_PER_PACKET = 2  # 40 ms per voice packet, as the apps send


def pack(frames: list) -> bytes:
    """Voice packet framing shared with the apps: n(1) then n x [len(2) data]."""
    return bytes([len(frames)]) + b"".join(struct.pack(">H", len(f)) + f for f in frames)


def unpack(payload: bytes) -> list:
    out, p = [], 1
    for _ in range(payload[0] if payload else 0):
        if p + 2 > len(payload):
            break
        n = struct.unpack(">H", payload[p:p + 2])[0]
        p += 2
        if p + n > len(payload):
            break
        out.append(payload[p:p + n])
        p += n
    return out


class TxPlayer:
    """Mixes mesh voice streams into 20 ms frames for the radio, with lead-in, tail, optional
    end tone and a time-out timer. pull() is called by the audio thread."""

    IDLE, LEAD, VOICE, TAIL = "idle", "lead", "voice", "tail"

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.streams: dict = {}         # id -> {"q": deque, "ended": bool, "started": bool, "name": str}
        self.state = self.IDLE
        self.pending = collections.deque()   # frames of lead-in / end tone to play
        self.tail_left = 0
        self.keyed_at = 0.0
        self.last_out = 0.0              # when audio last went to the radio
        self.timed_out = False
        self.talker = ""
        lead = tone(cfg.tx_lead_tone_hz, cfg.tx_lead_ms, cfg.tx_lead_level) if cfg.tx_lead_ms > 0 \
            else np.zeros(0, dtype=np.int16)
        self.lead_frames = frames_of(lead) if len(lead) else []
        self.end_frames = frames_of(tone(880, 120, 0.15)) if cfg.tx_end_tone else []
        self.tail_frames = max(0, int(cfg.tx_tail_ms / 20))

    def add_stream(self, sid: str, name: str):
        with self.lock:
            self.streams[sid] = {"q": collections.deque(), "ended": False, "started": False, "name": name}

    def add(self, sid: str, pcm: np.ndarray):
        with self.lock:
            s = self.streams.get(sid)
            if s is not None and len(s["q"]) < 500:   # 10 s cap
                s["q"].append(pcm)

    def end_stream(self, sid: str):
        with self.lock:
            s = self.streams.get(sid)
            if s is not None:
                s["ended"] = True

    def drop_all(self):
        with self.lock:
            self.streams.clear()

    @property
    def active(self) -> bool:
        """The radio is (or is about to be) transmitting."""
        return self.state != self.IDLE

    def _ready(self, s) -> bool:
        # small jitter buffer: start a stream once it has 60 ms queued (or has ended)
        if not s["started"] and (len(s["q"]) >= 3 or (s["ended"] and s["q"])):
            s["started"] = True
        return s["started"] and bool(s["q"])

    def pull(self):
        with self.lock:
            now = time.monotonic()
            # finished streams
            for k in [k for k, s in self.streams.items() if s["ended"] and not s["q"]]:
                del self.streams[k]
            ready = [s for s in self.streams.values() if self._ready(s)]
            if self.state == self.IDLE:
                if not ready:
                    return None
                self.state = self.LEAD
                self.keyed_at = now
                self.timed_out = False
                self.talker = ready[0]["name"]
                self.pending = collections.deque(self.lead_frames)
                log.info("radio TX: %s", self.talker)
            if self.cfg.tx_timeout_s > 0 and now - self.keyed_at > self.cfg.tx_timeout_s and not self.timed_out:
                log.warning("radio TX time-out after %.0f s: dropping audio until the talker stops",
                            self.cfg.tx_timeout_s)
                self.timed_out = True
            if self.timed_out:
                for s in self.streams.values():
                    s["q"].clear()
                if not self.streams:
                    self.state, self.pending = self.IDLE, collections.deque()
                    self.last_out = now
                return None
            if self.state == self.LEAD:
                if self.pending:
                    self.last_out = now
                    return self.pending.popleft()
                self.state = self.VOICE
            if self.state == self.VOICE:
                if ready:
                    mix = np.zeros(FRAME, dtype=np.float32)
                    for s in ready:
                        mix += s["q"].popleft().astype(np.float32)
                    self.last_out = now
                    return gain(np.clip(mix, -32768, 32767).astype(np.int16), self.cfg.tx_gain_db)
                if self.streams:
                    # a stream is still running but its audio is late: keep the radio keyed
                    self.last_out = now
                    return np.zeros(FRAME, dtype=np.int16)
                self.state = self.TAIL
                self.tail_left = self.tail_frames
                self.pending = collections.deque(self.end_frames)
            if self.state == self.TAIL:
                if ready:  # someone else started talking: carry on without re-keying
                    self.state = self.VOICE
                    return self.pull_locked_voice(ready, now)
                if self.pending:
                    self.last_out = now
                    return self.pending.popleft()
                if self.tail_left > 0:
                    self.tail_left -= 1
                    self.last_out = now
                    return np.zeros(FRAME, dtype=np.int16)
                self.state = self.IDLE
                log.info("radio TX end")
                return None
            return None

    def pull_locked_voice(self, ready, now):
        mix = np.zeros(FRAME, dtype=np.float32)
        for s in ready:
            mix += s["q"].popleft().astype(np.float32)
        self.last_out = now
        return gain(np.clip(mix, -32768, 32767).astype(np.int16), self.cfg.tx_gain_db)

    def recently_active(self, guard_s: float) -> bool:
        return self.active or time.monotonic() - self.last_out < guard_s


class RxKeyer:
    """Turns the radio's audio into mesh transmissions (software squelch / VOX)."""

    def __init__(self, gw: "Gateway"):
        self.gw = gw
        cfg = gw.cfg
        self.cfg = cfg
        self.q: queue.Queue = queue.Queue(maxsize=500)
        self.pre = collections.deque(maxlen=max(1, int(cfg.rx_preroll_ms / 20)))
        self.open_need = max(1, int(cfg.rx_open_ms / 20))
        self.hang = max(1, int(cfg.rx_hang_ms / 20))
        self.loud = 0
        self.quiet = 0
        self.tx = None
        self.enc = None
        self.buf = []
        self.started = 0.0
        self.level = -120.0
        self.active = False
        self.last_frame = time.monotonic()

    def feed(self, f: np.ndarray):
        self.last_frame = time.monotonic()
        try:
            self.q.put_nowait(f)
        except queue.Full:
            pass

    def run(self):
        while True:
            f = self.q.get()
            try:
                self._frame(f)
            except Exception as e:
                log.error("radio RX: %r", e)

    def _frame(self, f: np.ndarray):
        f = gain(f, self.cfg.rx_gain_db)
        db = level_db(f)
        self.level = db
        if self.gw.player.recently_active(self.cfg.tx_guard_ms / 1000):
            # we're transmitting on the radio: what comes back is ourselves (or nothing)
            if self.active:
                self._close("radio keyed by the mesh")
            self.loud = 0
            self.pre.clear()
            return
        loud = db >= self.cfg.rx_threshold_db
        if not self.active:
            self.pre.append(f)
            self.loud = self.loud + 1 if loud else 0
            if self.loud >= self.open_need:
                self._open()
            return
        self._send(f)
        self.quiet = 0 if loud else self.quiet + 1
        if self.quiet >= self.hang:
            self._close("quiet")
        elif self.cfg.rx_max_s > 0 and time.monotonic() - self.started > self.cfg.rx_max_s:
            self._close(f"longer than RX_MAX_S ({self.cfg.rx_max_s:.0f} s)")

    def _open(self):
        node = self.gw.node
        if node is None or opuslib is None:
            return
        self.enc = opuslib.Encoder(RATE, 1, "voip")
        try:
            self.enc.bitrate = self.cfg.rx_bitrate
        except Exception:
            pass
        self.tx = node.start_talk(Target(talkgroup=self.gw.tg), 1, RATE, 20)
        self.active = True
        self.started = time.monotonic()
        self.quiet = 0
        self.buf = []
        log.info("radio RX -> %s (%.0f dBFS)", self.gw.tg.name, self.level)
        pre = list(self.pre)
        self.pre.clear()
        for f in pre:
            self._send(f)

    def _send(self, f: np.ndarray):
        if self.tx is None:
            return
        self.buf.append(self.enc.encode(f.tobytes(), FRAME))
        if len(self.buf) >= FRAMES_PER_PACKET:
            self.tx.send(pack(self.buf))
            self.buf = []

    def _close(self, why: str):
        if self.tx is not None:
            if self.buf:
                self.tx.send(pack(self.buf))
            self.tx.end()
            log.info("radio RX end (%s, %.1f s)", why, time.monotonic() - self.started)
        self.tx, self.buf, self.active = None, [], False
        self.loud = self.quiet = 0


class Gateway(Listener):
    def __init__(self, cfg: Config, backend: str | None = None):
        self.cfg = cfg
        self.mesh_keys = MeshKeys.from_text(cfg.mesh_key)
        self.tg = Talkgroup.from_text(cfg.talkgroup_name, cfg.talkgroup_key)
        self.player = TxPlayer(cfg)
        self.keyer = RxKeyer(self)
        self.decoders: dict = {}
        self.node: MeshNode | None = None
        self.last_rx = None      # (name, time) of the last mesh talker played on the radio
        kind = backend or cfg.audio_backend
        if kind == "test":
            self.audio = TestBackend(self.keyer.feed, self.player.pull)
        else:
            self.audio = SoundDeviceBackend(self.keyer.feed, self.player.pull, cfg.audio_device)

    # ------------------------------------------------------------------ setup
    def identity(self) -> Identity:
        path = os.path.join(self.cfg.data_dir, "identity.bin")
        try:
            with open(path, "rb") as f:
                return Identity.deserialize(f.read())
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning("identity.bin unreadable (%r): making a new identity", e)
        ident = Identity.create()
        try:
            os.makedirs(self.cfg.data_dir, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(ident.serialize())
            os.replace(tmp, path)
        except OSError as e:
            log.warning("can't save the identity in %s (%s): it changes on every restart; mount a volume "
                        "at DATA_DIR", self.cfg.data_dir, e)
        return ident

    def mesh_config(self) -> MeshConfig:
        servers = [ServerConfig(u, "", self.cfg.server_token, self.cfg.server_pin) for u in self.cfg.servers]
        return MeshConfig(mesh=self.mesh_keys, name=self.cfg.name, talkgroups=[self.tg], servers=servers,
                          static_peers=list(self.cfg.static_peers), udp_port=self.cfg.udp_port,
                          lan_discovery=self.cfg.lan_discovery, relay=self.cfg.relay)

    def start(self):
        if opuslib is None:
            raise SystemExit(f"libopus is missing: {_OPUS_ERR}")
        ident = self.identity()
        log.info("Mesh PTT radio gateway %s: %r, node %s, network %s, talkgroup %r", __version__, self.cfg.name,
                 ident.node_id[:4].hex(), self.mesh_keys.network_id.hex(), self.tg.name)
        log.info("servers: %s; LAN discovery %s; relay for local phones %s; UDP port %d",
                 ", ".join(self.cfg.servers) or "none", "on" if self.cfg.lan_discovery else "off",
                 "on" if self.cfg.relay else "off", self.cfg.udp_port)
        self.node = MeshNode(ident, self.mesh_config(), self)
        self.node.start()
        self.node.set_listening([self.tg])
        threading.Thread(target=self.keyer.run, name="radio-rx", daemon=True).start()
        self.start_audio()
        threading.Thread(target=self._audio_watchdog, name="audio-watchdog", daemon=True).start()

    def start_audio(self) -> bool:
        try:
            self.audio.start()
            self.keyer.last_frame = time.monotonic()
            self.audio_ok = True
            return True
        except SystemExit:
            raise
        except Exception as e:
            self.audio_ok = False
            log.error("sound card: %s. Is the APRS-K1 PRO plugged in, and /dev/snd passed to the container "
                      "(devices: /dev/snd, group_add: audio)? Retrying every 10 s; the mesh side keeps running.", e)
            return False

    def _audio_watchdog(self):
        """Reopens the sound card if it stops delivering audio (cable unplugged, USB reset)."""
        while True:
            time.sleep(5)
            if getattr(self, "audio_ok", False) and time.monotonic() - self.keyer.last_frame < 5:
                continue
            if getattr(self, "audio_ok", False):
                log.warning("no audio from the sound card for 5 s: reopening it")
            try:
                self.audio.stop()
            except Exception:
                pass
            if not self.start_audio():
                time.sleep(5)

    def stop(self):
        try:
            self.keyer._close("stopping")
        except Exception:
            pass
        self.audio.stop()
        if self.node:
            self.node.stop()

    # ------------------------------------------------------------------ mesh events
    def on_rx_start(self, s):
        ours = s.talkgroup is not None and s.talkgroup.tag == self.tg.tag
        if not ours and not (s.private and self.cfg.allow_private):
            return
        if self.keyer.active:
            log.info("%s talks while the radio is receiving: not keying the radio", s.sender_name)
            return
        self.decoders[s.id] = opuslib.Decoder(RATE, 1)
        self.player.add_stream(s.id, s.sender_name + (" (private)" if s.private else ""))
        self.last_rx = (s.sender_name, time.time())

    def on_rx_audio(self, s, seq, payload):
        dec = self.decoders.get(s.id)
        if dec is None:
            return
        for f in unpack(payload):
            try:
                pcm = np.frombuffer(dec.decode(f, FRAME * 3), dtype=np.int16)
            except Exception:
                continue
            for i in range(0, len(pcm), FRAME):
                chunk = pcm[i:i + FRAME]
                if len(chunk) == FRAME:
                    self.player.add(s.id, chunk)

    def on_rx_end(self, s):
        if self.decoders.pop(s.id, None) is not None:
            self.player.end_stream(s.id)

    def on_message(self, m):
        try:
            text = m.payload.decode("utf-8", "replace")
        except Exception:
            text = repr(m.payload)
        log.info("message from %s: %s", m.sender_name, text[:300])

    def on_state_changed(self):
        n = self.node
        if n is None:
            return
        st = n.server_status()
        name = n.server_name()
        msg = f"online via {name}" if n.is_connected() and name else (st or "no server configured")
        if getattr(self, "_last_state", None) != msg:
            self._last_state = msg
            log.info("server: %s", msg)

    def on_peers_changed(self):
        if not self.cfg.verbose or self.node is None:
            return
        for p in self.node.peer_list():
            log.debug("peer %s: %s", p.display_name, p.route)

    def log(self, msg: str):
        log.debug("mesh: %s", msg)

    # ------------------------------------------------------------------ status
    def status(self) -> dict:
        n = self.node
        peers = n.peer_list() if n else []
        return {
            "name": self.cfg.name,
            "version": __version__,
            "talkgroup": self.tg.name,
            "server": n.server_name() if n and n.is_connected() else None,
            "server_status": n.server_status() if n else None,
            "links": n.link_count() if n else 0,
            "radio": {
                "audio_ok": getattr(self, "audio_ok", False),
                "transmitting": self.player.active,
                "receiving": self.keyer.active,
                "level_dbfs": round(self.keyer.level, 1),
                "audio": self.audio.describe(),
            },
            "last_mesh_talker": self.last_rx[0] if self.last_rx else None,
            "peers": [{"name": p.display_name, "online": p.online, "route": p.route,
                       "in_talkgroup": p.in_talkgroup(self.tg.tag)} for p in peers],
        }


def serve_status(gw: Gateway, port: int):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/healthz"):
                body, ctype = b"ok\n", "text/plain"
            elif self.path in ("/", "/status"):
                body, ctype = json.dumps(gw.status(), indent=2).encode(), "application/json"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("0.0.0.0", port), H)
    threading.Thread(target=srv.serve_forever, name="status", daemon=True).start()
    log.info("status page on http://0.0.0.0:%d/status", port)


def show_levels(cfg: Config, seconds: float = 30):
    """Prints the radio's audio level twice a second, to choose RX_THRESHOLD_DB: note the level
    with the squelch closed and while someone talks, and pick a value in between."""
    levels = []
    be = SoundDeviceBackend(lambda f: levels.append(level_db(gain(f, cfg.rx_gain_db))), lambda: None,
                            cfg.audio_device)
    be.start()
    print(f"Radio audio level (dBFS) for {seconds:.0f} s; RX_THRESHOLD_DB is {cfg.rx_threshold_db:.0f}. "
          "Key up a radio nearby to see the level of a call.")
    end = time.time() + seconds
    while time.time() < end:
        time.sleep(0.5)
        chunk, levels[:] = list(levels), []
        if chunk:
            peak = max(chunk)
            bar = "#" * max(0, int((peak + 80) / 2))
            mark = "  <- above threshold" if peak >= cfg.rx_threshold_db else ""
            print(f"{peak:6.1f} dBFS {bar}{mark}", flush=True)
    be.stop()


def main():
    cfg = Config.from_env()
    logging.basicConfig(level=logging.DEBUG if cfg.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    if "--list-devices" in sys.argv:
        import sounddevice as sd
        print(sd.query_devices())
        return
    if "--levels" in sys.argv:
        show_levels(cfg)
        return
    problems = cfg.problems()
    if problems:
        for p in problems:
            log.error(p)
        sys.exit(2)
    gw = Gateway(cfg)
    gw.start()
    if cfg.status_port:
        serve_status(gw, cfg.status_port)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *a: stop.set())
    while not stop.wait(600):
        log.info("alive: %s", json.dumps({k: v for k, v in gw.status().items() if k != "peers"}))
    log.info("stopping")
    gw.stop()
