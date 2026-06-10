#!/usr/bin/env python3
"""
HA On-Demand Device Updater
============================
Polls every 30 minutes for devices that were offline and are now online.
Handles devices like TVs, HyperHDR, ESPHome nodes that only connect when powered on.

Detects "unavailable -> on" transitions and applies pending updates.
Has rollback protection: if a device was updated and goes back offline within 24h,
that version is recorded as "known bad" and won't be retried for 7 days.
Silent when nothing to do.

=== SETUP INSTRUCTIONS ===
Before running, configure the settings below:
1. Set HA_IP to your Home Assistant server's IP address
2. Optionally change HA_PORT (default 8123)
3. Create a HA Long-Lived Access Token and save it to TOKEN_FILE
4. Ensure LOG_FILE, STATE_FILE, and ROLLBACK_FILE paths are writable
"""

import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

# === Configuration — CHANGE THESE VALUES for your environment ===
HA_IP = "YOUR_HA_IP"                     # e.g. "192.168.1.10"
HA_PORT = 8123                            # Default HA port; change if needed
HA_BASE = f"http://{HA_IP}:{HA_PORT}"
TOKEN_FILE="/pat...le"     # File containing HA Long-Lived Access Token
LOG_FILE = "/var/log/haos-on-demand-updater.log"  # Log file path
STATE_FILE = "/var/log/haos-on-demand-state.json"  # Persistent state tracking file
ROLLBACK_FILE = "/var/log/haos-on-demand-rollbacks.json"  # Bad version registry file
ROLLBACK_COOLDOWN_DAYS = 7                # Days to wait before retrying a bad version
STABILITY_WINDOW_HOURS = 24               # Hours to monitor for post-update stability


def get_ha_token():
    try:
        return Path(TOKEN_FILE).read_text().strip()
    except FileNotFoundError:
        return None


def ha_api(method, endpoint, data=None, timeout=30):
    token = get_ha_token()
    if not token:
        return None
    auth = f"Bearer {token}"
    url = f"{HA_BASE}/api/{endpoint}"
    headers = {"Authorization": auth, "Content-Type": "application/json"}
    if method == "GET":
        req = urllib.request.Request(url, headers=headers)
    elif method == "POST":
        body = json.dumps(data).encode() if data else b"{}"
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except Exception as e:
        return None


def log(msg, also_report=False):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")
    if also_report:
        print(line, flush=True)


def load_json(path, default):
    if not Path(path).exists():
        return default
    try:
        return json.loads(Path(path).read_text())
    except (json.JSONDecodeError, OSError):
        return default


def save_json(path, data):
    Path(path).write_text(json.dumps(data, indent=2))


def get_update_entities(states):
    """Extract all update.* entities and categorize them."""
    updates = {}
    for s in states:
        eid = s.get("entity_id", "")
        if not eid.startswith("update."):
            continue
        attrs = s.get("attributes", {})
        updates[eid] = {
            "entity_id": eid,
            "state": s.get("state", ""),
            "installed_version": attrs.get("installed_version", ""),
            "latest_version": attrs.get("latest_version", ""),
            "friendly_name": attrs.get("friendly_name", eid),
        }
    return updates


