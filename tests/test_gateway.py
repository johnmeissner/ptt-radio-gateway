"""End-to-end tests of the gateway without radio hardware.

A real coordination server (PTT_COORD_SERVER=path to the binary), the gateway on the test audio
backend, a phone on the server, and a "local" phone that reaches only the gateway (a direct UDP
link, as a phone on the same Wi-Fi would).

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

from gateway.audio import FRAME, RATE, level_db, tone, frames_of  # noqa: E402
from gateway.config import Config  # noqa: E402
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


class Phone(Listener):
    """A phone: records what it hears and can talk a tone."""

    def __init__(self, name, servers=(), statics=()):
        self.name = name
        self.events: queue.Queue = queue.Queue()
        self.audio: dict = {}    # sender name -> list of decoded frames
        self.dec: dict = {}
        self.tg = Talkgroup.from_text(TG_NAME, TG_KEY)
        cfg = MeshConfig(MeshKeys.from_text(MESH), name=name, talkgroups=[self.tg],
                         servers=[ServerConfig(s) for s in servers], static_peers=list(statics),
                         udp_port=0, lan_discovery=False)
        self.node = MeshNode(Identity.create(), cfg, self)
        self.node.start()

    def on_rx_start(self, s):
        self.dec[s.id] = opuslib.Decoder(RATE, 1)
        self.audio.setdefault(s.sender_name, [])
        self.events.put(f"RX {s.sender_name}")

    def on_rx_audio(self, s, seq, payload):
        d = self.dec.get(s.id)
        for f in unpack(payload):
            self.audio[s.sender_name].append(np.frombuffer(d.decode(f, FRAME * 3), dtype=np.int16))

    def on_rx_end(self, s):
        self.events.put(f"END {s.sender_name}")

    def log(self, msg):
        if os.environ.get("GW_TEST_VERBOSE"):
            print(f"  [{self.name}] {msg}")

    def talk(self, seconds=1.0, hz=600):
        enc = opuslib.Encoder(RATE, 1, "voip")
        tx = self.node.start_talk(Target(talkgroup=self.tg), 1, RATE, 20)
        frames = frames_of(tone(hz, seconds * 1000, 0.3))
        for i in range(0, len(frames), 2):
            tx.send(pack([enc.encode(f.tobytes(), FRAME) for f in frames[i:i + 2]]))
            time.sleep(0.04)
        tx.end()

    def heard_level(self, sender) -> float:
        frames = self.audio.get(sender) or []
        return max((level_db(f) for f in frames), default=-120.0)


def expect(q, prefix, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            e = q.get(timeout=max(0.01, end - time.time()))
        except queue.Empty:
            break
        if e.startswith(prefix):
            return e
    raise AssertionError(f"no event {prefix!r}")


def wait_for(cond, timeout, what):
    end = time.time() + timeout
    while not cond():
        if time.time() > end:
            raise AssertionError("timeout: " + what)
        time.sleep(0.05)


def knows(a: MeshNode, b: MeshNode) -> bool:
    p = a.peer(b.id.node_id)
    return p is not None and p.online and p.prekey_public is not None


def make_gateway(server, name="Radio Gateway") -> Gateway:
    os.environ.update({"MESH_KEY": MESH, "TALKGROUP_NAME": TG_NAME, "TALKGROUP_KEY": TG_KEY, "SERVERS": server,
                       "GATEWAY_NAME": name, "LAN_DISCOVERY": "false", "UDP_PORT": "0", "AUDIO_BACKEND": "test",
                       "DATA_DIR": os.path.join(os.environ.get("TMPDIR", "/tmp"), f"gw-{os.getpid()}"),
                       "TX_LEAD_MS": "200", "RX_HANG_MS": "400"})
    gw = Gateway(Config.from_env())
    gw.start()
    return gw


def played_since(gw: Gateway, t0: float) -> list:
    return [f for t, f in list(gw.audio.played) if t >= t0]


def main():
    try:
        server = start_server()
    except Skip as e:
        print("SKIP:", e)
        return 0
    failures = 0
    gw = make_gateway(server)
    remote = Phone("Remote phone", servers=[server])
    wait_for(lambda: gw.node.udp is not None and gw.node.udp.port, 5, "gateway UDP")
    local = Phone("Local phone", statics=[("127.0.0.1", gw.node.udp.port)])
    try:
        wait_for(lambda: knows(remote.node, gw.node) and knows(gw.node, remote.node), 15, "gateway <-> remote phone")
        wait_for(lambda: knows(local.node, gw.node), 15, "local phone <-> gateway")
        wait_for(lambda: knows(remote.node, local.node) and knows(local.node, remote.node), 20,
                 "local and remote phones through the gateway relay")

        def check(name, fn):
            nonlocal failures
            t0 = time.time()
            try:
                fn()
                print(f"PASS {name} ({(time.time() - t0) * 1000:.0f} ms)")
            except Exception as e:
                failures += 1
                print(f"FAIL {name}: {e!r}")

        def mesh_to_radio():
            t0 = time.monotonic()
            remote.talk(1.2, 600)
            wait_for(lambda: not gw.player.active and time.monotonic() - t0 > 1.5, 6, "radio TX done")
            out = played_since(gw, t0)
            loud = [f for f in out if level_db(f) > -30]
            assert len(loud) >= 40, f"only {len(loud)} loud frames played to the radio"
            first = next(i for i, f in enumerate(out) if level_db(f) > -60)
            lead = out[first:first + 8]
            # the lead-in tone (1 kHz, quiet) comes before the voice (600 Hz, louder)
            assert -40 < level_db(lead[2]) < -20, f"lead-in level {level_db(lead[2]):.1f}"
            assert max(level_db(f) for f in out) > -15, "voice too quiet"

        def radio_to_mesh():
            time.sleep(1.0)  # past the TX guard
            for f in frames_of(tone(800, 1500, 0.3)):
                gw.audio.inject.put(f)
            expect(remote.events, "RX Radio Gateway")
            expect(remote.events, "END Radio Gateway", 6)
            expect(local.events, "RX Radio Gateway")
            expect(local.events, "END Radio Gateway", 6)
            assert remote.heard_level("Radio Gateway") > -20, "remote phone didn't hear the radio"
            assert local.heard_level("Radio Gateway") > -20, "local phone didn't hear the radio"
            # pre-roll: the start of the radio audio arrives too (> 1.4 s of 1.5 s)
            n = len(remote.audio["Radio Gateway"])
            assert n >= 70, f"only {n} frames of 75 arrived"

        def relay_local_to_remote():
            t0 = time.monotonic()
            local.talk(1.0, 500)
            expect(remote.events, "RX Local phone")
            expect(remote.events, "END Local phone", 6)
            assert remote.heard_level("Local phone") > -20, "relayed audio missing"
            wait_for(lambda: not gw.player.active and time.monotonic() - t0 > 1.2, 6, "radio TX done")
            assert sum(1 for f in played_since(gw, t0) if level_db(f) > -30) >= 30, "not played on the radio"

        def half_duplex():
            # radio audio while the gateway transmits must not be sent back to the mesh
            while not remote.events.empty():
                remote.events.get()
            th = threading.Thread(target=remote.talk, args=(1.5, 600))
            th.start()
            wait_for(lambda: gw.player.active, 4, "radio keyed")
            for f in frames_of(tone(700, 1000, 0.3)):
                gw.audio.inject.put(f)
            th.join()
            time.sleep(1.0)
            evs = []
            while not remote.events.empty():
                evs.append(remote.events.get())
            assert not any(e == "RX Radio Gateway" for e in evs), f"gateway heard itself: {evs}"

        def status():
            s = gw.status()
            assert s["name"] == "Radio Gateway" and s["talkgroup"] == TG_NAME, s
            assert s["server"], s
            names = {p["name"]: p for p in s["peers"]}
            assert names["Local phone"]["route"] == "Local network (direct)", names
            assert names["Remote phone"]["route"].startswith("Through server"), names

        check("mesh_to_radio", mesh_to_radio)
        check("radio_to_mesh", radio_to_mesh)
        check("relay_local_to_remote", relay_local_to_remote)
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
