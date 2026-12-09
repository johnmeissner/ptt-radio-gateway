"""End-to-end tests of the gateway without a radio.

A simulated RadioFoundry radio (USRP voice on UDP with the firmware's keyup rules, and its debug link with
the dmr_call and usrp views), a real coordination server (PTT_COORD_SERVER = path to the binary), the
gateway, a phone on the server and a "local" phone that reaches only the gateway (a direct UDP link, as a
phone on the same Wi-Fi would).

    scripts/fetch-mesh-core.sh && PTT_COORD_SERVER=/path/to/ptt-coord-server python3 tests/test_gateway.py
"""
from __future__ import annotations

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

from gateway import debuglink, usrp  # noqa: E402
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
            if f.type == usrp.TYPE_VOICE and f.keyup and not self.receiving:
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
                if cmd == debuglink.CMD_GET_VIEW and payload[:1] == bytes([debuglink.VIEW_DMR_CALL]):
                    kv = self.call
                elif cmd == debuglink.CMD_GET_VIEW and payload[:1] == bytes([debuglink.VIEW_USRP]):
                    kv = {"usrp.built": "1", "usrp.peer": "127.0.0.1", "usrp.rx_on": "1"}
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


class Phone(Listener):
    def __init__(self, name, servers=(), statics=()):
        self.name = name
        self.events: queue.Queue = queue.Queue()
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
            # the radio is receiving: a mesh talker must not key it over the call
            time.sleep(0.5)
            th = threading.Thread(target=radio.receive, args=(2.0, 700))
            th.start()
            time.sleep(0.4)
            k0 = radio.keyups
            remote.talk(0.8, 600)
            th.join()
            time.sleep(0.5)
            assert radio.keyups == k0, "the gateway keyed the radio while it was receiving"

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
        check("status", status)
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
