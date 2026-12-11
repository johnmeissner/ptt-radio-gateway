"""Radio gateway: one Mesh PTT talkgroup <-> one radio running RadioFoundry, over its USB / serial cable.

The radio's firmware does the radio side: it transmits while the gateway keys it (USRP keyup), with its own
vocoder (DMR, as a call to the channel's contact) or FM path, its TOT and its refusals (TX inhibit, busy
channel); and it tells the gateway when it receives (USRP keyup from the radio = its squelch is open or a DMR
call is playing), with the decoded audio. No VOX and no audio level guessing.

Mesh -> radio: voice in the talkgroup is decoded, mixed, converted to 8 kHz and sent to the radio with keyup,
after TX_LEAD_MS of keyed silence (call set-up) and followed by TX_TAIL_MS.
Radio -> mesh: while the radio reports a signal, its audio goes to the talkgroup. For DMR calls the talker is
named after the caller (from the radio's debug link), e.g. "Crivitz VHF: Bob (3106)".

Half duplex: while the gateway keys the radio (and TX_GUARD_MS after), the radio's audio is ignored; while the
radio receives, mesh talkers aren't put on the air over it.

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


class TxPlayer:
    """Mixes mesh voice streams into 48 kHz 20 ms frames for the radio. pull() returns a frame while the radio
    should be keyed (keyed silence during the lead-in, gaps and the tail) and None while it should be unkeyed."""

    IDLE, LEAD, VOICE, TAIL = "idle", "lead", "voice", "tail"

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.streams: dict = {}
        self.state = self.IDLE
        self.left = 0
        self.keyed_at = 0.0
        self.last_out = 0.0
        self.timed_out = False
        self.talker = ""
        self.silence = np.zeros(MESH_FRAME, dtype=np.int16)

    def add_stream(self, sid: str, name: str):
        with self.lock:
            self.streams[sid] = {"q": collections.deque(), "ended": False, "started": False, "name": name}

    def add(self, sid: str, pcm: np.ndarray):
        with self.lock:
            s = self.streams.get(sid)
            if s is not None and len(s["q"]) < 500:
                s["q"].append(pcm)

    def end_stream(self, sid: str):
        with self.lock:
            s = self.streams.get(sid)
            if s is not None:
                s["ended"] = True

    def drop_all(self):
        with self.lock:
            self.streams.clear()
            self.state = self.IDLE

    @property
    def active(self) -> bool:
        return self.state != self.IDLE

    def recently_active(self, guard_s: float) -> bool:
        return self.active or time.monotonic() - self.last_out < guard_s

    def _ready(self, s) -> bool:
        if not s["started"] and (len(s["q"]) >= 3 or (s["ended"] and s["q"])):
            s["started"] = True
        return s["started"] and bool(s["q"])

    def _mix(self, ready) -> np.ndarray:
        mix = np.zeros(MESH_FRAME, dtype=np.float32)
        for s in ready:
            mix += s["q"].popleft().astype(np.float32)
        return gain(np.clip(mix, -32768, 32767).astype(np.int16), self.cfg.tx_gain_db)

    def pull(self):
        with self.lock:
            now = time.monotonic()
            for k in [k for k, s in self.streams.items() if s["ended"] and not s["q"]]:
                del self.streams[k]
            ready = [s for s in self.streams.values() if self._ready(s)]
            if self.state == self.IDLE:
                if not ready:
                    return None
                self.state = self.LEAD
                self.left = max(0, int(self.cfg.tx_lead_ms / 20))
                self.keyed_at = now
                self.timed_out = False
                self.talker = ready[0]["name"]
                log.info("radio TX: %s", self.talker)
            if self.cfg.tx_timeout_s > 0 and now - self.keyed_at > self.cfg.tx_timeout_s and not self.timed_out:
                log.warning("radio TX time-out after %.0f s: unkeying until the talker stops", self.cfg.tx_timeout_s)
                self.timed_out = True
            if self.timed_out:
                for s in self.streams.values():
                    s["q"].clear()
                if not self.streams:
                    self.state = self.IDLE
                return None
            self.last_out = now
            if self.state == self.LEAD:
                if self.left > 0:
                    self.left -= 1
                    return self.silence
                self.state = self.VOICE
            if self.state == self.VOICE:
                if ready:
                    return self._mix(ready)
                if self.streams:
                    return self.silence      # a talker's audio is late: stay keyed
                self.state = self.TAIL
                self.left = max(0, int(self.cfg.tx_tail_ms / 20))
            if self.state == self.TAIL:
                if ready:
                    self.state = self.VOICE
                    return self._mix(ready)
                if self.left > 0:
                    self.left -= 1
                    return self.silence
                self.state = self.IDLE
                log.info("radio TX end (%.1f s)", now - self.keyed_at)
                return None
            return None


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
        if not self.gw.bridge_rx:
            if self.open:
                self.close("radio -> mesh switched off")
            return
        if not f.keyup or f.pcm is None:
            return
        now = time.monotonic()
        self.last_cos = now
        pcm = gain(f.pcm, self.cfg.rx_gain_db)
        self.level = level_db(pcm)
        if not self.open:
            self._open()
        if self.open:
            self._send(self.up(pcm))
            if self.cfg.rx_max_s > 0 and now - self.started > self.cfg.rx_max_s:
                self.close(f"longer than RX_MAX_S ({self.cfg.rx_max_s:.0f} s)")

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
                frame = self.gw.player.pull()
                if frame is not None and self.gw.rx.open:
                    # the radio is receiving: don't transmit over the call
                    self.gw.player.drop_all()
                    log.info("radio busy receiving: mesh audio not transmitted")
                elif frame is not None and self.radio is not None:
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
        self.player = TxPlayer(cfg)
        self.rx = RadioRx(self)
        self.port: RadioPort | None = None
        self.link = RadioLink(cfg)
        self.dl: debuglink.Client | None = None
        self.radio_info: dict = {}
        self.hotspot: dict = {"active": False}
        self.restart: dict = {}
        self.decoders: dict = {}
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
            self.player.drop_all()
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
        if not self.bridge_tx:
            return
        if self.rx.open:
            log.info("%s talks while the radio is receiving: not keying the radio", s.sender_name)
            return
        if self.port is None or self.port.radio is None:
            log.info("%s talks, but the radio isn't connected", s.sender_name)
            return
        if self.hotspot.get("active"):
            log.info("%s talks, but the radio is in MMDVM hotspot mode: not transmitted", s.sender_name)
            return
        self.decoders[s.id] = opuslib.Decoder(MESH_RATE, 1)
        self.player.add_stream(s.id, s.sender_name + (" (private)" if s.private else ""))
        self.last_mesh_talker = s.sender_name

    def on_rx_audio(self, s, seq, payload):
        dec = self.decoders.get(s.id)
        if dec is None:
            return
        for f in unpack(payload):
            try:
                pcm = np.frombuffer(dec.decode(f, MESH_FRAME * 3), dtype=np.int16)
            except Exception:
                continue
            for i in range(0, len(pcm), MESH_FRAME):
                chunk = pcm[i:i + MESH_FRAME]
                if len(chunk) == MESH_FRAME:
                    self.player.add(s.id, chunk)

    def on_rx_end(self, s):
        if self.decoders.pop(s.id, None) is not None:
            self.player.end_stream(s.id)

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
