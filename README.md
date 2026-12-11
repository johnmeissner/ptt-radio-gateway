# Mesh PTT radio gateway

Connects a radio running [RadioFoundry](https://radiofoundry.org) firmware to one
[Mesh PTT](https://github.com/johnmeissner/ptt-custom) talkgroup, both ways, over the radio's
USB cable. The firmware handles the radio side:

- **TX (mesh → radio):** the gateway keys the radio and sends it the audio. The radio transmits
  with its own vocoder (DMR, as a call to the channel's contact) or its FM path, and applies its own
  TOT, TX inhibit and busy-channel rules.
- **RX (radio → mesh):** the radio says when it receives (squelch open, or a DMR call playing) and
  sends the decoded audio. The gateway sends it to the talkgroup. For DMR calls the talker is named
  after the caller, e.g. `Crivitz VHF: N0CALL Bob (3106)`.
- **Local phones:** the gateway is a full mesh node and relays like the Android app. Phones on its
  local network find it by themselves; phones that can only reach the gateway still talk to
  everyone on the coordination servers, and the other way round.

No VOX, no audio levels to tune, no separate audio cable. A web controller on the LAN gives the
radio's front panel, rig control and its APRS TNC to any browser and APRS program. It runs in Docker on any Linux machine
with a USB port (Raspberry Pi included: amd64, arm64 and armv7 images), configured by one `.env`
file.

## How it talks to the radio

Audio and PTT use the USRP voice protocol (the one AllStarLink and DVSwitch use with RadioFoundry):
8 kHz audio on UDP. Each frame carries a keyup flag. From the gateway, keyup keys the transmitter;
the radio unkeys itself within 300 ms if the gateway stops. From the radio, keyup means its receiver
is active. Caller names and status come from the radio's debug link. Both run over an IP link on the
radio's USB cable:

| `RADIO_LINK` | Link | Radios | Firmware |
|---|---|---|---|
| `usb-network` (default) | The radio as a USB network adapter. If it shows up as a serial port, the gateway switches it over the debug link, then gets an address from the radio's DHCP. | USB radios: DM-1701, MD-380, MD-UV380, MD-9600… | Stock RadioFoundry |
| `ppp` | PPP on the radio's serial port | A USB radio's serial port | Built with `CONFIG_NET_PPP=y` |
| `udp` | The radio's address is already set up on the host (`RADIO_IP`) | Any | Stock RadioFoundry |

Radios whose only cable is a 115200-baud programming cable (DM-32UV, DM-1801 Pro, DB25-D) can't
carry voice this way yet: RadioFoundry's PPP link at that speed is too slow for audio, and its
serial audio transport is designed but not built.

## Setup

1. **Radio:**
   - Put RadioFoundry on it and pick the channel to bridge. For DMR, set the channel's contact to
     the talkgroup you want to transmit to.
   - Optionally turn on **Settings > Connections > USB network at start**. Otherwise the gateway
     switches the radio itself.
   - Plug it into the computer by USB.
2. **Host (once):** install the udev rule. It gives the radio stable names and keeps ModemManager
   off its serial port:
   ```
   git clone https://github.com/johnmeissner/ptt-radio-gateway && cd ptt-radio-gateway
   sudo cp host/99-radiofoundry.rules /etc/udev/rules.d/ && sudo udevadm control --reload && sudo udevadm trigger
   ```
3. **Config:** `cp .env.example .env`, then set at least:

   | Variable | Value |
   |---|---|
   | `GATEWAY_NAME` | Name the phones see, e.g. `Crivitz VHF` |
   | `MESH_KEY` | The apps' mesh key (Settings → Mesh key) |
   | `TALKGROUP_NAME`, `TALKGROUP_KEY` | The talkgroup to bridge, as configured in the apps |
   | `SERVERS` | Coordination servers, comma separated, e.g. `https://ptt1.radiomesh.me:8443,https://ptt2.radiomesh.me:8443` |
4. **Check the radio:** `docker compose run --rm gateway --find-radio` lists the radio's serial port
   or network adapter, its address, its firmware and whether it has USRP audio.
5. **Start:**
   ```
   docker compose up -d
   docker compose logs -f
   ```
   The log shows the radio link coming up (`radio link up: radio at 12.x.y.z`), then every
   transmission (`radio TX: <mesh talker>`, `radio RX -> <talkgroup>: <caller>`). The phones list
   the gateway in the talkgroup.

`docker compose up -d` always fetches the newest image (`pull_policy: always`). The container uses
host networking with `NET_ADMIN` (to bring up the radio's adapter, or run pppd) and sees `/dev`, so
the radio can change from serial port to network adapter and back. The device rules in the compose
file limit it to the radio's serial ports and `/dev/ppp`.

## Behavior

- **Mesh → radio:**
  - Voice in the talkgroup is resampled to 8 kHz and sent with keyup, one message at a time in
    the order they were spoken (see [Transmit queue](#transmit-queue)).
  - Before the first word, `TX_LEAD_MS` of keyed silence gives the DMR call time to set up;
    `TX_TAIL_MS` of keyed silence follows the last word.
  - `TX_TIMEOUT_S` (170 s) is the gateway's own time-out, under the radio's 180 s limit for host
    transmissions.
- **Radio → mesh:**
  - The transmission into the talkgroup starts with the radio's receive and ends `RX_HANG_MS`
    after it.
  - DMR callers are named from the radio's talker alias, contact name or ID (`CALLER_NAMES`,
    `CALLER_NAME_FORMAT`).
- **Half duplex:**
  - While the radio receives, mesh talkers aren't put on the air over the call: their messages wait
    in the transmit queue.
  - While the gateway transmits, and for `TX_GUARD_MS` after, the radio's receive is ignored.
- **Recovery:** if the radio is unplugged or restarts, the gateway drops any radio call in progress
  (a mesh message on the air goes back to the head of the transmit queue) and reconnects (switching and DHCPing again as needed). The mesh side keeps running meanwhile.
- **Private calls and messages:** private calls to the gateway go on the radio only with
  `ALLOW_PRIVATE_CALLS=true`. Text messages to the gateway are logged.

## Transmit queue

Messages from the mesh are never mixed or thrown away because the channel is busy. Each one is kept
(as its Opus audio, a few kB) and goes out on the radio when it can:

- **One at a time, in order.** Two people talking at once go out one after the other, with
  `TX_QUEUE_GAP_MS` (800 ms) unkeyed between them so radio users can answer.
- **Busy channel.** While the radio receives, and for `TX_CLEAR_MS` (500 ms) after, nothing is
  keyed. A message spoken meanwhile waits and goes out once the channel is clear.
- **The radio refused.** Once per transmission, 0.6 s after keying, the gateway asks the radio
  whether it really went on the air (one debug-link request; `TX_VERIFY=false` turns it off). If it
  refused (busy channel lock-out on a DMR slot, TX inhibit, no DMR ID, a receive-only channel...),
  the gateway unkeys and tries the message again after `TX_RETRY_S` (5 s), up to `TX_RETRIES` (3)
  more times.
- **Radio not connected.** Messages wait for it to come back.
- **Limits.** At most `TX_QUEUE_MAX` (10) messages wait; one that hasn't gone out within
  `TX_QUEUE_WAIT_S` (120 s) is dropped. `TX_QUEUE_MAX=0` turns the queue off (a message that can't
  go out at once is dropped).

**The talker is told.** The gateway sends the app that spoke a private message:

| When | App shows |
| --- | --- |
| The message has to wait (when the talker lets go of PTT) | "The channel is busy: your message (4 s) is queued (#1)…", quietly |
| A queued message went out | "Your queued message went out on the radio (12 s after you spoke)", quietly |
| It didn't go out: queue full, waited too long, the radio kept refusing, cleared, hotspot mode, mesh → radio switched off | "Not transmitted on the radio: …" as a notice (chime and notification) |
| Cut off by `TX_TIMEOUT_S` | "Cut off on the radio after 170 s…" as a notice |

`TX_NOTIFY=failed` sends only the last two; `TX_NOTIFY=off` none. Apps from v1.0.14 show the quiet
ones as a short status line; older apps show every one as a private message from the gateway.

The dashboard's Gateway card lists the queue (on air, waiting, why) with counters, and has
**Clear queue** (each sender is told).

## MMDVM hotspot mode

When a hotspot program (MMDVMHost, Pi-Star, WPSD) drives the radio over its serial port, the radio
is in MMDVM hotspot mode. That program owns the modem, so the radio:
- refuses gateway audio (USRP keyup) and sends no receive audio;
- refuses zone, channel, frequency and DMR changes; the hotspot program sets the frequency and
  color code.

The gateway checks for this every 10 seconds:
- the log says so, and mesh talkers aren't sent to the radio meanwhile;
- the dashboard shows a banner with the hotspot's frequency, color code and current call, and a
  **Leave hotspot mode** button;
- `HOTSPOT_AUTO_EXIT=true` makes the radio leave hotspot mode whenever the gateway finds it in it.

A radio used as the gateway's radio and as a hotspot at the same time doesn't work. Use one radio
for each.

## Local phones and NetBird

With host networking:
- Phones on the same network discover the gateway and link to it on UDP 7480.
- Phones or sites over NetBird (NetBird on the host) can be listed as `STATIC_PEERS`
  (`100.x.y.z:7480`), or phones can add the gateway as a fixed peer.

With `RELAY=true` (default) the gateway passes traffic between those phones and the servers. The
apps' peer list shows the gateway's route, e.g. "Local network (direct)" or "Through server PTT 1 →
ptt2".

## Web controller

Open `http://<gateway host>:8080/` from any device on the LAN (or over NetBird). The password is
`WEB_PASSWORD`; if that's blank, one is generated, printed in the log and kept in the data volume
(`docker compose exec gateway cat /data/web_password`).

- **Dashboard:**
  - **Gateway:** server, radio link and who is talking, with switches for mesh → radio and
    radio → mesh (for example, to stop bridging without stopping the container).
  - **Radio:** zone, channel, frequency, mode, state and battery, with zone and channel step
    buttons.
  - **Channels:** the radio's own zones and channels, read from its codeplug, with frequencies,
    mode, talkgroup, color code, timeslot, tones and power. Click a channel to switch the radio to
    it.
    - It's the radio's own channel selection (as turning the knob, leaving the VFO), so
      everything comes from the saved channel and stays.
    - The current channel is highlighted. A search box finds a channel by name, number or
      talkgroup across all zones.
    - The gateway reads the codeplug from the radio (`codeplug.bin` by TFTP, a few seconds over
      USB). It reads it again when the radio reports a codeplug change (a CPS write, a zone edited
      on the radio), or on **Reload codeplug**.
  - **DMR & channel** (over the radio's debug link), for settings that aren't in a saved channel:
    - set the mode (FM / DMR), color code (0–15), timeslot (1 / 2) and talk target (a talkgroup,
      or a radio ID as a private call);
    - go back to the channel's own talkgroup, or call back the last caller;
    - copy the channel to the VFO, and switch the VFO on or off;
    - step the power, set the volume or hand it back to the knob.

    On a channel, changes last until the channel changes (the radio marks them temporary); in the
    VFO they are the VFO's own settings and are kept. The card shows what is in force next to the
    channel's own settings, and the radio's own refusals (while transmitting, for instance).
  - **Rig control:** the frequency, mode, squelch and S-meter, from the radio's rigctld. You can
    tune the VFO to a frequency and set FM narrow or wide.
  - **TNC / APRS:** packets the radio hears and sends. You can send a packet in TNC2 form
    (`N0CALL-9>APRS,WIDE1-1:>text`); the radio checks the callsign and rate as usual.
  - **Peers:** how each one is connected.
- **Front panel** (`/panel`, or Show on the dashboard): the radio's own web control page. It has
  the live screen, every key (clickable and from the keyboard), a hold-to-talk PTT, Listen with
  volume, and the encoder.
  - The radio takes keys and PTT only from the computer it's plugged into. The gateway is that
    computer, so the panel works from anywhere on the LAN.
  - The radio allows one web control connection; the gateway holds it and shares it, so several
    people can have the panel open at once. A key held in a page that closes is released.
- **KISS TNC on the LAN** (`KISS_LISTEN`, port 8001): APRS programs (APRSdroid, Xastir, YAAC,
  Dire Wolf clients) connect to the gateway as a network TNC. They hear what the radio hears and
  send through it. Several can connect at once (the radio itself takes one).

Access is limited to `WEB_ALLOW_NETS` (private networks and NetBird by default). Logins last 30
days. Changes go through same-origin requests only. The TNC needs **KISS on USB** on in the
radio's APRS menu.

## Monitoring

- **Logs:** the radio link, the server connection, every transmission both ways, and a status line
  every 10 minutes.
- **Status:** the dashboard, or `/gateway/api/status` (JSON, logged in). `/healthz` returns `ok`
  without a login.

## Troubleshooting: the radio drops off USB

`radio link lost … (the radio left USB …)` means the radio's USB device disappeared from the computer. The gateway
keeps looking for it and reconnects by itself when it comes back. After about 20 s it logs one of two things:
- the radio is on USB but shows no network adapter or serial port;
- the radio has not come back at all.

When the radio comes back, the gateway logs why it last started, from the radio's own records:
- `brownout`: the supply voltage dropped, typically while transmitting. Check the battery, power supply and cable.
- `watchdog`: the radio stopped running and its watchdog restarted it.
- a crash record: the kind, task and address. Worth sending to RadioFoundry.

If only switching the radio off and on brings it back, the radio's USB side is stuck while the rest of it runs, so
its watchdog doesn't act. When this happens during transmissions, it's nearly always RF getting into the USB cable or
the radio's supply:
- **Ferrite chokes** (clip-on, several turns) on the USB cable at both ends.
- **The antenna away** from the computer and the cable: a separate antenna on coax rather than the radio's own, if
  possible.
- **Lower power** to test: if the drop-outs stop at low power, it's RF.
- **A short, shielded USB cable**, or a powered USB hub between the computer and the radio.
- **A steady supply**: a battery eliminator or a charged battery, not a nearly flat one.

Before switching the radio off next time, check whether its screen and keys still work, and on the host run
`dmesg -T | grep -iE "usb|cdc_ncm" | tail -40`. "disabled by hub (EMI?)" or a burst of resets at that moment points
to RF. The gateway keeps its own load on the radio low:
- no polling while the radio transmits or receives for it;
- dashboards poll only while they're visible;
- the radio's status is fetched once for everyone;
- rig control doesn't hold a connection open. The radio has 4 TCP connections in all.

## Several gateways on one machine

Each needs its own radio, directory (`.env`, data volume) and `UDP_PORT`. Set `RADIO_IP` or
`RADIO_SERIAL_PORT` to tell the radios apart, and give each its own `USRP_LOCAL_PORT`.

## All settings

See [.env.example](.env.example); every variable is described there.

## Development

The protocol core is the same code as the Windows app, taken from
[ptt-custom](https://github.com/johnmeissner/ptt-custom) (`desktop/mesh_ptt/mesh`) at build time.

```
scripts/fetch-mesh-core.sh                 # copies it to ./mesh
pip install -r requirements.txt            # plus libopus
PTT_COORD_SERVER=/path/to/ptt-coord-server python3 tests/test_gateway.py
```

The tests need no radio. They run a simulated RadioFoundry radio (USRP with the firmware's keyup
rules, plus the debug link's caller and USRP views), a real coordination server, the gateway, a
phone on the server and a phone that reaches only the gateway. They check:
- mesh → radio: one keyed transmission with lead-in, the right audio, and unkey;
- radio → mesh: DMR with the caller's name, and FM in mu-law;
- relaying between local and remote phones;
- busy-channel lockout;
- half duplex;
- the status report;
- the web controller: login, the proxied panel, the shared front-panel connection (held keys
  released), rig control, zone and channel steps, cross-site refusal, the TNC both ways
  (including a LAN KISS client), the codeplug's zones and channels (read by TFTP, positions as the
  radio counts them) and selecting one (over web control, or the debug link when that's taken),
  the DMR settings (the exact requests sent to the radio, ranges
  checked, refusals explained) and the bridge switches;
- MMDVM hotspot mode: detected, mesh audio held back, changes refused with the reason, and left on
  request.

Every push builds the image. Pushes to `main` also publish it to
`ghcr.io/johnmeissner/ptt-radio-gateway` and create a release listing the changes. Running the
workflow by hand rebuilds it with the newest mesh core.

## License

GPL-3.0-or-later, like Mesh PTT. The udev rule and DHCP script come from
[radioscanner-docker](https://github.com/johnmeissner/radioscanner-docker).