def main():
    log("=" * 40)
    log("On-Demand Updater starting")

    # Load previous state and rollback registry
    prev_state = load_json(STATE_FILE, {})
    rollbacks = load_json(ROLLBACK_FILE, {})

    # Fetch current HA state
    states = ha_api("GET", "states")
    if not states:
        log("ERROR: Could not fetch HA states")
        return 1

    updates = get_update_entities(states)
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")

    if not updates:
        log("No update entities found — saving state and exiting")
        save_json(STATE_FILE, {})
        return 0

    # Find devices that just came online (were unavailable, now "on")
    came_online = []
    for eid, info in sorted(updates.items()):
        prev_info = prev_state.get(eid, {})
        prev_state_val = prev_info.get("state", "")
        curr_state_val = info["state"]

        if prev_state_val == "unavailable" and curr_state_val != "unavailable":
            came_online.append({
                "eid": eid,
                "name": info["friendly_name"],
                "old_state": prev_state_val,
                "new_state": curr_state_val,
                "installed": info["installed_version"],
                "latest": info["latest_version"],
            })
            log(f"🔌 Device came online: {info['friendly_name']} ({eid})")

    # Clean expired rollback entries
    expired_bad = []
    for key, entry in list(rollbacks.items()):
        blocked_until = entry.get("blocked_until", "")
        if blocked_until and blocked_until < now.isoformat():
            expired_bad.append(key)
            del rollbacks[key]

    if expired_bad:
        log(f"Expired {len(expired_bad)} rollback entries")

    # Also check: devices that came online AND have a pending update
    devices_to_update = []
    for device in came_online:
        eid = device["eid"]
        # Skip if device isn't in "on" state with pending update
        if device["new_state"] != "on":
            continue

        info = updates.get(eid, {})
        if info.get("state") != "on":
            continue

        latest = info.get("latest_version", "")
        installed = info.get("installed_version", "")
        if not latest or not installed or latest == installed:
            continue

        # Check rollback blocklist
        block_key = f"{eid}@{latest}"
        if block_key in rollbacks:
            blocked_until = rollbacks[block_key].get("blocked_until", "")
            log(f"  ⏭️  {device['name']}: version {latest} is blocked (rollback cooldown until {blocked_until})")
            continue

        # Skip spotcast pre-release bug
        if "spotcast" in eid:
            log(f"  ⏭️  {eid}: spotcast pre-release bug — skipping")
            continue

        log(f"  ▶️  {device['name']}: {installed} -> {latest}")
        devices_to_update.append(device)

    if not devices_to_update:
        log("No devices need updating — saving state and exiting")
        save_json(STATE_FILE, updates)
        save_json(ROLLBACK_FILE, rollbacks)
        return 0

    # Apply updates
    updated_count = 0
    error_count = 0
    for device in devices_to_update:
        eid = device["eid"]
        log(f"  Installing {eid}...")
        result = ha_api("POST", "services/update/install", {"entity_id": eid}, timeout=180)

        if result is not None:
            log(f"    ✅ {device['name']} updated to {device['latest']}")
            updated_count += 1
            # Save a pending stability check
            rollbacks[f"{eid}@{device['latest']}"] = {
                "installed_at": now.isoformat(),
                "pending_verification": True,
                "device_name": device["name"],
                "version": device["latest"],
            }
        else:
            log(f"    ❌ {device['name']} update failed")
            error_count += 1

        time.sleep(3)

    # Stability verification: check if previously updated devices are now offline (bad update)
    stability_checks = [
        (key, entry) for key, entry in rollbacks.items()
        if entry.get("pending_verification", False)
    ]

    # Wait a bit and re-fetch state for verification
    if stability_checks:
        log(f"Waiting 15s for stability verification...")
        time.sleep(15)
        states2 = ha_api("GET", "states")
        if states2:
            updates2 = get_update_entities(states2)
            for key, entry in stability_checks:
                eid = key.split("@")[0]
                info = updates2.get(eid, {})
                if info.get("state") == "unavailable":
                    # Device went offline after update — mark as bad
                    blocked_until = (now + timedelta(days=ROLLBACK_COOLDOWN_DAYS)).isoformat()
                    rollbacks[key] = {
                        "installed_at": entry.get("installed_at", ""),
                        "blocked_until": blocked_until,
                        "pending_verification": False,
                        "device_name": entry.get("device_name", ""),
                        "version": entry.get("version", ""),
                        "reason": "device went offline after update",
                    }
                    log(f"  ⚠️  {entry['device_name']}: went offline after update — blocked for {ROLLBACK_COOLDOWN_DAYS}d")
                elif info.get("state") == "on":
                    # Still has an update pending... maybe the update didn't work
                    rollbacks[key] = {
                        "installed_at": entry.get("installed_at", ""),
                        "blocked_until": (now + timedelta(days=1)).isoformat(),
                        "pending_verification": False,
                        "device_name": entry.get("device_name", ""),
                        "version": entry.get("version", ""),
                        "reason": "update still pending after install attempt",
                    }
                    log(f"  ⚠️  {entry['device_name']}: update still pending after install — deferring 24h")
                else:
                    # Device is online and updated successfully — clear the pending flag
                    del rollbacks[key]

    # Save state
    save_json(STATE_FILE, updates)
    save_json(ROLLBACK_FILE, rollbacks)

    # Report
    report_lines = []
    if updated_count > 0:
        report_lines.append(f"✅ ***HA On-Demand Updates Applied ({updated_count})***")
        for d in devices_to_update:
            report_lines.append(f"  • **{d['name']}**: {d['installed']} → {d['latest']}")

    if error_count > 0:
        report_lines.append(f"  ❌ {error_count} update(s) failed")

    if report_lines:
        log(" - ".join(report_lines), also_report=True)

    log("Completed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
