"""The gateway's web controller on the LAN.

- /               the dashboard (gateway, radio, rig control, TNC, peers)
- /panel          the radio's own front panel (its live screen, every key, PTT, listen, zone and channel),
                  proxied from the radio. The radio only takes keys and PTT from the computer it's plugged into;
                  the gateway is that computer, so the panel works from any browser on the LAN.
- /ws             the radio's web control WebSocket, shared: the radio takes one client, the gateway holds that one
                  connection and fans it out to every open panel
- radio paths     /status, /keys.json, /radio.svg, /mic.svg, /api/... proxied to the radio
- /gateway/api/*  the dashboard's API

Access: a password (WEB_PASSWORD, or one generated into DATA_DIR/web_password and logged), a session cookie, and
only from WEB_ALLOW_NETS (private addresses and NetBird by default).
"""
from __future__ import annotations

import gzip
import hmac
import http.client
import ipaddress
import json
import logging
import os
import queue
import secrets
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import codeplug, debuglink, ws

log = logging.getLogger("gateway.web")

STATIC = os.path.join(os.path.dirname(__file__), "static")
SESSION_DAYS = 30
DEFAULT_ALLOW = "127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,169.254.0.0/16,::1/128,fc00::/7,fe80::/10"


def parse_nets(text: str) -> list:
    out = []
    for p in (text or "").replace(";", ",").split(","):
        p = p.strip()
        if p and p.lower() not in ("any", "all"):
            out.append(ipaddress.ip_network(p, strict=False))
        elif p:
            return []
    return out


def allowed(nets: list, addr: str) -> bool:
    if not nets:
        return True
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return any(ip in n for n in nets)


