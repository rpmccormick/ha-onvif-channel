# `ha-onvif-channel` — Local Broadcast ONVIF/RTSP TV Channel for Home Assistant & NVRs

Turn a **single camera slot** in **UniFi Protect (including AI Port)**, **Frigate**, **Blue Iris**, or **Scrypted** into a **24/7 Local Broadcast TV Channel** powered by Home Assistant:

- **Regular Programming (Configurable Standby Modes, ~12 kbps H.264 idle):**
  1. **`weather_radar`:** Live watermark-free **NOAA/NEXRAD + RainViewer Doppler Weather Radar HUD** (any radar station / coordinates + Home Assistant `weather.*` current sky & 18-hour forecast).
  2. **`ha_telemetry`:** **Custom Home Assistant Flight-Recorder HUD** — renders any YAML-configured Home Assistant entities (`climate.*`, `lock.*`, `cover.*`, `sensor.*`, solar/UPS/alarm) directly onto your NVR's 24/7 scrubbable timeline as a visual black-box recorder.
  3. **`base_camera`:** Continuous 24/7 camera feed (`RTSP`, `HTTP Snapshot`, or `USB V4L2`) with an optional Home Assistant sensor chyron.
- **"Breaking News" Motion-Burst Takeovers (Battery-Safe Preemption):**
  - The instant a motion or doorbell event fires in Home Assistant—even on **cloud-locked / battery cameras with `$0` monthly subscriptions**—the channel flashes a `BREAKING MOTION` slate, streams the live 720p/1080p burst with a timestamped `REC • <CAMERA>` chyron so your local NVR records and runs AI smart detections onto local HDD storage, and cleanly disconnects when done to save battery!

| Regular Programming Mode 1: NOAA Doppler Radar HUD | Regular Programming Mode 2: HA Telemetry Flight Recorder |
| :---: | :---: |
| ![NOAA Doppler Radar HUD](docs/preview_weather_radar.jpg) | ![Home Assistant Flight Recorder HUD](docs/preview_ha_telemetry.jpg) |

```mermaid
flowchart LR
    subgraph Regular["Regular Programming (Base Mode)"]
        WX["NOAA Doppler Radar HUD\n+ HA 18h Forecast"]
        HUD["HA Sensor Flight Recorder\n(Locks / HVAC / UPS / Solar)"]
        BASE["24/7 Base Camera\n(Eufy RTSP / Yi / Reolink / V4L2)"]
    end

    subgraph Bursts["Breaking News Motion Bursts (Preempts Base)"]
        RING["$0-Tier Ring / Nest\n(HA WebRTC via aiortc)"]
        SS["$0-Tier SimpliSafe\n(HACS SimpliRTC WebRTC)"]
        SNAP["Battery RTSP & Snapshot Cams\n(Anker/Eufy, Yi, 3D Printers, Bots)"]
        API["REST Push API\nPOST /api/splash & /api/frame"]
    end

    Regular --> MUX["ha-onvif-channel\nONVIF Profile S + H.264 RTSP"]
    Bursts -->|"Immediate Priority Takeover"| MUX
    MUX --> NVR["UniFi Protect (AI Port) • Frigate • Blue Iris • Scrypted"]
```

---

## Why Build a "Broadcast Channel" Instead of 1-to-1 RTSP Restreams?

