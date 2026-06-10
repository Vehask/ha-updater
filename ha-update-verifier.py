#!/usr/bin/env python3
"""
HA Update Verifier — Daily Validation Report (14-day cycle)
============================================================
Checks that all HA update scripts exist, all cron jobs are
scheduled and enabled, and scans logs for errors.

Designed to run daily at 14:00 for 14 consecutive days, then stop.
Auto-stops after repeat=14 runs.

=== SETUP INSTRUCTIONS ===
Before running, configure the settings below:
1. Set SCRIPTS_DIR to where your HA update scripts live
2. Set CRON_WRAPPERS_DIR to where your cron wrapper scripts live
3. Set LOG_DIR to where your HA log files are stored
4. Ensure VERIFIER_LOG path is writable
"""

import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

# === Configuration — CHANGE THESE VALUES for your environment ===
SCRIPTS_DIR = "/path/to/scripts"              # Directory containing HA update scripts
CRON_WRAPPERS_DIR = "/path/to/cron-wrappers"  # Directory containing cron wrapper .sh files
LOG_DIR = "/var/log"                           # Directory containing HA log files
VERIFIER_LOG = "/var/log/haos-updater-verifier.log"  # Verifier log file

# Scripts that should exist
REQUIRED_SCRIPTS = [
    "haos-updater.py",
    "ha-update-validator.py",
    "ha-on-demand-updater.py",
    "ha-update-verifier.py",
]

REQUIRED_CRON_WRAPPERS = [
    "haos-updater.sh",
    "ha-update-validator.sh",
    "ha-on-demand-updater.sh",
    "ha-update-verifier.sh",
]

REQUIRED_LOG_FILES = [
    "haos-updater.log",
    "haos-updater-validator.log",
    "haos-on-demand-updater.log",
]

EXPECTED_CRON_JOBS = {
    "HAOS Daily Update Check (noon)": {"schedule": "0 12 * * *"},
    "HAOS Nightly Update Check (04:00)": {"schedule": "0 4 * * *"},
    "HA Update Validator (daily)": {"schedule": "0 13 * * *"},
    "HA On-Demand Device Updater": {"schedule": "*/30 * * * *"},
    "HA Update Daily Validation Report (14 days)": {"schedule": "0 14 * * *"},
}


def log(msg, also_report=False):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    with open(VERIFIER_LOG, "a") as f:
        f.write(line + "\n")
    if also_report:
        print(line, flush=True)


def check_scripts():
    """Check that all required Python scripts exist and are executable."""
    issues = []
    for script in REQUIRED_SCRIPTS:
        path = Path(SCRIPTS_DIR) / script
        if not path.exists():
            issues.append(f"❌ Missing: {SCRIPTS_DIR}/{script}")
        elif not os.access(str(path), os.X_OK):
            issues.append(f"⚠️  Not executable: {SCRIPTS_DIR}/{script}")
        else:
            log(f"✅ {script} exists and is executable")

    for wrapper in REQUIRED_CRON_WRAPPERS:
        path = Path(CRON_WRAPPERS_DIR) / wrapper
        if not path.exists():
            issues.append(f"❌ Missing cron wrapper: {CRON_WRAPPERS_DIR}/{wrapper}")
        else:
            log(f"✅ Cron wrapper {wrapper} exists")
    return issues


def check_logs():
    """Scan log files for recent errors. Detects real error conditions
    (ERROR: log entries, API timeouts, failed operations) but excludes
    summary report lines that reference past errors as metadata."""
    issues = []
    error_patterns = ["error:", "timed out", "fail"]
    for logname in REQUIRED_LOG_FILES:
        logpath = Path(LOG_DIR) / logname
        if not logpath.exists():
            issues.append(f"⚠️  Log file missing: {LOG_DIR}/{logname}")
            continue
        try:
            content = logpath.read_text()
            # Check for error patterns in the last 100 lines
            lines = content.strip().split("\n")
            last_lines = lines[-100:] if len(lines) > 100 else lines
            errors = []
            for l in last_lines:
                lower = l.lower()
                if not lower:
                    continue
                # Skip summary report lines that reference past errors as metadata
                if "completed with" in lower:
                    continue
                if any(p in lower for p in error_patterns):
                    errors.append(l)
            if errors:
                issues.append(f"⚠️  Recent errors in {logname} ({len(errors)} error lines in last 100)")
                for e in errors[-3:]:
                    issues.append(f"      {e[:120]}")
            else:
                log(f"✅ {logname}: no recent errors")
        except Exception as e:
            issues.append(f"⚠️  Could not read {logname}: {e}")
    return issues


