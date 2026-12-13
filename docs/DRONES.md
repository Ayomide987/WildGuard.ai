# Drone support: as many aircraft as possible

WildGuard does not try to speak every vendor's protocol from the browser —
no web app honestly can. Instead it speaks **one normalised model** and
small **bridges** translate for each brand:

```
DJI / Parrot / Autel / Skydio / MAVLink / custom aircraft
        │  vendor SDK, cloud API, or MAVLink
        ▼
Bridge (ground station, companion computer, or cloud worker)
        │  POST /api/telemetry            (X-API-Key)
        │  GET  /api/drones/<id>/commands?status=pending
        │  PATCH /api/commands/<id>       (acknowledge / complete)
        ▼
WildGuard backend  ──►  full-screen map, live feed, detections, missions
        ▲
Camera ── RTSP/RTMP ──► MediaMTX ── HLS/WebRTC ──► browser live feed
```

## Support matrix

| Aircraft | How it connects | Control | Video |
|---|---|---|---|
| ArduPilot / PX4 / MAVLink (custom builds, Holybro, CubePilot, many Yuneec, VOXL) | **Native bridge included**: `backend/bridges/mavlink_bridge.py` | Arm, takeoff, land, RTL, goto (off by default; `ALLOW_COMMANDS=1`) | Camera RTSP → MediaMTX |
| DJI (Mavic, Matrice, Phantom, Inspire, Dock) | Bridge via DJI Cloud API (MQTT, FlightHub) or a Mobile SDK app | Through DJI app/cloud only — DJI offers no direct web-server control API | DJI Cloud live stream (RTMP) → MediaMTX |
| Parrot ANAFI / ANAFI Ai / USA | Bridge via Parrot Olympe (Python) or Ground SDK | Takeoff, land, RTL, goto via Olympe | ANAFI RTSP → MediaMTX |
| Autel EVO / Dragonfish | Bridge via Autel SDK / companion app | Via SDK | RTSP where available → MediaMTX |
| Skydio 2+ / X10 / Dock | Bridge polling Skydio Cloud API | Mission-level, per Skydio plan | Cloud stream where plan allows |
| Anything else / custom / camera traps / sensors | **Generic HTTP**: POST JSON telemetry + detections | Your bridge polls the command queue and does what it understands | Publish RTSP/RTMP to MediaMTX, or set any HLS URL |

`GET /api/drone-adapters` returns this catalogue from the backend itself.

## Generic bridge contract (works for every brand)

Register the aircraft once:

```bash
curl -X POST $WILDGUARD_API/api/drones \
  -H "X-API-Key: $INGEST_API_KEY" -H "Content-Type: application/json" \
  -d '{"id":"alpha-1","name":"Alpha","adapter":"dji","model":"Matrice 30"}'
```

Post telemetry about once a second:

```bash
curl -X POST $WILDGUARD_API/api/telemetry \
  -H "X-API-Key: $INGEST_API_KEY" -H "Content-Type: application/json" \
  -d '{"drone_id":"alpha-1","lat":-1.5043,"lon":35.1432,"altitude_m":120,
       "speed_mps":8,"heading_deg":90,"battery_pct":87,"status":"online"}'
```

A drone counts as **connected** in the UI when its latest telemetry is
under 60 seconds old. No telemetry = honestly shown as not connected.

Post a detection (from an AI model, camera trap, or ranger app):

```bash
curl -X POST $WILDGUARD_API/api/detections \
  -H "X-API-Key: $INGEST_API_KEY" -H "Content-Type: application/json" \
  -d '{"species":"African Elephant","count":3,"confidence":0.92,
       "type":"wildlife","lat":-1.5,"lon":35.14,"drone_id":"alpha-1",
       "source":"yolov8-camera-1"}'
```

Poll and acknowledge commands:

```bash
curl "$WILDGUARD_API/api/drones/alpha-1/commands?status=pending" -H "X-API-Key: $INGEST_API_KEY"
curl -X PATCH $WILDGUARD_API/api/commands/42 \
  -H "X-API-Key: $INGEST_API_KEY" -H "Content-Type: application/json" \
  -d '{"status":"completed","result":"landed"}'
```

## MAVLink bridge (included)

```bash
pip install pymavlink
WILDGUARD_API=https://your-backend.example \
INGEST_API_KEY=... DRONE_ID=alpha-1 \
MAVLINK_CONNECTION=udpin:0.0.0.0:14550 \
python3 backend/bridges/mavlink_bridge.py
```

Telemetry-only by default. Set `ALLOW_COMMANDS=1` only with a pilot able to
take over, after testing in SITL. Connections: UDP (telemetry radio/SITL),
TCP (SITL), or serial (`/dev/ttyUSB0,57600`).

## Video

Browsers cannot play RTSP directly, so video goes through MediaMTX
(bundled in `docker-compose.yml`): publish RTSP/RTMP from the drone,
ground station, or DJI Cloud, then set `STREAM_URL` to the HLS playback
URL, e.g. `https://your-host:8888/drone/index.m3u8`. An admin can also
change it at runtime with `PUT /api/stream`.

## Safety and honesty rules built in

- Simulator data is off by default, clearly labelled, and never mixed with
  real telemetry.
- Command execution in the MAVLink bridge is opt-in.
- Ingestion requires a login or the `INGEST_API_KEY`.
- Status lights report real checks; unconfigured services say so.
