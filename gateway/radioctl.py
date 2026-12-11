"""The radio's TCP control services on its USB link (RadioFoundry docs/spec/tcp-services.md):
rigctld (port 4532: frequency, mode, signal) and the KISS TNC (port 8001: APRS packets both ways), with the
TNC re-published on the LAN as a KISS-over-TCP server for APRS programs."""
from __future__ import annotations

import collections
import ipaddress
import logging
import socket
import threading
import time

from . import ax25

log = logging.getLogger("gateway.radioctl")


class Rig:
    """A rigctld client (one connection, reopened as needed)."""

    def __init__(self, port: int = 4532):
        self.port = port
        self.ip: str | None = None
        self.sock: socket.socket | None = None
        self.lock = threading.Lock()

    def set_radio(self, ip: str | None):
        with self.lock:
            self.ip = ip
            self._close()

    def _close(self):
        # the file wrapper too: a socket with an open makefile() isn't really closed
        f = getattr(self, "f", None)
        if f is not None:
            try:
                f.close()
            except OSError:
                pass
            self.f = None
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    def _cmd(self, line: str, lines: int = 1) -> list:
        if not self.ip:
            raise ConnectionError("radio not connected")
        for attempt in (0, 1):
            try:
                if self.sock is None:
                    self.sock = socket.create_connection((self.ip, self.port), timeout=2)
                    self.f = self.sock.makefile("r", encoding="ascii", errors="replace", newline="\n")
                self.sock.sendall((line + "\n").encode())
                out = []
                for _ in range(lines):
                    s = self.f.readline()
                    if not s:
                        raise ConnectionError("rigctld closed")
                    out.append(s.strip())
                return out
            except OSError:
                self._close()
                if attempt:
                    raise
        return []

    def get(self) -> dict:
        with self.lock:
            try:
                return self._get()
            finally:
                self._close()          # don't hold one of the radio's 4 TCP connections between polls

    def _get(self) -> dict:
        if True:
            st = {}
            try:
                st["freq_hz"] = int(float(self._cmd("f")[0]))
                mode, pb = self._cmd("m", 2)
                st["mode"], st["passband"] = mode, int(pb) if pb.lstrip("-").isdigit() else pb
                st["dcd"] = self._cmd("\\get_dcd")[0] == "1"
                s = self._cmd("l STRENGTH")[0]
                st["strength_db_over_s9"] = int(s) if s.lstrip("-").isdigit() else None
                st["ok"] = True
            except (OSError, ValueError, IndexError) as e:
                st = {"ok": False, "error": str(e)}
            return st

    def set_freq(self, hz: int) -> str:
        with self.lock:
            try:
                return self._cmd(f"F {int(hz)}")[0]
            finally:
                self._close()

    def set_mode(self, mode: str, passband: int = 0) -> str:
        with self.lock:
            try:
                return self._cmd(f"M {mode} {int(passband)}")[0]
            finally:
                self._close()


class Tnc:
    """KISS client to the radio's TNC (one client at a time on the radio: a new one replaces the old), with
    a packet log and fan-out to LAN KISS clients."""

    def __init__(self, port: int = 8001, enabled: bool = True):
        self.port = port
        self.enabled = enabled
        self.ip: str | None = None
        self.sock: socket.socket | None = None
        self.lock = threading.Lock()
        self.packets = collections.deque(maxlen=300)   # {"id","t","dir","text"}
        self.next_id = 1
        self.connected = False
        self.error = ""
        self.lan_clients: list = []
        self.frames_in = self.frames_out = 0
        threading.Thread(target=self._run, name="tnc", daemon=True).start()

    def set_radio(self, ip: str | None):
        self.ip = ip
        self._drop()

    def set_enabled(self, on: bool):
        self.enabled = on
        if not on:
            self._drop()

    def _drop(self):
        s = self.sock
        self.sock = None
        if s:
            try:
                s.close()
            except OSError:
                pass

    def _log(self, direction: str, text: str):
        with self.lock:
            self.packets.append({"id": self.next_id, "t": time.time(), "dir": direction, "text": text})
            self.next_id += 1

    def _run(self):
        while True:
            if not (self.enabled and self.ip):
                self.connected = False
                time.sleep(1)
                continue
            try:
                s = socket.create_connection((self.ip, self.port), timeout=5)
                s.settimeout(1)
                self.sock = s
                self.connected, self.error = True, ""
                log.info("TNC: connected to the radio's KISS port")
                dec = ax25.KissDecoder()
                while self.sock is s:
                    try:
                        data = s.recv(4096)
                    except socket.timeout:
                        continue
                    if not data:
                        break
                    for typ, frame in dec.feed(data):
                        if typ & 0x0F != 0:
                            continue
                        self.frames_in += 1
                        text = ax25.ax25_to_tnc2(frame)
                        self._log("rx", text if text else "(non-UI frame, %d bytes)" % len(frame))
                        self._to_lan(ax25.kiss_encode(frame))
            except OSError as e:
                self.error = str(e)
            self.connected = False
            self._drop()
            time.sleep(3)

    def send_frame(self, frame: bytes, source: str = "web"):
        s = self.sock
        if s is None:
            raise ConnectionError("TNC not connected (is KISS on USB on in the radio's APRS menu?)")
        s.sendall(ax25.kiss_encode(frame))
        self.frames_out += 1
        text = ax25.ax25_to_tnc2(frame)
        self._log("tx", (text or "(frame)") + ("" if source == "web" else f"  [from {source}]"))

    def send_tnc2(self, line: str):
        self.send_frame(ax25.tnc2_to_ax25(line.strip()))

    def since(self, after: int) -> list:
        with self.lock:
            return [p for p in self.packets if p["id"] > after]

    # ---------------------------------------------------------------- LAN KISS server
    def _to_lan(self, kiss: bytes):
        for c in list(self.lan_clients):
            try:
                c.sendall(kiss)
            except OSError:
                self._lan_drop(c)

    def _lan_drop(self, c):
        if c in self.lan_clients:
            self.lan_clients.remove(c)
        try:
            c.close()
        except OSError:
            pass

    def serve_lan(self, listen: str, allowed):
        host, _, port = listen.rpartition(":")
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((host or "0.0.0.0", int(port)))
        srv.listen(8)
        log.info("KISS TNC for APRS programs on %s (from %s)", listen, ", ".join(str(n) for n in allowed) or "any")

        def accept():
            while True:
                c, addr = srv.accept()
                if allowed and not any(ipaddress.ip_address(addr[0]) in n for n in allowed):
                    c.close()
                    continue
                self.lan_clients.append(c)
                log.info("KISS client %s connected", addr[0])
                threading.Thread(target=self._lan_client, args=(c, addr[0]), daemon=True).start()
        threading.Thread(target=accept, name="kiss-lan", daemon=True).start()
        self.lan_port = srv.getsockname()[1]
        return srv

    def _lan_client(self, c, who):
        dec = ax25.KissDecoder()
        try:
            while True:
                data = c.recv(4096)
                if not data:
                    break
                for typ, frame in dec.feed(data):
                    if typ & 0x0F == 0 and (typ >> 4) == 0:
                        try:
                            self.send_frame(frame, who)
                        except (OSError, ConnectionError) as e:
                            log.info("KISS client %s: %s", who, e)
        except OSError:
            pass
        self._lan_drop(c)
        log.info("KISS client %s disconnected", who)
