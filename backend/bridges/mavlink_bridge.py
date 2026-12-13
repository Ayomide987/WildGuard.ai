#!/usr/bin/env python3
"""MAVLink bridge: ArduPilot / PX4 (and other MAVLink) aircraft -> WildGuard.

Runs wherever the drone link is: a ground-station laptop, a Raspberry Pi /
Jetson companion computer, or a cloud VM receiving forwarded MAVLink UDP.

It does two things:
  1. Reads MAVLink telemetry (GLOBAL_POSITION_INT, SYS_STATUS, HEARTBEAT)
     and POSTs normalised telemetry to the WildGuard backend.
  2. Polls the WildGuard command queue and translates commands
     (arm/disarm/takeoff/land/return_to_home/goto/set_mode) to MAVLink.

Setup:
  pip install pymavlink
  WILDGUARD_API=https://your-backend.example \
  INGEST_API_KEY=... DRONE_ID=alpha-1 \
  MAVLINK_CONNECTION=udpin:0.0.0.0:14550 \
  python3 backend/bridges/mavlink_bridge.py

Common MAVLINK_CONNECTION values:
  udpin:0.0.0.0:14550        telemetry radio / SITL / forwarded UDP
  tcp:127.0.0.1:5760         SITL
  /dev/ttyUSB0,57600         serial telemetry radio
  /dev/ttyACM0,115200        USB flight controller

Safety: command execution is OFF unless ALLOW_COMMANDS=1. Telemetry-only is
the safe default. Never enable commands without a pilot able to take over.
"""

from __future__ import annotations

import json
import os
import time
import urllib.request

API = os.environ.get("WILDGUARD_API", "http://127.0.0.1:8000").rstrip("/")
API_KEY = os.environ.get("INGEST_API_KEY", "")
DRONE_ID = os.environ.get("DRONE_ID", "mavlink-1")
DRONE_NAME = os.environ.get("DRONE_NAME", DRONE_ID)
CONNECTION = os.environ.get("MAVLINK_CONNECTION", "udpin:0.0.0.0:14550")
ALLOW_COMMANDS = os.environ.get("ALLOW_COMMANDS", "0") == "1"


def api(method: str, path: str, payload: dict | None = None):
    req = urllib.request.Request(
        API + path,
        method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json", "X-API-Key": API_KEY},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode() or "{}")


def normalise_telemetry(msg, state: dict) -> dict | None:
    """Fold one MAVLink message into the normalised telemetry dict.

    Pure function (msg is any object with get_type() and fields) so it can be
    unit-tested without pymavlink or a real aircraft.
    """
    kind = msg.get_type()
    if kind == "GLOBAL_POSITION_INT":
        state.update(
            lat=msg.lat / 1e7,
            lon=msg.lon / 1e7,
            altitude_m=msg.relative_alt / 1000.0,
            heading_deg=msg.hdg / 100.0 if msg.hdg != 65535 else None,
            speed_mps=((msg.vx**2 + msg.vy**2) ** 0.5) / 100.0,
        )
    elif kind == "SYS_STATUS":
        if msg.battery_remaining >= 0:
            state["battery_pct"] = float(msg.battery_remaining)
    elif kind == "HEARTBEAT":
        state["status"] = "online"
        state["armed"] = bool(msg.base_mode & 128)  # MAV_MODE_FLAG_SAFETY_ARMED
    else:
        return None
    return {"drone_id": DRONE_ID, "adapter": "mavlink", "name": DRONE_NAME, **state}


# MAV_CMD values (from the MAVLink common message set)
MAV_CMD = {
    "arm": (400, [1, 0, 0, 0, 0, 0, 0]),            # COMPONENT_ARM_DISARM
    "disarm": (400, [0, 0, 0, 0, 0, 0, 0]),
    "takeoff": (22, [0, 0, 0, 0, 0, 0, 10]),         # NAV_TAKEOFF, alt in param7
    "land": (21, [0, 0, 0, 0, 0, 0, 0]),             # NAV_LAND
    "return_to_home": (20, [0, 0, 0, 0, 0, 0, 0]),   # NAV_RETURN_TO_LAUNCH
}


def translate_command(command: dict):
    """Return (mav_cmd, params) or ('goto', lat, lon, alt) or None."""
    ctype = command.get("type")
    payload = command.get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            payload = {}
    if ctype == "goto":
        return ("goto", float(payload["lat"]), float(payload["lon"]), float(payload.get("altitude_m", 30)))
    if ctype == "takeoff":
        cmd, params = MAV_CMD["takeoff"]
        params = list(params)
        params[6] = float(payload.get("altitude_m", 10))
        return (cmd, params)
    if ctype in MAV_CMD:
        cmd, params = MAV_CMD[ctype]
        return (cmd, list(params))
    return None


def main():
    try:
        from pymavlink import mavutil
    except ImportError:
        raise SystemExit("pymavlink is required: pip install pymavlink") from None

    print(f"Connecting to MAVLink: {CONNECTION}")
    link = mavutil.mavlink_connection(CONNECTION)
    link.wait_heartbeat(timeout=30)
    print(f"Heartbeat from system {link.target_system}, component {link.target_component}")
    print(f"Reporting as drone '{DRONE_ID}' to {API}; commands {'ENABLED' if ALLOW_COMMANDS else 'disabled (telemetry only)'}")

    api("POST", "/api/drones", {"id": DRONE_ID, "name": DRONE_NAME, "adapter": "mavlink"})
    state: dict = {}
    last_post = 0.0
    last_poll = 0.0
    while True:
        msg = link.recv_match(blocking=True, timeout=1)
        if msg is not None:
            telemetry = normalise_telemetry(msg, state)
            if telemetry and time.time() - last_post >= 1.0 and "lat" in telemetry:
                try:
                    api("POST", "/api/telemetry", telemetry)
                    last_post = time.time()
                except Exception as exc:
                    print(f"Telemetry post failed: {exc}")

        if ALLOW_COMMANDS and time.time() - last_poll >= 2.0:
            last_poll = time.time()
            try:
                pending = api("GET", f"/api/drones/{DRONE_ID}/commands?status=pending").get("commands", [])
            except Exception as exc:
                print(f"Command poll failed: {exc}")
                pending = []
            for command in pending:
                translated = translate_command(command)
                try:
                    if translated is None:
                        raise ValueError(f"Unsupported command: {command.get('type')}")
                    if translated[0] == "goto":
                        _, lat, lon, alt = translated
                        link.mav.set_position_target_global_int_send(
                            0, link.target_system, link.target_component,
                            mavutil.mavlink.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT,
                            0b110111111000, int(lat * 1e7), int(lon * 1e7), alt,
                            0, 0, 0, 0, 0, 0, 0, 0,
                        )
                    else:
                        cmd, params = translated
                        link.mav.command_long_send(
                            link.target_system, link.target_component, cmd, 0, *params
                        )
                    api("PATCH", f"/api/commands/{command['id']}",
                        {"status": "completed", "result": "sent to aircraft via MAVLink"})
                    print(f"Executed command {command['id']}: {command['type']}")
                except Exception as exc:
                    api("PATCH", f"/api/commands/{command['id']}",
                        {"status": "failed", "result": str(exc)})
                    print(f"Command {command['id']} failed: {exc}")


if __name__ == "__main__":
    main()
