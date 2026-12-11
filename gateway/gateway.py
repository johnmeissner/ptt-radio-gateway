"""Radio gateway: one Mesh PTT talkgroup <-> one radio running RadioFoundry, over its USB / serial cable.

The radio's firmware does the radio side: it transmits while the gateway keys it (USRP keyup), with its own
vocoder (DMR, as a call to the channel's contact) or FM path, its TOT and its refusals (TX inhibit, busy
channel); and it tells the gateway when it receives (USRP keyup from the radio = its squelch is open or a DMR
call is playing), with the decoded audio. No VOX and no audio level guessing.

Mesh -> radio: each transmission in the talkgroup is queued (TxQueue) and played to the radio one at a time,
converted to 8 kHz and sent with keyup, after TX_LEAD_MS of keyed silence (call set-up) and followed by
TX_TAIL_MS. While the channel is busy messages wait; the talker gets a private notice when a message has to wait,
when it went out late, and when it couldn't be transmitted.
Radio -> mesh: while the radio reports a signal, its audio goes to the talkgroup. For DMR calls the talker is
named after the caller (from the radio's debug link), e.g. "Crivitz VHF: Bob (3106)".

Half duplex: while the gateway keys the radio (and TX_GUARD_MS after), the radio's audio is ignored; while the
radio receives, mesh talkers wait in the queue.

The gateway is a full mesh node too: it relays for phones on the local network like the Android app.
"""
from __future__ import annotations

import collections
import json
import logging
import os
import signal
import socket
import struct
import sys
import threading
import time

import numpy as np

from . import __version__, debuglink, usrp
from .config import Config
from .dsp import MESH_FRAME, MESH_RATE, Down, Up, gain, level_db
from .radioctl import Rig, Tnc
from .radiolink import RadioLink

from mesh import Identity, Listener, MeshConfig, MeshKeys, MeshNode, ServerConfig, Talkgroup, Target  # noqa: E402

try:
    import opuslib
except Exception as e:  # libopus missing
    opuslib = None
    _OPUS_ERR = str(e)

log = logging.getLogger("gateway")

FRAMES_PER_PACKET = 2  # 40 ms per voice packet, as the apps send
TICK = 0.02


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


DENY_REASONS = {
    "busy": "the channel is busy", "inhibit": "TX inhibit is on", "rx_only": "the channel is receive-only",
    "band": "the frequency is outside the radio's transmit band", "timeout": "the radio's transmit time-out",
    "no_freq": "the channel has no transmit frequency", "no_id": "the radio has no DMR ID",
    "no_repeater": "no repeater answered", "rejected": "the repeater rejected the call",
    "hotspot": "the radio is in MMDVM hotspot mode", "battery": "the radio's battery is too low",
    "refused": "the radio refused", "not_keyed": "the radio didn't key up",
}


def deny_text(code: str) -> str:
    return DENY_REASONS.get(code, f"the radio refused ({code})")


class TxMessage:
    """One transmission from the mesh, kept as its Opus frames so it can wait in the queue (and be tried again)
    without holding decoded audio."""

    _n = 0

    def __init__(self, sid: str, sender: bytes, name: str):
        TxMessage._n += 1
        self.no = TxMessage._n
        self.sid = sid
        self.sender = sender
        self.name = name
        self.frames: list = []     # Opus frames, 20 ms each
        self.ended = False
        self.created = time.monotonic()
        self.ended_at = 0.0
        self.attempts = 0
        self.retry_reason = ""
        self.told_queued = False
        self.waiting_for = ""      # why it's waiting now (for the dashboard)

    @property
    def seconds(self) -> float:
        return len(self.frames) * 0.02

    def ready(self) -> bool:
        """Enough to start playing: three frames (60 ms) buffered, or the whole (short) message."""
        return len(self.frames) >= 3 or (self.ended and bool(self.frames))


