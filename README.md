# HA Updater — Home Assistant Auto-Update Toolkit

A suite of Python scripts to automate, validate, and monitor Home Assistant updates via the HA REST API. Designed for HAOS running on Proxmox, but the core update logic works with any Home Assistant installation.

## Scripts Overview

### 1. `haos-updater.py` — HAOS Auto-Updater v4
Applies **all** update types via the HA REST API:
- **HACS** integrations, cards, themes
- **ESPHome** device firmware
- **Supervisor add-ons** (via `update.*` entities)
- **HA Core / OS** updates — reboot types applied **only during the night window** (3–5 AM)
- Creates a **pre-update backup** via QEMU guest agent (if available)
- Runs pre/post **health checks** with automatic **rollback** on failure
- Takes an **update snapshot** for the stale detector to use

### 2. `ha-update-validator.py` — Daily Stale Update Detector
Checks if updates have been pending for **3+ consecutive days**:
- Maintains a 14-day snapshot history
- Compares current update state against history
- Flags updates stuck for ≥3 days (configurable via `STALE_THRESHOLD_DAYS`)
- Detects updates the updater script may have missed
- **Silent when nothing is wrong** — output only when issues exist

### 3. `ha-on-demand-updater.py` — On-Demand Device Updater
Polls every 30 minutes for devices transitioning **unavailable → online**:
- Catches TVs, HyperHDR, ESPHome nodes that only connect when powered on
- Applies pending updates to newly-online devices
- **Rollback protection**: records "known bad" versions if a device goes offline within 24h of an update
- Bad versions are blocked for 7 days before retry
- **Silent when nothing to do**

### 4. `ha-update-verifier.py` — Daily Validation Report (14-day cycle)
Verifies the entire update infrastructure is healthy:
- Checks all 4 scripts exist and are executable
- Checks cron wrapper scripts exist
- Scans logs for recent errors
- Verifies all 5 expected cron jobs are scheduled
- Reports data file status
- Designed for daily runs (auto-stops after 14 cycles if configured)

## Prerequisites

### Home Assistant
- **HA Long-Lived Access Token** — Create at: HA Profile → Security → Long-Lived Access Tokens
- **HA REST API accessible** — Network access from the host running these scripts

### Proxmox (for backup/rollback features)
- **SSH key access** to the Proxmox host with sufficient privileges to run `qm guest *` commands
- **QEMU Guest Agent** installed and running inside the HAOS VM
  - Without the guest agent, backup/rollback is **gracefully skipped** — updates still work
- VM must have `agent: 1` set in its Proxmox configuration

### System
- **Python 3** (stdlib only — no pip packages required)
- **Cron** (or Hermes cron) for scheduling
- **SSH client** (`ssh`) available on PATH for Proxmox commands

## Step-by-Step Setup

### 1. Clone or copy the scripts
```bash
mkdir -p /path/to/scripts
# Copy all 4 .py files to your scripts directory
chmod +x /path/to/scripts/haos-updater.py
chmod +x /path/to/scripts/ha-update-validator.py
chmod +x /path/to/scripts/ha-on-demand-updater.py
chmod +x /path/to/scripts/ha-update-verifier.py
```

### 2. Create the HA token file
```bash
echo "YOUR_HA_LONG_LIVED_ACCESS_TOKEN" > /path/to/ha-token-file
chmod 600 /path/to/ha-token-file
```

### 3. Configure each script
Edit each `.py` file and replace the placeholder values at the top of each file:

| Placeholder | Replace With |
|---|---|
| `YOUR_HA_IP` | Your HA server IP, e.g. `192.168.1.10` |
| `YOUR_PVE_HOST` | Your Proxmox host IP, e.g. `192.168.1.200` |
| `YOUR_HA_VM_ID` | Your HAOS VM ID, e.g. `100` |
| `/path/to/your/ssh/key` | Path to your SSH private key for Proxmox |
| `/path/to/ha-token-file` | Path to your HA token file |
| `/path/to/scripts` | Path to your scripts directory |
| `/path/to/cron-wrappers` | Path to your cron wrapper scripts |

**HA port** defaults to `8123` — change if you use a different port.

### 4. Set up cron jobs
Add these entries to your crontab (e.g., `crontab -e` or via Hermes cron):

```cron
# HAOS Auto-Updater — daily at noon (non-reboot updates)
0 12 * * * /usr/bin/python3 /path/to/scripts/haos-updater.py

# HAOS Auto-Updater — nightly at 4AM (all updates including Core/OS)
0 4 * * * /usr/bin/python3 /path/to/scripts/haos-updater.py

# HA Update Validator — daily at 1PM (stale detection)
0 13 * * * /usr/bin/python3 /path/to/scripts/ha-update-validator.py

# HA On-Demand Updater — every 30 minutes
*/30 * * * * /usr/bin/python3 /path/to/scripts/ha-on-demand-updater.py

# HA Update Verifier — daily at 2PM (14-day validation cycle)
0 14 * * * /usr/bin/python3 /path/to/scripts/ha-update-verifier.py
```

Or use cron wrapper scripts (`.sh` files) that set environment variables before invoking the Python scripts.

### 5. Create log directories
```bash
mkdir -p /var/log
touch /var/log/haos-updater.log
touch /var/log/haos-updater-validator.log
touch /var/log/haos-on-demand-updater.log
touch /var/log/haos-updater-verifier.log
chmod 644 /var/log/haos-updater*.log
```

### 6. Verify setup
Run the verifier manually to check everything:
```bash
python3 /path/to/scripts/ha-update-verifier.py
```

## Cron Schedule Reference

| Job | Schedule | Script |
|---|---|---|
| Daily update check (noon) | `0 12 * * *` | `haos-updater.py` |
| Nightly update check | `0 4 * * *` | `haos-updater.py` |
| Stale update detection | `0 13 * * *` | `ha-update-validator.py` |
| On-demand device updater | `*/30 * * * *` | `ha-on-demand-updater.py` |
| Daily validation report | `0 14 * * *` | `ha-update-verifier.py` |

## Dependencies

**Python 3 standard library only** — no pip packages required:
- `json`
- `os`
- `subprocess`
- `sys`
- `time`
- `urllib.request`
- `datetime` / `pathlib`

**System requirements:**
- `ssh` client (for Proxmox QEMU guest agent commands)
- `ha` CLI (inside HAOS, accessed via QEMU guest exec for backup operations)

## Files & Data

The scripts create and maintain these data files in `/var/log/`:

| File | Purpose | Created By |
|---|---|---|
| `haos-updater-snapshot.json` | Current update state snapshot | `haos-updater.py` |
| `haos-updater-snapshot-history.json` | 14-day history for stale detection | `ha-update-validator.py` |
| `haos-on-demand-state.json` | Previous device state for transition detection | `ha-on-demand-updater.py` |
| `haos-on-demand-rollbacks.json` | Known bad version registry | `ha-on-demand-updater.py` |

## Security Notes

- **HA tokens** and **SSH keys** are read from files, not hardcoded
- Token file should have restrictive permissions (`chmod 600`)
- Scripts use `urllib` (no SSL verification by default — configure if using HTTPS)
- All logging is local to `/var/log/`
- No external network calls except to your HA instance and Proxmox host

## License

MIT
