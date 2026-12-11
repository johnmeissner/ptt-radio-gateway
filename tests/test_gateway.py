"""End-to-end tests of the gateway without a radio.

A simulated RadioFoundry radio (USRP voice on UDP with the firmware's keyup rules, and its debug link with
the dmr_call and usrp views), a real coordination server (PTT_COORD_SERVER = path to the binary), the
gateway, a phone on the server and a "local" phone that reaches only the gateway (a direct UDP link, as a
phone on the same Wi-Fi would).

    scripts/fetch-mesh-core.sh && PTT_COORD_SERVER=/path/to/ptt-coord-server python3 tests/test_gateway.py
"""
from __future__ import annotations

import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import opuslib  # noqa: E402

import gzip  # noqa: E402
import http.client  # noqa: E402
import json  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402

from gateway import ax25, codeplug, debuglink, usrp, ws  # noqa: E402
from gateway.config import Config  # noqa: E402
from gateway.dsp import MESH_FRAME, MESH_RATE, Down, Up, frames_of, level_db, tone  # noqa: E402
from gateway.gateway import Gateway, pack, unpack  # noqa: E402
from mesh import Identity, Listener, MeshConfig, MeshKeys, MeshNode, ServerConfig, Talkgroup, Target  # noqa: E402
from mesh.transport import ping  # noqa: E402

MESH = "gateway test mesh"
TG_NAME, TG_KEY = "Radio", "gateway test talkgroup"
PROCS = []


class Skip(Exception):
    pass