class TxQueue:
    """Mesh -> radio: one message at a time, in the order they were spoken. A message that comes in while the
    radio transmits another one, or while the channel is busy (the radio receives, it refused to key up, or it
    isn't connected), waits here with its audio. pull() is called every 20 ms and returns a 48 kHz frame while
    the radio should be keyed (keyed silence during the lead-in, gaps and the tail) and None while unkeyed.

    gw supplies blocked() (why nothing may be keyed now, or None) and notify(msg, status, text)."""

    IDLE, LEAD, VOICE, TAIL = "idle", "lead", "voice", "tail"

    def __init__(self, cfg: Config, gw=None):
        self.cfg = cfg
        self.gw = gw
        self.lock = threading.Lock()
        self.queue: list = []           # waiting TxMessages, oldest first
        self.by_sid: dict = {}          # stream id -> TxMessage (waiting or on the air)
        self.cur: TxMessage | None = None
        self.dec = None
        self.pcm: collections.deque = collections.deque()
        self.pos = 0
        self.state = self.IDLE
        self.left = 0
        self.keyed_at = 0.0
        self.last_out = 0.0
        self.next_start = 0.0
        self.talker = ""
        self.attempt = 0                # counts keyings, so a late verdict can't hit a later transmission
        self.stats = {"sent": 0, "sent_late": 0, "failed": 0, "retried": 0}
        self.silence = np.zeros(MESH_FRAME, dtype=np.int16)

    # ---------------------------------------------------------------- from the mesh
    def add_stream(self, sid: str, sender: bytes, name: str) -> TxMessage | None:
        """A new transmission; None (and a notice) when the queue is full."""
        m = TxMessage(sid, sender, name)
        with self.lock:
            waiting = len(self.queue)
            if self.cfg.tx_queue_max == 0:
                busy = self.cur is not None or waiting or (self.gw is not None and self.gw.blocked())
                why = "the radio is busy and the gateway keeps no queue (TX_QUEUE_MAX=0)" if busy else None
            else:
                why = f"the queue is full ({waiting} messages waiting)" if waiting >= self.cfg.tx_queue_max else None
            if why is None:
                self.queue.append(m)
                self.by_sid[sid] = m
                return m
            self.stats["failed"] += 1
        log.warning("mesh -> radio: %s not transmitted: %s", name, why)
        self._notify(m, "failed", why)
        return None

    def add(self, sid: str, frame: bytes):
        with self.lock:
            m = self.by_sid.get(sid)
            if m is not None and len(m.frames) < int(self.cfg.tx_timeout_s * 50) + 50:
                m.frames.append(frame)

    def end_stream(self, sid: str):
        tell = None
        with self.lock:
            m = self.by_sid.get(sid)
            if m is None:
                return
            m.ended, m.ended_at = True, time.monotonic()
            if not m.frames:
                self._forget(m)
                return
            if m is not self.cur and m in self.queue:
                pos = self.queue.index(m) + 1
                why = self._wait_reason(m)
                if why and not m.told_queued:
                    m.told_queued = True
                    tell = (m, pos, why)
        if tell:
            m, pos, why = tell
            log.info("mesh -> radio: %s (%.1f s) queued, #%d: %s", m.name, m.seconds, pos, why)
            self._notify(m, "queued", f"{why}: your message ({m.seconds:.0f} s) is queued (#{pos}) and goes "
                                      f"out on the radio when it can")

    def _wait_reason(self, m: TxMessage) -> str:
        blocked = self.gw.blocked() if self.gw else None
        if blocked:
            return blocked
        if m.retry_reason:
            return m.retry_reason
        ahead = ([self.cur] if self.cur else []) + self.queue[:self.queue.index(m)]
        names = ", ".join(dict.fromkeys(x.name for x in ahead))
        return f"the radio is busy with {names}" if names else None

    def _forget(self, m: TxMessage):
        if m in self.queue:
            self.queue.remove(m)
        if self.by_sid.get(m.sid) is m:
            del self.by_sid[m.sid]

    # ---------------------------------------------------------------- control
    def clear(self, why: str) -> int:
        """Drops every waiting message (each sender is told) and stops the one on the air."""
        with self.lock:
            gone = list(self.queue) + ([self.cur] if self.cur else [])
            self.queue.clear()
            self.by_sid.clear()
            self._stop()
            self.stats["failed"] += len(gone)
        for m in gone:
            self._notify(m, "failed", why)
        if gone:
            log.info("mesh -> radio: %d message(s) dropped: %s", len(gone), why)
        return len(gone)

    def drop_all(self):
        """Stopping: nothing more goes out, nobody is told."""
        with self.lock:
            self.queue.clear()
            self.by_sid.clear()
            self._stop()

    def interrupted(self, why: str):
        """The radio link went down: the message on the air goes back to the head of the queue."""
        with self.lock:
            if self.cur is not None:
                self._requeue(self.cur, why)
            self._stop()

    def denied(self, attempt: int, code: str):
        """The radio said it didn't transmit the current message (TX denied)."""
        why = deny_text(code)
        fail = None
        with self.lock:
            if attempt != self.attempt or self.cur is None:
                return
            m = self.cur
            self._stop()
            self.stats["retried"] += 1
            if m.attempts > self.cfg.tx_retries or time.monotonic() - m.created > self.cfg.tx_queue_wait_s:
                self._forget(m)
                self.stats["failed"] += 1
                fail = m
            else:
                self._requeue(m, why)
                self.next_start = time.monotonic() + self.cfg.tx_retry_s
        if fail:
            log.warning("mesh -> radio: %s not transmitted: %s (tried %d times)", fail.name, why, fail.attempts)
            self._notify(fail, "failed", f"{why} (tried {fail.attempts} times)")
        else:
            log.info("mesh -> radio: the radio didn't transmit %s (%s): trying again in %.0f s", m.name, why,
                     self.cfg.tx_retry_s)
            if m.ended and not m.told_queued:
                m.told_queued = True
                self._notify(m, "queued", f"{why}: your message ({m.seconds:.0f} s) is queued and will be "
                                          f"tried again")

    def _requeue(self, m: TxMessage, why: str):
        m.retry_reason = why
        if m not in self.queue:
            self.queue.insert(0, m)

    def _stop(self):
        self.cur = None
        self.dec = None
        self.pcm.clear()
        if self.state != self.IDLE:
            self.state = self.IDLE
            self.last_out = time.monotonic()

    # ---------------------------------------------------------------- state
    @property
    def active(self) -> bool:
        return self.state != self.IDLE

    def recently_active(self, guard_s: float) -> bool:
        return self.active or time.monotonic() - self.last_out < guard_s

    def waiting(self) -> list:
        now = time.monotonic()
        with self.lock:
            out = []
            if self.cur is not None:
                out.append({"no": self.cur.no, "name": self.cur.name, "seconds": round(self.cur.seconds, 1),
                            "state": "on air", "waiting_s": 0, "talking": not self.cur.ended})
            for m in self.queue:
                out.append({"no": m.no, "name": m.name, "seconds": round(m.seconds, 1), "state": "waiting",
                            "waiting_s": round(now - (m.ended_at or m.created)), "talking": not m.ended,
                            "reason": m.waiting_for or m.retry_reason})
            return out

    def _notify(self, m: TxMessage, status: str, text: str):
        if self.gw is not None:
            try:
                self.gw.notify(m, status, text)
            except Exception as e:
                log.debug("notify: %r", e)

    # ---------------------------------------------------------------- every 20 ms
    def _expire(self, now: float) -> list:
        gone = [m for m in self.queue if now - m.created > self.cfg.tx_queue_wait_s and m.ended]
        for m in gone:
            self._forget(m)
            self.stats["failed"] += 1
        return gone

    def _decode_next(self) -> np.ndarray | None:
        while not self.pcm:
            if self.pos >= len(self.cur.frames):
                return None
            f = self.cur.frames[self.pos]
            self.pos += 1
            try:
                pcm = np.frombuffer(self.dec.decode(f, MESH_FRAME * 3), dtype=np.int16)
            except Exception:
                continue
            for i in range(0, len(pcm) - MESH_FRAME + 1, MESH_FRAME):
                self.pcm.append(pcm[i:i + MESH_FRAME])
        return gain(self.pcm.popleft(), self.cfg.tx_gain_db)

    def pull(self):
        expired, done, cut, started = [], None, None, None
        frame = None
        with self.lock:
            now = time.monotonic()
            expired = self._expire(now)
            if self.state == self.IDLE:
                frame = None
                while self.queue and self.queue[0].ended and not self.queue[0].frames:
                    self._forget(self.queue[0])
                if self.queue and self.queue[0].ready():
                    blocked = self.gw.blocked() if self.gw else None
                    for m in self.queue:
                        m.waiting_for = blocked or ""
                    if blocked is None and now >= self.next_start:
                        m = self.queue.pop(0)
                        m.attempts += 1
                        self.cur = m
                        self.dec = opuslib.Decoder(MESH_RATE, 1)
                        self.pcm.clear()
                        self.pos = 0
                        self.state = self.LEAD
                        self.left = max(0, int(self.cfg.tx_lead_ms / 20))
                        self.keyed_at = now
                        self.talker = m.name
                        self.attempt += 1
                        started = (m, self.attempt)
            if self.cur is not None and self.state != self.IDLE:
                m = self.cur
                if self.cfg.tx_timeout_s > 0 and now - self.keyed_at > self.cfg.tx_timeout_s:
                    cut = (m, now - self.keyed_at)
                    self._forget(m)
                    self._stop()
                    self.stats["failed"] += 1
                    self.next_start = now + self.cfg.tx_queue_gap_ms / 1000
                else:
                    self.last_out = now
                    if self.state == self.LEAD:
                        if self.left > 0:
                            self.left -= 1
                            frame = self.silence
                        else:
                            self.state = self.VOICE
                    if self.state == self.VOICE:
                        frame = self._decode_next()
                        if frame is None:
                            if not m.ended:
                                frame = self.silence      # the talker's audio is late: stay keyed
                            else:
                                self.state = self.TAIL
                                self.left = max(0, int(self.cfg.tx_tail_ms / 20))
                    if self.state == self.TAIL:
                        if self.left > 0:
                            self.left -= 1
                            frame = self.silence
                        else:
                            done = (m, now - self.keyed_at)
                            self._forget(m)
                            self._stop()
                            self.stats["sent"] += 1
                            if m.told_queued:
                                self.stats["sent_late"] += 1
                            self.next_start = now + self.cfg.tx_queue_gap_ms / 1000
                            frame = None
        for m in expired:
            log.warning("mesh -> radio: %s not transmitted: waited %.0f s (TX_QUEUE_WAIT_S)", m.name,
                        self.cfg.tx_queue_wait_s)
            why = m.waiting_for or m.retry_reason or "the radio stayed busy"
            self._notify(m, "failed", f"{why} for over {self.cfg.tx_queue_wait_s:.0f} s")
        if started:
            m, attempt = started
            log.info("radio TX: %s (%.1f s%s)", m.name, m.seconds,
                     "" if not m.ended else f", waited {time.monotonic() - m.ended_at:.0f} s")
            if self.gw is not None:
                self.gw.tx_started(m, attempt)
        if cut:
            m, secs = cut
            log.warning("radio TX time-out after %.0f s: %s cut off", secs, m.name)
            self._notify(m, "failed", f"Cut off on the radio after {secs:.0f} s (the gateway's transmit "
                                      f"time-out, TX_TIMEOUT_S)")
        if done:
            m, secs = done
            log.info("radio TX end (%.1f s)", secs)
            if m.told_queued:
                self._notify(m, "sent", f"your queued message went out on the radio "
                                        f"({time.monotonic() - m.ended_at:.0f} s after you spoke)")
        return frame