class Browser:
    def __init__(self, sock: socket.socket, who: str):
        self.sock, self.who = sock, who
        self.q: queue.Queue = queue.Queue(maxsize=2000)
        self.screen = False
        self.audio = False
        self.held: set = set()
        self.alive = True

    def send(self, op: int, data: bytes):
        if not self.alive:
            return
        try:
            self.q.put_nowait(ws.frame(op, data))
        except queue.Full:
            self.close()

    def writer(self):
        while self.alive:
            try:
                b = self.q.get(timeout=1)
            except queue.Empty:
                continue
            try:
                self.sock.sendall(b)
            except OSError:
                self.close()

    def close(self):
        if self.alive:
            self.alive = False
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class PanelHub:
    """One web control connection to the radio, shared by every browser."""

    def __init__(self, gw, port: int):
        self.gw = gw
        self.port = port
        self.lock = threading.RLock()
        self.browsers: list = []
        self.sock: socket.socket | None = None
        self.hello: bytes | None = None
        self.status: bytes | None = None
        self.idle_since = 0.0
        self.error = ""
        threading.Thread(target=self._idle_closer, daemon=True).start()

    def _radio_ip(self):
        return self.gw.link.radio_ip if self.gw.link.state == "up" else None

    def ensure(self) -> bool:
        with self.lock:
            if self.sock is not None:
                return True
            ip = self._radio_ip()
            if not ip:
                self.error = "radio not connected"
                return False
            try:
                s = ws.client_connect(ip, self.port)
            except OSError as e:
                self.error = str(e)
                log.info("radio web control: %s", e)
                return False
            self.sock, self.hello, self.status, self.error = s, None, None, ""
            threading.Thread(target=self._reader, args=(s,), name="panel-radio", daemon=True).start()
            if any(b.screen for b in self.browsers):
                self._to_radio("s1")
            if any(b.audio for b in self.browsers):
                self._to_radio("a1")
            return True

    def _to_radio(self, text: str):
        s = self.sock
        if s is None:
            return
        try:
            s.sendall(ws.frame(ws.TEXT, text.encode(), mask=True))
        except OSError:
            self._radio_closed(s)

    def command(self, text: str) -> bool:
        """A request from the dashboard (select / step), on the shared connection."""
        with self.lock:
            if not self.ensure():
                return False
            self.idle_since = time.monotonic()
            self._to_radio(text)
            return True

    def _reader(self, s: socket.socket):
        try:
            while True:
                op, data = ws.read_frame(s)
                if op == ws.PING:
                    s.sendall(ws.frame(ws.PONG, data, mask=True))
                elif op == ws.CLOSE:
                    break
                elif op == ws.TEXT:
                    if data.startswith(b'{"hello"'):
                        self.hello = data
                    elif not data.startswith(b'{"err"') and not data.startswith(b'{"gps"'):
                        self.status = data
                    for b in list(self.browsers):
                        b.send(ws.TEXT, data)
                elif op == ws.BINARY and data:
                    kind = data[:1]
                    for b in list(self.browsers):
                        if (kind == b"S" and b.screen) or (kind == b"A" and b.audio):
                            b.send(ws.BINARY, data)
        except (OSError, ConnectionError):
            pass
        self._radio_closed(s)

    def _radio_closed(self, s):
        with self.lock:
            if self.sock is not s:
                return
            self.sock = None
            try:
                s.close()
            except OSError:
                pass
            for b in list(self.browsers):   # the page reconnects by itself
                b.close()

    def attach(self, b: Browser):
        with self.lock:
            self.browsers.append(b)
            ok = self.ensure()
            if not ok:
                b.send(ws.TEXT, json.dumps({"err": 503, "msg": self.error}).encode())
                b.send(ws.CLOSE, b"\x03\xf3")
                return False
            if self.hello:
                b.send(ws.TEXT, self.hello)
            if self.status:
                b.send(ws.TEXT, self.status)
            return True

    def from_browser(self, b: Browser, text: str):
        with self.lock:
            if text == "s1":
                b.screen = True
                self._to_radio("s1")          # every row again (the new viewer needs them all)
                return
            if text == "s0":
                b.screen = False
                if not any(x.screen for x in self.browsers):
                    self._to_radio("s0")
                return
            if text in ("a1", "a0"):
                was = any(x.audio for x in self.browsers)
                b.audio = text == "a1"
                now = any(x.audio for x in self.browsers)
                if now != was:
                    self._to_radio("a1" if now else "a0")
                return
            if len(text) > 1 and text[0] in "du" and text[1:].isdigit():
                (b.held.add if text[0] == "d" else b.held.discard)(text[1:])
            self._to_radio(text)

    def detach(self, b: Browser):
        with self.lock:
            b.close()
            if b in self.browsers:
                self.browsers.remove(b)
            for bit in sorted(b.held):        # a page closed with a key held: let go of it
                self._to_radio("u" + bit)
            b.held.clear()
            if not any(x.screen for x in self.browsers):
                self._to_radio("s0")
            if not any(x.audio for x in self.browsers):
                self._to_radio("a0")
            if not self.browsers:
                self.idle_since = time.monotonic()

    def _idle_closer(self):
        while True:
            time.sleep(5)
            with self.lock:
                if self.sock is not None and not self.browsers and time.monotonic() - self.idle_since > 20:
                    s, self.sock = self.sock, None
                    try:
                        s.sendall(ws.frame(ws.CLOSE, b"\x03\xe8", mask=True))
                        s.close()
                    except OSError:
                        pass

    def drop(self):
        with self.lock:
            if self.sock is not None:
                self._radio_closed(self.sock)


