#!/usr/bin/env python3
"""WildGuard AI backend.

Standard-library-only API server so it can run anywhere Python 3.10+ runs:
locally, in Docker, or on a small VPS / PaaS without a dependency install.

It serves the static frontend (index.html / app.html) and a JSON API:

  GET  /api/health                     liveness + version
  GET  /api/config                     public runtime config (stream, simulator)
  GET  /api/status                     honest status of backend + external APIs
  GET  /api/weather?lat=&lon=          Open-Meteo proxy (normalised)
  GET  /api/geocode?q=                 Nominatim search proxy
  GET  /api/reverse?lat=&lon=          Nominatim reverse proxy
  GET  /api/wildlife/nearby?lat=&lon=  iNaturalist observations near a point
  POST /api/auth/register|login        user accounts (PBKDF2 password hashing)
  GET  /api/auth/me                    current user from bearer token
  POST /api/auth/logout
  GET/POST /api/missions               mission records
  PATCH /api/missions/<id>             update mission status
  GET/POST /api/detections             detection records (ingestion: auth or API key)
  GET/POST /api/alerts                 alert records
  PATCH /api/alerts/<id>               acknowledge an alert
  GET  /api/drone-adapters             supported drone integration adapters
  GET/POST /api/drones                 drone registry (any brand/protocol)
  GET  /api/drones/<id>                one drone + latest telemetry
  POST /api/telemetry                  telemetry ingestion (auth or API key)
  GET  /api/telemetry/latest           latest telemetry per drone
  POST /api/drones/<id>/commands       queue a command for a drone/bridge
  GET  /api/drones/<id>/commands       list commands (?status=pending for bridges)
  PATCH /api/commands/<id>             bridge acknowledges / completes a command
  GET/PUT /api/stream                  live-feed stream URL (PUT: admin only)

Drone strategy: WildGuard speaks one normalised telemetry/command model.
Brand-specific code lives in small "bridges" that run next to the drone
(companion computer, ground station, or vendor cloud) and talk to this API.
That is how one backend can support MAVLink aircraft natively and DJI,
Parrot, Autel, Skydio and custom aircraft through their SDKs/clouds.
See docs/DRONES.md.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import os
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "1.0.0"
ROOT = Path(__file__).resolve().parent.parent
USER_AGENT = "WildGuardAI/1.0 (wildlife conservation monitoring)"

# ---------------------------------------------------------------------------
# Drone adapter catalogue. "native" = WildGuard ships a bridge for it.
# "bridge" = works through a small bridge using the vendor SDK/cloud, which
# posts normalised telemetry to /api/telemetry and polls the command queue.
# "generic" = anything that can POST JSON.
# ---------------------------------------------------------------------------
DRONE_ADAPTERS = [
    {
        "id": "mavlink",
        "name": "MAVLink (ArduPilot / PX4)",
        "support": "native",
        "examples": ["ArduCopter/PX4 custom builds", "Holybro", "CubePilot", "many Yuneec models", "ModalAI VOXL"],
        "telemetry": "backend/bridges/mavlink_bridge.py (UDP/TCP/serial via pymavlink)",
        "commands": ["arm", "disarm", "takeoff", "land", "return_to_home", "goto", "set_mode"],
        "video": "RTSP/UDP camera -> MediaMTX -> HLS/WebRTC (see docker-compose.yml)",
    },
    {
        "id": "dji",
        "name": "DJI",
        "support": "bridge",
        "examples": ["Mavic", "Matrice", "Phantom", "Inspire", "DJI Dock"],
        "telemetry": "DJI Cloud API (MQTT) or Mobile SDK app posting to /api/telemetry",
        "commands": ["takeoff", "land", "return_to_home", "goto", "start_mission"],
        "video": "DJI Cloud API live stream (RTMP/GB28181) -> MediaMTX -> HLS/WebRTC",
        "note": "DJI has no public direct-control API from a web server; control goes through the DJI app/SDK or FlightHub Cloud API, so a bridge is required.",
    },
    {
        "id": "parrot",
        "name": "Parrot",
        "support": "bridge",
        "examples": ["ANAFI", "ANAFI Ai", "ANAFI USA"],
        "telemetry": "Parrot Olympe (Python) / Ground SDK bridge posting to /api/telemetry",
        "commands": ["takeoff", "land", "return_to_home", "goto"],
        "video": "ANAFI RTSP stream -> MediaMTX -> HLS/WebRTC",
    },
    {
        "id": "autel",
        "name": "Autel Robotics",
        "support": "bridge",
        "examples": ["EVO II", "EVO Max", "Dragonfish"],
        "telemetry": "Autel SDK / companion app bridge posting to /api/telemetry",
        "commands": ["takeoff", "land", "return_to_home", "goto"],
        "video": "RTSP where available -> MediaMTX -> HLS/WebRTC",
    },
    {
        "id": "skydio",
        "name": "Skydio",
        "support": "bridge",
        "examples": ["Skydio 2+", "X10", "Dock"],
        "telemetry": "Skydio Cloud API polling bridge posting to /api/telemetry",
        "commands": ["start_mission"],
        "video": "Skydio Cloud live stream where the plan allows it",
    },
    {
        "id": "generic_http",
        "name": "Generic HTTP / custom aircraft",
        "support": "generic",
        "examples": ["Custom builds", "Raspberry Pi / Jetson companion computers", "camera traps", "ground sensors"],
        "telemetry": "POST JSON to /api/telemetry with the ingestion API key",
        "commands": ["any command your bridge understands; poll /api/drones/<id>/commands?status=pending"],
        "video": "Publish RTSP/RTMP to MediaMTX, or set any HLS/MP4 URL via PUT /api/stream",
    },
    {
        "id": "simulator",
        "name": "Simulator (training / demo only)",
        "support": "native",
        "examples": ["Browser simulator, clearly labelled in the UI"],
        "telemetry": "Generated in the browser; never presented as a real drone",
        "commands": [],
        "video": "None",
    },
]
ADAPTER_IDS = {a["id"] for a in DRONE_ADAPTERS}
COMMAND_TYPES = {
    "arm", "disarm", "takeoff", "land", "return_to_home", "goto",
    "set_mode", "start_mission", "stop_mission", "take_photo",
    "start_recording", "stop_recording", "custom",
}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def env_bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def fetch_json(url: str, timeout: float = 8.0, headers: dict | None = None):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed public APIs
        return json.loads(resp.read().decode("utf-8"))


class Store:
    """SQLite storage. One file, no external database needed to get started."""

    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self):
        with self.lock, self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users(
                    id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL, name TEXT, role TEXT NOT NULL DEFAULT 'ranger',
                    organization TEXT, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions(
                    token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL, expires_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE IF NOT EXISTS drones(
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, adapter TEXT NOT NULL,
                    model TEXT, stream_url TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS telemetry(
                    id INTEGER PRIMARY KEY, drone_id TEXT NOT NULL, ts TEXT NOT NULL,
                    lat REAL, lon REAL, altitude_m REAL, speed_mps REAL, heading_deg REAL,
                    battery_pct REAL, status TEXT, raw TEXT);
                CREATE TABLE IF NOT EXISTS commands(
                    id INTEGER PRIMARY KEY, drone_id TEXT NOT NULL, type TEXT NOT NULL,
                    payload TEXT, status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, result TEXT);
                CREATE TABLE IF NOT EXISTS missions(
                    id INTEGER PRIMARY KEY, name TEXT, type TEXT, status TEXT NOT NULL DEFAULT 'planned',
                    drone_id TEXT, params TEXT, created_by TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS detections(
                    id INTEGER PRIMARY KEY, species TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 1,
                    confidence REAL, type TEXT NOT NULL DEFAULT 'wildlife',
                    lat REAL, lon REAL, drone_id TEXT, source TEXT NOT NULL DEFAULT 'api',
                    created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS alerts(
                    id INTEGER PRIMARY KEY, title TEXT NOT NULL, message TEXT,
                    severity TEXT NOT NULL DEFAULT 'info', acknowledged INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL);
                """
            )

    # -- generic helpers -----------------------------------------------------
    def execute(self, sql, params=()):
        with self.lock, self.conn:
            cur = self.conn.execute(sql, params)
            return cur.lastrowid

    def query(self, sql, params=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def one(self, sql, params=()):
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def get_setting(self, key, default=None):
        row = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return row["value"] if row else default

    def set_setting(self, key, value):
        self.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 240_000)
    return f"pbkdf2${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, salt_hex, digest_hex = stored.split("$")
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), 240_000)
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, AttributeError):
        return False


