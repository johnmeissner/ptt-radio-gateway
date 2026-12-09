# Mesh PTT radio gateway

Connects a two-way radio to one [Mesh PTT](https://github.com/johnmeissner/ptt-custom) talkgroup,
both ways, through a **BTECH APRS-K1 PRO** cable (a USB sound card with automatic PTT):

- **Mesh → radio:** whoever talks in the talkgroup is transmitted on the radio.
- **Radio → mesh:** whatever the radio receives is sent to the talkgroup, as a talker named
  `GATEWAY_NAME`.
- **Local phones:** the gateway is a full mesh node and relays like the Android app. Phones on
  its local network find it by themselves; phones that can only reach the gateway still talk to
  everyone on the coordination servers, and the other way round.

It runs in Docker on any Linux machine with a USB port (Raspberry Pi included: amd64, arm64 and
armv7 images). Everything is set in one `.env` file.

## Setup

1. **Radio:** plug the cable's K1 plug into the radio and the USB-C end into the computer.
   - Turn the radio's **squelch on** (so it's silent between calls) and its **VOX off** (the
     cable keys the radio itself).
   - Set the radio volume to about half, then fine-tune with `--levels` (below).
   - Pick the channel to bridge.
2. **Config:**
   ```
   git clone https://github.com/johnmeissner/ptt-radio-gateway && cd ptt-radio-gateway
   cp .env.example .env
   ```
   Set at least:

   | Variable | Value |
   |---|---|
   | `GATEWAY_NAME` | Name the phones see, e.g. `Crivitz VHF` |
   | `MESH_KEY` | The apps' mesh key (Settings → Mesh key) |
   | `TALKGROUP_NAME`, `TALKGROUP_KEY` | The talkgroup to bridge, as configured in the apps |
   | `SERVERS` | Coordination servers, comma separated, e.g. `https://ptt1.radiomesh.me:8443,https://ptt2.radiomesh.me:8443` |
3. **Check the sound card and levels:**
   ```
   docker compose run --rm gateway --list-devices   # the cable shows up as a USB audio device
   docker compose run --rm gateway --levels         # live audio level from the radio
   ```
   Note the level with the squelch closed and while someone talks on the channel, and set
   `RX_THRESHOLD_DB` between the two (default −45 dBFS).
4. **Start:**
   ```
   docker compose up -d
   docker compose logs -f
   ```
   The phones now list the gateway in the talkgroup.

`docker compose up -d` always fetches the newest image (`pull_policy: always`).

## How it decides when to transmit

| Direction | Trigger | Details |
|---|---|---|
| Radio → mesh | Radio audio above `RX_THRESHOLD_DB` for `RX_OPEN_MS` | `RX_PREROLL_MS` of audio from just before is included, so the first word is whole. Ends after `RX_HANG_MS` of quiet, or at `RX_MAX_S`. |
| Mesh → radio | Voice in the talkgroup | The cable keys the radio when audio starts. A short, quiet lead-in tone (`TX_LEAD_MS`, `TX_LEAD_TONE_HZ`, `TX_LEAD_LEVEL`) plays while the radio keys up, then the voice, then `TX_TAIL_MS` of silence. Several talkers are mixed. `TX_TIMEOUT_S` is a time-out timer. |

The gateway is half duplex. While it transmits on the radio, and for `TX_GUARD_MS` after, it
ignores the radio's audio, so it never re-sends itself. If the radio is receiving when someone
talks in the mesh, the radio isn't keyed over it (the log says so).

Private calls to the gateway go on the radio only with `ALLOW_PRIVATE_CALLS=true`. Text messages
to the gateway are logged.

## Local phones and NetBird

The container uses host networking, so:

- **Phones on the same network** discover the gateway by LAN discovery and link to it on UDP 7480.
- **Phones or sites over NetBird** (NetBird on the host) can be listed as `STATIC_PEERS`
  (`100.x.y.z:7480`, commas); phones can also add the gateway as a fixed peer.

With `RELAY=true` (default) the gateway passes traffic between those phones and the servers, like
the Android app's relay setting. In the apps' peer list the gateway appears with its route, e.g.
"Local network (direct)" or "Through server PTT 1 → ptt2".

## Monitoring

- **Logs:** every radio transmission (`radio TX: <talker>`, `radio RX -> <talkgroup>`), the
  server connection, and a status line every 10 minutes.
- **Status page:** with `STATUS_PORT=8090`, `http://<host>:8090/status` returns JSON with the
  server, the peers and how each is reached, whether the radio is transmitting or receiving, and
  the live audio level. `/healthz` returns `ok`.
- **Audio recovery:** if the sound card stops delivering audio (cable unplugged), the gateway
  reopens it every few seconds, and the mesh side keeps running meanwhile.

## Several gateways on one machine

Give each its own directory (and so its own `.env` and data volume), its own `UDP_PORT`, and its
own `AUDIO_DEVICE` (part of the device name or its number from `--list-devices`).

## All settings

See [.env.example](.env.example); every variable is described there.

## Development

The protocol core is the same code as the Windows app, taken from
[ptt-custom](https://github.com/johnmeissner/ptt-custom) (`desktop/mesh_ptt/mesh`) at build time.

```
scripts/fetch-mesh-core.sh                 # copies it to ./mesh
pip install -r requirements.txt            # plus libopus (and PortAudio for real audio)
PTT_COORD_SERVER=/path/to/ptt-coord-server python3 tests/test_gateway.py
```

The tests need no radio. They run a real coordination server, the gateway on a simulated sound
card, a phone on the server and a phone that reaches only the gateway, and check:
- mesh → radio, with the lead-in tone;
- radio → mesh, including the pre-roll;
- relaying between local and remote phones;
- half duplex;
- the status report.

Every push builds the image. Pushes to `main` also publish it to
`ghcr.io/johnmeissner/ptt-radio-gateway` and create a release listing the changes. Running the
workflow by hand rebuilds it with the newest mesh core.

## License

GPL-3.0-or-later, like Mesh PTT.
