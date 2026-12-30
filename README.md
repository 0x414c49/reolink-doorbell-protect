# Reolink PoE Doorbell → UniFi Protect Bridge

Docker bridge that connects a stock Reolink PoE Doorbell to a UniFi Protect controller as a UVC Doorbell Lite.

## Capabilities

- Runs one Alpine container (~95 MB) per camera with its own static LAN IP.
- Uses stock camera software.
- Requires no Protect administrator password, Home Assistant, MQTT, or database.
- Copies H.264 video and AAC audio without video transcoding.
- Forwards doorbell rings, motion, person, vehicle, animal events, and JPEG snapshots.
- Supports two-way audio (ADTS AAC over UDP `7004` to 8 kHz G.711 μ-law over ONVIF RTSP).
- Supports optional one-way settings sync (Protect → camera).

> **Warning:** The Protect camera adoption protocol is unofficial. Offline tests pass on ARM64 and AMD64. Test carefully on your own hardware.

## Architecture

```mermaid
flowchart LR
    CAM["Reolink Doorbell (HTTPS 443, RTSP 554)"] <-->|"Pinned HTTPS + Digest RTSP"| BRIDGE["Bridge Container (UID 10001, read-only fs, /state volume)"]
    BRIDGE <-->|"mTLS WSS 7442 + HTTPS 7444"| NVR["UniFi Protect Controller"]
    BRIDGE -->|"3x Extended FLV (TCP 7550-7552)"| NVR
    NVR -->|"Talkback ADTS AAC (UDP 7004)"| BRIDGE
```

See [docs/architecture.md](docs/architecture.md) for ports, security, and `/state` details.

## Requirements

- Reolink PoE Doorbell with HTTPS and RTSP enabled.
- H.264 video (`2560×1920 @ 20 fps` main, `640×480 @ 10 fps` sub) and 16 kHz mono AAC-LC audio (or audio disabled).
- Dedicated camera account (administrator privileges are usually required for two-way audio and `CAMERA_CONTROL=true`).
- Existing Docker LAN network (for example, `br0` on Unraid) on the same discovery network as the controller.
- One unused static IPv4 address outside DHCP per camera.

## Setup on Unraid (Native XML Template)

1. Open the Unraid terminal.
2. Create the persistent state folder owned by UID `10001:10001`:

```bash
mkdir -p /mnt/user/appdata/reolink-doorbell-protect/state
chown 10001:10001 /mnt/user/appdata/reolink-doorbell-protect/state
chmod 700 /mnt/user/appdata/reolink-doorbell-protect/state
```

3. Download the Unraid template:

```bash
wget -O /boot/config/plugins/dockerMan/templates-user/my-reolink-doorbell-protect.xml \
  https://raw.githubusercontent.com/0x414c49/reolink-doorbell-protect/main/unraid/reolink-doorbell-protect.xml
```

4. Open **Unraid GUI → Docker → Add Container**.
5. Select **reolink-doorbell-protect** from the **Template** dropdown.
6. Set **Network Type** to `Custom : br0` (or your camera VLAN) and set **Fixed IP address** to your unused static IPv4 address.
7. Fill in `NVR_HOST`, `BRIDGE_IP` (same as Fixed IP), `REOLINK_HOST`, `REOLINK_USER`, and `REOLINK_PASSWORD`.
8. Click **Apply** to pull `ghcr.io/0x414c49/reolink-doorbell-protect:latest` and start the container.
9. Open **UniFi Protect → Devices** within 5 minutes and adopt the Doorbell Lite.

> **Note:** Discovery (`UDP 10001`) and pairing (`HTTPS 443`) accept traffic from `NVR_HOST` only and close permanently after adoption. If the 5-minute window expires, restart the container.

## Setup with Docker Compose

1. Copy `.env.example` to `.env`.
2. Set `NVR_HOST`, `BRIDGE_IP`, `REOLINK_HOST`, `REOLINK_USER`, `BRIDGE_NAME`, and `UNRAID_NETWORK` in `.env`.
3. Do not store the camera password in `.env`.
4. Start the container and supply the camera password:

```bash
read -rs -p 'Camera password: ' REOLINK_PASSWORD
export REOLINK_PASSWORD
docker compose -p front-door up -d --build
unset REOLINK_PASSWORD
docker compose -p front-door logs -f --tail=50
```

### Secret File Option (Compose)

Use a secret file readable by UID `10001` instead of an environment variable:

```bash
REOLINK_PASSWORD_FILE=/path/to/secret \
  docker compose -p front-door -f compose.yaml -f compose.secret.yaml up -d --build
```

## Two-Way Audio

- `TALKBACK=true` is the default. Keep it enabled before adoption.
- Allow `NVR_HOST` to reach the container on `UDP 7004` (or the negotiated port).
- The bridge checks the RTSP substream for a PCMU speaker before the Protect hello. A transient timeout allows another attempt when you press Talk. A confirmed incompatible profile or denied account disables talkback for that connection.
- Send one complete ADTS AAC frame per datagram. Opus is unsupported.
- `CAMERA_CONTROL=false` does not disable two-way audio.

## Settings Sync (Protect → Camera)

| Protect setting | Camera action | Required flags |
|---|---|---|
| Smart detect classes | Local event filter (no camera write) | Always enabled |
| Brightness, contrast, saturation, hue, sharpness | `GetImage` / `SetImage` (`0–100` → `0–255`) | `CAMERA_CONTROL=true` |
| IR Auto / Off | `GetIrLights` / `SetIrLights` | `CAMERA_CONTROL=true` |
| Doorbell face LED | `GetPowerLed` / `SetPowerLed` | `CAMERA_CONTROL=true` |
| Motion sensitivity | `GetMdAlarm` / `SetMdAlarm` (inverted, active modern or single full-day legacy mode) | `CAMERA_CONTROL=true` |
| Privacy masks | `GetMask` / `SetMask` (up to four rectangles, 1024 × 768 default for an empty list) | `CAMERA_CONTROL=true`, `SYNC_MASKS=true` |
| Motion zones | `GetMdAlarm` / `SetMdAlarm` (polygon union to grid) | `CAMERA_CONTROL=true`, `SYNC_ZONES=true` |

See [docs/settings.md](docs/settings.md) for safety rules and verification steps.

## Operations

- **Multiple cameras:** Give each container a unique Compose project name, `BRIDGE_IP`, credentials, and `identity` volume.
- **Backup:** Back up the `identity` volume securely. Do not share one volume between two running containers.
- **Stop:** Run `docker compose -p front-door down`. Do not use `down -v` unless you want to delete the paired identity.
- **Offline tests:**

```bash
sh check
PLATFORM=linux/amd64 sh check
```

## License

See [THIRD_PARTY_LICENSE](THIRD_PARTY_LICENSE) for the MIT notice covering RTSP backchannel code adapted from [woutersteegers/reolink-unifi-protect](https://github.com/woutersteegers/reolink-unifi-protect).