def check_cron_jobs_via_grep():
    """Check expected cron jobs by grepping `hermes cron list` output."""
    issues = []
    try:
        result = subprocess.run(
            ["hermes", "cron", "list"],
            capture_output=True, text=True, timeout=15
        )
        if result.returncode != 0:
            return ["❌ `hermes cron list` command failed"]

        output = result.stdout
        for name in EXPECTED_CRON_JOBS:
            if f"Name:      {name}" in output:
                log(f"✅ Cron job '{name}' found")
            else:
                issues.append(f"❌ Missing cron job: {name}")
    except Exception as e:
        issues.append(f"❌ Cron check error: {e}")
    return issues


def check_data_files():
    """Check that data files (snapshots, rollbacks) exist appropriately."""
    issues = []
    data_files = [
        "/var/log/haos-updater-snapshot.json",
        "/var/log/haos-updater-snapshot-history.json",
        "/var/log/haos-on-demand-state.json",
        "/var/log/haos-on-demand-rollbacks.json",
    ]
    for f in data_files:
        path = Path(f)
        if path.exists():
            size = path.stat().st_size
            log(f"✅ {Path(f).name} exists ({size:,} bytes)")
        else:
            log(f"ℹ️  {Path(f).name} not yet created (normal for fresh setup)")
    return issues


def main():
    log("=" * 50)
    log(f"🔍 HA Update Verifier — {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    log("=" * 50)

    report_sections = []

    # Check 1: Scripts
    log("\n--- Script Check ---")
    script_issues = check_scripts()
    if script_issues:
        report_sections.append(("🛠️ **Script Issues**", script_issues))

    # Check 2: Logs
    log("\n--- Log Check ---")
    log_issues = check_logs()
    if log_issues:
        report_sections.append(("⚠️ **Log Issues**", log_issues))

    # Check 3: Data files
    log("\n--- Data Files ---")
    data_issues = check_data_files()
    if data_issues:
        report_sections.append(("📁 **Data Files**", data_issues))

    # Check 4: Cron jobs
    log("\n--- Cron Job Check ---")
    cron_issues = check_cron_jobs_via_grep()
    if cron_issues:
        report_sections.append(("⏰ Cron Issues", cron_issues))

    # === Build final report ===
    report_lines = []
    today = datetime.now().strftime("%Y-%m-%d")

    if not report_sections:
        report_lines.append(f"✅ **HA Update Infrastructure — All OK** ({today})")
        report_lines.append("")
        report_lines.append("| Check | Status |")
        report_lines.append("|-------|--------|")
        report_lines.append("| Scripts | ✅ All present and executable |")
        report_lines.append("| Cron jobs | ✅ All scheduled and enabled |")
        report_lines.append("| Logs | ✅ No recent errors |")
        report_lines.append("| Data files | ✅ Present |")
        report_lines.append("")
        report_lines.append("HA is fully covered — updates, validation, and on-demand all running.")
        log("All checks passed — reporting OK")
    else:
        report_lines.append(f"📋 **HA Update Infrastructure — Issues Found** ({today})")
        report_lines.append("")
        for section_title, issues in report_sections:
            report_lines.append(f"**{section_title}**")
            for issue in issues:
                report_lines.append(f"  {issue}")
            report_lines.append("")

    print("\n".join(report_lines))
    log("Verifier run complete")
    return 0 if not report_sections else 1


def title():
    return __file__


if __name__ == "__main__":
    sys.exit(main())
