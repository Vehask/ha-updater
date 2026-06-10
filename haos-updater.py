#!/usr/bin/env python3
"""
HAOS Auto-Updater v4 — REST API First Approach
===============================================
Applies ALL update types via HA REST API:
- HACS integrations, cards, themes
- ESPHome device firmware
- Supervisor add-ons (via update.* entities)
- HA Core, Supervisor, OS updates (reboot types only during night window)
- QEMU guest exec fallback for backup (if agent available)

No dependency on QEMU guest agent for core update logic.
Agent is only needed for backup/rollback — gracefully skipped if unavailable.

=== SETUP INSTRUCTIONS ===
Before running, configure the settings below:
1. Set HA_IP to your Home Assistant server's IP address
2. Optionally change HA_PORT (default 8123)
3. Set PVE_HOST to your Proxmox VE host IP
4. Set VM_ID to your HAOS VM ID on Proxmox
5. Set SSH_KEY to your SSH private key path for Proxmox access
6. Create a HA Long-Lived Access Token and save it to TOKEN_FILE
7. Ensure LOG_FILE and SNAPSHOT_FILE directories exist and are writable
"""

import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

# === Configuration — CHANGE THESE VALUES for your environment ===
HA_IP = "YOUR_HA_IP"                     # e.g. "192.168.1.10"
HA_PORT = 8123                            # Default HA port; change if needed
HA_BASE = f"http://{HA_IP}:{HA_PORT}"
PVE_HOST = "YOUR_PVE_HOST"                # e.g. "192.168.1.200"
VM_ID = "YOUR_HA_VM_ID"                   # e.g. "100"
SSH_KEY = "/path/to/your/ssh/key"        # e.g. "/home/user/.ssh/id_ed25519"
TOKEN_FILE="/pat...le"     # File containing HA Long-Lived Access Token
LOG_FILE = "/var/log/haos-updater.log"    # Log file path
SNAPSHOT_FILE = "/var/log/haos-updater-snapshot.json"  # Snapshot state file

# === Helpers ===


def log(msg, also_report=False):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")
    if also_report:
        print(line, flush=True)


def report(msg):
    log(msg, also_report=True)


def get_ha_token():
    try:
        return Path(TOKEN_FILE).read_text().strip()
    except FileNotFoundError:
        return None


def ha_api(method, endpoint, data=None):
    """Call HA REST API"""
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
    except Exception as e:
        log(f"API {method} {endpoint}: {e}")
        return None