1. **NVRs Hate Intermittent Battery Streams:** Cloud/battery cameras (**Ring**, **SimpliSafe**, **Anker/Eufy battery cams**) sleep 99% of the day. Directly adopting a sleeping battery stream in UniFi Protect, Frigate, or Blue Iris causes endless `Camera Disconnected` alerts, reconnect loops, and dead batteries.
2. **NVR Channel Limits (e.g., UniFi Protect AI Port's 3-Stream Cap):** Hardware accelerators and NVRs cap third-party ONVIF slots. Multiplexing 4–6 event-driven cameras onto a single 24/7 broadcast channel gives every battery camera full local NVR HDD retention + AI person/vehicle/package detection inside one slot.
3. **Zero-Bitrate Visual Flight Recorder When Idle:** Pure-black `#000000` Standby HUD frames compile down to skipped H.264 P-frame macroblocks (`~12–25 kbps` = `<0.2 GB/day` on disk) with zero false motion triggers, while letting you scrub your NVR timeline to see exact radar storm bands and house sensor states at any minute of the day.

---

## Supported Camera & Vendor Recipes

| Ecosystem / Camera | Mode | How `ha-onvif-channel` Connects |
| :--- | :--- | :--- |
| **Ring** (`$0` no-subscription tier) | `webrtc` Burst | Pair via `ring-mqtt` -> Home Assistant `camera.*_live_view` + `event.*_motion` / `event.*_ding`. `ha-onvif-channel` negotiates headless WebRTC via `aiortc` for 25s on motion/ding with a 180s battery-safe cooldown. |
| **SimpliSafe** (`$0` tier) | `webrtc` Burst | Install HACS [`hass-simplirtc`](https://github.com/gilliginsisland/hass-simplirtc) -> exposes `camera.*` + `event.*_motion`. `ha-onvif-channel` fetches STUN/TURN config (`get_client_config`), negotiates `MAX_BUNDLE` trickle ICE, and records live 720p bursts. |
| **Anker / Eufy** (Floodlight, Indoor, HomeBase, Battery) | `base_camera` or `rtsp` Burst | Enable **NAS (RTSP)** in the Eufy app (continuous or motion-activated) *or* bridge via `eufy-security-ws` / `go2rtc`. Use as a 24/7 `base_camera` or event-driven `rtsp` takeover triggered by `binary_sensor.*_motion`. |
| **Yi / Kami Cameras** (`yi-hack`) | `base_camera`, `rtsp`, or `snapshot` | Point `stream_url` to `rtsp://<yi-cam>/ch0_0.h264` or `snapshot_url` to `http://<yi-cam>:8080/cgi-bin/snapshot.sh?res=high`. |
| **3D Printers & Robotics** (Klipper / Moonraker / OctoPrint / Bambu / Rovers) | `snapshot` Burst or `POST /api/frame` | Trigger a channel takeover when a print finishes/fails or push live JPEG frames from any Python/curl script via `POST http://<host>:8085/api/frame/override`. |
| **USB Webcams / Capture Cards** (`V4L2`) | `base_camera` (`v4l2`) | Reads `/dev/video0` directly via `ffmpeg` (`v4l2`) with optional Intel/AMD `/dev/dri/renderD128` VAAPI hardware H.264 encoding. |

---

## Quick Start (Docker Compose — Recommended)

```bash
git clone https://github.com/rpmccormick/ha-onvif-channel.git
cd ha-onvif-channel
cp .env.example .env
cp config.yaml.example config.yaml
# Edit .env (HA_URL, HA_TOKEN, ONVIF_PASSWORD) and config.yaml (coordinates, entities, cameras)
docker compose up -d --build
```

`docker-compose.yml` launches both [`bluenviron/mediamtx`](https://github.com/bluenviron/mediamtx) (`:8554`) and `ha-onvif-channel` (`:8085`, `:8086`, `:8087`).

### Adopt in Your NVR
- **UniFi Protect / UniFi AI Port:** *Devices -> Adopt Third-Party Camera -> Advanced* -> Enter `<HOST_IP>:8085` (Channel 1), `<HOST_IP>:8086` (Channel 2), `<HOST_IP>:8087` (Channel 3) with your `ONVIF_USER` and `ONVIF_PASSWORD`.
- **Frigate (`config.yml`):** Point `inputs.path` to `rtsp://<HOST_IP>:8554/ch1`.
- **Blue Iris / Scrypted:** Add via ONVIF (`http://<HOST_IP>:8085/onvif/device_service`) with HTTP Digest / WS-Security credentials.

---

## Bare-Metal / Proxmox LXC (`systemd`) Install

```bash
apt-get update && apt-get install -y ffmpeg python3-venv fonts-dejavu-core v4l-utils
git clone https://github.com/rpmccormick/ha-onvif-channel.git /opt/ha-onvif-channel
cd /opt/ha-onvif-channel
python3 -m venv .venv
.venv/bin/pip install -e ".[webrtc]"

cp .env.example .env
cp config.yaml.example config.yaml
# Preview your rendered 1280x720 Doppler & Telemetry HUD JPEGs before starting:
.venv/bin/ha-onvif-channel render-test --config config.yaml --out-dir ./runtime/preview

cp systemd/ha-onvif-channel.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now ha-onvif-channel
```

---

## HTTP Control & Push API (Per Channel Port)

Every channel exposes a lightweight local HTTP API alongside its ONVIF SOAP service:

| Endpoint | Description |
| :--- | :--- |
| `GET /api/status` | Active source (`standby`, `base`, `webrtc`, `override`), ONVIF URL, and RTSP URL |
| `GET /snapshot.jpg` | Instant JPEG frame from the live multiplexer |
| `POST /api/frame/<source>` | Push raw `image/jpeg` bytes (optional `X-Frame-Banner: Garage Rover` header stamps a live red `REC •` chyron) |
| `POST /api/splash` | Trigger a timed motion takeover via raw JPEG bytes (`X-Splash-Label`, `X-Splash-Duration`) or JSON `{"stream_url": "rtsp://...", "label": "DRIVEWAY", "duration_sec": 25}` |
| `POST /api/standby` | Push a custom 1280x720 standby JPEG background (`X-Standby-Label: __raw__` to skip badge) |

### Example: Home Assistant `rest_command` / `curl` Push
```bash
# Trigger a 25-second RTSP "Breaking News" takeover on Channel 1:
curl -X POST http://127.0.0.1:8085/api/splash \
  -H "Content-Type: application/json" \
  -d '{"stream_url": "rtsp://camera.local:554/live0", "label": "GATE MOTION", "duration_sec": 25}'

# Trigger an on-demand WebRTC camera burst from CLI:
ha-onvif-channel burst --entity camera.front_door_live_view --label "FRONT DOOR" --port 8086 --duration 25
```

---

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT © [Ryan McCormick](https://github.com/rpmccormick)
