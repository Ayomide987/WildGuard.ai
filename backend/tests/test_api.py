import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridges"))
os.environ["INGEST_API_KEY"] = "test-ingest-key"

import server  # noqa: E402
import mavlink_bridge  # noqa: E402


def fake_fetcher(url, timeout=8, headers=None):
    if "open-meteo" in url:
        return {"current": {"temperature_2m": 24.5, "relative_humidity_2m": 67,
                            "wind_speed_10m": 12, "weather_code": 0},
                "hourly": {"visibility": [15000], "uv_index": [6]}}
    if "nominatim" in url and "search" in url:
        return [{"lat": "-1.5043", "lon": "35.1432", "display_name": "Maasai Mara, Kenya"}]
    if "nominatim" in url:
        return {"display_name": "Maasai Mara, Kenya", "address": {"country": "Kenya"}}
    if "inaturalist" in url:
        return {"total_results": 1, "results": [{
            "taxon": {"name": "Loxodonta africana", "preferred_common_name": "African Elephant"},
            "observed_on": "2026-12-01",
            "geojson": {"coordinates": [35.14, -1.50]},
            "uri": "https://www.inaturalist.org/observations/1",
        }]}
    if "gbif" in url:
        return {"results": []}
    raise AssertionError(f"Unexpected URL {url}")


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        backend = server.Backend(db_path=":memory:", fetcher=fake_fetcher)
        cls.httpd = server.make_server(host="127.0.0.1", port=0, backend=backend)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def call(self, method, path, payload=None, token=None, api_key=None):
        req = urllib.request.Request(
            self.base + path, method=method,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Content-Type": "application/json",
                     **({"Authorization": f"Bearer {token}"} if token else {}),
                     **({"X-API-Key": api_key} if api_key else {})},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def test_health_config_adapters(self):
        status, body = self.call("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        status, body = self.call("GET", "/api/drone-adapters")
        ids = {a["id"] for a in body["adapters"]}
        self.assertTrue({"mavlink", "dji", "parrot", "autel", "skydio", "generic_http"} <= ids)

    def test_external_proxies(self):
        status, body = self.call("GET", "/api/weather?lat=-1.5&lon=35.14")
        self.assertEqual(body["temperature_c"], 24.5)
        status, body = self.call("GET", "/api/geocode?q=Maasai%20Mara")
        self.assertEqual(body["results"][0]["display_name"], "Maasai Mara, Kenya")
        status, body = self.call("GET", "/api/wildlife/nearby?lat=-1.5&lon=35.14")
        self.assertEqual(body["results"][0]["species"], "African Elephant")
        status, body = self.call("GET", "/api/status")
        self.assertEqual(body["external"]["ebird"], "not_configured")

    def test_auth_and_missions(self):
        status, _ = self.call("POST", "/api/auth/register",
                              {"username": "ranger1", "password": "longpassword", "role": "ranger"})
        self.assertEqual(status, 201)
        status, body = self.call("POST", "/api/auth/login",
                                 {"username": "ranger1", "password": "wrongpassword"})
        self.assertEqual(status, 401)
        status, body = self.call("POST", "/api/auth/login",
                                 {"username": "ranger1", "password": "longpassword"})
        self.assertEqual(status, 200)
        token = body["token"]
        status, body = self.call("GET", "/api/auth/me", token=token)
        self.assertEqual(body["user"]["username"], "ranger1")
        status, body = self.call("POST", "/api/missions",
                                 {"name": "Dawn patrol", "type": "patrol"}, token=token)
        self.assertEqual(status, 201)
        mid = body["mission"]["id"]
        status, body = self.call("PATCH", f"/api/missions/{mid}", {"status": "active"}, token=token)
        self.assertEqual(body["mission"]["status"], "active")

    def test_drone_telemetry_command_flow(self):
        # Ingestion requires the API key (or a login).
        status, _ = self.call("POST", "/api/telemetry", {"drone_id": "alpha-1", "lat": -1.5, "lon": 35.14})
        self.assertEqual(status, 401)
        status, _ = self.call("POST", "/api/drones",
                              {"id": "alpha-1", "name": "Alpha", "adapter": "mavlink"},
                              api_key="test-ingest-key")
        self.assertEqual(status, 201)
        status, _ = self.call("POST", "/api/telemetry",
                              {"drone_id": "alpha-1", "lat": -1.5, "lon": 35.14,
                               "altitude_m": 120, "battery_pct": 87},
                              api_key="test-ingest-key")
        self.assertEqual(status, 201)
        status, body = self.call("GET", "/api/telemetry/latest")
        self.assertEqual(body["telemetry"][0]["battery_pct"], 87)

        # Operator queues a command; bridge polls and acknowledges it.
        self.call("POST", "/api/auth/register",
                  {"username": "pilot1", "password": "longpassword", "role": "pilot"})
        _, body = self.call("POST", "/api/auth/login",
                            {"username": "pilot1", "password": "longpassword"})
        token = body["token"]
        status, body = self.call("POST", "/api/drones/alpha-1/commands",
                                 {"type": "return_to_home"}, token=token)
        self.assertEqual(status, 201)
        cid = body["command"]["id"]
        status, body = self.call("GET", "/api/drones/alpha-1/commands?status=pending",
                                 api_key="test-ingest-key")
        self.assertEqual([c["id"] for c in body["commands"]], [cid])
        status, body = self.call("PATCH", f"/api/commands/{cid}",
                                 {"status": "completed", "result": "sent"}, api_key="test-ingest-key")
        self.assertEqual(body["command"]["status"], "completed")

    def test_detections_and_alerts(self):
        status, body = self.call("POST", "/api/detections",
                                 {"species": "African Elephant", "count": 3, "confidence": 0.92,
                                  "lat": -1.5, "lon": 35.14, "source": "camera-trap-7"},
                                 api_key="test-ingest-key")
        self.assertEqual(status, 201)
        status, body = self.call("GET", "/api/detections")
        self.assertEqual(body["detections"][0]["species"], "African Elephant")

    def test_frontend_fullscreen_hooks_present(self):
        for path, needle in [("/app.html", "mapFullscreen"), ("/app.html", "feedFullscreen"),
                             ("/app.html", "liveVideo"), ("/index.html", "/api/auth/login")]:
            with urllib.request.urlopen(self.base + path, timeout=5) as resp:
                self.assertIn(needle, resp.read().decode())


class MavlinkBridgeTest(unittest.TestCase):
    def test_normalise_and_translate(self):
        class Msg:
            def __init__(self, kind, **fields):
                self._kind = kind
                self.__dict__.update(fields)

            def get_type(self):
                return self._kind

        state = {}
        out = mavlink_bridge.normalise_telemetry(
            Msg("GLOBAL_POSITION_INT", lat=-15043000, lon=351432000,
                relative_alt=120000, hdg=9000, vx=300, vy=400), state)
        self.assertAlmostEqual(out["lat"], -1.5043)
        self.assertAlmostEqual(out["altitude_m"], 120)
        self.assertAlmostEqual(out["speed_mps"], 5)
        self.assertEqual(mavlink_bridge.translate_command({"type": "land"})[0], 21)
        self.assertEqual(
            mavlink_bridge.translate_command(
                {"type": "goto", "payload": {"lat": -1.5, "lon": 35.1}})[0], "goto")


if __name__ == "__main__":
    unittest.main()