class Backend:
    def __init__(self, db_path=None, fetcher=fetch_json):
        self.store = Store(db_path or os.environ.get("DATABASE_PATH", str(ROOT / "backend" / "wildguard.db")))
        self.fetcher = fetcher
        self.ingest_key = os.environ.get("INGEST_API_KEY", "")
        self.simulator_enabled = env_bool("SIMULATOR_ENABLED", False)
        self.ebird_key = os.environ.get("EBIRD_API_KEY", "")
        self._seed_admin()
        self._status_cache = (0.0, None)

    def _seed_admin(self):
        username = os.environ.get("ADMIN_USERNAME", "").strip()
        password = os.environ.get("ADMIN_PASSWORD", "")
        if username and password and not self.store.one("SELECT id FROM users WHERE username=?", (username,)):
            self.store.execute(
                "INSERT INTO users(username,password_hash,name,role,organization,created_at) VALUES(?,?,?,?,?,?)",
                (username, hash_password(password), "Administrator", "admin", "custom", utcnow()),
            )

    # -- auth ----------------------------------------------------------------
    def create_user(self, username, password, name="", role="ranger", organization=""):
        if len(username) < 3 or len(password) < 8:
            raise ValueError("Username must be 3+ characters and password 8+ characters")
        if role not in {"ranger", "researcher", "admin", "pilot"}:
            raise ValueError("Invalid role")
        if self.store.one("SELECT id FROM users WHERE username=?", (username,)):
            raise ValueError("Username already exists")
        uid = self.store.execute(
            "INSERT INTO users(username,password_hash,name,role,organization,created_at) VALUES(?,?,?,?,?,?)",
            (username, hash_password(password), name or username, role, organization, utcnow()),
        )
        return self.public_user(self.store.one("SELECT * FROM users WHERE id=?", (uid,)))

    @staticmethod
    def public_user(row):
        if not row:
            return None
        return {k: row[k] for k in ("id", "username", "name", "role", "organization", "created_at")}

    def login(self, username, password):
        row = self.store.one("SELECT * FROM users WHERE username=?", (username,))
        if not row or not check_password(password, row["password_hash"]):
            return None
        token = secrets.token_urlsafe(32)
        self.store.execute(
            "INSERT INTO sessions(token_hash,user_id,created_at,expires_at) VALUES(?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), row["id"], utcnow(), time.time() + 7 * 86400),
        )
        return {"token": token, "user": self.public_user(row)}

    def user_for_token(self, token):
        if not token:
            return None
        row = self.store.one(
            "SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id "
            "WHERE s.token_hash=? AND s.expires_at>?",
            (hashlib.sha256(token.encode()).hexdigest(), time.time()),
        )
        return self.public_user(row)

    def logout(self, token):
        if token:
            self.store.execute(
                "DELETE FROM sessions WHERE token_hash=?",
                (hashlib.sha256(token.encode()).hexdigest(),),
            )

    def authorised_ingest(self, handler, user) -> bool:
        if user:
            return True
        key = handler.headers.get("X-API-Key", "")
        return bool(self.ingest_key) and hmac.compare_digest(key, self.ingest_key)

    # -- external data ---------------------------------------------------------
    def weather(self, lat, lon):
        url = (
            "https://api.open-meteo.com/v1/forecast"
            f"?latitude={lat}&longitude={lon}&current=temperature_2m,relative_humidity_2m,"
            "wind_speed_10m,weather_code&hourly=visibility,uv_index&forecast_days=1"
        )
        data = self.fetcher(url)
        cur = data.get("current", {})
        hourly = data.get("hourly", {})
        return {
            "source": "open-meteo",
            "temperature_c": cur.get("temperature_2m"),
            "humidity_pct": cur.get("relative_humidity_2m"),
            "wind_kmh": cur.get("wind_speed_10m"),
            "weather_code": cur.get("weather_code"),
            "visibility_m": (hourly.get("visibility") or [None])[0],
            "uv_index": (hourly.get("uv_index") or [None])[0],
            # Compatibility shape used by the existing frontend panels.
            "current_weather": {
                "temperature": cur.get("temperature_2m"),
                "windspeed": cur.get("wind_speed_10m"),
                "weathercode": cur.get("weather_code"),
            },
            "hourly": {
                "relative_humidity_2m": [cur.get("relative_humidity_2m")],
                "visibility": hourly.get("visibility") or [None],
                "uv_index": hourly.get("uv_index") or [None],
            },
        }

    def geocode(self, q):
        url = "https://nominatim.openstreetmap.org/search?format=json&limit=5&addressdetails=1&q=" + urllib.parse.quote(q)
        return [
            {"lat": float(r["lat"]), "lon": float(r["lon"]), "display_name": r.get("display_name", "")}
            for r in self.fetcher(url)
        ]

    def reverse(self, lat, lon):
        url = f"https://nominatim.openstreetmap.org/reverse?format=json&lat={lat}&lon={lon}&addressdetails=1"
        data = self.fetcher(url)
        return {"display_name": data.get("display_name", ""), "address": data.get("address", {})}

    def wildlife_nearby(self, lat, lon, radius_km=50, per_page=50):
        url = (
            "https://api.inaturalist.org/v1/observations"
            f"?lat={lat}&lng={lon}&radius={radius_km}&per_page={per_page}&order_by=observed_on"
        )
        data = self.fetcher(url)
        results = []
        for obs in data.get("results", []):
            taxon = obs.get("taxon") or {}
            geo = obs.get("geojson") or {}
            coords = geo.get("coordinates") or [None, None]
            results.append(
                {
                    "species": taxon.get("preferred_common_name") or taxon.get("name") or "Unknown",
                    "scientific_name": taxon.get("name"),
                    "observed_on": obs.get("observed_on"),
                    "lat": coords[1],
                    "lon": coords[0],
                    "url": obs.get("uri"),
                    "source": "inaturalist",
                }
            )
        return {"source": "inaturalist", "total": data.get("total_results"), "results": results}

    def external_status(self):
        now = time.time()
        cached_at, cached = self._status_cache
        if cached and now - cached_at < 60:
            return cached
        checks = {}

        def check(name, url, headers=None):
            try:
                self.fetcher(url, timeout=5, headers=headers)
                checks[name] = "connected"
            except Exception:
                checks[name] = "unreachable"

        check("inaturalist", "https://api.inaturalist.org/v1/observations?per_page=1")
        check("gbif", "https://api.gbif.org/v1/species/search?q=Loxodonta&limit=1")
        check("open_meteo", "https://api.open-meteo.com/v1/forecast?latitude=0&longitude=0&current=temperature_2m")
        checks["ebird"] = "configured" if self.ebird_key else "not_configured"
        self._status_cache = (now, checks)
        return checks

    def config(self):
        return {
            "version": VERSION,
            "simulator_enabled": self.simulator_enabled,
            "stream_url": self.store.get_setting("stream_url", os.environ.get("STREAM_URL", "")),
            "ebird_configured": bool(self.ebird_key),
            "ingest_key_required": bool(self.ingest_key),
        }


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------

