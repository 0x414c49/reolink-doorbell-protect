# Reolink PoE Doorbell → UniFi Protect Bridge

A lightweight, self-contained Docker bridge that presents a stock **Reolink Video Doorbell PoE** to **UniFi Protect** as a native **UVC Doorbell Lite**.

- **Stock camera untouched** — no camera modifications; runs in its own ~95 MB Alpine container (for example on Unraid with a dedicated LAN IP on `br0`).
- **No Protect admin password** — uses native camera discovery, adoption, and mutual-TLS WebSocket (`wss://7442`).
- **No Home Assistant, MQTT, database, or sidecar** — one container per doorbell, one third-party Python package (`aiohttp`), and a minimal checksum-pinned FFmpeg build.
- **Zero video transcoding** — copies H.264 video and AAC microphone audio directly from two RTSP sessions (`Preview_01_main` + `Preview_01_sub`) into Protect's three extended-FLV tracks.
- **Two-way audio (talkback)** — converts Protect's ADTS AAC talkback stream to 8 kHz mono G.711 μ-law over an on-demand ONVIF RTSP backchannel.
- **Doorbell rings, motion, and AI detections** — forwards button presses (`MCUEventMessage`), person/vehicle/animal (`EventSmartDetect`), motion (`EventAnalytics`), and JPEG snapshots.
- **Optional one-way settings sync** — local smart-detect class filtering works read-only (`CAMERA_CONTROL=false`); opt-in `CAMERA_CONTROL=true` maps selected Protect controls to Reolink with read-modify-write and readback verification.

> **Note:** The UniFi Protect camera adoption protocol is unofficial. Offline compatibility is verified in isolated Docker tests on both ARM64 and AMD64; validate carefully on your own controller and camera.

---

## Architecture

```mermaid
flowchart LR
    subgraph CAM["Stock Reolink PoE Doorbell"]
        CGI["HTTPS 443 /cgi-bin/api.cgi (CGI + Snap)"]
        RTSP_M["RTSP 554 /Preview_01_main (H.264 + AAC)"]
        RTSP_S["RTSP 554 /Preview_01_sub (H.264 + AAC)"]
        RTSP_BC["RTSP 554 /Preview_01_sub (ONVIF Backchannel)"]
    end

    subgraph DOCKER["Docker Container (Dedicated LAN IP, UID 10001, read-only fs)"]
        MAIN["main.py (Adoption, mTLS WSS, Snapshots)"]
        CAMC["camera.py (Pinned HTTPS CGI Client)"]
        EV["events.py (Event Poller & State Machine)"]
        SET["settings.py (One-Way Protect -> Reolink)"]
        MED["media.py (2x FFmpeg Copy -> Extended FLV)"]
        TB["talkback.py (UDP 7004 -> On-Demand PCMU)"]
        STATE["/state Volume (MAC, Certs, Pins, Token)"]
    end

    subgraph PROTECT["UniFi Protect Controller"]
        DISC["UDP 10001 + HTTPS 443 (5-min Adoption)"]
        WSS["WSS 7442 (Control, Events, Settings)"]
        INGEST["TCP 7550-7552 (3x Extended FLV Tracks)"]
        SNAP_UP["HTTPS 7444/7442 (Snapshot Uploads)"]
        TALK_OUT["UDP 7004 (ADTS AAC Talkback)"]
    end

    MAIN <-->|"Adoption only (closes after pairing)"| DISC
    MAIN <-->|"mTLS WSS (ECDHE)"| WSS
    MAIN --- STATE
    MAIN -->|"Snapshot upload"| SNAP_UP
    MAIN --> EV
    EV --> CAMC
    MAIN -->|"GetRequest"| CAMC
    CAMC <-->|"Pinned HTTPS + Token"| CGI
    MAIN -->|"Change*Settings"| SET
    SET -->|"CAMERA_CONTROL=true"| CAMC
    RTSP_M -->|"1x RTSP TCP"| MED
    RTSP_S -->|"1x RTSP TCP (shared)"| MED
    MED -->|"3x Extended FLV"| INGEST
    TALK_OUT -->|"Controller-IP filtered UDP"| TB
    TB -->|"On-demand PCMU + 3s TEARDOWN"| RTSP_BC
```

See [docs/architecture.md](docs/architecture.md) for the full port matrix, security model, and `/state` volume details, and [docs/settings.md](docs/settings.md) for the settings reference.

---

## Quick Start (Unraid / Docker Compose)

### 1. Camera prerequisites
- Enable **HTTPS** and **RTSP** on the Reolink doorbell.
- Verify both streams use **H.264** (target profile: `2560×1920 @ 20 fps` main, `640×480 @ 10 fps` sub) and **AAC-LC mono 16 kHz** audio (or disable camera audio; silent AAC is generated automatically).
- Create a dedicated camera account. Read-only monitoring works with minimal privileges; two-way audio (ONVIF backchannel) and `CAMERA_CONTROL=true` typically require an administrator account.