class WebServer:
    def __init__(self, gw, cfg):
        self.gw, self.cfg = gw, cfg
        self.nets = parse_nets(cfg.web_allow_nets)
        self.password = self._password()
        self.sessions: dict = {}
        self.hub = PanelHub(gw, cfg.radio_http_port)
        self.fail_at: dict = {}
        self._rig_cache = (0.0, {})
        self._radio_cache = (0.0, {})
        self.cp: dict | None = None          # decoded codeplug
        self.cp_meta = {"state": "not loaded", "error": "", "loaded_at": 0, "edit": None}
        self.cp_lock = threading.Lock()

    def _password(self) -> str:
        if self.cfg.web_password:
            return self.cfg.web_password
        path = os.path.join(self.cfg.data_dir, "web_password")
        try:
            with open(path) as f:
                p = f.read().strip()
            if p:
                log.info("web controller password: in %s (set WEB_PASSWORD to choose one)", path)
                return p
        except OSError:
            pass
        p = secrets.token_urlsafe(9)
        try:
            os.makedirs(self.cfg.data_dir, exist_ok=True)
            with open(path, "w") as f:
                f.write(p + "\n")
            os.chmod(path, 0o600)
        except OSError:
            pass
        log.warning("web controller password: %s (generated, saved in %s; set WEB_PASSWORD to choose one)", p, path)
        return p

    def start(self):
        host, _, port = self.cfg.web_listen.rpartition(":")
        server = self

        class Handler(_Handler):
            srv = server

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                # a browser going away mid-request is normal; anything else goes to the debug log
                import traceback
                log.debug("web: %s: %s", client_address[0], traceback.format_exc().strip().splitlines()[-1])

        httpd = Server((host or "0.0.0.0", int(port)), Handler)
        self.httpd = httpd
        threading.Thread(target=httpd.serve_forever, name="web", daemon=True).start()
        log.info("web controller on http://%s:%d/ (from %s)", host or "<this host>", httpd.server_address[1],
                 self.cfg.web_allow_nets or "any address")

    # ---------------------------------------------------------------- sessions
    def new_session(self) -> str:
        sid = secrets.token_urlsafe(24)
        self.sessions[sid] = time.time() + SESSION_DAYS * 86400
        return sid

    def session_ok(self, cookie: str | None) -> bool:
        if not cookie:
            return False
        for part in cookie.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "gwsid":
                exp = self.sessions.get(v)
                return exp is not None and exp > time.time()
        return False

    def radio_busy(self) -> bool:
        """The radio is transmitting or receiving for the gateway: polls wait (cached values are served)."""
        return self.gw.player.active or self.gw.rx.open

    def radio_settings(self, fresh: bool = False) -> dict:
        at, st = self._radio_cache
        if fresh or (time.time() - at > 3.0 and not (self.radio_busy() and st)):
            dl = self.gw.dl if self.gw.link.state == "up" else None
            if dl is None:
                st = {"ok": False, "error": "radio not connected"}
            else:
                try:
                    st = dict(debuglink.radio_settings(dl), ok=True)
                    st["hotspot"] = debuglink.hotspot_state(dl)
                    self.gw.hotspot = st["hotspot"]
                except (OSError, debuglink.DebugLinkError) as e:
                    st = {"ok": False, "error": f"radio debug link: {e}"}
            self._radio_cache = (time.time(), st)
        return st

    # ---------------------------------------------------------------- codeplug
    def _radio_status(self) -> dict:
        """The radio's /status, fetched at most every 2 s (and not while it's busy) and shared by every caller."""
        at, st = getattr(self, "_status_cache", (0.0, {}))
        if time.time() - at < 2.0 or (self.radio_busy() and st):
            return st
        st = self._fetch_status()
        self._status_cache = (time.time(), st)
        return st

    def _fetch_status(self) -> dict:
        ip = self.gw.link.radio_ip if self.gw.link.state == "up" else None
        if not ip:
            return {}
        try:
            c = http.client.HTTPConnection(ip, self.cfg.radio_http_port, timeout=3)
            c.request("GET", "/status", headers={"Host": ip})
            r = c.getresponse()
            data = r.read()
            c.close()
            return json.loads(data) if r.status == 200 else {}
        except (OSError, ValueError):
            return {}

    def load_codeplug(self):
        """Reads codeplug.bin from the radio by TFTP and decodes the zones and channels (a few seconds)."""
        if not self.cp_lock.acquire(blocking=False):
            return
        try:
            ip = self.gw.link.radio_ip if self.gw.link.state == "up" else None
            if not ip:
                self.cp_meta.update(state="error", error="radio not connected")
                return
            self.cp_meta.update(state="loading", error="")
            edit = self._radio_status().get("codeplug")
            t0 = time.time()
            img = codeplug.tftp_read(ip, "codeplug.bin", self.cfg.radio_tftp_port)
            cp = codeplug.parse(img)
            self.cp = cp
            self.cp_meta.update(state="loaded", loaded_at=time.time(), edit=edit, error="",
                                bytes=len(img), seconds=round(time.time() - t0, 1))
            log.info("codeplug read from the radio: %d zones, %d channels (%.1f s)", len(cp["zones"]),
                     cp["channel_count"], time.time() - t0)
        except (OSError, ValueError, TimeoutError) as e:
            self.cp_meta.update(state="error", error=f"reading the codeplug: {e}")
            log.warning("codeplug: %s", e)
        finally:
            self.cp_lock.release()

    def codeplug_view(self, reload: bool = False) -> dict:
        st0 = self.cp_meta["state"]
        retry = st0 == "not loaded" or (st0 == "error" and time.time() - self.cp_meta.get("attempt_at", 0) > 60)
        if reload or (self.cp is None and retry):
            self.cp_meta["attempt_at"] = time.time()
            threading.Thread(target=self.load_codeplug, daemon=True).start()
        elif self.cp is not None and time.time() - self.cp_meta.get("checked", 0) > 15:
            # the radio counts codeplug edits: read it again when it changed (CPS write, zone edits on the radio)
            self.cp_meta["checked"] = time.time()
            edit = self._radio_status().get("codeplug")
            if edit is not None and self.cp_meta.get("edit") is not None and edit != self.cp_meta["edit"]:
                threading.Thread(target=self.load_codeplug, daemon=True).start()
        st = self._radio_status() if self.cp is not None else {}
        return {"meta": self.cp_meta, "codeplug": self.cp,
                "current": {"zone": st.get("zone"), "pos": st.get("pos"), "vfo": st.get("vfo")}}

    def select_channel(self, zone: int, pos: int) -> str:
        """The radio core's own channel selection (leaves the VFO): over the shared web control connection, else
        the debug link."""
        if self.hub.command(f"select?zone={zone}&pos={pos}"):
            return "ok"
        dl = self.gw.dl if self.gw.link.state == "up" else None
        if dl is None:
            raise ConnectionError("radio not connected")
        dl.radio_raw(debuglink.RADIO_OP_VFO, b"\x00")
        dl.radio_raw(debuglink.RADIO_OP_ZONE, struct.pack("<H", zone))
        dl.radio_raw(debuglink.RADIO_OP_ZONE_POS, struct.pack("<H", pos))
        return "ok (debug link)"

    def rig_status(self) -> dict:
        at, st = self._rig_cache
        if time.time() - at > 3.0 and not (self.radio_busy() and st):
            st = self.gw.rig.get() if self.gw.link.state == "up" else {"ok": False, "error": "radio not connected"}
            self._rig_cache = (time.time(), st)
        return st