class RadioRx:
    """Radio -> mesh: follows the radio's receive state (USRP keyup from the radio)."""

    def __init__(self, gw: "Gateway"):
        self.gw = gw
        self.cfg = gw.cfg
        self.up = Up()
        self.open = False
        self.tx = None
        self.enc = None
        self.buf = []
        self.started = 0.0
        self.last_cos = 0.0
        self.level = -120.0
        self.talker = ""
        self.calls = 0

    def frame(self, f: usrp.Frame):
        """A voice frame from the radio (receiver thread)."""
        if self.gw.player.recently_active(self.cfg.tx_guard_ms / 1000):
            if self.open:
                self.close("radio keyed by the mesh")
            return
        if f.keyup:
            self.last_cos = time.monotonic()      # the channel is busy, bridged or not
        if not self.gw.bridge_rx:
            if self.open:
                self.close("radio -> mesh switched off")
            return
        if not f.keyup or f.pcm is None:
            return
        now = self.last_cos
        pcm = gain(f.pcm, self.cfg.rx_gain_db)
        self.level = level_db(pcm)
        if not self.open:
            self._open()
        if self.open:
            self._send(self.up(pcm))
            if self.cfg.rx_max_s > 0 and now - self.started > self.cfg.rx_max_s:
                self.close(f"longer than RX_MAX_S ({self.cfg.rx_max_s:.0f} s)")

    def busy(self, now: float) -> bool:
        """The radio receives, or did within TX_CLEAR_MS (plus the hang time)."""
        return self.open or now - self.last_cos < (self.cfg.rx_hang_ms + self.cfg.tx_clear_ms) / 1000

    def tick(self, now: float):
        if self.open and now - self.last_cos > self.cfg.rx_hang_ms / 1000:
            self.close("radio receive ended")

    def _open(self):
        node = self.gw.node
        if node is None or opuslib is None:
            return
        caller = self.gw.caller() if self.cfg.caller_names else None
        name = self.cfg.caller_name_format.format(gateway=self.cfg.name, caller=caller) if caller else None
        self.talker = name or self.cfg.name
        self.enc = opuslib.Encoder(MESH_RATE, 1, "voip")
        try:
            self.enc.bitrate = self.cfg.rx_bitrate
        except Exception:
            pass
        self.up.reset()
        self.tx = node.start_talk(Target(talkgroup=self.gw.tg), 1, MESH_RATE, 20, name=name)
        self.open = True
        self.started = time.monotonic()
        self.buf = []
        self.calls += 1
        log.info("radio RX -> %s: %s", self.gw.tg.name, self.talker)

    def _send(self, pcm48: np.ndarray):
        if self.tx is None:
            return
        self.buf.append(self.enc.encode(pcm48.tobytes(), MESH_FRAME))
        if len(self.buf) >= FRAMES_PER_PACKET:
            self.tx.send(pack(self.buf))
            self.buf = []

    def close(self, why: str):
        if self.tx is not None:
            if self.buf:
                self.tx.send(pack(self.buf))
            self.tx.end()
            log.info("radio RX end (%s, %.1f s)", why, time.monotonic() - self.started)
        self.tx, self.buf, self.open = None, [], False


