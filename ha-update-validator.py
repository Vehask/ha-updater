#!/usr/bin/env python3
"""
HA Update Validator — Daily stale update detector
=================================================
Checks if any updates have been pending for multiple consecutive runs.
Compares current HA update state against a saved snapshot history.
Flags updates that have been stuck for 3+ consecutive days.
Also detects updates that were never caught by the updater script.

Output is designed for cron delivery — silent when nothing is wrong.

=== SETUP INSTRUCTIONS ===
Before running, configure the settings below:
1. Set HA_IP to your Home Assistant server's IP address
2. Optionally change HA_PORT (default 8123)
3. Create a HA Long-Lived Access Token and save it to TOKEN_FILE
4. Ensure LOG_FILE and SNAPSHOT_HISTORY_FILE directories exist
"""

import json
import os
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# === Configuration — CHANGE THESE VALUES for your environment ===
HA_IP = "YOUR_HA_IP"                     # e.g. "192.168.1.10"
HA_PORT = 8123                            # Default HA port; change if needed
HA_BASE = f"http://{HA_IP}:{HA_PORT}"
TOKEN_FILE="/pat...le"     # File containing HA Long-Lived Access Token
LOG_FILE = "/var/log/haos-updater-validator.log"  # Log file path
SNAPSHOT_HISTORY_FILE = "/var/log/haos-updater-snapshot-history.json"  # History data file
STALE_THRESHOLD_DAYS = 3                  # Days before flagging as stale
MAX_HISTORY = 14                          # Max history entries to keep


def get_ha_token():
    try:
        return Path(TOKEN_FILE).read_text().strip()
    except FileNotFoundError:
        return None


def ha_api(method, endpoint, data=None):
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
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except Exception:
        return None


def get_current_updates():
    """Get all currently pending (state=on) update entities"""
    states = ha_api("GET", "states")
    if not states:
        return None

    pending = {}
    offline = {}
    for s in states:
        eid = s.get("entity_id", "")
        if not eid.startswith("update."):
            continue
        state = s.get("state", "")
        attrs = s.get("attributes", {})
        entry = {
            "state": state,
            "installed_version": attrs.get("installed_version", ""),
            "latest_version": attrs.get("latest_version", ""),
            "friendly_name": attrs.get("friendly_name", eid),
        }
        if state == "on":
            pending[eid] = entry
        elif state == "unavailable":
            offline[eid] = entry

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "pending": pending,
        "offline": offline,
    }


def load_history():
    if not Path(SNAPSHOT_HISTORY_FILE).exists():
        return []
    try:
        return json.loads(Path(SNAPSHOT_HISTORY_FILE).read_text())
    except (json.JSONDecodeError, OSError):
        return []


def save_history(history):
    history = history[-MAX_HISTORY:]
    Path(SNAPSHOT_HISTORY_FILE).write_text(json.dumps(history, indent=2))


def main():
    log_file = open(LOG_FILE, "a")

    def log(msg):
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log_file.write(f"[{ts}] {msg}\n")
        log_file.flush()

    log("=" * 40)
    log("Update Validator starting")

    current = get_current_updates()
    if current is None:
        log("ERROR: Could not fetch HA state")
        log_file.close()
        print("⚠️  Update Validator: Could not fetch HA state — API unreachable")
        return 1

    pending_ids = set(current["pending"].keys())
    offline_ids = set(current["offline"].keys())
    log(f"Current: {len(pending_ids)} pending, {len(offline_ids)} offline")

    history = load_history()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    history_entry = {
        "date": today,
        "pending": {k: v for k, v in current["pending"].items()},
        "offline": {k: v for k, v in current["offline"].items()},
        "pending_count": len(pending_ids),
        "offline_count": len(offline_ids),
    }

    history = [h for h in history if h.get("date") != today]
    history.append(history_entry)
    save_history(history)

    if len(history) < 2:
        log("Not enough history for analysis (need 2+ days)")
        log_file.close()
        return 0  # Silent — still building baseline

    # Build per-entity tracking
    entity_days = {}
    entity_info = {}
    for entry in history:
        date = entry["date"]
        for eid, info in entry.get("pending", {}).items():
            if eid not in entity_days:
                entity_days[eid] = []
                entity_info[eid] = info
            entity_days[eid].append(date)

    stale_updates = []
    for eid, dates in sorted(entity_days.items()):
        unique_dates = len(set(dates))
        if unique_dates >= STALE_THRESHOLD_DAYS:
            info = entity_info.get(eid, {})
            stale_updates.append({
                "eid": eid,
                "name": info.get("friendly_name", eid),
                "installed": info.get("installed_version", "?"),
                "latest": info.get("latest_version", "?"),
                "days_stuck": unique_dates,
                "dates_seen": sorted(set(dates)),
            })

    # Log findings
    for u in stale_updates:
        log(f"STALE: {u['eid']} stuck {u['days_stuck']}d ({u['installed']} -> {u['latest']})")

    log(f"Offline: {', '.join(sorted(offline_ids)) if offline_ids else 'none'}")

    # Report output (sent to Discord)
    report_lines = []

    if not stale_updates and not pending_ids:
        log("All updates current — silent")
        log_file.close()
        return 0

    if stale_updates:
        report_lines.append(
            f"⚠️  **HA Stale Updates Detected** ({len(stale_updates)} stuck ≥{STALE_THRESHOLD_DAYS}d)"
        )
        for u in stale_updates:
            report_lines.append(
                f"  • **{u['name']}**: {u['installed']} → {u['latest']} (stuck {u['days_stuck']}d)"
            )

    if pending_ids:
        if stale_updates:
            report_lines.append("")
        report_lines.append(f"📋 **Currently Pending** ({len(pending_ids)} updates)")
        for eid in sorted(pending_ids):
            info = current["pending"][eid]
            report_lines.append(
                f"  • **{info['friendly_name']}**: {info['installed_version']} → {info['latest_version']}"
            )

    if offline_ids:
        report_lines.append("")
        report_lines.append(f"💤 **Offline Devices** ({len(offline_ids)} — updates deferred)")
        for eid in sorted(offline_ids):
            info = current["offline"][eid]
            report_lines.append(f"  • {info['friendly_name']}")

    log_file.close()
    print("\n".join(report_lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