def guest_agent_available():
    """Check if QEMU guest agent is running inside HAOS VM"""
    cmd = [
        "ssh", "-i", SSH_KEY, f"root@{PVE_HOST}",
        "qm", "guest", "cmd", str(VM_ID), "ping"
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return "return" in result.stdout
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        return False


def ha_cmd(*args):
    """Run ha CLI via QEMU guest exec"""
    cmd = [
        "ssh", "-i", SSH_KEY, f"root@{PVE_HOST}",
        "qm", "guest", "exec", str(VM_ID), "--", "ha", *args
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        return result.stdout, result.returncode
    except subprocess.TimeoutExpired:
        return "TIMEOUT", 124
    except Exception as e:
        return str(e), 1


def wait_for_ha(max_wait=300):
    """Wait for HA to come back after reboot"""
    token = get_ha_token()
    if not token:
        return False

    log("Waiting for HA to come back online...")
    auth = f"Bearer {token}"
    for waited in range(0, max_wait, 10):
        try:
            req = urllib.request.Request(f"{HA_BASE}/api/", headers={"Authorization": auth})
            with urllib.request.urlopen(req, timeout=10) as resp:
                status = resp.status
            if status in (200, 302):
                log(f"HA is back online (HTTP {status} after {waited}s)")
                time.sleep(10)
                return True
        except Exception:
            pass
        time.sleep(10)
    log(f"ERROR: HA did not come back within {max_wait}s")
    return False


# === Phases ===


def refresh_stores():
    if guest_agent_available():
        log("Refreshing add-on store catalog via QEMU guest exec...")
        out, rc = ha_cmd("refresh-updates")
        if rc == 0:
            log("Store catalog refreshed")
        else:
            log(f"WARN: Store refresh had issues (exit: {rc})")
        time.sleep(3)
    else:
        log("QEMU guest agent not available — skipping store refresh (HA auto-refreshes)")


def check_health():
    """Check HA health via REST API"""
    errors = 0

    config = ha_api("GET", "config")
    if config:
        ver = config.get("version", "?")
        state = config.get("state", "?")
        log(f"OK: HA Core {ver} is running (state: {state})")
    else:
        log("ERROR: HA Core health check FAILED")
        errors += 1

    return errors


def create_backup():
    """Create pre-update backup if guest agent available"""
    if not guest_agent_available():
        log("QEMU guest agent not available — skipping pre-update backup")
        return None

    backup_name = f"pre-auto-update-{datetime.now().strftime('%Y-%m-%d-%H%M')}"
    log(f'Creating pre-update backup "{backup_name}"...')
    out, rc = ha_cmd("backups", "new", "--name", backup_name)
    if rc != 0:
        log(f"WARN: Backup command failed (continue anyway)")
        return None

    # Extract slug from output
    for line in out.splitlines():
        if "slug:" in line:
            slug = line.split(":", 1)[1].strip()
            log(f"Backup initiated: slug={slug}")
            time.sleep(15)
            return slug

    log("WARN: Could not extract backup slug (continue anyway)")
    return None


def apply_updates():
    """Apply ALL pending updates via REST API"""
    is_night = 3 <= datetime.now().hour < 5

    # Fetch all states
    states = ha_api("GET", "states")
    if not states:
        log("ERROR: Could not fetch HA states")
        return 0, 0

    # Find pending updates
    pending = []
    for s in states:
        eid = s.get("entity_id", "")
        if not eid.startswith("update."):
            continue
        if s.get("state") != "on":
            continue
        attrs = s.get("attributes", {})
        installed = attrs.get("installed_version", "?")
        latest = attrs.get("latest_version", "?")
        name = attrs.get("friendly_name", eid)

        # Skip spotcast pre-release bug
        if "spotcast" in eid:
            log(f"  ⏭️  {eid}: skipping (spotcast pre-release bug)")
            continue

        pending.append((eid, name, installed, latest))

    if not pending:
        log("  All updates are current")
        return 0, 0

    log(f"  Found {len(pending)} pending updates:")
    for eid, name, installed, latest in pending:
        log(f"    {eid}: {installed} -> {latest}  [{name}]")

    # Apply each
    updated = 0
    errors = 0
    for eid, name, installed, latest in pending:
        # Check if this is a reboot update
        is_reboot = any(
            x in eid
            for x in ["home_assistant_core", "home_assistant_operating_system", "host"]
        )

        if is_reboot and not is_night:
            log(f"  ⏭️  {eid}: Core/OS update requires night window (3-5AM)")
            continue

        log(f"  Installing {eid} ({name}: {installed} -> {latest})...")

        result = ha_api("POST", "services/update/install", {"entity_id": eid})
        if result is not None:
            log(f"    ✅ {eid} updated")
            updated += 1
        else:
            log(f"    ❌ {eid} update failed")
            errors += 1

        time.sleep(2)

    return updated, errors


def rollback(backup_slug):
    if not backup_slug:
        log("ERROR: No backup slug provided for rollback")
        return False

    if not guest_agent_available():
        log("ERROR: Cannot rollback — QEMU guest agent not available")
        return False

    log(f"⚠️  ATTEMPTING ROLLBACK from backup: {backup_slug}")
    out, rc = ha_cmd("backups", "restore", backup_slug)
    if rc != 0 or "error" in out.lower():
        log(f"ERROR: Rollback failed")
        return False

    log("Rollback initiated. Waiting for HA to restart...")
    time.sleep(30)
    wait_for_ha()
    check_health()
    return True


def take_snapshot():
    """Record current update state for daily validation"""
    states = ha_api("GET", "states")
    if not states:
        log("WARN: Could not take update snapshot")
        return

    snapshot = {
        "timestamp": datetime.now().isoformat(),
        "entities": {},
    }

    for s in states:
        eid = s.get("entity_id", "")
        if not eid.startswith("update."):
            continue
        attrs = s.get("attributes", {})
        snapshot["entities"][eid] = {
            "state": s.get("state", ""),
            "installed_version": attrs.get("installed_version", ""),
            "latest_version": attrs.get("latest_version", ""),
            "friendly_name": attrs.get("friendly_name", eid),
        }

    Path(SNAPSHOT_FILE).write_text(json.dumps(snapshot, indent=2))
    log("Update snapshot saved")


def prune_backups():
    log("Pruning backups older than 7 days...")
    try:
        subprocess.run(
            ["python3", "/usr/local/bin/scripts/haos-prune-backups.py"],
            capture_output=True, text=True, timeout=60
        )
    except Exception as e:
        log(f"WARN: Backup pruning failed: {e}")


def cleanup_old_logs():
    subprocess.run(
        ["find", "/var/log/haos-updater.log*", "-mtime", "+30", "-delete"],
        capture_output=True, timeout=30
    )


# === Main ===
def main():
    log("")
    log("=" * 40)
    log(f" HAOS Auto-Updater v4 starting at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    log("=" * 40)

    is_night = 3 <= datetime.now().hour < 5
    if is_night:
        log("🌙 NIGHT window — all updates allowed")
    else:
        log("☀️ DAY window — no reboot updates (Core/OS deferred)")

    all_updated = 0
    all_errors = 0
    summary_items = []

    # Phase 0: Refresh
    log("")
    log("--- Phase 0: Refresh Store Catalog ---")
    refresh_stores()

    # Phase 1: Pre-health check
    log("")
    log("--- Phase 1: Pre-update Health Check ---")
    pre_health = check_health()
    if pre_health > 0:
        log(f"ERROR: {pre_health} failures — aborting")
        cleanup_old_logs()
        return 1

    # Phase 2: Backup
    log("")
    log("--- Phase 2: Pre-update Backup ---")
    backup_slug = create_backup()

    # Phase 3: Apply all updates
    log("")
    log("--- Phase 3: Apply All Available Updates ---")
    updated_count, error_count = apply_updates()
    all_updated = updated_count
    all_errors = error_count
    if updated_count > 0:
        summary_items.append(f"Updates({updated_count})")

    # Phase 4: Post-update health check
    log("")
    log("--- Phase 4: Post-update Health Check ---")
    time.sleep(5)
    post_health = check_health()

    if post_health > 0:
        all_errors += 1
        log("WARNING: Health check failures after update")
        if backup_slug:
            rollback(backup_slug)
    else:
        log("✅ Health check passed")

    # Phase 5: Take snapshot for validator
    take_snapshot()

    # Cleanup
    prune_backups()
    cleanup_old_logs()

    log("")
    log("=" * 40)
    log(" HAOS Auto-Updater completed")
    log("=" * 40)

    summary = ", ".join(summary_items)
    if all_errors > 0:
        report(f"⚠️  HAOS updates completed with {all_errors} error(s)" +
               (f" — {summary}" if summary else ""))
    elif all_updated > 0:
        report(f"✅ HAOS updates applied: {summary}")
    # Silent if nothing changed

    return 0


if __name__ == "__main__":
    sys.exit(main())