class RadioPort:
    """The USRP endpoint towards the radio."""

    def __init__(self, gw: "Gateway"):
        self.gw = gw
        self.cfg = gw.cfg
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("0.0.0.0", self.cfg.usrp_local_port))
        self.radio: tuple | None = None
        self.seq = 0
        self.down = Down()
        self.keyed = False
        self.unkey_frames = 0
        self.rx_frames = self.tx_frames = 0
        self.last_rx = 0.0

    def set_radio(self, ip: str | None):
        self.radio = (ip, self.cfg.usrp_radio_port) if ip else None
        if self.radio:
            self._send(usrp.pack(self._seq(), False, usrp.TYPE_PING))

    def _seq(self) -> int:
        self.seq = (self.seq + 1) & 0xFFFFFFFF
        return self.seq

    def _send(self, b: bytes):
        r = self.radio
        if r is None:
            return
        try:
            self.sock.sendto(b, r)
        except OSError as e:
            log.debug("usrp send: %s", e)

    def receive_loop(self):
        while True:
            try:
                b, src = self.sock.recvfrom(2048)
            except OSError:
                time.sleep(0.1)
                continue
            r = self.radio
            if r is None or src[0] != r[0]:
                continue
            f = usrp.parse(b)
            if f is None or f.type not in (usrp.TYPE_VOICE, usrp.TYPE_ULAW):
                continue
            self.rx_frames += 1
            self.last_rx = time.monotonic()
            try:
                self.gw.rx.frame(f)
            except Exception as e:
                log.error("radio RX: %r", e)

    def tx_loop(self):
        """Every 20 ms: the next frame to the radio while keyed; a few keyup-0 frames to unkey; pings when idle."""
        nxt = time.monotonic()
        last_ping = 0.0
        while True:
            now = time.monotonic()
            try:
                frame = self.gw.player.pull()      # waits by itself while the channel is busy
                if frame is not None and self.radio is not None:
                    self._send(usrp.pack(self._seq(), True, usrp.TYPE_VOICE, self.down(frame)))
                    self.tx_frames += 1
                    self.keyed = True
                    self.unkey_frames = 3
                elif self.unkey_frames > 0:
                    self._send(usrp.pack(self._seq(), False, usrp.TYPE_VOICE))
                    self.unkey_frames -= 1
                    if self.unkey_frames == 0:
                        self.keyed = False
                        self.down.reset()
                elif now - last_ping > 5:
                    self._send(usrp.pack(self._seq(), False, usrp.TYPE_PING))   # keeps us the radio's peer
                    last_ping = now
                self.gw.rx.tick(now)
            except Exception as e:
                log.error("radio TX: %r", e)
            nxt += TICK
            delay = nxt - time.monotonic()
            if delay < -0.2:
                nxt = time.monotonic()
            else:
                time.sleep(max(0.0, delay))


