# WildGuard.ai

Wildlife conservation monitoring: a full-screen map and live feed, real
wildlife/weather/location data, and a backend that can work with as many
drones as possible (MAVLink natively; DJI, Parrot, Autel, Skydio and custom
aircraft through bridges). See [docs/DRONES.md](docs/DRONES.md).

## Run it (frontend + backend together)

No dependencies to install — the backend is Python standard library only.

```bash
INGEST_API_KEY=choose-a-long-secret \
ADMIN_USERNAME=admin ADMIN_PASSWORD=choose-a-password \
python3 backend/server.py
```

Open http://localhost:8000 — log in with the admin account, or create an
account from the login page. The map and live feed each fill the screen,
with ⛶ buttons for true fullscreen.

With video (MediaMTX converts drone RTSP/RTMP to browser HLS):

```bash
docker compose up --build
```

## Deploy

GitHub Pages serves only the static frontend; the backend needs a host.
`render.yaml` deploys it on Render, the `Dockerfile` works on Railway, Fly,
or any VPS. After deploying, point the static frontend at it once per
browser:

```js
localStorage.setItem('wildguard_api_base', 'https://your-backend.example')
```

Configuration is via environment variables — see `.env.example`
(`INGEST_API_KEY`, `ADMIN_USERNAME/PASSWORD`, `STREAM_URL`,
`SIMULATOR_ENABLED`, `EBIRD_API_KEY`).

## What is real, what is simulated

Real: user accounts, missions, detections, alerts, drone registry,
telemetry and command queue (SQLite), iNaturalist wildlife observations,
Open-Meteo weather, Nominatim geocoding, HLS/MP4 live stream playback,
and honest service-status checks.

Simulated, only when explicitly enabled (`SIMULATOR_ENABLED=true` or
`?simulator=1`, or choosing Simulator in the UI): training detections and
a virtual drone, always labelled as simulator. AI species identification
from video still needs a model/detector posting to `/api/detections` —
the API is ready for it; no fake detections are generated in real mode.

## API

`GET /api/health`, `/api/config`, `/api/status`, `/api/weather`,
`/api/geocode`, `/api/reverse`, `/api/wildlife/nearby`,
`/api/drone-adapters`, `/api/drones`, `/api/telemetry/latest`,
`/api/missions`, `/api/detections`, `/api/alerts`, `/api/stream`.
Writes: auth (`/api/auth/register|login|me|logout`), missions, detections,
alerts, drone registry, telemetry ingestion, and the per-drone command
queue bridges poll. Full contract in [docs/DRONES.md](docs/DRONES.md).

## Tests

```bash
python3 -m unittest discover -s backend/tests -v
```