class _Handler(BaseHTTPRequestHandler):
    srv: WebServer = None
    protocol_version = "HTTP/1.1"
    server_version = "MeshPTTGateway"

    def log_message(self, fmt, *a):
        log.debug("%s %s", self.client_address[0], fmt % a)

    # ---------------------------------------------------------------- helpers
    def _send(self, code: int, body: bytes = b"", ctype: str = "text/plain; charset=utf-8", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _guard(self) -> bool:
        """Source address and login. True: go on."""
        if not allowed(self.srv.nets, self.client_address[0]):
            self._send(403, b"Not from this network (WEB_ALLOW_NETS)\n")
            return False
        if self.srv.session_ok(self.headers.get("Cookie")):
            return True
        path = urlsplit(self.path).path
        if self.command == "GET" and not path.startswith(("/gateway/api", "/ws", "/api/")) and "." not in path:
            self._send(302, b"", headers={"Location": "/login?next=" + path})
        else:
            self._json({"error": "login required"}, 401)
        return False

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        return urlsplit(origin).netloc == self.headers.get("Host", "")

    def _static(self, name: str, ctype: str = "text/html; charset=utf-8"):
        with open(os.path.join(STATIC, name), "rb") as f:
            self._send(200, f.read(), ctype)

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(min(n, 65536)) if n else b""

    # ---------------------------------------------------------------- routes
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/healthz":
            return self._send(200, b"ok\n")
        if path == "/login":
            if not allowed(self.srv.nets, self.client_address[0]):
                return self._send(403, b"Not from this network (WEB_ALLOW_NETS)\n")
            return self._static("login.html")
        if not self._guard():
            return
        if path == "/":
            return self._static("index.html")
        if path == "/logout":
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == "gwsid":
                    self.srv.sessions.pop(v, None)
            return self._send(302, b"", headers={"Location": "/login",
                                                 "Set-Cookie": "gwsid=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"})
        if path == "/ws":
            return self._websocket()
        if path == "/gateway/api/status":
            return self._json(self._status())
        if path == "/gateway/api/radio":
            return self._json(self.srv.radio_settings())
        if path == "/gateway/api/codeplug":
            q = parse_qs(urlsplit(self.path).query)
            return self._json(self.srv.codeplug_view(reload=bool(q.get("reload"))))
        if path == "/gateway/api/tnc":
            after = int((parse_qs(urlsplit(self.path).query).get("after") or ["0"])[0] or 0)
            return self._json({"packets": self.srv.gw.tnc.since(after)})
        return self._proxy(path)

    def do_POST(self):
        path = urlsplit(self.path).path
        body = self._body()          # always read, so a refused request leaves nothing on a kept-alive connection
        if path == "/login":
            return self._login(body)
        if not self._guard():
            return
        if not self._same_origin() or self.headers.get("X-Gateway") != "1":
            return self._json({"error": "cross-site request refused"}, 403)
        try:
            req = json.loads(body or b"{}")
        except ValueError:
            return self._json({"error": "bad JSON"}, 400)
        gw = self.srv.gw
        try:
            if path == "/gateway/api/bridge":
                if "tx" in req:
                    gw.bridge_tx = bool(req["tx"])
                if "rx" in req:
                    gw.bridge_rx = bool(req["rx"])
                logging.getLogger("gateway").info("bridge set from the web: mesh->radio %s, radio->mesh %s",
                                                  "on" if gw.bridge_tx else "off", "on" if gw.bridge_rx else "off")
                return self._json({"tx": gw.bridge_tx, "rx": gw.bridge_rx})
            if path == "/gateway/api/queue":
                n = 0
                if req.get("clear"):
                    n = gw.player.clear("the gateway's operator cleared the transmit queue")
                    logging.getLogger("gateway").info("transmit queue cleared from the web (%d message(s))", n)
                return self._json({"dropped": n, "queue": gw.player.waiting()})
            if path == "/gateway/api/rig":
                out = {}
                if "freq_mhz" in req:
                    out["freq"] = gw.rig.set_freq(round(float(req["freq_mhz"]) * 1e6))
                if "mode" in req:
                    out["mode"] = gw.rig.set_mode(str(req["mode"]).upper(), int(req.get("passband") or 0))
                self.srv._rig_cache = (0.0, {})
                bad = [v for v in out.values() if v != "RPRT 0"]
                return self._json({"result": out, "ok": not bad}, 200 if not bad else 409)
            if path == "/gateway/api/radio":
                cmd = None
                if "zone" in req:
                    z, p = int(req["zone"]), int(req.get("pos", 0))
                    if z < 0 or p < 0:
                        return self._json({"error": "zone and pos are 0-based"}, 400)
                    how = self.srv.select_channel(z, p)
                    logging.getLogger("gateway").info("channel selected from the web: zone %d, position %d", z, p)
                    return self._json({"ok": True, "via": how})
                if "step_channel" in req:
                    cmd = f"step?channel={int(req['step_channel'])}"
                elif "step_zone" in req:
                    cmd = f"step?zone={int(req['step_zone'])}"
                if cmd is not None:
                    if not self.srv.hub.command(cmd):
                        return self._json({"error": self.srv.hub.error or "radio not connected"}, 503)
                    return self._json({"ok": True})
                return self._radio_settings_post(req)
            if path == "/gateway/api/tnc":
                if "enabled" in req:
                    gw.tnc.set_enabled(bool(req["enabled"]))
                if req.get("send"):
                    gw.tnc.send_tnc2(str(req["send"]))
                return self._json({"ok": True, "enabled": gw.tnc.enabled})
        except (ValueError, ConnectionError, OSError, debuglink.DebugLinkError) as e:
            return self._json({"error": str(e)}, 409)
        return self._json({"error": "not found"}, 404)

    def _radio_settings_post(self, req: dict):
        """DMR mode / color code / timeslot / talkgroup, VFO, power and volume over the radio's debug link."""
        gw = self.srv.gw
        dl = gw.dl if gw.link.state == "up" else None
        if dl is None:
            return self._json({"error": "radio not connected"}, 503)
        done = []
        try:
            if req.get("hotspot_exit"):
                gw.leave_hotspot()
                done.append("left MMDVM hotspot mode")
            if req.get("vfo_copy"):
                dl.radio_raw(debuglink.RADIO_OP_VFO_COPY)
                done.append("channel copied to the VFO")
            if "vfo" in req:
                dl.radio_raw(debuglink.RADIO_OP_VFO, bytes([1 if req["vfo"] else 0]))
                done.append("VFO " + ("on" if req["vfo"] else "off"))
            keys = ("mode", "color_code", "timeslot", "talkgroup")
            if any(req.get(k) not in (None, "") for k in keys):
                tg = req.get("talkgroup")
                debuglink.set_dmr(dl, mode=req.get("mode") or None,
                                  color_code=None if req.get("color_code") in (None, "") else int(req["color_code"]),
                                  timeslot=None if req.get("timeslot") in (None, "") else int(req["timeslot"]),
                                  talkgroup=None if tg in (None, "") else int(tg), private=bool(req.get("private")))
                done.append("DMR settings")
            if req.get("target_clear"):
                dl.radio_raw(debuglink.RADIO_OP_DMR_TARGET_CLEAR)
                done.append("back to the channel's talk target")
            if req.get("call_back"):
                dl.radio_raw(debuglink.RADIO_OP_DMR_CALL_BACK)
                done.append("talk target: the last caller")
            if "power_step" in req:
                dl.radio_raw(debuglink.RADIO_OP_POWER, int(req["power_step"]).to_bytes(1, "little", signed=True))
                done.append("power")
            if "volume" in req:
                v = req["volume"]
                step = 0xFF if v in ("knob", None) else max(0, min(16, int(v)))
                dl.radio_raw(debuglink.RADIO_OP_VOLUME, bytes([step]))
                done.append("volume")
        except debuglink.DebugLinkError as e:
            why = str(e)
            hint = {"refused": " (the radio is in MMDVM hotspot mode: leave it first)" if gw.hotspot.get("active") else
                               " (the radio refused it now: transmitting, or not possible on this channel; the VFO "
                               "takes mode changes only if it has both FM and DMR)",
                    "unavailable": " (not in this radio's firmware)"}.get(why, "")
            return self._json({"error": f"radio: {why}{hint}", "done": done}, 409)
        if not done:
            return self._json({"error": "nothing to change"}, 400)
        time.sleep(0.15)
        logging.getLogger("gateway").info("radio set from the web: %s", ", ".join(done))
        return self._json({"ok": True, "done": done, "radio": self.srv.radio_settings(fresh=True)})

    def _login(self, body: bytes):
        ip = self.client_address[0]
        if not allowed(self.srv.nets, ip):
            return self._send(403, b"Not from this network (WEB_ALLOW_NETS)\n")
        form = parse_qs(body.decode("utf-8", "replace"))
        pw = (form.get("password") or [""])[0]
        nxt = (form.get("next") or ["/"])[0]
        if not nxt.startswith("/") or nxt.startswith("//"):
            nxt = "/"
        if time.time() - self.srv.fail_at.get(ip, 0) < 1:
            time.sleep(1)
        if hmac.compare_digest(pw.encode(), self.srv.password.encode()):
            sid = self.srv.new_session()
            log.info("web login from %s", ip)
            return self._send(302, b"", headers={"Location": nxt, "Set-Cookie":
                              f"gwsid={sid}; Path=/; Max-Age={SESSION_DAYS * 86400}; HttpOnly; SameSite=Strict"})
        self.srv.fail_at[ip] = time.time()
        log.warning("web login failed from %s", ip)
        self._send(302, b"", headers={"Location": "/login?bad=1&next=" + nxt})

    def _status(self) -> dict:
        gw = self.srv.gw
        tnc = gw.tnc
        return {
            "gateway": gw.status(),
            "bridge": {"tx": gw.bridge_tx, "rx": gw.bridge_rx},
            "rig": self.srv.rig_status(),
            "tnc": {"enabled": tnc.enabled, "connected": tnc.connected, "error": tnc.error,
                    "frames_in": tnc.frames_in, "frames_out": tnc.frames_out,
                    "lan_clients": len(tnc.lan_clients), "lan_listen": self.srv.cfg.kiss_listen},
            "panel": {"viewers": len(self.srv.hub.browsers), "connected": self.srv.hub.sock is not None,
                      "error": self.srv.hub.error},
        }

    # ---------------------------------------------------------------- the shared web control socket
    def _websocket(self):
        key = self.headers.get("Sec-WebSocket-Key")
        if not key or "websocket" not in (self.headers.get("Upgrade") or "").lower():
            return self._send(400, b"WebSocket expected\n")
        if not self._same_origin():
            return self._send(403, b"cross-site WebSocket refused\n")
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", ws.accept_key(key))
        self.end_headers()
        self.wfile.flush()
        sock = self.connection
        sock.settimeout(None)
        b = Browser(sock, self.client_address[0])
        threading.Thread(target=b.writer, daemon=True).start()
        hub = self.srv.hub
        if hub.attach(b):
            try:
                while b.alive:
                    op, data = ws.read_frame(sock, 4096)
                    if op == ws.CLOSE:
                        break
                    if op == ws.PING:
                        b.send(ws.PONG, data)
                    elif op == ws.TEXT:
                        hub.from_browser(b, data.decode("utf-8", "replace").strip())
            except (OSError, ConnectionError):
                pass
        hub.detach(b)
        time.sleep(0.2)
        self.close_connection = True

    # ---------------------------------------------------------------- the radio's own pages
    def _proxy(self, path: str):
        gw = self.srv.gw
        ip = gw.link.radio_ip if gw.link.state == "up" else None
        if not ip:
            return self._send(503, b"<!doctype html><title>Radio not connected</title><body style='font:16px "
                              b"sans-serif;background:#111;color:#ddd;padding:2em'>The radio isn't connected to the "
                              b"gateway yet. <a style='color:#6cf' href='/'>Gateway</a></body>",
                              "text/html; charset=utf-8")
        if path == "/status" and self.command == "GET":
            st = self.srv._radio_status()      # one shared, cached fetch for every open page
            if st:
                return self._send(200, json.dumps(st).encode(), "application/json")
        target = "/" if path == "/panel" else self.path
        try:
            c = http.client.HTTPConnection(ip, self.srv.cfg.radio_http_port, timeout=15)
            c.request("GET" if self.command == "GET" else "HEAD", target, headers={"Host": ip})
            r = c.getresponse()
            body = r.read()
            c.close()
        except OSError as e:
            return self._send(502, f"Radio web server: {e}\n".encode())
        ctype = r.getheader("Content-Type") or "application/octet-stream"
        enc = r.getheader("Content-Encoding")
        if path == "/panel" and "html" in ctype:
            html = gzip.decompress(body) if enc == "gzip" else body
            nav = (b"<a href='/' style='position:fixed;top:6px;right:8px;z-index:99;font:13px sans-serif;"
                   b"color:#9cf;background:#0008;padding:4px 8px;border-radius:6px;text-decoration:none'>"
                   b"&#8592; Gateway</a>")
            i = html.lower().rfind(b"</body>")
            html = html[:i] + nav + html[i:] if i >= 0 else html + nav
            return self._send(r.status, html, ctype)
        headers = {"Content-Encoding": enc} if enc else {}
        self._send(r.status, body, ctype, headers)
