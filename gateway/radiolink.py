"""Getting an IP link to a RadioFoundry radio over its USB / serial cable.

Modes (RADIO_LINK):
- usb-network: the radio is a USB network adapter (cdc_ncm, USB 1fc9:0096). If the radio is still a serial
  port (1fc9:0094) the gateway switches it over the debug link. The adapter gets its address from the radio's
  DHCP (13.<DMR ID>); the radio is 12.<DMR ID>.
- ppp: pppd on the radio's serial port (firmware built with CONFIG_NET_PPP=y); the radio's address comes from
  IPCP. Audio needs a fast port (the USB serial port of a USB radio); a 115200 baud programming cable is too
  slow for voice.
- udp: the radio's address is already reachable (RADIO_IP), the host set the link up.
"""
from __future__ import annotations

import glob
import logging
import os
import re
import shutil
import subprocess
import threading
import time

from . import debuglink

log = logging.getLogger("gateway.radio")

DHCP_SCRIPT = "/app/udhcpc.script"
RADIO_USB_SERIAL = "1fc9_0094"   # by-id names contain the vendor/product in some kernels; also matched by name


def interfaces_v4() -> list:
    """[(ifname, ip)] from `ip -4 -o addr`."""
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_ip_addr(out)


def parse_ip_addr(out: str) -> list:
    res = []
    for line in out.splitlines():
        m = re.search(r"^\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)", line)
        if m:
            res.append((m.group(1), m.group(2)))
    return res


def radio_ip_from_host(ip: str) -> str | None:
    """13.x.y.z (ours on the radio's link) -> 12.x.y.z (the radio)."""
    p = ip.split(".")
    if len(p) == 4 and p[0] == "13":
        return ".".join(["12"] + p[1:])
    return None


def radio_adapters() -> list:
    """Network interfaces bound to cdc_ncm / cdc_ether (a RadioFoundry radio in USB network mode)."""
    out = []
    for link in glob.glob("/sys/class/net/*/device/driver"):
        try:
            drv = os.path.basename(os.readlink(link))
        except OSError:
            continue
        if drv in ("cdc_ncm", "cdc_ether"):
            out.append(link.split("/")[4])
    return out


def radio_usb_devices() -> list:
    """RadioFoundry radios on the USB bus (vendor 1fc9), whatever interfaces they show: [(path, product id)]."""
    out = []
    for d in glob.glob("/sys/bus/usb/devices/*"):
        try:
            with open(os.path.join(d, "idVendor")) as f:
                if f.read().strip().lower() != "1fc9":
                    continue
            with open(os.path.join(d, "idProduct")) as f:
                out.append((os.path.basename(d), f.read().strip().lower()))
        except OSError:
            continue
    return out


def radio_serial_ports() -> list:
    """The radio's USB serial port(s) in serial mode."""
    found = []
    for p in ["/dev/radiofoundry"] + sorted(glob.glob("/dev/serial/by-id/*")):
        if not os.path.exists(p):
            continue
        name = os.path.basename(p).lower()
        if p == "/dev/radiofoundry" or "radiofoundry" in name or "1fc9" in name or "nxp" in name:
            found.append(p)
    if not found:
        found = sorted(glob.glob("/dev/ttyACM*"))
    return found


