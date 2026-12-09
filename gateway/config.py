"""Gateway settings, all from environment variables (normally a .env file)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field


def _env(k: str, default: str = "") -> str:
    v = os.environ.get(k)
    return v.strip() if v is not None and v.strip() != "" else default


def _bool(k: str, default: bool) -> bool:
    v = _env(k, "")
    if not v:
        return default
    return v.lower() in ("1", "true", "yes", "on")


def _float(k: str, default: float) -> float:
    v = _env(k, "")
    try:
        return float(v) if v else default
    except ValueError:
        raise SystemExit(f"{k}: {v!r} is not a number")


def split_list(s: str) -> list:
    """Comma/semicolon/space/newline separated, optionally quoted or bracketed."""
    out = []
    for p in re.split(r"[,\s;]+", s or ""):
        p = p.strip().strip("\"'`[]")
        if p:
            out.append(p)
    return out


@dataclass
class Config:
    name: str = "Radio Gateway"
    mesh_key: str = ""
    talkgroup_name: str = "Radio"
    talkgroup_key: str = ""
    servers: list = field(default_factory=list)
    server_token: str = ""
    server_pin: str = ""
    static_peers: list = field(default_factory=list)   # (host, port)
    udp_port: int = 7480
    lan_discovery: bool = True
    relay: bool = True
    allow_private: bool = False
    data_dir: str = "/data"
    # audio
    audio_device: str = "auto"
    audio_backend: str = "alsa"          # alsa (PortAudio) | test
    # radio -> mesh
    rx_threshold_db: float = -45.0
    rx_open_ms: float = 60.0
    rx_hang_ms: float = 700.0
    rx_preroll_ms: float = 120.0
    rx_max_s: float = 180.0
    rx_gain_db: float = 0.0
    rx_bitrate: int = 16000
    # mesh -> radio
    tx_lead_ms: float = 250.0
    tx_lead_tone_hz: float = 1000.0
    tx_lead_level: float = 0.08
    tx_tail_ms: float = 200.0
    tx_end_tone: bool = False
    tx_gain_db: float = 0.0
    tx_timeout_s: float = 180.0
    tx_guard_ms: float = 600.0
    status_port: int = 0
    verbose: bool = False

    @classmethod
    def from_env(cls) -> "Config":
        c = cls()
        c.name = _env("GATEWAY_NAME", c.name)
        c.mesh_key = _env("MESH_KEY")
        c.talkgroup_name = _env("TALKGROUP_NAME", c.talkgroup_name)
        c.talkgroup_key = _env("TALKGROUP_KEY")
        c.servers = split_list(_env("SERVERS", _env("COORDINATION_SERVERS")))
        c.server_token = _env("SERVER_TOKEN")
        c.server_pin = _env("SERVER_PIN")
        for p in split_list(_env("STATIC_PEERS")):
            host, _, port = p.rpartition(":")
            if not host:
                host, port = p, "7480"
            try:
                c.static_peers.append((host.strip("[]"), int(port)))
            except ValueError:
                raise SystemExit(f"STATIC_PEERS: {p!r} is not host:port")
        c.udp_port = int(_float("UDP_PORT", c.udp_port))
        c.lan_discovery = _bool("LAN_DISCOVERY", c.lan_discovery)
        c.relay = _bool("RELAY", c.relay)
        c.allow_private = _bool("ALLOW_PRIVATE_CALLS", c.allow_private)
        c.data_dir = _env("DATA_DIR", c.data_dir)
        c.audio_device = _env("AUDIO_DEVICE", c.audio_device)
        c.audio_backend = _env("AUDIO_BACKEND", c.audio_backend).lower()
        for attr, key in [("rx_threshold_db", "RX_THRESHOLD_DB"), ("rx_open_ms", "RX_OPEN_MS"),
                          ("rx_hang_ms", "RX_HANG_MS"), ("rx_preroll_ms", "RX_PREROLL_MS"),
                          ("rx_max_s", "RX_MAX_S"), ("rx_gain_db", "RX_GAIN_DB"),
                          ("tx_lead_ms", "TX_LEAD_MS"), ("tx_lead_tone_hz", "TX_LEAD_TONE_HZ"),
                          ("tx_lead_level", "TX_LEAD_LEVEL"), ("tx_tail_ms", "TX_TAIL_MS"),
                          ("tx_gain_db", "TX_GAIN_DB"), ("tx_timeout_s", "TX_TIMEOUT_S"),
                          ("tx_guard_ms", "TX_GUARD_MS")]:
            setattr(c, attr, _float(key, getattr(c, attr)))
        c.rx_bitrate = int(_float("RX_BITRATE", c.rx_bitrate))
        c.tx_end_tone = _bool("TX_END_TONE", c.tx_end_tone)
        c.status_port = int(_float("STATUS_PORT", c.status_port))
        c.verbose = _bool("VERBOSE", c.verbose)
        return c

    def problems(self) -> list:
        p = []
        if not self.mesh_key:
            p.append("MESH_KEY is not set (the same mesh key as the apps: Settings > Mesh key)")
        if not self.talkgroup_key:
            p.append("TALKGROUP_KEY is not set (the key of the talkgroup to bridge)")
        if not self.servers and not self.lan_discovery and not self.static_peers:
            p.append("no SERVERS, STATIC_PEERS or LAN_DISCOVERY: the gateway can't reach anyone")
        return p