class Gateway(Listener):
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.mesh_keys = MeshKeys.from_text(cfg.mesh_key)
        self.tg = Talkgroup.from_text(cfg.talkgroup_name, cfg.talkgroup_key)
        self.player = TxQueue(cfg, self)
        self._notified: dict = {}
        self.rx = RadioRx(self)
        self.port: RadioPort | None = None
        self.link = RadioLink(cfg)
        self.dl: debuglink.Client | None = None
        self.radio_info: dict = {}
        self.hotspot: dict = {"active": False}
        self.restart: dict = {}
        self.node: MeshNode | None = None
        self.last_mesh_talker = None
        self.stop_ev = threading.Event()
        # bridging, switchable from the web controller
        self.bridge_tx = True    # mesh -> radio
        self.bridge_rx = True    # radio -> mesh
        self.rig = Rig(cfg.radio_rigctl_port)
        self.tnc = Tnc(cfg.radio_kiss_port, cfg.tnc)
        self.web = None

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
            log.warning("can't save the identity in %s (%s): it changes on every restart; mount a volume at "
                        "DATA_DIR", self.cfg.data_dir, e)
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
        log.info("servers: %s; LAN discovery %s; relay for local phones %s; UDP port %d; radio link %s",
                 ", ".join(self.cfg.servers) or "none", "on" if self.cfg.lan_discovery else "off",
                 "on" if self.cfg.relay else "off", self.cfg.udp_port, self.cfg.radio_link)
        self.port = RadioPort(self)
        self.node = MeshNode(ident, self.mesh_config(), self)
        self.node.start()
        self.node.set_listening([self.tg])
        threading.Thread(target=self.port.receive_loop, name="usrp-rx", daemon=True).start()
        threading.Thread(target=self.port.tx_loop, name="usrp-tx", daemon=True).start()
        threading.Thread(target=self._supervise, name="radio-link", daemon=True).start()
        if self.cfg.web_listen.lower() not in ("off", "", "false", "0"):
            from .web import WebServer, parse_nets
            self.web = WebServer(self, self.cfg)
            self.web.start()
            if self.cfg.kiss_listen.lower() not in ("off", "", "false", "0"):
                try:
                    self.tnc.serve_lan(self.cfg.kiss_listen, parse_nets(self.cfg.web_allow_nets))
                except OSError as e:
                    log.warning("KISS TNC for APRS programs on %s: %s", self.cfg.kiss_listen, e)

    def stop(self):
        self.stop_ev.set()
        try:
            self.rx.close("stopping")
        except Exception:
            pass
        self.player.drop_all()
        time.sleep(0.1)
        self.link.close()
        if self.node:
            self.node.stop()

    # ------------------------------------------------------------------ the radio link
    def _supervise(self):
        while not self.stop_ev.is_set():
            ip = self.link.connect(self.stop_ev)
            if not ip:
                return
            self.dl = debuglink.udp_client(ip, self.cfg.debuglink_port, timeout=0.5)
            self.port.set_radio(ip)
            self.rig.set_radio(ip)
            self.tnc.set_radio(ip)
            self._check_radio(first=True)
            self._report_restart()
            fails = 0
            last_check = time.monotonic()
            while not self.stop_ev.wait(2):
                if not self.link.alive():
                    busy = " while transmitting" if self.player.active else " while receiving" if self.rx.open else ""
                    log.warning("radio link lost%s (the radio left USB: unplugged, restarted or frozen): reconnecting",
                                busy)
                    self.link.lost_at = time.time()
                    break
                if self.player.active or self.rx.open:
                    continue          # no extra requests to a busy radio
                if time.monotonic() - last_check > 10:
                    last_check = time.monotonic()
                    fails = 0 if self._check_radio() else fails + 1
                    if fails == 3:
                        log.warning("the radio doesn't answer on its debug link at %s", ip)
            self.port.set_radio(None)
            self.rig.set_radio(None)
            self.tnc.set_radio(None)
            if self.web:
                self.web.hub.drop()
            self.rx.close("radio link lost")
            self.player.interrupted("the radio's link dropped")
            self.link.close()
            self.link.state = "reconnecting"

    def _check_radio(self, first: bool = False) -> bool:
        try:
            kv = self.dl.view(debuglink.VIEW_USRP)
        except Exception as e:
            if first:
                log.warning("radio debug link at %s: %s (USRP audio may still work)", self.link.radio_ip, e)
            return False
        self.radio_info = kv
        self.check_hotspot()
        if first:
            if kv.get("usrp.built") == "0":
                log.error("this radio's firmware has no USRP audio (CONFIG_NET_USRP): the gateway can't carry "
                          "voice through it")
            else:
                log.info("radio audio link ready (USRP): radio's peer %s, receive audio %s", kv.get("usrp.peer"),
                         "on" if kv.get("usrp.rx_on") == "1" else "off")
        return True

    def _report_restart(self):
        """Logs why the radio last started when it wasn't a plain power-on, with its crash record."""
        try:
            rep = debuglink.restart_report(self.dl)
        except Exception:
            return
        self.restart = rep
        cause, crash = rep.get("cause", ""), rep.get("crash")
        if crash:
            log.warning("the radio restarted after a crash: %s in task %r (pc %s, cause %s, build %s); last run lasted "
                        "%s s. Worth reporting to RadioFoundry with this line", crash["kind"], crash["task"],
                        crash["pc"], crash["cause"], crash["build"], rep.get("last_uptime_s"))
        elif cause in ("brownout",):
            log.warning("the radio restarted from a brownout (its supply voltage dropped, typically while "
                        "transmitting): check its battery / power supply and cable")
        elif cause in ("watchdog",):
            log.warning("the radio was restarted by its watchdog (it stopped running) after %s s", rep.get("last_uptime_s"))
        elif cause:
            log.info("radio start: %s", cause)

    def check_hotspot(self):
        """MMDVM hotspot mode takes the radio's modem: no gateway audio, no channel changes."""
        try:
            hs = debuglink.hotspot_state(self.dl)
        except Exception:
            return
        was = self.hotspot.get("active")
        self.hotspot = hs
        if hs["active"] and not was:
            log.warning("the radio is in MMDVM hotspot mode (a hotspot program drives it): it can't carry gateway "
                        "audio or take channel / zone / frequency changes until hotspot mode ends%s",
                        "" if self.cfg.hotspot_auto_exit else
                        " (leave it from the dashboard, or set HOTSPOT_AUTO_EXIT=true)")
            if self.cfg.hotspot_auto_exit:
                self.leave_hotspot()
        elif was and not hs["active"]:
            log.info("the radio left MMDVM hotspot mode: gateway audio works again")

    def leave_hotspot(self):
        self.dl.radio_raw(debuglink.RADIO_OP_HOTSPOT_EXIT)
        log.info("asked the radio to leave MMDVM hotspot mode")
        time.sleep(0.3)
        self.check_hotspot()

    def caller(self) -> str | None:
        """Who the radio is receiving (DMR caller), or None (FM, or not known)."""
        dl = self.dl
        if dl is None:
            return None
        try:
            return debuglink.caller_from_view(dl.view(debuglink.VIEW_DMR_CALL, timeout=0.3))
        except Exception:
            return None

    # ------------------------------------------------------------------ mesh events
    def on_rx_start(self, s):
        ours = s.talkgroup is not None and s.talkgroup.tag == self.tg.tag
        if not ours and not (s.private and self.cfg.allow_private):
            return
        name = s.sender_name + (" (private)" if s.private else "")
        if not self.bridge_tx:
            log.info("%s talks, but mesh -> radio is switched off", s.sender_name)
            self.notify_sender(s.sender, "failed", "mesh -> radio is switched off on the gateway", dedupe=True)
            return
        if self.hotspot.get("active"):
            log.info("%s talks, but the radio is in MMDVM hotspot mode: not transmitted", s.sender_name)
            self.notify_sender(s.sender, "failed", "the radio is in MMDVM hotspot mode", dedupe=True)
            return
        if self.player.add_stream(s.id, s.sender, name) is not None:
            self.last_mesh_talker = s.sender_name

    def on_rx_audio(self, s, seq, payload):
        for f in unpack(payload):
            self.player.add(s.id, f)

    def on_rx_end(self, s):
        self.player.end_stream(s.id)

    # ------------------------------------------------------------------ the transmit queue
    def blocked(self) -> str | None:
        """Why nothing may be put on the air now (None: the channel is free)."""
        if not self.bridge_tx:
            return "mesh -> radio is switched off on the gateway"
        if self.port is None or self.port.radio is None:
            return "the radio isn't connected to the gateway"
        if self.hotspot.get("active"):
            return "the radio is in MMDVM hotspot mode"
        if self.rx.busy(time.monotonic()):
            return "the channel is busy"
        return None

    def notify(self, m, status: str, text: str):
        self.notify_sender(m.sender, status, text)

    def notify_sender(self, sender: bytes, status: str, text: str, dedupe: bool = False):
        """A private message to the app that spoke: queued / sent (late) / failed. The apps show it as a
        notice (failed) or a quiet status line; older apps as a private message from the gateway."""
        mode = self.cfg.tx_notify
        if mode == "off" or (mode == "failed" and status != "failed") or self.node is None or not sender:
            return
        text = text.strip()
        if status == "failed" and not text.startswith("Cut off"):
            text = f"Not transmitted on the radio: {text}"
        text = text[:1].upper() + text[1:]
        if not text.endswith("."):
            text += "."
        if dedupe:
            now = time.monotonic()
            key = (sender, status, text)
            if now - self._notified.get(key, -1e9) < 30:
                return        # the same notice again (everyone talking while the bridge is off)
            self._notified = {k: t for k, t in self._notified.items() if now - t < 30}
            self._notified[key] = now
        payload = json.dumps({"v": 1, "level": "notice" if status == "failed" else "text", "text": text,
                              "id": os.urandom(4).hex(), "kind": "radio_tx", "status": status,
                              "gateway": self.cfg.name, "talkgroup": self.tg.name},
                             separators=(",", ":")).encode()
        n = self.node.send_message(Target(node=sender), payload)
        log.debug("notice to %s (%s): %s%s", sender[:4].hex(), status, text, "" if n else " (not reachable)")

    def tx_started(self, m, attempt: int):
        if self.cfg.tx_verify and self.dl is not None:
            t = threading.Timer(0.6, self._verify_tx, (attempt,))
            t.daemon = True
            t.start()

    def _verify_tx(self, attempt: int):
        """One look at the radio's state after keying: did it go on the air, or refuse (busy channel lock-out,
        TX inhibit, a DMR channel it can't transmit on...)? A refused message is tried again later."""
        dl = self.dl
        for i in range(2):
            if self.player.attempt != attempt or not self.player.active or dl is None:
                return
            try:
                kv = dl.view(debuglink.VIEW_CORE, timeout=0.5)
            except Exception:
                return            # no answer: assume it went out
            state = kv.get("state")
            if state is None or state == "tx":
                return
            if state == "tx_denied":
                self.player.denied(attempt, kv.get("tx_deny") or "refused")
                return
            time.sleep(0.4)
        self.player.denied(attempt, "not_keyed")

    def on_message(self, m):
        log.info("message from %s: %s", m.sender_name, m.payload.decode("utf-8", "replace")[:300])

    def on_state_changed(self):
        n = self.node
        if n is None:
            return
        name = n.server_name()
        msg = f"online via {name}" if n.is_connected() and name else (n.server_status() or "no server configured")
        if getattr(self, "_last_state", None) != msg:
            self._last_state = msg
            log.info("server: %s", msg)

    def on_peers_changed(self):
        if self.cfg.verbose and self.node is not None:
            for p in self.node.peer_list():
                log.debug("peer %s: %s", p.display_name, p.route)

    def log(self, msg: str):
        log.debug("mesh: %s", msg)

    # ------------------------------------------------------------------ status
    def status(self) -> dict:
        n = self.node
        peers = n.peer_list() if n else []
        p = self.port
        return {
            "name": self.cfg.name,
            "version": __version__,
            "talkgroup": self.tg.name,
            "server": n.server_name() if n and n.is_connected() else None,
            "server_status": n.server_status() if n else None,
            "links": n.link_count() if n else 0,
            "radio": {
                "link": self.cfg.radio_link,
                "state": self.link.state,
                "detail": self.link.detail,
                "address": self.link.radio_ip,
                "interface": self.link.iface,
                "transmitting": self.player.active,
                "receiving": self.rx.open,
                "talker": self.rx.talker if self.rx.open else (self.player.talker if self.player.active else None),
                "rx_level_dbfs": round(self.rx.level, 1),
                "frames_from_radio": p.rx_frames if p else 0,
                "frames_to_radio": p.tx_frames if p else 0,
                "tx_queue": self.player.waiting(),
                "tx_blocked": self.blocked(),
                "tx_stats": dict(self.player.stats),
                "usrp": {k: v for k, v in self.radio_info.items() if k.startswith("usrp.")},
                "hotspot": self.hotspot,
                "last_restart": self.restart,
            },
            "last_mesh_talker": self.last_mesh_talker,
            "peers": [{"name": q.display_name, "online": q.online, "route": q.route,
                       "in_talkgroup": q.in_talkgroup(self.tg.tag)} for q in peers],
        }