### 2. Network & environment
Use an existing custom Docker network on your camera LAN/VLAN (typically `br0` on Unraid) and reserve an unused static IPv4 address outside DHCP. For multiple doorbells, give each one its own Compose project name, `BRIDGE_IP`, credentials, and `identity` volume.

Copy `.env.example` to `.env` and fill in your addresses, network name, and camera username (keep the password out of `.env`):

```env
NVR_HOST=192.0.2.10
BRIDGE_IP=192.0.2.11
REOLINK_HOST=192.0.2.12
REOLINK_USER=doorbell
BRIDGE_NAME=Front Door
UNRAID_NETWORK=br0
TALKBACK=true
CAMERA_SHA256=
CAMERA_CONTROL=false
```

- Set `CAMERA_SHA256` to your camera's verified HTTPS certificate SHA-256 fingerprint (recommended), or leave blank to trust-on-first-use (TOFU) on a trusted LAN. Protect's certificate is also pinned on first boot.

### 3. Build and start

```bash
read -rs -p 'Camera password: ' REOLINK_PASSWORD
export REOLINK_PASSWORD
docker compose -p front-door up -d --build
unset REOLINK_PASSWORD
docker compose -p front-door logs -f --tail=50
```

Open **UniFi Protect → Devices** and adopt the new **Doorbell Lite** within the 5-minute pairing window. Only `NVR_HOST` can reach discovery (`UDP 10001`) and pairing (`HTTPS 443`), and both listeners close permanently once adopted. If the 5-minute window expires, run `docker compose -p front-door start`.

### Secret manager option (recommended)
Mount the camera password from a protected runtime file (readable by UID `10001`, ideally in memory) instead of an environment variable:

```bash
REOLINK_PASSWORD_FILE=/path/to/secret \
  docker compose -p front-door -f compose.yaml -f compose.secret.yaml up -d --build
```

`compose.secret.yaml` clears `REOLINK_PASSWORD` and mounts the file read-only at `/run/secrets/password`.

---

## Two-Way Audio

`TALKBACK=true` is enabled by default so Protect caches the speaker capability at adoption.

- Allow `NVR_HOST` to reach the container on **UDP `7004`** (or the port negotiated via `ChangeTalkbackSettings`).
- On the first incoming ADTS AAC packet from `NVR_HOST`, the bridge spawns FFmpeg to convert AAC → 8 kHz mono G.711 μ-law, opens an authenticated ONVIF RTSP backchannel on `Preview_01_sub`, pads the final 1024-byte block with silence so the last word is not clipped, and sends `TEARDOWN` after 3 seconds of idle silence.
- Only ADTS AAC input is supported (Opus is rejected). `CAMERA_CONTROL=false` does not disable talkback.

---

## Settings Sync (One-Way: Protect → Reolink)

| Protect input | Action | Notes |
|---|---|---|
| Smart detection object classes | Local event filter | Always active; sends zero camera writes |
| Brightness, contrast, saturation, hue, sharpness | `GetImage` / `SetImage` | Requires `CAMERA_CONTROL=true`; `0–100` → `0–255` |
| IR Auto / Off | `GetIrLights` / `SetIrLights` | Requires `CAMERA_CONTROL=true`; independent of day/night |
| Doorbell face LED | `GetPowerLed` / `SetPowerLed` | Requires `CAMERA_CONTROL=true`; preserves status LED |
| Motion sensitivity | `GetMdAlarm` / `SetMdAlarm` | Requires `CAMERA_CONTROL=true`; inverted scale, single full-day schedule |
| Privacy masks *(opt-in)* | `GetMask` / `SetMask` | Requires `CAMERA_CONTROL=true` + `SYNC_MASKS=true`; conservative bounding boxes, max 4 masks (refuses > 4) |
| Motion zones *(opt-in)* | `GetMdAlarm` / `SetMdAlarm` | Requires `CAMERA_CONTROL=true` + `SYNC_ZONES=true`; polygon union rasterized to camera's `cols×rows` grid |

Remote reboot, firmware updates, and encoder changes are intentionally **not** synced. See [docs/settings.md](docs/settings.md) for details and verification notes before enabling `SYNC_MASKS` or `SYNC_ZONES`.

---

## Verification & Operations

- **Persistent identity:** Back up the `identity` Docker volume securely. Never share one volume between two running containers, and avoid `docker compose down -v` (which deletes the paired identity and forces re-adoption).
- **Offline test suite:** Run all unit, regression, talkback, and end-to-end loopback tests inside a network-isolated, read-only container:

```bash
sh check
# Or explicitly for x86-64:
PLATFORM=linux/amd64 sh check
```

## License & Acknowledgments

See [THIRD_PARTY_LICENSE](THIRD_PARTY_LICENSE) for the MIT notice covering the RTSP backchannel logic adapted from [woutersteegers/reolink-unifi-protect](https://github.com/woutersteegers/reolink-unifi-protect).
