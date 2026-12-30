# Architecture & Security Model

## Design Principles

- **One container per camera:** Each doorbell runs as an independent container with its own static LAN IP, virtual MAC address, TLS identity, and `/state` volume.
- **Zero Protect admin credentials:** The bridge speaks only the camera-side adoption and `ubnt_avclient` protocol — no Protect web account, API key, or Home Assistant service is required.
- **Minimal dependencies:** Python 3 standard library + `aiohttp` + `openssl` (first-boot keygen only) + a minimal checksum-pinned FFmpeg build (~95 MB Alpine image).
- **No video transcoding:** H.264 video and AAC audio are stream-copied (`-c copy`) into Protect's extended-FLV framing.

---

## Module Breakdown

| File | Responsibility |
|---|---|
| `main.py` | Lifecycle orchestration, `/state` lock & identity management, 5-minute adoption server (`UDP 10001` + `HTTPS 443`), outbound mTLS WebSocket (`wss://7442`), FIFO settings/snapshot workers, and snapshot uploads. |
| `camera.py` | Authenticated HTTPS client for Reolink `/cgi-bin/api.cgi`. Performs credential-free TLS handshake to enforce SHA-256 certificate pinning before sending credentials; handles session login/logout, lease renewal, serialized JSON requests, independent snapshot slot, and transient vs. credential error classification. |
| `events.py` | Polls `GetEvents` at ~2 Hz and drives Protect event state machines: `visitor` → `MCUEventMessage` (rearms only on observed release), `people`/`vehicle`/`dog_cat` → `EventSmartDetect` (filtered locally by Protect's enabled classes), and `md` → `EventAnalytics`. |
| `settings.py` | One-way Protect → Reolink translation with local smart-detect filtering, per-field baseline replay guard, read-modify-write, readback verification, and permission-denial latching. |
| `media.py` | Manages at most two RTSP TCP sessions (`Preview_01_main` for `video1`, `Preview_01_sub` shared across `video2` and `video3`), rebases FLV timestamps per viewer, restarts viewers on changed codec headers, reopens the input after large timestamp rollbacks, synthesizes silent 16 kHz AAC if camera audio is absent, and emits `onMetaData`, `onClockSync`, and `onMpma`. |
| `talkback.py` | Controller-IP-filtered UDP `7004` listener, on-demand FFmpeg ADTS AAC → 8 kHz mono G.711 μ-law converter, and pure-asyncio ONVIF RTSP backchannel client with Digest auth, 1024-byte tail padding, and 3-second idle `TEARDOWN`. A read-only DESCRIBE checks the speaker profile. Silence from the camera during playback does not end the call. |

---

## Network Ports & Security Matrix

### Control, Events, Settings, and Snapshots (Encrypted & Mutually Authenticated)

| Flow | Direction & Port | Encryption | Authentication |
|---|---|---|---|
| Discovery *(first boot only)* | Protect → Bridge `UDP 10001` | None | Source IP `== NVR_HOST` (closes permanently after pairing) |
| Adoption *(first boot only)* | Protect → Bridge `HTTPS 443` | TLS | Source IP `== NVR_HOST` (closes permanently after pairing) |
| Control, events, & settings | Bridge → Protect `WSS 7442` | **TLS (ECDHE)** | **Mutual TLS (mTLS)** — pinned `console.pem` + client `device.pem`/`key.pem` |
| Snapshot uploads | Bridge → Protect `HTTPS 7444/7442` | **TLS (ECDHE)** | **Mutual TLS (mTLS)** + strict `https`, `NVR_HOST`, and port allowlist |
| Reolink CGI & Snapshots | Bridge → Camera `HTTPS 443` | **TLS (ECDHE)** | SHA-256 certificate pin (`CAMERA_SHA256` or TOFU) + session token |

After adoption completes, **no TCP ports listen on the bridge container**. All Protect → Bridge commands (`Change*Settings`, `GetRequest`, time sync) travel back down the outbound `wss://7442` connection.

### Media & Talkback Plane (LAN Traffic)

| Flow | Direction & Port | Encryption | Authentication |
|---|---|---|---|
| Camera video & mic IN | Bridge → Camera `RTSP 554` | Plain TCP | RTSP Digest (MD5); credentials passed via stdin `pipe:0` (never in `argv`) |
| Protect video & mic OUT | Bridge → Protect `TCP 7550–7552` | Plain TCP | Per-session `streamName` negotiated over `wss://7442` |
| Protect talkback IN | Protect → Bridge `UDP 7004` | Plain UDP | Source IP `== NVR_HOST` + ADTS sync and frame-length checks (no cryptographic auth) |
| Camera talkback OUT | Bridge → Camera `RTSP 554` | Plain TCP | RTSP Digest (MD5; refuses `Basic` when `Digest` is offered) |

This matches the native protocol behavior of both UniFi Protect cameras and stock Reolink cameras. Place Protect, the bridge container's IP, and the camera on a **dedicated, isolated camera VLAN** with firewall rules restricting traffic to the ports above.

---

## Persistent State (`/state`) & Container Hardening

The `identity` volume mounted at `/state` (mode `0700`, files `0600`, UID `10001:10001`) stores:

- `bridge.mac` — Persistent locally-administered virtual MAC (`02...`)
- `key.pem` / `device.pem` — EC P-256 client keypair bound to Protect at adoption
- `console.pem` — Pinned Protect console certificate
- `camera.sha256` — Pinned camera HTTPS certificate SHA-256 (when `CAMERA_SHA256` is blank)
- `token` / `adopted` — Pairing state (skips adoption on restart)
- `bridge.lock` — Exclusive `flock` preventing duplicate instances from sharing an identity

**Container hardening defaults in `compose.yaml`:**
- `read_only: true` with `tmpfs: /tmp:size=32m`
- Non-root `USER 10001:10001`, `init: true`
- `cap_drop: [ALL]`, `cap_add: [NET_BIND_SERVICE]` (needed only for the temporary port 443 adoption window)
- `security_opt: ["no-new-privileges:true"]`
- `REOLINK_PASSWORD` and `REOLINK_USER` are removed from `os.environ` at startup before any child process spawns and are never written to `/state` or logs.