def _float(value, name):
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number") from None


def _lat_lon(params):
    lat = _float(params.get("lat", [None])[0], "lat")
    lon = _float(params.get("lon", params.get("lng", [None]))[0], "lon")
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("lat/lon out of range")
    return lat, lon


class Handler(BaseHTTPRequestHandler):
    backend: Backend = None  # set by make_server
    server_version = f"WildGuard/{VERSION}"

    def log_message(self, fmt, *args):  # keep logs readable
        print(f"{self.address_string()} {fmt % args}")

    # -- plumbing ------------------------------------------------------------
    def send_json(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _cors(self):
        origin = os.environ.get("ALLOWED_ORIGINS", "*")
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-API-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, PUT, OPTIONS")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def body_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1_000_000:
            raise ValueError("Request body too large")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            raise ValueError("Body must be JSON") from None
        if not isinstance(data, dict):
            raise ValueError("Body must be a JSON object")
        return data

    def current_user(self):
        auth = self.headers.get("Authorization", "")
        token = auth[7:] if auth.lower().startswith("bearer ") else ""
        return self.backend.user_for_token(token), token

    def require_user(self):
        user, _ = self.current_user()
        if not user:
            self.send_json({"error": "Login required"}, 401)
        return user

    def require_ingest(self):
        user, _ = self.current_user()
        if not self.backend.authorised_ingest(self, user):
            self.send_json(
                {"error": "Login or a valid X-API-Key ingestion key is required"}, 401
            )
            return False
        return True

    # -- routing ---------------------------------------------------------------
    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_PATCH(self):
        self._route("PATCH")

    def do_PUT(self):
        self._route("PUT")

    def _route(self, method):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        params = urllib.parse.parse_qs(parsed.query)
        try:
            if path.startswith("/api/"):
                self.api(method, path, params)
            elif method == "GET":
                self.static(path)
            else:
                self.send_json({"error": "Not found"}, 404)
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
        except urllib.error.URLError as exc:
            self.send_json({"error": f"External service unreachable: {exc.reason}"}, 502)
        except Exception as exc:  # never leak a stack trace to clients
            print(f"ERROR {method} {path}: {exc!r}")
            self.send_json({"error": "Internal server error"}, 500)

    def static(self, path):
        if path == "/":
            path = "/index.html"
        target = (ROOT / path.lstrip("/")).resolve()
        allowed_suffixes = {".html", ".css", ".js", ".png", ".jpg", ".jpeg", ".svg", ".ico", ".webp"}
        if ROOT not in target.parents or target.suffix.lower() not in allowed_suffixes or not target.is_file():
            self.send_json({"error": "Not found"}, 404)
            return
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(target.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # -- API -------------------------------------------------------------------
    def api(self, method, path, params):
        b, store = self.backend, self.backend.store
        parts = [p for p in path.split("/") if p]  # ['api', ...]

        if method == "GET" and path == "/api/health":
            return self.send_json({"ok": True, "service": "wildguard-backend", "version": VERSION, "time": utcnow()})
        if method == "GET" and path == "/api/config":
            return self.send_json(b.config())
        if method == "GET" and path == "/api/status":
            drones = store.query("SELECT COUNT(*) AS n FROM drones")[0]["n"]
            latest = store.one("SELECT MAX(ts) AS ts FROM telemetry")
            return self.send_json({
                "backend": "connected",
                "database": "connected",
                "external": b.external_status(),
                "stream_configured": bool(b.config()["stream_url"]),
                "simulator_enabled": b.simulator_enabled,
                "registered_drones": drones,
                "last_telemetry_at": latest["ts"] if latest else None,
            })
        if method == "GET" and path == "/api/weather":
            lat, lon = _lat_lon(params)
            return self.send_json(b.weather(lat, lon))
        if method == "GET" and path == "/api/geocode":
            q = params.get("q", [""])[0].strip()
            if not q:
                raise ValueError("q is required")
            return self.send_json({"results": b.geocode(q)})
        if method == "GET" and path == "/api/reverse":
            lat, lon = _lat_lon(params)
            return self.send_json(b.reverse(lat, lon))
        if method == "GET" and path == "/api/wildlife/nearby":
            lat, lon = _lat_lon(params)
            radius = min(max(_float(params.get("radius_km", [50])[0], "radius_km"), 1), 200)
            return self.send_json(b.wildlife_nearby(lat, lon, radius))

        # Auth
        if method == "POST" and path == "/api/auth/register":
            data = self.body_json()
            user = b.create_user(
                str(data.get("username", "")).strip(), str(data.get("password", "")),
                str(data.get("name", "")), str(data.get("role", "ranger")),
                str(data.get("organization", "")),
            )
            return self.send_json({"user": user}, 201)
        if method == "POST" and path == "/api/auth/login":
            data = self.body_json()
            result = b.login(str(data.get("username", "")).strip(), str(data.get("password", "")))
            if not result:
                return self.send_json({"error": "Invalid username or password"}, 401)
            return self.send_json(result)
        if method == "GET" and path == "/api/auth/me":
            user = self.require_user()
            if user:
                return self.send_json({"user": user})
            return
        if method == "POST" and path == "/api/auth/logout":
            _, token = self.current_user()
            b.logout(token)
            return self.send_json({"ok": True})

        # Stream config
        if method == "GET" and path == "/api/stream":
            return self.send_json({"stream_url": b.config()["stream_url"]})
        if method == "PUT" and path == "/api/stream":
            user = self.require_user()
            if not user:
                return
            if user["role"] != "admin":
                return self.send_json({"error": "Admin role required"}, 403)
            url = str(self.body_json().get("stream_url", "")).strip()
            if url and not url.startswith(("https://", "http://")):
                raise ValueError("stream_url must be an http(s) HLS/MP4/WebM URL browsers can play")
            store.set_setting("stream_url", url)
            return self.send_json({"stream_url": url})

        # Drone adapters + registry
        if method == "GET" and path == "/api/drone-adapters":
            return self.send_json({"adapters": DRONE_ADAPTERS})
        if method == "GET" and path == "/api/drones":
            drones = store.query("SELECT * FROM drones ORDER BY name")
            for d in drones:
                d["latest_telemetry"] = store.one(
                    "SELECT * FROM telemetry WHERE drone_id=? ORDER BY id DESC LIMIT 1", (d["id"],)
                )
            return self.send_json({"drones": drones})
        if method == "POST" and path == "/api/drones":
            if not self.require_ingest():
                return
            data = self.body_json()
            drone_id = str(data.get("id", "")).strip()
            adapter = str(data.get("adapter", "generic_http")).strip()
            if not drone_id:
                raise ValueError("id is required (a stable id for this aircraft)")
            if adapter not in ADAPTER_IDS:
                raise ValueError(f"adapter must be one of: {', '.join(sorted(ADAPTER_IDS))}")
            now = utcnow()
            store.execute(
                """INSERT INTO drones(id,name,adapter,model,stream_url,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                   name=excluded.name, adapter=excluded.adapter, model=excluded.model,
                   stream_url=excluded.stream_url, updated_at=excluded.updated_at""",
                (drone_id, str(data.get("name") or drone_id), adapter,
                 str(data.get("model", "")), str(data.get("stream_url", "")), now, now),
            )
            return self.send_json({"drone": store.one("SELECT * FROM drones WHERE id=?", (drone_id,))}, 201)
        if method == "GET" and len(parts) == 3 and parts[1] == "drones":
            drone = store.one("SELECT * FROM drones WHERE id=?", (parts[2],))
            if not drone:
                return self.send_json({"error": "Drone not found"}, 404)
            drone["latest_telemetry"] = store.one(
                "SELECT * FROM telemetry WHERE drone_id=? ORDER BY id DESC LIMIT 1", (parts[2],)
            )
            return self.send_json({"drone": drone})

        # Telemetry ingestion / latest
        if method == "POST" and path == "/api/telemetry":
            if not self.require_ingest():
                return
            data = self.body_json()
            drone_id = str(data.get("drone_id", "")).strip()
            if not drone_id:
                raise ValueError("drone_id is required")
            if not store.one("SELECT id FROM drones WHERE id=?", (drone_id,)):
                adapter = str(data.get("adapter", "generic_http"))
                if adapter not in ADAPTER_IDS:
                    adapter = "generic_http"
                now = utcnow()
                store.execute(
                    "INSERT INTO drones(id,name,adapter,model,stream_url,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                    (drone_id, str(data.get("name") or drone_id), adapter,
                     str(data.get("model", "")), str(data.get("stream_url", "")), now, now),
                )
            lat = data.get("lat", data.get("latitude"))
            lon = data.get("lon", data.get("longitude"))
            tid = store.execute(
                """INSERT INTO telemetry(drone_id,ts,lat,lon,altitude_m,speed_mps,heading_deg,
                   battery_pct,status,raw) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (drone_id, str(data.get("ts") or utcnow()),
                 _float(lat, "lat") if lat is not None else None,
                 _float(lon, "lon") if lon is not None else None,
                 data.get("altitude_m"), data.get("speed_mps"), data.get("heading_deg"),
                 data.get("battery_pct"), str(data.get("status", "online")),
                 json.dumps(data)[:4000]),
            )
            return self.send_json({"ok": True, "telemetry_id": tid}, 201)
        if method == "GET" and path == "/api/telemetry/latest":
            rows = store.query(
                """SELECT t.* FROM telemetry t JOIN
                   (SELECT drone_id, MAX(id) AS max_id FROM telemetry GROUP BY drone_id) m
                   ON t.id=m.max_id ORDER BY t.drone_id"""
            )
            return self.send_json({"telemetry": rows})

        # Command queue (bridges poll this; the UI / operators enqueue)
        if len(parts) == 4 and parts[1] == "drones" and parts[3] == "commands":
            drone_id = parts[2]
            if method == "POST":
                user = self.require_user()
                if not user:
                    return
                data = self.body_json()
                ctype = str(data.get("type", "")).strip()
                if ctype not in COMMAND_TYPES:
                    raise ValueError(f"type must be one of: {', '.join(sorted(COMMAND_TYPES))}")
                if not store.one("SELECT id FROM drones WHERE id=?", (drone_id,)):
                    return self.send_json({"error": "Drone not found; register it first"}, 404)
                now = utcnow()
                cid = store.execute(
                    "INSERT INTO commands(drone_id,type,payload,status,created_at,updated_at) VALUES(?,?,?,'pending',?,?)",
                    (drone_id, ctype, json.dumps(data.get("payload") or {}), now, now),
                )
                return self.send_json({"command": store.one("SELECT * FROM commands WHERE id=?", (cid,))}, 201)
            if method == "GET":
                if not self.require_ingest():
                    return
                status = params.get("status", [""])[0]
                sql = "SELECT * FROM commands WHERE drone_id=?"
                args = [drone_id]
                if status:
                    sql += " AND status=?"
                    args.append(status)
                return self.send_json({"commands": store.query(sql + " ORDER BY id", args)})
        if method == "PATCH" and len(parts) == 3 and parts[1] == "commands":
            if not self.require_ingest():
                return
            data = self.body_json()
            status = str(data.get("status", "")).strip()
            if status not in {"acknowledged", "completed", "failed"}:
                raise ValueError("status must be acknowledged, completed or failed")
            store.execute(
                "UPDATE commands SET status=?, result=?, updated_at=? WHERE id=?",
                (status, str(data.get("result", ""))[:2000], utcnow(), parts[2]),
            )
            row = store.one("SELECT * FROM commands WHERE id=?", (parts[2],))
            if not row:
                return self.send_json({"error": "Command not found"}, 404)
            return self.send_json({"command": row})

        # Missions
        if path == "/api/missions" and method == "GET":
            return self.send_json({"missions": store.query("SELECT * FROM missions ORDER BY id DESC LIMIT 100")})
        if path == "/api/missions" and method == "POST":
            user = self.require_user()
            if not user:
                return
            data = self.body_json()
            now = utcnow()
            mid = store.execute(
                """INSERT INTO missions(name,type,status,drone_id,params,created_by,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (str(data.get("name", "Mission")), str(data.get("type", "patrol")),
                 str(data.get("status", "planned")), str(data.get("drone_id", "")),
                 json.dumps(data.get("params") or {}), user["username"], now, now),
            )
            return self.send_json({"mission": store.one("SELECT * FROM missions WHERE id=?", (mid,))}, 201)
        if method == "PATCH" and len(parts) == 3 and parts[1] == "missions":
            user = self.require_user()
            if not user:
                return
            status = str(self.body_json().get("status", "")).strip()
            if status not in {"planned", "active", "completed", "aborted"}:
                raise ValueError("Invalid mission status")
            store.execute("UPDATE missions SET status=?, updated_at=? WHERE id=?", (status, utcnow(), parts[2]))
            row = store.one("SELECT * FROM missions WHERE id=?", (parts[2],))
            if not row:
                return self.send_json({"error": "Mission not found"}, 404)
            return self.send_json({"mission": row})

        # Detections
        if path == "/api/detections" and method == "GET":
            limit = min(int(params.get("limit", [50])[0]), 500)
            return self.send_json(
                {"detections": store.query("SELECT * FROM detections ORDER BY id DESC LIMIT ?", (limit,))}
            )
        if path == "/api/detections" and method == "POST":
            if not self.require_ingest():
                return
            data = self.body_json()
            species = str(data.get("species", "")).strip()
            if not species:
                raise ValueError("species is required")
            did = store.execute(
                """INSERT INTO detections(species,count,confidence,type,lat,lon,drone_id,source,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (species, int(data.get("count", 1)), data.get("confidence"),
                 str(data.get("type", "wildlife")), data.get("lat"), data.get("lon"),
                 str(data.get("drone_id", "")), str(data.get("source", "api")), utcnow()),
            )
            return self.send_json({"detection": store.one("SELECT * FROM detections WHERE id=?", (did,))}, 201)

        # Alerts
        if path == "/api/alerts" and method == "GET":
            return self.send_json({"alerts": store.query("SELECT * FROM alerts ORDER BY id DESC LIMIT 100")})
        if path == "/api/alerts" and method == "POST":
            if not self.require_ingest():
                return
            data = self.body_json()
            title = str(data.get("title", "")).strip()
            if not title:
                raise ValueError("title is required")
            aid = store.execute(
                "INSERT INTO alerts(title,message,severity,created_at) VALUES(?,?,?,?)",
                (title, str(data.get("message", "")), str(data.get("severity", "info")), utcnow()),
            )
            return self.send_json({"alert": store.one("SELECT * FROM alerts WHERE id=?", (aid,))}, 201)
        if method == "PATCH" and len(parts) == 3 and parts[1] == "alerts":
            user = self.require_user()
            if not user:
                return
            store.execute("UPDATE alerts SET acknowledged=1 WHERE id=?", (parts[2],))
            row = store.one("SELECT * FROM alerts WHERE id=?", (parts[2],))
            if not row:
                return self.send_json({"error": "Alert not found"}, 404)
            return self.send_json({"alert": row})

        return self.send_json({"error": "Not found"}, 404)


def make_server(host="0.0.0.0", port=None, backend=None):
    handler = type("BoundHandler", (Handler,), {"backend": backend or Backend()})
    return ThreadingHTTPServer((host, int(port or os.environ.get("PORT", "8000"))), handler)


if __name__ == "__main__":
    server = make_server()
    print(f"WildGuard backend v{VERSION} listening on http://{server.server_address[0]}:{server.server_address[1]}")
    print("Frontend: /  API: /api/health  Drones: /api/drone-adapters")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