class RadioLink:
    def __init__(self, cfg):
        self.cfg = cfg
        self.radio_ip: str | None = None
        self.iface: str | None = None
        self.ppp: subprocess.Popen | None = None
        self.state = "connecting"
        self.detail = ""
        self.lost_at = 0.0          # when the radio was lost (for the "still gone" diagnostics)
        self.gone_noted = False
        self._last_note = ("", 0.0)

    def _note(self, msg: str, level=logging.INFO):
        """Log a status line once, and again every 5 minutes while it lasts."""
        self.detail = msg
        last, at = self._last_note
        if msg != last or time.time() - at > 300:
            log.log(level, msg)
            self._last_note = (msg, time.time())

    # ---------------------------------------------------------------- connect (blocks until up)
    def connect(self, stop: threading.Event) -> str:
        while not stop.is_set():
            ip = None
            try:
                if self.cfg.radio_link == "udp":
                    ip = self.cfg.radio_ip
                elif self.cfg.radio_link == "ppp":
                    ip = self._ppp()
                else:
                    ip = self._usb_network()
            except Exception as e:
                self._note(f"radio link: {e}", logging.WARNING)
            if ip:
                self.radio_ip = ip
                self.state = "up"
                if self.lost_at:
                    log.info("the radio is back after %.0f s", time.time() - self.lost_at)
                self.lost_at = 0.0
                self._note(f"radio link up: radio at {ip}" + (f" on {self.iface}" if self.iface else ""))
                return ip
            stop.wait(3)
        return ""

    def alive(self) -> bool:
        if self.cfg.radio_link == "udp":
            return True
        if self.cfg.radio_link == "ppp":
            return self.ppp is not None and self.ppp.poll() is None
        if self.cfg.radio_ip:
            return True
        return any(radio_ip_from_host(a) == self.radio_ip for _, a in interfaces_v4())

    def close(self):
        if self.ppp is not None and self.ppp.poll() is None:
            self.ppp.terminate()
            try:
                self.ppp.wait(5)
            except subprocess.TimeoutExpired:
                self.ppp.kill()
        self.ppp = None
        self.state = "down"

    # ---------------------------------------------------------------- usb-network
    def _usb_network(self) -> str | None:
        if self.cfg.radio_ip:
            return self.cfg.radio_ip
        for ifc, addr in interfaces_v4():
            r = radio_ip_from_host(addr)
            if r:
                self.iface = ifc
                return r
        adapters = radio_adapters()
        if adapters:
            if self.cfg.radio_dhcp:
                for ifc in adapters:
                    self._dhcp(ifc)
                for ifc, addr in interfaces_v4():
                    r = radio_ip_from_host(addr)
                    if r:
                        self.iface = ifc
                        return r
            self._note(f"radio's USB network adapter {', '.join(adapters)} has no address yet "
                       "(RADIO_DHCP=false: waiting for the host to configure it)")
            return None
        ports = [self.cfg.radio_serial_port] if self.cfg.radio_serial_port else radio_serial_ports()
        ports = [p for p in ports if p and os.path.exists(p)]
        if ports and self.cfg.radio_switch_to_network:
            self._switch_to_network(ports[0])
            return None
        if ports:
            self._note(f"the radio is a serial port ({ports[0]}): switch it to USB network on the radio (Tools > "
                       "USB network), or set RADIO_SWITCH_TO_NETWORK=true")
        else:
            self._no_radio()
        return None

    def _no_radio(self):
        usb = radio_usb_devices()
        gone_for = time.time() - self.lost_at if self.lost_at else 0
        if usb:
            msg = (f"the radio is on USB ({', '.join(f'{p} 1fc9:{pid}' for p, pid in usb)}) but shows no network "
                   "adapter or serial port: it may still be starting, or be stuck; if this lasts, power-cycle the radio")
        elif self.lost_at and gone_for <= 20:
            msg = "the radio is gone from USB: waiting for it to come back (a restarting radio takes a few seconds)"
        elif self.lost_at:
            msg = ("the radio hasn't come back on USB. It froze (power-cycle it), or the computer "
                   "turned its USB port off after interference (on the host: dmesg | grep -i usb, look for 'disabled by "
                   "hub (EMI?)'). RF from the antenna into the USB cable while transmitting is the usual cause: put "
                   "ferrite chokes on the USB cable, move the antenna away from the computer and cable, or lower the "
                   "power; also check the radio's power supply")
        else:
            msg = ("no radio found: plug in a RadioFoundry radio by USB (USB network mode, or a serial port the gateway "
                   "can switch); see RADIO_LINK in .env")
        self._note(msg, logging.WARNING)

    def _switch_to_network(self, port: str):
        self._note(f"radio found as a serial port on {port}: switching it to USB network mode")
        try:
            c = debuglink.serial_client(port, self.cfg.radio_baud)
            try:
                c.radio(debuglink.RADIO_OP_USB_NETWORK, 1)
            finally:
                c.serial.close()
            log.info("radio is switching to USB network mode (it reconnects as a network adapter)")
            time.sleep(4)
        except Exception as e:
            self._note(f"couldn't switch the radio on {port} to USB network: {e} (is it running RadioFoundry, and "
                       "the port free? ModemManager can hold it: see host/99-radiofoundry.rules)", logging.WARNING)

    def _dhcp(self, ifc: str):
        if any(i == ifc for i, _ in interfaces_v4()):
            return
        if not shutil.which("udhcpc"):
            self._note(f"{ifc} has no address and udhcpc isn't installed", logging.WARNING)
            return
        subprocess.run(["ip", "link", "set", "dev", ifc, "up"], capture_output=True, timeout=10)
        r = subprocess.run(["udhcpc", "-i", ifc, "-n", "-q", "-f", "-t", "5", "-T", "2", "-s", DHCP_SCRIPT],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            tail = (r.stderr or r.stdout).strip().splitlines()[-1:] or [""]
            self._note(f"DHCP from the radio on {ifc} failed: {tail[0]} (does the container have NET_ADMIN and "
                       "network_mode: host?)", logging.WARNING)

    # ---------------------------------------------------------------- ppp
    def _ppp(self) -> str | None:
        port = self.cfg.radio_serial_port or next(iter(radio_serial_ports()), None)
        if not port:
            self._note("RADIO_LINK=ppp: no serial port found; set RADIO_SERIAL_PORT", logging.WARNING)
            return None
        if not shutil.which("pppd"):
            raise RuntimeError("pppd isn't installed")
        if not os.path.exists("/dev/ppp"):
            raise RuntimeError("/dev/ppp is missing: pass it to the container and load ppp_generic on the host")
        self.close()
        args = ["pppd", port, str(self.cfg.radio_baud), "noauth", "local", "nocrtscts", "noipdefault",
                "nodefaultroute", "novj", "noccp", "lcp-echo-interval", "10", "lcp-echo-failure", "3", "unit",
                str(self.cfg.ppp_unit), "nodetach", "logfd", "2", "maxfail", "1"]
        self._note(f"starting PPP on {port} at {self.cfg.radio_baud} baud")
        self.ppp = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        local = remote = None
        end = time.time() + 40
        while time.time() < end:
            line = self.ppp.stdout.readline()
            if not line:
                if self.ppp.poll() is not None:
                    break
                continue
            line = line.strip()
            log.debug("pppd: %s", line)
            m = re.search(r"local\s+IP address (\d+\.\d+\.\d+\.\d+)", line)
            if m:
                local = m.group(1)
            m = re.search(r"remote IP address (\d+\.\d+\.\d+\.\d+)", line)
            if m:
                remote = m.group(1)
                break
        if not remote:
            self.close()
            raise RuntimeError("PPP didn't come up (is the firmware built with CONFIG_NET_PPP=y, and the port "
                               "and RADIO_BAUD right?)")
        self.iface = f"ppp{self.cfg.ppp_unit}"
        for net in ("12.0.0.0/8", "13.0.0.0/8", "225.0.0.0/8"):
            subprocess.run(["ip", "route", "replace", net, "dev", self.iface], capture_output=True, timeout=10)
        threading.Thread(target=self._drain_ppp, daemon=True).start()
        log.info("PPP up: us %s, radio %s", local, remote)
        return remote

    def _drain_ppp(self):
        p = self.ppp
        if p is None:
            return
        for line in p.stdout:
            log.debug("pppd: %s", line.strip())