def find_radio(cfg: Config):
    """--find-radio: what the gateway sees of the radio, without starting the mesh."""
    from . import radiolink
    print("Serial ports that look like a RadioFoundry radio:", radiolink.radio_serial_ports() or "none")
    print("USB network adapters (cdc_ncm):", radiolink.radio_adapters() or "none")
    for ifc, ip in radiolink.interfaces_v4():
        r = radiolink.radio_ip_from_host(ip)
        if r:
            print(f"Radio link on {ifc}: us {ip}, radio {r}")
            try:
                c = debuglink.udp_client(r, cfg.debuglink_port)
                v = c.request(debuglink.CMD_VERSION).decode("utf-8", "replace")
                print("Radio firmware:", " ".join(v.split()))
                kv = c.view(debuglink.VIEW_USRP)
                print("USRP:", "built" if kv.get("usrp.built") != "0" else "NOT in this firmware", kv)
            except Exception as e:
                print("Debug link:", e)


def main():
    cfg = Config.from_env()
    logging.basicConfig(level=logging.DEBUG if cfg.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    if "--find-radio" in sys.argv:
        find_radio(cfg)
        return
    problems = cfg.problems()
    if problems:
        for p in problems:
            log.error(p)
        sys.exit(2)
    gw = Gateway(cfg)
    gw.start()
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *a: stop.set())
    while not stop.wait(600):
        st = gw.status()
        log.info("alive: server %s, radio %s (%s), %d peers", st["server"] or st["server_status"],
                 st["radio"]["state"], st["radio"]["address"], len(st["peers"]))
    log.info("stopping")
    gw.stop()
