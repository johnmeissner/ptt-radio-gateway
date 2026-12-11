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
    # mesh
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
    # radio link
    radio_link: str = "usb-network"      # usb-network | ppp | udp
    radio_ip: str = ""
    radio_serial_port: str = ""
    radio_baud: int = 115200
    radio_switch_to_network: bool = True
    radio_dhcp: bool = True
    ppp_unit: int = 7
    usrp_radio_port: int = 34001
    usrp_local_port: int = 32001
    debuglink_port: int = 3334
    hotspot_auto_exit: bool = False
    caller_names: bool = True
    caller_name_format: str = "{gateway}: {caller}"
    # radio -> mesh
    rx_hang_ms: float = 300.0
    rx_max_s: float = 180.0
    rx_gain_db: float = 0.0
    rx_bitrate: int = 16000
    # mesh -> radio
    tx_lead_ms: float = 150.0
    tx_tail_ms: float = 100.0
    tx_gain_db: float = 0.0
    tx_timeout_s: float = 170.0
    tx_guard_ms: float = 300.0
    # the transmit queue: messages from the mesh wait their turn while the channel is busy
    tx_queue_max: int = 10          # messages waiting (the one on the air not counted); 0 = no queue
    tx_queue_wait_s: float = 120.0  # a message that hasn't gone out this long after it was spoken is dropped
    tx_queue_gap_ms: float = 800.0  # unkeyed gap between queued messages (lets radio users answer)
    tx_clear_ms: float = 500.0      # how long the channel must be quiet after the radio receives
    tx_verify: bool = True          # ask the radio once per transmission whether it really keyed up
    tx_retries: int = 3             # transmissions the radio refused are tried again this many times
    tx_retry_s: float = 5.0
    tx_notify: str = "all"          # notices to the sender: all (queued, sent late, failed), failed, off
    # web controller and TNC
    web_listen: str = "0.0.0.0:8080"
    web_password: str = ""
    web_allow_nets: str = ""
    tnc: bool = True
    kiss_listen: str = "0.0.0.0:8001"
    radio_http_port: int = 80
    radio_rigctl_port: int = 4532
    radio_kiss_port: int = 8001
    radio_tftp_port: int = 69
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

        c.radio_link = _env("RADIO_LINK", c.radio_link).lower()
        if c.radio_link not in ("usb-network", "ppp", "udp"):
            raise SystemExit(f"RADIO_LINK: {c.radio_link!r}: use usb-network, ppp or udp")
        c.radio_ip = _env("RADIO_IP")
        c.radio_serial_port = _env("RADIO_SERIAL_PORT")
        c.radio_baud = int(_float("RADIO_BAUD", c.radio_baud))
        c.radio_switch_to_network = _bool("RADIO_SWITCH_TO_NETWORK", c.radio_switch_to_network)
        c.radio_dhcp = _bool("RADIO_DHCP", c.radio_dhcp)
        c.ppp_unit = int(_float("PPP_UNIT", c.ppp_unit))
        c.usrp_radio_port = int(_float("USRP_RADIO_PORT", c.usrp_radio_port))
        c.usrp_local_port = int(_float("USRP_LOCAL_PORT", c.usrp_local_port))
        c.debuglink_port = int(_float("DEBUGLINK_PORT", c.debuglink_port))
        c.caller_names = _bool("CALLER_NAMES", c.caller_names)
        c.hotspot_auto_exit = _bool("HOTSPOT_AUTO_EXIT", c.hotspot_auto_exit)
        c.caller_name_format = _env("CALLER_NAME_FORMAT", c.caller_name_format)

        for attr, key in [("rx_hang_ms", "RX_HANG_MS"), ("rx_max_s", "RX_MAX_S"), ("rx_gain_db", "RX_GAIN_DB"),
                          ("tx_lead_ms", "TX_LEAD_MS"), ("tx_tail_ms", "TX_TAIL_MS"), ("tx_gain_db", "TX_GAIN_DB"),
                          ("tx_timeout_s", "TX_TIMEOUT_S"), ("tx_guard_ms", "TX_GUARD_MS")]:
            setattr(c, attr, _float(key, getattr(c, attr)))
        c.rx_bitrate = int(_float("RX_BITRATE", c.rx_bitrate))
        for attr, key in [("tx_queue_wait_s", "TX_QUEUE_WAIT_S"), ("tx_queue_gap_ms", "TX_QUEUE_GAP_MS"),
                          ("tx_clear_ms", "TX_CLEAR_MS"), ("tx_retry_s", "TX_RETRY_S")]:
            setattr(c, attr, _float(key, getattr(c, attr)))
        c.tx_queue_max = max(0, int(_float("TX_QUEUE_MAX", c.tx_queue_max)))
        c.tx_retries = max(0, int(_float("TX_RETRIES", c.tx_retries)))
        c.tx_verify = _bool("TX_VERIFY", c.tx_verify)
        c.tx_notify = _env("TX_NOTIFY", c.tx_notify).lower()
        if c.tx_notify in ("true", "yes", "on", "1"):
            c.tx_notify = "all"
        if c.tx_notify in ("false", "no", "none", "0"):
            c.tx_notify = "off"
        if c.tx_notify not in ("all", "failed", "off"):
            raise SystemExit(f"TX_NOTIFY: {c.tx_notify!r}: use all, failed or off")
        from .web import DEFAULT_ALLOW
        c.web_listen = _env("WEB_LISTEN", c.web_listen)
        if c.web_listen.isdigit():
            c.web_listen = "0.0.0.0:" + c.web_listen
        c.web_password = _env("WEB_PASSWORD")
        c.web_allow_nets = _env("WEB_ALLOW_NETS", DEFAULT_ALLOW)
        c.tnc = _bool("TNC", c.tnc)
        c.kiss_listen = _env("KISS_LISTEN", c.kiss_listen)
        if c.kiss_listen.isdigit():
            c.kiss_listen = "0.0.0.0:" + c.kiss_listen
        c.radio_http_port = int(_float("RADIO_HTTP_PORT", c.radio_http_port))
        c.radio_rigctl_port = int(_float("RADIO_RIGCTL_PORT", c.radio_rigctl_port))
        c.radio_kiss_port = int(_float("RADIO_KISS_PORT", c.radio_kiss_port))
        c.radio_tftp_port = int(_float("RADIO_TFTP_PORT", c.radio_tftp_port))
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
        if self.radio_link == "udp" and not self.radio_ip:
            p.append("RADIO_LINK=udp needs RADIO_IP (the radio's address)")
        return p