def free_port(kind=socket.SOCK_STREAM) -> int:
    s = socket.socket(socket.AF_INET, kind)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def start_server() -> str:
    binp = os.environ.get("PTT_COORD_SERVER")
    if not binp or not os.access(binp, os.X_OK):
        raise Skip("PTT_COORD_SERVER not set")
    port, udp = free_port(), free_port(socket.SOCK_DGRAM)
    env = dict(os.environ, LISTEN=f"127.0.0.1:{port}", UDP_LISTEN=f"127.0.0.1:{udp}", SERVER_ID="gwtest",
               PUBLIC_URL=f"http://127.0.0.1:{port}", PING_INTERVAL="10")
    PROCS.append(subprocess.Popen([binp], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    url = f"http://127.0.0.1:{port}"
    for _ in range(50):
        if ping(ServerConfig(url)) != float("inf"):
            return url
        time.sleep(0.1)
    raise AssertionError("server didn't start")


def ulaw_encode(pcm: np.ndarray) -> np.ndarray:
    """G.711 mu-law (for the simulator)."""
    x = np.clip(pcm.astype(np.int32), -32635, 32635)
    sign = np.where(x < 0, 0x80, 0)
    x = np.abs(x) + 132
    seg = np.clip(np.floor(np.log2(x)).astype(np.int32) - 7, 0, 7)
    mant = (x >> (seg + 3)) & 0x0F
    return (~(sign | (seg << 4) | mant) & 0xFF).astype(np.uint8)


class SimRadio:
    """A RadioFoundry radio as the gateway sees it: USRP on UDP (keyup from the host keys the transmitter;
    300 ms without a keyup frame unkeys) and the debug link on UDP."""

    def __init__(self):
        self.usrp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.usrp.bind(("127.0.0.1", 0))
        self.dl = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.dl.bind(("127.0.0.1", 0))
        self.peer = None
        self.tx_frames = []              # (time, pcm) while keyed
        self.last_keyup = 0.0
        self.keyups = 0
        self.unkeys = 0
        self.call = {"call.src": "0"}
        self.receiving = False
        self.radio_ops = []              # (op, payload) RADIO requests
        self.views = 0                   # GET_VIEW requests
        self.restart = {"reset.cause": "power"}
        self.crash = {"crash.built": "1", "crash.valid": "0"}
        self.dmr = {"mode": "fm", "cc": 1, "ts": 1, "target": 9, "private": 0, "vfo": 0, "power": "High",
                    "refuse": False}
        self.hotspot = False
        self.deny = None                 # e.g. "busy": the radio refuses to key up (state tx_denied)
        self.denied_at = 0.0
        self.lock = threading.Lock()
        threading.Thread(target=self._usrp_loop, daemon=True).start()
        threading.Thread(target=self._dl_loop, daemon=True).start()

    @property
    def usrp_port(self):
        return self.usrp.getsockname()[1]

    @property
    def dl_port(self):
        return self.dl.getsockname()[1]

    @property
    def transmitting(self) -> bool:
        return time.monotonic() - self.last_keyup < 0.3

    def _usrp_loop(self):
        while True:
            b, src = self.usrp.recvfrom(2048)
            f = usrp.parse(b)
            if f is None:
                continue
            self.peer = src
            if f.type == usrp.TYPE_VOICE and f.keyup and self.deny:
                self.denied_at = time.monotonic()
            elif f.type == usrp.TYPE_VOICE and f.keyup and not self.receiving:
                with self.lock:
                    if not self.transmitting:
                        self.keyups += 1
                    self.last_keyup = time.monotonic()
                    self.tx_frames.append((time.monotonic(), f.pcm))
            elif f.type == usrp.TYPE_VOICE and not f.keyup:
                self.unkeys += 1

    def _dl_loop(self):
        while True:
            b, src = self.dl.recvfrom(2048)
            for cmd, seq, payload in debuglink.decode(bytearray(b)):
                if cmd == debuglink.CMD_GET_VIEW:
                    self.views += 1
                if cmd == debuglink.CMD_GET_VIEW and payload[:1] == bytes([debuglink.VIEW_RESET]):
                    kv = self.restart
                elif cmd == debuglink.CMD_GET_VIEW and payload[:1] == bytes([debuglink.VIEW_CRASH]):
                    kv = self.crash
                elif cmd == debuglink.CMD_GET_VIEW and payload[:1] == bytes([debuglink.VIEW_DMR_CALL]):
                    kv = self.call
                elif cmd == debuglink.CMD_GET_VIEW and payload[:1] == bytes([debuglink.VIEW_USRP]):
                    kv = {"usrp.built": "1", "usrp.peer": "127.0.0.1", "usrp.rx_on": "1"}
                elif cmd == debuglink.CMD_GET_VIEW and payload[:1] == bytes([debuglink.VIEW_CORE]):
                    d = self.dmr
                    now = time.monotonic()
                    state = "tx_denied" if now - self.denied_at < 0.3 else "tx" if self.transmitting else \
                        "rx" if self.receiving else "idle"
                    kv = {"state": state, "tx_deny": self.deny if state == "tx_denied" else "none",
                          "mode": d["mode"], "vfo": str(d["vfo"]), "zone_name": "Home", "channel_name": "Simplex",
                          "channel_number": "3", "rx_hz": "146520000", "tx_hz": "146520000",
                          "power_name": d["power"], "temporary": "1" if self.radio_ops else "0", "squelch": "3"}
                elif cmd == debuglink.CMD_GET_VIEW and payload[:1] == bytes([debuglink.VIEW_DMR]):
                    d = self.dmr
                    kv = {"dmr.built": "1", "dmr.own_id": "3106001", "dmr.cc": str(d["cc"]), "dmr.ts": str(d["ts"]),
                          "dmr.target_id": str(d["target"]), "dmr.target_private": str(d["private"]),
                          "dmr.target_name": "Local" if d["target"] == 9 else "", "dmr.target_manual": "0"}
                elif cmd == debuglink.CMD_GET_VIEW and payload[:1] == bytes([debuglink.VIEW_HOTSPOT]):
                    kv = {"hostlink": "hotspot" if self.hotspot else "idle", "hs.running": "1" if self.hotspot else "0",
                          "hs.rx_hz": "438800000", "hs.tx_hz": "438800000", "hs.cc": "1", "hs.receiving": "0",
                          "hs.transmitting": "0", "hostlink.left": "none"}
                elif cmd == debuglink.CMD_GET_VIEW and payload[:1] == bytes([debuglink.VIEW_CHANNEL]):
                    kv = {"ch.color_code": "1", "ch.timeslot": "1", "ch.contact": "Local"}
                elif cmd == debuglink.CMD_RADIO:
                    op, args = payload[0], payload[1:]
                    self.radio_ops.append((op, args))
                    d = self.dmr
                    status = b"\x07" if d["refuse"] or (self.hotspot and op != debuglink.RADIO_OP_HOTSPOT_EXIT) \
                        else b"\x00"
                    if op == debuglink.RADIO_OP_HOTSPOT_EXIT:
                        self.hotspot = False
                    if not d["refuse"]:
                        if op == debuglink.RADIO_OP_MODE_CC_TS:
                            if args[0] != 0xFF:
                                d["mode"] = "dmr" if args[0] == 1 else "fm"
                            if args[1] != 0xFF:
                                d["cc"] = args[1]
                            if args[2]:
                                d["ts"] = args[2]
                        elif op == debuglink.RADIO_OP_DMR_TARGET:
                            v = int.from_bytes(args, "little")
                            d["target"], d["private"] = v & 0xFFFFFF, (v >> 24) & 1
                        elif op == debuglink.RADIO_OP_DMR_TARGET_CLEAR:
                            d["target"], d["private"] = 9, 0
                        elif op == debuglink.RADIO_OP_VFO_COPY:
                            d["vfo"] = 1
                    self.dl.sendto(debuglink.encode(cmd | 0x80, seq, status), src)
                    continue
                else:
                    self.dl.sendto(debuglink.encode(cmd | 0x80, seq, b"\x01"), src)
                    continue
                text = "\n".join(f"{k}={v}" for k, v in kv.items()).encode()
                reply = b"\x00" + (1234).to_bytes(4, "little") + bytes([payload[0]]) + text
                self.dl.sendto(debuglink.encode(cmd | 0x80, seq, reply), src)

    def send_rx(self, pcm: np.ndarray, seq: int, ulaw: bool = False):
        if ulaw:
            hdr = bytearray(usrp.pack(seq, True, usrp.TYPE_PING))
            hdr[20:24] = usrp.TYPE_ULAW.to_bytes(4, "big")
            pkt = bytes(hdr) + ulaw_encode(pcm).tobytes()
        else:
            pkt = usrp.pack(seq, True, usrp.TYPE_VOICE, pcm)
        self.usrp.sendto(pkt, self.peer)

    def receive(self, seconds: float, hz: float = 800, ulaw: bool = False):
        """The radio receives a signal: its audio to the host with keyup 1, then one keyup 0 frame."""
        assert self.peer, "no host has talked to the radio yet"
        self.receiving = True
        seq = 0
        nxt = time.monotonic()
        for f in frames_of(tone(hz, seconds * 1000, 0.3, rate=8000), usrp.SAMPLES):
            seq += 1
            self.send_rx(f, seq, ulaw)
            nxt += 0.02
            time.sleep(max(0, nxt - time.monotonic()))
        self.usrp.sendto(usrp.pack(seq + 1, False, usrp.TYPE_VOICE), self.peer)
        self.receiving = False

    def tx_since(self, t0: float) -> list:
        with self.lock:
            return [p for t, p in self.tx_frames if t >= t0]


class SimRadioServices:
    """The radio's TCP services on its link: HTTP (front panel page, /status, /keys.json, /ws taking one client),
    rigctld and the KISS TNC."""

    PACKET = "W1AW-9>APDR15,WIDE1-1*:!4151.00N/07240.00W>Sim radio"

    def __init__(self):
        self.hosts = []            # Host headers the radio saw
        self.ws_conns = 0
        self.ws_busy = False
        self.ws_cmds = []
        self.rig_cmds = []
        self.rig_open = 0                # rigctld connections open now
        self.http_gets = 0
        self.freq = 146520000
        self.kiss_frames = []      # AX.25 frames the TNC got from the host
        self.kiss_socks = []
        sim = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                sim.hosts.append(self.headers.get("Host"))
                sim.http_gets += 1
                if self.path == "/ws":
                    return self.ws()
                if self.path == "/":
                    body, ct, enc = gzip.compress(b"<html><body><h1>radio panel</h1></body></html>"), "text/html", "gzip"
                elif self.path == "/status":
                    body, ct, enc = json.dumps({"state": "idle", "zone_name": "Home", "channel": "Simplex",
                                                "channel_number": 3, "rx_hz": sim.freq, "mode": "fm", "zone": 0,
                                                "pos": 0, "vfo": False, "codeplug": 1}).encode(), \
                        "application/json", None
                elif self.path == "/keys.json":
                    body, ct, enc = b'{"ptt":21,"up":5}', "application/json", None
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", ct)
                if enc:
                    self.send_header("Content-Encoding", enc)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def ws(self):
                if sim.ws_busy:
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                sim.ws_busy = True
                sim.ws_conns += 1
                self.send_response(101)
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", ws.accept_key(self.headers["Sec-WebSocket-Key"]))
                self.end_headers()
                self.wfile.flush()
                c = self.connection
                c.sendall(ws.frame(ws.TEXT, b'{"hello":1,"proto":1,"control":true,"keys":[5,21],"ptt":21}'))
                c.sendall(ws.frame(ws.TEXT, b'{"state":"idle","zone":0,"pos":2}'))
                try:
                    while True:
                        op, data = ws.read_frame(c)
                        if op == ws.CLOSE:
                            break
                        t = data.decode()
                        sim.ws_cmds.append(t)
                        if t == "s1":
                            c.sendall(ws.frame(ws.BINARY, b"S\x02\x00\x00\xff\xff\x00\x00\x0f\x01"))
                        elif t == "a1":
                            c.sendall(ws.frame(ws.BINARY, b"A\x00" + bytes(320)))
                except (OSError, ConnectionError):
                    pass
                sim.ws_busy = False
                self.close_connection = True

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.http.daemon_threads = True
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.rig = socket.socket()
        self.rig.bind(("127.0.0.1", 0))
        self.rig.listen(4)
        threading.Thread(target=self._rig_loop, daemon=True).start()
        self.kiss = socket.socket()
        self.kiss.bind(("127.0.0.1", 0))
        self.kiss.listen(4)
        threading.Thread(target=self._kiss_loop, daemon=True).start()
        # TFTP: codeplug.bin
        self.image = codeplug.build_image(
            [{"number": 1, "name": "Simplex", "rx_hz": 146520000},
             {"number": 2, "name": "Crivitz Rptr", "rx_hz": 444875000, "tx_hz": 449875000, "mode": "dmr",
              "color_code": 3, "timeslot": 2, "contact": 1},
             {"number": 3, "name": "NOAA", "rx_hz": 162550000},
             {"number": 300, "name": "De Pere", "rx_hz": 443500000, "tx_hz": 448500000, "mode": "dmr",
              "color_code": 1, "timeslot": 1, "contact": 2}],
            [("Home", [1, 2, 7, 3]), ("Trunk", [300, 2])],
            [("Statewide", 3100, "group"), ("Local 9", 9, "group")])
        self.tftp_reads = 0
        self.tftp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.tftp.bind(("127.0.0.1", 0))
        threading.Thread(target=self._tftp_loop, daemon=True).start()

    def _tftp_loop(self):
        import struct as st
        while True:
            pkt, peer = self.tftp.recvfrom(1024)
            if st.unpack(">H", pkt[:2])[0] != 1 or not pkt[2:].split(b"\0")[0].lower().endswith(b"codeplug.bin"):
                self.tftp.sendto(st.pack(">HH", 5, 1) + b"not found\0", peer)
                continue
            self.tftp_reads += 1
            threading.Thread(target=self._tftp_send, args=(peer,), daemon=True).start()

    def _tftp_send(self, peer):
        import struct as st
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(1)
        data = self.image
        block = 1
        while True:
            chunk = data[(block - 1) * 512:block * 512]
            for _ in range(5):
                s.sendto(st.pack(">HH", 3, block & 0xFFFF) + chunk, peer)
                try:
                    ack, _ = s.recvfrom(64)
                    if st.unpack(">HH", ack[:4]) == (4, block & 0xFFFF):
                        break
                except socket.timeout:
                    continue
            else:
                return
            if len(chunk) < 512:
                return
            block += 1

    def _rig_loop(self):
        while True:
            c, _ = self.rig.accept()
            threading.Thread(target=self._rig_client, args=(c,), daemon=True).start()

    def _rig_client(self, c):
        self.rig_open += 1
        try:
            self._rig_lines(c)
        finally:
            self.rig_open -= 1

    def _rig_lines(self, c):
        f = c.makefile("rw", newline="\n")
        for line in f:
            line = line.strip()
            self.rig_cmds.append(line)
            if line == "f":
                f.write(f"{self.freq}\n")
            elif line == "m":
                f.write("FM\n12500\n")
            elif line == "\\get_dcd":
                f.write("0\n")
            elif line == "l STRENGTH":
                f.write("-20\n")
            elif line.startswith("F "):
                self.freq = int(line[2:])
                f.write("RPRT 0\n")
            elif line.startswith("M "):
                f.write("RPRT 0\n")
            else:
                f.write("RPRT -4\n")
            f.flush()

    def _kiss_loop(self):
        while True:
            c, _ = self.kiss.accept()
            for old in self.kiss_socks:     # one client at a time, as the radio
                old.close()
            self.kiss_socks = [c]
            c.sendall(ax25.kiss_encode(ax25.tnc2_to_ax25(self.PACKET)))
            threading.Thread(target=self._kiss_client, args=(c,), daemon=True).start()

    def _kiss_client(self, c):
        dec = ax25.KissDecoder()
        try:
            while True:
                d = c.recv(4096)
                if not d:
                    break
                self.kiss_frames += [f for t, f in dec.feed(d)]
        except OSError:
            pass

    def heard(self, tnc2: str):
        for c in list(self.kiss_socks):
            c.sendall(ax25.kiss_encode(ax25.tnc2_to_ax25(tnc2)))


class Web:
    """A browser: cookie, JSON API, WebSocket."""

    def __init__(self, port):
        self.port, self.cookie = port, ""

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Cookie": self.cookie} if self.cookie else {}
        h.update(headers or {})
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r, data

    def login(self, pw):
        r, _ = self.req("POST", "/login", f"password={pw}&next=/",
                        {"Content-Type": "application/x-www-form-urlencoded"})
        sc = r.getheader("Set-Cookie") or ""
        if sc.startswith("gwsid=") and "Max-Age=0" not in sc:
            self.cookie = sc.split(";")[0]
        return r

    def api(self, path, obj):
        r, d = self.req("POST", path, json.dumps(obj), {"Content-Type": "application/json", "X-Gateway": "1"})
        return r.status, json.loads(d or b"{}")

    def get_json(self, path):
        r, d = self.req("GET", path)
        return json.loads(d)

    def ws(self):
        s = ws.client_connect("127.0.0.1", self.port, headers={"Cookie": self.cookie})
        s.settimeout(3)
        return s


class Phone(Listener):
    def __init__(self, name, servers=(), statics=()):
        self.name = name
        self.events: queue.Queue = queue.Queue()
        self.notices: queue.Queue = queue.Queue()
        self.audio: dict = {}
        self.dec: dict = {}
        self.tg = Talkgroup.from_text(TG_NAME, TG_KEY)
        cfg = MeshConfig(MeshKeys.from_text(MESH), name=name, talkgroups=[self.tg],
                         servers=[ServerConfig(s) for s in servers], static_peers=list(statics),
                         udp_port=0, lan_discovery=False)
        self.node = MeshNode(Identity.create(), cfg, self)
        self.node.start()

    def on_rx_start(self, s):
        self.dec[s.id] = opuslib.Decoder(MESH_RATE, 1)
        self.audio[s.sender_name] = []
        self.events.put(f"RX {s.sender_name}")

    def on_rx_audio(self, s, seq, payload):
        d = self.dec.get(s.id)
        for f in unpack(payload):
            self.audio[s.sender_name].append(np.frombuffer(d.decode(f, MESH_FRAME * 3), dtype=np.int16))

    def on_rx_end(self, s):
        self.events.put(f"END {s.sender_name}")

    def on_message(self, m):
        o = json.loads(m.payload)
        self.notices.put(o)

    def log(self, msg):
        if os.environ.get("GW_TEST_VERBOSE"):
            print(f"  [{self.name}] {msg}")

    def talk(self, seconds=1.0, hz=600):
        enc = opuslib.Encoder(MESH_RATE, 1, "voip")
        tx = self.node.start_talk(Target(talkgroup=self.tg), 1, MESH_RATE, 20)
        frames = frames_of(tone(hz, seconds * 1000, 0.3), MESH_FRAME)
        nxt = time.monotonic()
        for i in range(0, len(frames), 2):
            tx.send(pack([enc.encode(f.tobytes(), MESH_FRAME) for f in frames[i:i + 2]]))
            nxt += 0.04
            time.sleep(max(0, nxt - time.monotonic()))
        tx.end()

    def heard_level(self, sender) -> float:
        return max((level_db(f) for f in self.audio.get(sender) or []), default=-120.0)

    def clear(self):
        while not self.events.empty():
            self.events.get()
        while not self.notices.empty():
            self.notices.get()

    def notice(self, status, timeout=8.0) -> dict:
        end = time.time() + timeout
        seen = []
        while time.time() < end:
            try:
                o = self.notices.get(timeout=max(0.01, end - time.time()))
            except queue.Empty:
                break
            seen.append(o)
            if o.get("status") == status:
                assert o.get("kind") == "radio_tx" and o.get("v") == 1 and o.get("id"), o
                return o
        raise AssertionError(f"no {status!r} notice (got {seen})")


def expect(q, prefix, timeout=8.0):
    end = time.time() + timeout
    seen = []
    while time.time() < end:
        try:
            e = q.get(timeout=max(0.01, end - time.time()))
        except queue.Empty:
            break
        seen.append(e)
        if e.startswith(prefix):
            return e
    raise AssertionError(f"no event {prefix!r} (got {seen})")


def wait_for(cond, timeout, what):
    end = time.time() + timeout
    while not cond():
        if time.time() > end:
            raise AssertionError("timeout: " + what)
        time.sleep(0.05)


def knows(a: MeshNode, b: MeshNode) -> bool:
    p = a.peer(b.id.node_id)
    return p is not None and p.online and p.prekey_public is not None


def peak_hz(frames: list, rate=8000) -> float:
    x = np.concatenate(frames).astype(np.float32)
    spec = np.abs(np.fft.rfft(x * np.hanning(len(x))))
    return float(np.argmax(spec) * rate / len(x))


def unit_tests():
    assert debuglink.crc16(b"123456789") == 0x29B1
    buf = bytearray(b"\x00junk" + debuglink.encode(0x89, 3, b"\x00ok") + b"\xA5")
    assert debuglink.decode(buf) == [(0x89, 3, b"\x00ok")] and buf == bytearray(b"\xA5")
    assert debuglink.caller_from_view({"call.src": "3106", "call.alias": "N0CALL Bob"}) == "N0CALL Bob (3106)"
    assert debuglink.caller_from_view({"call.src": "3106", "call.src_name": "Bob"}) == "Bob (3106)"
    assert debuglink.caller_from_view({"call.src": "3106"}) == "ID 3106"
    assert debuglink.caller_from_view({"call.src": "0"}) is None
    f = usrp.parse(usrp.pack(7, True, usrp.TYPE_VOICE, np.arange(160, dtype=np.int16)))
    assert f.seq == 7 and f.keyup and f.pcm[159] == 159
    pcm = (np.sin(np.arange(160) / 5) * 8000).astype(np.int16)
    back = usrp.ulaw_decode(ulaw_encode(pcm))
    assert np.max(np.abs(back.astype(int) - pcm)) < 600, np.max(np.abs(back.astype(int) - pcm))
    d, u = Down(), Up()
    x = tone(1000, 400, 0.5)
    y = np.concatenate([d(f) for f in frames_of(x, MESH_FRAME)])
    assert abs(level_db(y[400:]) - level_db(x)) < 0.5
    z = np.concatenate([u(f) for f in frames_of(y, 160)])
    assert abs(level_db(z[4000:]) - level_db(x)) < 0.5
    from gateway.radiolink import parse_ip_addr, radio_ip_from_host
    assert parse_ip_addr("5: rfradio0    inet 13.1.2.3/32 scope global rfradio0") == [("rfradio0", "13.1.2.3")]
    assert radio_ip_from_host("13.152.116.66") == "12.152.116.66" and radio_ip_from_host("10.0.0.1") is None
    from gateway.config import split_list
    assert split_list('"https://a:8443, https://b"') == ["https://a:8443", "https://b"]


def main():
    failures = 0

    def check(name, fn):
        nonlocal failures
        t0 = time.time()
        try:
            fn()
            print(f"PASS {name} ({(time.time() - t0) * 1000:.0f} ms)")
        except Exception as e:
            failures += 1
            import traceback
            print(f"FAIL {name}: {e!r}")
            traceback.print_exc()

    check("unit", unit_tests)
    try:
        server = start_server()
    except Skip as e:
        print("SKIP end-to-end:", e)
        return 1 if failures else 0
    radio = SimRadio()
    svc = SimRadioServices()
    web_port, kiss_port = free_port(), free_port()
    os.environ.update({"RADIO_HTTP_PORT": str(svc.http.server_address[1]),
                       "RADIO_RIGCTL_PORT": str(svc.rig.getsockname()[1]),
                       "RADIO_KISS_PORT": str(svc.kiss.getsockname()[1]),
                       "WEB_LISTEN": f"127.0.0.1:{web_port}", "WEB_PASSWORD": "s3cret",
                       "KISS_LISTEN": f"127.0.0.1:{kiss_port}",
                       "RADIO_TFTP_PORT": str(svc.tftp.getsockname()[1])})
    os.environ.update({"MESH_KEY": MESH, "TALKGROUP_NAME": TG_NAME, "TALKGROUP_KEY": TG_KEY, "SERVERS": server,
                       "GATEWAY_NAME": "Radio Gateway", "LAN_DISCOVERY": "false", "UDP_PORT": "0",
                       "RADIO_LINK": "udp", "RADIO_IP": "127.0.0.1", "USRP_RADIO_PORT": str(radio.usrp_port),
                       "USRP_LOCAL_PORT": str(free_port(socket.SOCK_DGRAM)), "DEBUGLINK_PORT": str(radio.dl_port),
                       "DATA_DIR": os.path.join(os.environ.get("TMPDIR", "/tmp"), f"gw-{os.getpid()}")})
    gw = Gateway(Config.from_env())
    gw.start()
    remote = Phone("Remote phone", servers=[server])
    wait_for(lambda: gw.node.udp is not None and gw.node.udp.port, 5, "gateway UDP")
    local = Phone("Local phone", statics=[("127.0.0.1", gw.node.udp.port)])
    try:
        wait_for(lambda: radio.peer is not None, 5, "gateway registered with the radio (USRP ping)")
        wait_for(lambda: knows(remote.node, gw.node) and knows(gw.node, remote.node), 15, "gateway <-> remote phone")
        wait_for(lambda: knows(local.node, gw.node), 15, "local phone <-> gateway")
        wait_for(lambda: knows(remote.node, local.node) and knows(local.node, remote.node), 20,
                 "local and remote phones through the gateway relay")

        def mesh_to_radio():
            t0 = time.monotonic()
            k0 = radio.keyups
            remote.talk(1.2, 600)
            wait_for(lambda: not gw.player.active and not radio.transmitting and time.monotonic() - t0 > 1.4, 6,
                     "radio unkeyed")
            out = radio.tx_since(t0)
            assert radio.keyups == k0 + 1, f"radio keyed {radio.keyups - k0} times (one transmission expected)"
            loud = [f for f in out if level_db(f) > -30]
            assert len(loud) >= 50, f"only {len(loud)} voice frames reached the radio"
            assert all(level_db(f) < -60 for f in out[:5]), "no keyed silence before the voice (TX_LEAD_MS)"
            hz = peak_hz(loud)
            assert abs(hz - 600) < 20, f"tone at {hz:.0f} Hz, sent 600 Hz"
            assert radio.unkeys >= 1, "no keyup-0 frame at the end"

        def radio_to_mesh_dmr_caller():
            time.sleep(0.6)
            radio.call = {"call.src": "3106", "call.alias": "N0CALL Bob"}
            remote.clear()
            local.clear()
            radio.receive(1.5, 800)
            name = "Radio Gateway: N0CALL Bob (3106)"
            expect(remote.events, f"RX {name}")
            expect(remote.events, f"END {name}", 6)
            expect(local.events, f"RX {name}")
            assert remote.heard_level(name) > -20, "remote phone didn't hear the radio"
            assert local.heard_level(name) > -20, "local phone didn't hear the radio"
            n = len(remote.audio[name])
            assert n >= 70, f"only {n} frames of 75 arrived"
            assert abs(peak_hz(remote.audio[name], MESH_RATE) - 800) < 20, "wrong tone"

        def radio_to_mesh_fm_ulaw():
            radio.call = {"call.src": "0"}
            remote.clear()
            radio.receive(1.0, 1200, ulaw=True)
            expect(remote.events, "RX Radio Gateway")
            expect(remote.events, "END Radio Gateway", 6)
            assert remote.heard_level("Radio Gateway") > -20

        def relay_local_to_remote():
            remote.clear()
            t0 = time.monotonic()
            local.talk(1.0, 500)
            expect(remote.events, "RX Local phone")
            expect(remote.events, "END Local phone", 6)
            assert remote.heard_level("Local phone") > -20, "relayed audio missing"
            wait_for(lambda: not gw.player.active and time.monotonic() - t0 > 1.2, 6, "radio TX done")
            assert sum(1 for f in radio.tx_since(t0) if level_db(f) > -30) >= 40, "not transmitted on the radio"

        def busy_channel():
            # the radio is receiving: a mesh talker must not key it over the call; the message waits and goes out
            # once the channel is clear, and the talker is told both
            time.sleep(0.5)
            remote.clear()
            th = threading.Thread(target=radio.receive, args=(2.5, 700))
            th.start()
            time.sleep(0.4)
            k0 = radio.keyups
            t0 = time.monotonic()
            remote.talk(0.8, 600)
            n = remote.notice("queued")
            assert "channel is busy" in n["text"] and "#1" in n["text"] and n["level"] == "text", n
            assert radio.keyups == k0, "the gateway keyed the radio while it was receiving"
            th.join()
            rx_end = time.monotonic()
            wait_for(lambda: radio.keyups == k0 + 1, 4, "queued message transmitted after the call")
            wait_for(lambda: not gw.player.active, 4, "queued message done")
            out = [f for f in radio.tx_since(rx_end) if level_db(f) > -30]
            assert len(out) >= 35 and abs(peak_hz(out) - 600) < 20, f"{len(out)} voice frames after the call"
            assert not radio.tx_since(t0)[:1] or radio.tx_since(t0) == radio.tx_since(rx_end), "keyed during RX"
            n = remote.notice("sent")
            assert "went out on the radio" in n["text"], n

        def queue_in_order():
            # two talkers at once: one after the other, not mixed, in the order they started
            time.sleep(1.0)
            t0 = time.monotonic()
            k0 = radio.keyups
            a = threading.Thread(target=remote.talk, args=(1.0, 600))
            a.start()
            time.sleep(0.15)
            local.talk(1.0, 900)
            a.join()
            wait_for(lambda: radio.keyups == k0 + 2 and not gw.player.active and not gw.player.queue, 8,
                     "both messages transmitted")
            frames = radio.tx_since(t0)
            loud = [f for f in frames if level_db(f) > -30]
            half = len(loud) // 2
            assert abs(peak_hz(loud[:half - 5]) - 600) < 20 and abs(peak_hz(loud[half + 5:]) - 900) < 20, \
                "messages not in order or mixed"
            n = local.notice("queued")
            assert "Remote phone" in n["text"], n
            local.notice("sent")

        def radio_refuses():
            # the radio refuses to key (busy channel lock-out on a DMR slot the gateway can't hear): the message is
            # tried again, and goes out once the radio takes it
            gw.cfg.tx_retry_s = 1.0
            time.sleep(1.0)
            remote.clear()
            radio.deny = "busy"
            t0 = time.monotonic()
            k0 = radio.keyups
            remote.talk(0.8, 600)
            n = remote.notice("queued", 6)
            assert "channel is busy" in n["text"] and "queued" in n["text"], n
            radio.deny = None
            wait_for(lambda: radio.keyups == k0 + 1 and not gw.player.active, 8, "retried and transmitted")
            assert sum(1 for f in radio.tx_since(t0) if level_db(f) > -30) >= 35, "message incomplete on retry"
            remote.notice("sent")
            assert gw.player.stats["retried"] >= 1
            # refused every time: the sender hears it wasn't sent
            gw.cfg.tx_retries = 1
            remote.clear()
            radio.deny = "inhibit"
            try:
                remote.talk(0.6, 600)
                n = remote.notice("failed", 10)
                assert n["level"] == "notice" and "Not transmitted" in n["text"] and "TX inhibit" in n["text"], n
            finally:
                radio.deny = None
                gw.cfg.tx_retries = 3

        def queue_limits():
            time.sleep(1.0)
            remote.clear()
            local.clear()
            gw.cfg.tx_queue_max, gw.cfg.tx_queue_wait_s = 1, 3.0
            th = threading.Thread(target=radio.receive, args=(5.0, 700))
            th.start()
            time.sleep(0.4)
            remote.talk(0.5, 600)
            local.talk(0.5, 600)     # one waiting already: the queue is full
            n = local.notice("failed")
            assert "queue is full" in n["text"], n
            n = remote.notice("failed", 8)      # waited longer than TX_QUEUE_WAIT_S
            assert "busy" in n["text"] and "over 3 s" in n["text"], n
            th.join()
            gw.cfg.tx_queue_max, gw.cfg.tx_queue_wait_s = 10, 120.0
            # cleared from the dashboard
            th = threading.Thread(target=radio.receive, args=(2.5, 700))
            th.start()
            time.sleep(0.4)
            remote.clear()
            remote.talk(0.5, 600)
            remote.notice("queued")
            w = Web(web_port)
            w.login("s3cret")
            q = w.get_json("/gateway/api/status")["gateway"]["radio"]["tx_queue"]
            assert len(q) == 1 and q[0]["state"] == "waiting" and q[0]["name"] == "Remote phone", q
            code, r = w.api("/gateway/api/queue", {"clear": True})
            assert code == 200 and r["dropped"] == 1 and r["queue"] == [], r
            n = remote.notice("failed")
            assert "cleared" in n["text"], n
            th.join()

        def half_duplex():
            # while the gateway transmits, the radio's audio isn't sent back to the mesh
            time.sleep(0.5)
            remote.clear()
            th = threading.Thread(target=remote.talk, args=(1.5, 600))
            th.start()
            wait_for(lambda: gw.player.active, 4, "radio keyed")
            seq = 0
            for f in frames_of(tone(700, 600, 0.3, rate=8000), 160):
                seq += 1
                radio.send_rx(f, seq)
                time.sleep(0.02)
            th.join()
            time.sleep(1.0)
            evs = []
            while not remote.events.empty():
                evs.append(remote.events.get())
            assert not any(e.startswith("RX Radio Gateway") for e in evs), f"gateway sent its own TX back: {evs}"


        def web_login():
            w = Web(web_port)
            r, _ = w.req("GET", "/")
            assert r.status == 302 and r.getheader("Location").startswith("/login"), r.status
            r, _ = w.req("GET", "/gateway/api/status")
            assert r.status == 401, r.status
            w.login("wrong")
            assert not w.cookie, "wrong password accepted"
            w.login("s3cret")
            assert w.cookie, "no session cookie"
            r, d = w.req("GET", "/")
            assert r.status == 200 and b"Radio gateway" in d, r.status
            r, d = w.req("GET", "/healthz")
            assert r.status == 200

        def web_proxy():
            w = Web(web_port)
            w.login("s3cret")
            r, d = w.req("GET", "/panel")
            assert r.status == 200 and b"radio panel" in d and b"Gateway</a>" in d, d[:200]
            assert set(svc.hosts) == {"127.0.0.1"}, f"radio saw Host {set(svc.hosts)}"
            st = w.get_json("/status")
            assert st["zone_name"] == "Home" and st["channel_number"] == 3, st
            r, d = w.req("GET", "/keys.json")
            assert json.loads(d)["ptt"] == 21

        def web_panel_shared():
            w = Web(web_port)
            w.login("s3cret")
            a, b = w.ws(), w.ws()
            for c in (a, b):
                op, d = ws.read_frame(c)
                assert op == ws.TEXT and b'"hello"' in d, d
            a.sendall(ws.frame(ws.TEXT, b"s1", mask=True))
            while True:
                op, d = ws.read_frame(a)
                if op == ws.BINARY:
                    assert d[:1] == b"S"
                    break
            a.sendall(ws.frame(ws.TEXT, b"d5", mask=True))
            wait_for(lambda: "d5" in svc.ws_cmds, 3, "key down reached the radio")
            assert svc.ws_conns == 1, f"{svc.ws_conns} connections to the radio (one shared expected)"
            a.close()      # closed with the key held
            wait_for(lambda: "u5" in svc.ws_cmds, 3, "held key released when its page closed")
            b.sendall(ws.frame(ws.TEXT, b"a1", mask=True))
            while True:
                op, d = ws.read_frame(b)
                if op == ws.BINARY and d[:1] == b"A":
                    break
            b.close()
            # cross-site WebSocket refused
            try:
                bad = ws.client_connect("127.0.0.1", web_port, headers={"Cookie": w.cookie}, host_header="127.0.0.1")
                bad.close()
            except ConnectionError:
                raise AssertionError("same-origin WebSocket refused")
            s2 = socket.create_connection(("127.0.0.1", web_port))
            s2.sendall(("GET /ws HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n"
                        f"Origin: http://evil.example\r\nCookie: {w.cookie}\r\n\r\n").encode())
            assert b" 403 " in s2.recv(200), "cross-site WebSocket accepted"
            s2.close()

        def web_rig_and_radio():
            w = Web(web_port)
            w.login("s3cret")
            wait_for(lambda: w.get_json("/gateway/api/status")["rig"].get("freq_hz") == 146520000, 5, "rig status")
            code, j = w.api("/gateway/api/rig", {"freq_mhz": 147.555})
            assert code == 200 and j["ok"], j
            assert "F 147555000" in svc.rig_cmds, svc.rig_cmds[-5:]
            r, _ = w.req("POST", "/gateway/api/rig", json.dumps({"freq_mhz": 146.52}),
                         {"Content-Type": "application/json"})
            assert r.status == 403, "request without the X-Gateway header accepted"
            code, j = w.api("/gateway/api/radio", {"step_channel": 1})
            assert code == 200, j
            wait_for(lambda: "step?channel=1" in svc.ws_cmds, 3, "channel step reached the radio")

        def web_tnc():
            w = Web(web_port)
            w.login("s3cret")
            wait_for(lambda: any(p["text"] == SimRadioServices.PACKET
                                 for p in w.get_json("/gateway/api/tnc?after=0")["packets"]), 8, "packet from the TNC")
            line = "N0CALL-9>APRS,WIDE1-1:>Gateway test"
            code, j = w.api("/gateway/api/tnc", {"send": line})
            assert code == 200, j
            wait_for(lambda: any(ax25.ax25_to_tnc2(f) == line for f in svc.kiss_frames), 3, "packet sent to the TNC")
            code, j = w.api("/gateway/api/tnc", {"send": "not a packet"})
            assert code == 409, j
            # an APRS program on the LAN
            k = socket.create_connection(("127.0.0.1", kiss_port), timeout=3)
            time.sleep(0.3)
            svc.heard("K1ABC>APRS:>Heard on the air")
            dec = ax25.KissDecoder()
            got = []
            end = time.time() + 3
            while not got and time.time() < end:
                got = [ax25.ax25_to_tnc2(f) for t, f in dec.feed(k.recv(4096))]
            assert got == ["K1ABC>APRS:>Heard on the air"], got
            k.sendall(ax25.kiss_encode(ax25.tnc2_to_ax25("N0CALL>APRS:>from an APRS program")))
            wait_for(lambda: any(ax25.ax25_to_tnc2(f) == "N0CALL>APRS:>from an APRS program" for f in svc.kiss_frames),
                     3, "LAN KISS client's packet reached the radio")
            k.close()

        def web_bridge_switch():
            w = Web(web_port)
            w.login("s3cret")
            code, j = w.api("/gateway/api/bridge", {"tx": False})
            assert code == 200 and j["tx"] is False, j
            time.sleep(0.5)
            k0 = radio.keyups
            remote.talk(0.6, 600)
            time.sleep(0.8)
            assert radio.keyups == k0, "radio keyed with mesh -> radio off"
            w.api("/gateway/api/bridge", {"tx": True})

        def web_dmr():
            w = Web(web_port)
            w.login("s3cret")
            st = w.get_json("/gateway/api/radio")
            assert st["ok"] and st["mode"] == "fm" and st["color_code"] == 1 and st["talk_target"] == 9, st
            code, j = w.api("/gateway/api/radio", {"mode": "dmr", "color_code": 7, "timeslot": 2, "talkgroup": 3100})
            assert code == 200, j
            assert (debuglink.RADIO_OP_MODE_CC_TS, bytes([1, 7, 2])) in radio.radio_ops, radio.radio_ops
            assert (debuglink.RADIO_OP_DMR_TARGET, (3100).to_bytes(4, "little")) in radio.radio_ops
            r = j["radio"]
            assert r["mode"] == "dmr" and r["color_code"] == 7 and r["timeslot"] == 2 and r["talk_target"] == 3100, r
            # private call, color code only (mode and slot kept)
            code, j = w.api("/gateway/api/radio", {"color_code": 3, "talkgroup": 3106099, "private": True})
            assert code == 200, j
            assert (debuglink.RADIO_OP_MODE_CC_TS, bytes([0xFF, 3, 0])) in radio.radio_ops
            assert (debuglink.RADIO_OP_DMR_TARGET, (3106099 | 1 << 24).to_bytes(4, "little")) in radio.radio_ops
            assert j["radio"]["talk_private"] and j["radio"]["mode"] == "dmr", j["radio"]
            code, j = w.api("/gateway/api/radio", {"target_clear": True, "vfo_copy": True})
            assert code == 200 and j["radio"]["talk_target"] == 9 and j["radio"]["vfo"], j
            code, j = w.api("/gateway/api/radio", {"power_step": -1, "volume": 8})
            assert code == 200, j
            assert (debuglink.RADIO_OP_POWER, b"\xff") in radio.radio_ops and (debuglink.RADIO_OP_VOLUME, b"\x08") in radio.radio_ops
            for bad in ({"color_code": 16}, {"timeslot": 3}, {"mode": "p25x"}, {"talkgroup": 0}):
                code, j = w.api("/gateway/api/radio", bad)
                assert code in (400, 409), (bad, code, j)
            radio.dmr["refuse"] = True
            code, j = w.api("/gateway/api/radio", {"color_code": 2})
            radio.dmr["refuse"] = False
            assert code == 409 and "refused" in j["error"], j

        def mmdvm_hotspot():
            # the radio in MMDVM hotspot mode: shown, mesh audio not sent to it, changes explained, and left on request
            w = Web(web_port)
            w.login("s3cret")
            radio.hotspot = True
            wait_for(lambda: w.get_json("/gateway/api/radio")["hotspot"]["active"], 3, "dashboard shows hotspot mode")
            st = w.get_json("/gateway/api/radio")
            assert st["hotspot"]["rx_hz"] == 438800000 and st["hotspot"]["color_code"] == 1, st
            wait_for(lambda: gw.status()["radio"]["hotspot"]["active"], 15, "gateway saw hotspot mode")
            time.sleep(0.3)
            k0 = radio.keyups
            remote.talk(0.6, 600)
            time.sleep(0.8)
            assert radio.keyups == k0, "mesh audio sent to a radio in hotspot mode"
            code, j = w.api("/gateway/api/radio", {"color_code": 5})
            assert code == 409 and "hotspot" in j["error"], j
            code, j = w.api("/gateway/api/radio", {"hotspot_exit": True})
            assert code == 200 and not j["radio"]["hotspot"]["active"], j
            assert (debuglink.RADIO_OP_HOTSPOT_EXIT, b"") in radio.radio_ops
            assert not gw.hotspot["active"]

        def web_codeplug_channels():
            w = Web(web_port)
            w.login("s3cret")
            wait_for(lambda: w.get_json("/gateway/api/codeplug")["meta"]["state"] == "loaded", 20, "codeplug read by TFTP")
            j = w.get_json("/gateway/api/codeplug")
            zones = j["codeplug"]["zones"]
            assert [z["name"] for z in zones] == ["Home", "Trunk"], zones
            home = [(c["pos"], c["number"], c["name"]) for c in zones[0]["channels"]]
            assert home == [(0, 1, "Simplex"), (1, 2, "Crivitz Rptr"), (2, 3, "NOAA")], home   # unused 7 skipped
            rp = zones[0]["channels"][1]
            assert rp["mode"] == "dmr" and rp["color_code"] == 3 and rp["timeslot"] == 2, rp
            assert rp["contact"] == {"name": "Statewide", "id": 3100, "type": "group"}, rp
            assert rp["rx_hz"] == 444875000 and rp["tx_hz"] == 449875000, rp
            assert zones[1]["channels"][0]["name"] == "De Pere" and zones[1]["channels"][0]["contact"]["id"] == 9
            assert j["current"] == {"zone": 0, "pos": 0, "vfo": False}, j["current"]
            code, r = w.api("/gateway/api/radio", {"zone": 1, "pos": 1})
            assert code == 200, r
            wait_for(lambda: "select?zone=1&pos=1" in svc.ws_cmds, 3, "channel selection reached the radio")
            # the radio's web control taken by another program: the debug link selects the channel instead
            gw.web.hub.drop()
            svc.ws_busy = True
            ops0 = len(radio.radio_ops)
            code, r = w.api("/gateway/api/radio", {"zone": 1, "pos": 0})
            svc.ws_busy = False
            assert code == 200 and r["via"] == "ok (debug link)", r
            assert radio.radio_ops[ops0:] == [(debuglink.RADIO_OP_VFO, b"\x00"), (debuglink.RADIO_OP_ZONE, b"\x01\x00"),
                                             (debuglink.RADIO_OP_ZONE_POS, b"\x00\x00")], radio.radio_ops[ops0:]
            n = svc.tftp_reads
            code, r = w.api("/gateway/api/radio", {"zone": -1, "pos": 0})
            assert code == 400, r
            w.get_json("/gateway/api/codeplug?reload=1")
            wait_for(lambda: svc.tftp_reads == n + 1, 10, "codeplug read again on reload")

        def quiet_while_busy():
            # while the radio transmits for the gateway, dashboards and health checks don't add requests
            w = Web(web_port)
            w.login("s3cret")
            w.get_json("/gateway/api/status")
            time.sleep(0.5)
            assert svc.rig_open == 0, f"{svc.rig_open} rigctld connection(s) held open between polls"
            th = threading.Thread(target=remote.talk, args=(3.0, 600))
            th.start()
            wait_for(lambda: gw.player.active, 4, "radio keyed")
            time.sleep(0.3)
            v0, r0, h0 = radio.views, len(svc.rig_cmds), svc.http_gets
            end = time.time() + 2.0
            while time.time() < end:
                w.get_json("/gateway/api/status")
                w.get_json("/gateway/api/radio")
                w.get_json("/status")
                w.get_json("/gateway/api/codeplug")
                time.sleep(0.2)
            busy = gw.player.active
            th.join()
            assert busy, "transmission ended before the check"
            # one look at the radio's state right after keying (did it go on the air?) and nothing else
            assert (radio.views - v0 <= 1, len(svc.rig_cmds) - r0, svc.http_gets - h0) == (True, 0, 0), \
                f"requests to a transmitting radio: {radio.views - v0} views, {len(svc.rig_cmds) - r0} rig, " \
                f"{svc.http_gets - h0} HTTP"

        def restart_report():
            radio.restart = {"reset.cause": "watchdog", "reset.uptime_ms": "754000"}
            radio.crash = {"crash.built": "1", "crash.valid": "1", "crash.kind": "5", "crash.task": "hostlink",
                           "crash.pc": "0x0801f2a4", "crash.cause": "3800", "crash.build": "abc1234"}
            gw._report_restart()
            r = gw.status()["radio"]["last_restart"]
            assert r["cause"] == "watchdog" and r["last_uptime_s"] == 754, r
            assert r["crash"]["kind"] == "hang" and r["crash"]["task"] == "hostlink", r
            radio.restart, radio.crash = {"reset.cause": "power"}, {"crash.built": "1", "crash.valid": "0"}

        def gone_diagnostics():
            from gateway import radiolink
            msgs = []
            lk = radiolink.RadioLink(Config.from_env())
            lk._note = lambda m, level=0: msgs.append(m)
            orig = radiolink.radio_usb_devices
            try:
                radiolink.radio_usb_devices = lambda: []
                lk._no_radio()
                assert msgs[-1].startswith("no radio found"), msgs
                lk.lost_at = time.time() - 5
                lk._no_radio()
                assert "waiting for it to come back" in msgs[-1], msgs
                lk.lost_at = time.time() - 60
                lk._no_radio()
                assert "hasn't come back" in msgs[-1] and "ferrite" in msgs[-1] and "disabled by hub" in msgs[-1], msgs
                radiolink.radio_usb_devices = lambda: [("1-1.2", "0096")]
                lk._no_radio()
                assert "is on USB" in msgs[-1] and "1fc9:0096" in msgs[-1], msgs
            finally:
                radiolink.radio_usb_devices = orig

        def status():
            s = gw.status()
            assert s["name"] == "Radio Gateway" and s["talkgroup"] == TG_NAME, s
            assert s["server"], s
            r = s["radio"]
            assert r["state"] == "up" and r["address"] == "127.0.0.1", r
            assert r["usrp"].get("usrp.built") == "1", r
            assert r["frames_to_radio"] > 100 and r["frames_from_radio"] > 100, r
            names = {p["name"]: p for p in s["peers"]}
            assert names["Local phone"]["route"] == "Local network (direct)", names
            assert names["Remote phone"]["route"].startswith("Through server"), names

        check("mesh_to_radio", mesh_to_radio)
        check("radio_to_mesh_dmr_caller", radio_to_mesh_dmr_caller)
        check("radio_to_mesh_fm_ulaw", radio_to_mesh_fm_ulaw)
        check("relay_local_to_remote", relay_local_to_remote)
        check("busy_channel", busy_channel)
        check("half_duplex", half_duplex)
        check("queue_in_order", queue_in_order)
        check("radio_refuses", radio_refuses)
        check("queue_limits", queue_limits)
        check("status", status)
        check("web_login", web_login)
        check("web_proxy", web_proxy)
        check("web_panel_shared", web_panel_shared)
        check("web_rig_and_radio", web_rig_and_radio)
        check("web_tnc", web_tnc)
        check("web_dmr", web_dmr)
        check("web_codeplug_channels", web_codeplug_channels)
        check("mmdvm_hotspot", mmdvm_hotspot)
        check("web_bridge_switch", web_bridge_switch)
        check("quiet_while_busy", quiet_while_busy)
        check("restart_report", restart_report)
        check("gone_diagnostics", gone_diagnostics)
    finally:
        for n in (remote.node, local.node):
            n.stop()
        gw.stop()
        for p in PROCS:
            p.kill()
    print("ALL PASSED" if failures == 0 else f"{failures} FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
