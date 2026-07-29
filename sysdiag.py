#!/usr/bin/env python3
"""
Adaptive CLI System Diagnostics & Configuration Tool
======================================================
A single-file CLI tool that:
  - Detects the host system (OS, CPU, RAM, disks, network)
  - Runs diagnostics with thresholds that ADAPT based on the detected
    platform and hardware tier (e.g. a laptop with 4GB RAM gets different
    memory thresholds than a 64GB server)
  - Scores overall system health (0-100) and gives remediation tips
  - Tracks diagnostic history over time so trends can be reviewed
  - Persists user configuration (thresholds, preferences) to a JSON file
  - Reports on top resource-consuming processes
  - Checks basic network reachability (DNS + socket connect)
  - Exports reports to TXT / JSON / Markdown
  - Offers both one-shot commands and an interactive menu

Usage:
    python sysdiag.py info                    Show system information
    python sysdiag.py diagnose                 Run adaptive diagnostics
    python sysdiag.py diagnose --export FILE    Also save report (.txt/.json/.md)
    python sysdiag.py processes [--top N]       Show top resource-consuming processes
    python sysdiag.py network                   Check DNS + internet reachability
    python sysdiag.py history [--limit N]        Show past diagnostic runs & trend
    python sysdiag.py config --show             Show current configuration
    python sysdiag.py config --set KEY=VALUE     Set a config value
    python sysdiag.py config --reset             Reset config to adaptive defaults
    python sysdiag.py monitor [--seconds N]      Live monitor CPU/RAM/Disk
    python sysdiag.py --version                  Show tool version
    python sysdiag.py                            Launch interactive menu

Dependencies: psutil (falls back to a reduced feature set if missing)
Author: Mini Project - Unit 1
"""

import json
import os
import platform
import shutil
import socket
import sys
import time
import argparse
from datetime import datetime
from pathlib import Path

try:
    import psutil
    HAS_PSUTIL = True
except ImportError:
    HAS_PSUTIL = False

VERSION = "2.0.0"
CONFIG_PATH = Path.home() / ".sysdiag_config.json"
HISTORY_PATH = Path.home() / ".sysdiag_history.jsonl"
HISTORY_MAX_ENTRIES = 200

# ----------------------------------------------------------------------
# ANSI colors (auto-disabled on dumb terminals / Windows cmd without ANSI)
# ----------------------------------------------------------------------
class C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    RED = "\033[91m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    BLUE = "\033[94m"
    CYAN = "\033[96m"
    GRAY = "\033[90m"
    MAGENTA = "\033[95m"

def _supports_color():
    if os.environ.get("NO_COLOR"):
        return False
    if platform.system() == "Windows" and not os.environ.get("WT_SESSION"):
        return False
    return sys.stdout.isatty()

if not _supports_color():
    for attr in ("RESET", "BOLD", "RED", "GREEN", "YELLOW", "BLUE", "CYAN", "GRAY", "MAGENTA"):
        setattr(C, attr, "")


def status_tag(level):
    return {
        "OK": f"{C.GREEN}[ OK ]{C.RESET}",
        "WARN": f"{C.YELLOW}[WARN]{C.RESET}",
        "CRIT": f"{C.RED}[CRIT]{C.RESET}",
        "INFO": f"{C.BLUE}[INFO]{C.RESET}",
    }.get(level, f"[{level}]")


# ----------------------------------------------------------------------
# System detection
# ----------------------------------------------------------------------
def get_system_info():
    info = {
        "os": platform.system(),
        "os_release": platform.release(),
        "os_version": platform.version(),
        "arch": platform.machine(),
        "hostname": platform.node(),
        "python": platform.python_version(),
        "cpu_cores_logical": os.cpu_count(),
    }

    if HAS_PSUTIL:
        info["cpu_cores_physical"] = psutil.cpu_count(logical=False)
        vm = psutil.virtual_memory()
        info["ram_total_gb"] = round(vm.total / (1024 ** 3), 2)
        info["boot_time"] = datetime.fromtimestamp(psutil.boot_time()).strftime("%Y-%m-%d %H:%M:%S")
        try:
            info["load_avg"] = os.getloadavg() if hasattr(os, "getloadavg") else None
        except OSError:
            info["load_avg"] = None
    else:
        info["cpu_cores_physical"] = None
        info["ram_total_gb"] = None
        info["boot_time"] = None
        info["load_avg"] = None

    du_total, du_used, du_free = shutil.disk_usage(os.path.abspath(os.sep))
    info["disk_total_gb"] = round(du_total / (1024 ** 3), 2)
    info["disk_free_gb"] = round(du_free / (1024 ** 3), 2)
    info["disk_used_pct"] = round(du_used / du_total * 100, 1)

    return info


def classify_machine(info):
    """Adaptive tiering: classify the machine so diagnostic thresholds
    can adapt automatically (a low-power box vs a beefy workstation)."""
    ram = info.get("ram_total_gb")

    if ram is None:
        tier = "unknown"
    elif ram <= 4:
        tier = "low-spec"
    elif ram <= 16:
        tier = "standard"
    elif ram <= 64:
        tier = "high-spec"
    else:
        tier = "server-grade"

    return tier


# ----------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------
def default_config_for(info):
    """Generate adaptive defaults based on the detected system tier."""
    tier = classify_machine(info)

    thresholds = {
        "cpu_warn_pct": 75,
        "cpu_crit_pct": 90,
        "ram_warn_pct": 80,
        "ram_crit_pct": 92,
        "disk_warn_pct": 80,
        "disk_crit_pct": 90,
        "disk_free_gb_warn": 10,
    }

    # Adapt: low-spec machines run hotter/fuller under normal use,
    # so we relax CPU/RAM thresholds slightly but tighten free-disk-space
    # warnings (small disks fill up fast and matter more).
    if tier == "low-spec":
        thresholds.update({
            "cpu_warn_pct": 85,
            "cpu_crit_pct": 95,
            "ram_warn_pct": 88,
            "ram_crit_pct": 96,
            "disk_free_gb_warn": 3,
        })
    elif tier == "server-grade":
        # Servers should be held to a stricter standard since headroom
        # usually indicates a problem, not idle capacity.
        thresholds.update({
            "cpu_warn_pct": 65,
            "cpu_crit_pct": 85,
            "ram_warn_pct": 75,
            "ram_crit_pct": 88,
            "disk_free_gb_warn": 25,
        })

    return {
        "_meta": {
            "generated": datetime.now().isoformat(timespec="seconds"),
            "detected_tier": tier,
            "note": "Auto-generated adaptive defaults. Edit freely or use `config --set`.",
        },
        "thresholds": thresholds,
        "preferences": {
            "color_output": True,
            "monitor_refresh_seconds": 2,
        },
    }


def load_config(info):
    if CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH, "r") as f:
                cfg = json.load(f)
            defaults = default_config_for(info)
            for section in ("thresholds", "preferences"):
                for k, v in defaults[section].items():
                    cfg.setdefault(section, {}).setdefault(k, v)
            cfg.setdefault("_meta", defaults["_meta"])
            return cfg
        except (json.JSONDecodeError, OSError):
            print(f"{status_tag('WARN')} Config file was corrupt, regenerating adaptive defaults.")
    cfg = default_config_for(info)
    save_config(cfg)
    return cfg


def save_config(cfg):
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)


def set_config_value(cfg, key_value):
    if "=" not in key_value:
        print(f"{status_tag('CRIT')} Use KEY=VALUE, e.g. cpu_warn_pct=80")
        return cfg
    key, val = key_value.split("=", 1)
    key = key.strip()
    val = val.strip()

    if val.lower() in ("true", "false"):
        parsed = val.lower() == "true"
    else:
        try:
            parsed = int(val)
        except ValueError:
            try:
                parsed = float(val)
            except ValueError:
                parsed = val

    found = False
    for section in ("thresholds", "preferences"):
        if key in cfg.get(section, {}):
            cfg[section][key] = parsed
            found = True
            break
    if not found:
        print(f"{status_tag('WARN')} Unknown key '{key}'. Adding it under 'preferences'.")
        cfg.setdefault("preferences", {})[key] = parsed

    save_config(cfg)
    print(f"{status_tag('OK')} Set {key} = {parsed}")
    return cfg


# ----------------------------------------------------------------------
# Diagnostics
# ----------------------------------------------------------------------
REMEDIATION_TIPS = {
    "CPU usage": "Check `processes` for the top CPU consumers; close unneeded apps or investigate runaway tasks.",
    "Memory usage": "Close unused browser tabs/apps, or check `processes` for memory-heavy tasks.",
    "Disk usage": "Free up space: clear temp/cache files, uninstall unused apps, or move large files to external storage.",
    "Free disk space": "Delete large/old files, empty the recycle bin/trash, or expand storage before it fills up.",
    "Load average": "System is oversubscribed relative to CPU cores; check `processes` and consider reducing concurrent tasks.",
    "Battery": "Plug in your charger soon to avoid an unexpected shutdown.",
    "Network interfaces": "Check physical/Wi-Fi connection; try toggling networking or reconnecting to your network.",
}

# Weight of each check when computing the overall 0-100 health score.
SCORE_WEIGHTS = {
    "CPU usage": 20,
    "Memory usage": 20,
    "Disk usage": 15,
    "Free disk space": 15,
    "Load average": 10,
    "Battery": 5,
    "Network interfaces": 15,
}
LEVEL_SCORE = {"OK": 1.0, "INFO": 1.0, "WARN": 0.5, "CRIT": 0.0}


def run_diagnostics(info, cfg):
    th = cfg["thresholds"]
    results = []

    def add(name, level, message):
        tip = REMEDIATION_TIPS.get(name) if level in ("WARN", "CRIT") else None
        results.append({"name": name, "level": level, "message": message, "tip": tip})

    # --- CPU ---
    if HAS_PSUTIL:
        cpu_pct = psutil.cpu_percent(interval=0.6)
        if cpu_pct >= th["cpu_crit_pct"]:
            add("CPU usage", "CRIT", f"{cpu_pct}% (>= {th['cpu_crit_pct']}% critical threshold)")
        elif cpu_pct >= th["cpu_warn_pct"]:
            add("CPU usage", "WARN", f"{cpu_pct}% (>= {th['cpu_warn_pct']}% warn threshold)")
        else:
            add("CPU usage", "OK", f"{cpu_pct}%")
    else:
        add("CPU usage", "INFO", "psutil not installed — skipped (pip install psutil)")

    # --- RAM ---
    if HAS_PSUTIL:
        vm = psutil.virtual_memory()
        if vm.percent >= th["ram_crit_pct"]:
            add("Memory usage", "CRIT", f"{vm.percent}% used (>= {th['ram_crit_pct']}%)")
        elif vm.percent >= th["ram_warn_pct"]:
            add("Memory usage", "WARN", f"{vm.percent}% used (>= {th['ram_warn_pct']}%)")
        else:
            add("Memory usage", "OK", f"{vm.percent}% used")
    else:
        add("Memory usage", "INFO", "psutil not installed — skipped")

    # --- Disk ---
    disk_pct = info["disk_used_pct"]
    if disk_pct >= th["disk_crit_pct"]:
        add("Disk usage", "CRIT", f"{disk_pct}% used (>= {th['disk_crit_pct']}%)")
    elif disk_pct >= th["disk_warn_pct"]:
        add("Disk usage", "WARN", f"{disk_pct}% used (>= {th['disk_warn_pct']}%)")
    else:
        add("Disk usage", "OK", f"{disk_pct}% used")

    if info["disk_free_gb"] <= th["disk_free_gb_warn"]:
        add("Free disk space", "WARN", f"only {info['disk_free_gb']} GB free (threshold {th['disk_free_gb_warn']} GB)")
    else:
        add("Free disk space", "OK", f"{info['disk_free_gb']} GB free")

    # --- Load average (Unix only) ---
    if info.get("load_avg"):
        load1, load5, load15 = info["load_avg"]
        cores = info["cpu_cores_logical"] or 1
        ratio = load1 / cores
        if ratio >= 1.5:
            add("Load average", "CRIT", f"1m load {load1:.2f} across {cores} cores ({ratio:.2f}x)")
        elif ratio >= 1.0:
            add("Load average", "WARN", f"1m load {load1:.2f} across {cores} cores ({ratio:.2f}x)")
        else:
            add("Load average", "OK", f"1m load {load1:.2f} across {cores} cores")

    # --- Battery (adaptive: only relevant on laptops, if available) ---
    if HAS_PSUTIL and hasattr(psutil, "sensors_battery"):
        try:
            batt = psutil.sensors_battery()
            if batt is not None:
                if batt.percent <= 15 and not batt.power_plugged:
                    add("Battery", "CRIT", f"{batt.percent}% and not charging")
                elif batt.percent <= 30 and not batt.power_plugged:
                    add("Battery", "WARN", f"{batt.percent}% and not charging")
                else:
                    state = "charging" if batt.power_plugged else "discharging"
                    add("Battery", "OK", f"{batt.percent}% ({state})")
        except Exception:
            pass

    # --- Network connectivity heuristic ---
    if HAS_PSUTIL:
        try:
            counters = psutil.net_if_stats()
            up_ifaces = [name for name, s in counters.items() if s.isup and name != "lo"]
            if up_ifaces:
                add("Network interfaces", "OK", f"{len(up_ifaces)} interface(s) up: {', '.join(up_ifaces[:4])}")
            else:
                add("Network interfaces", "WARN", "no active (non-loopback) network interfaces detected")
        except Exception:
            pass

    return results


def compute_health_score(results):
    """Weighted 0-100 health score across all diagnostic checks that ran."""
    total_weight = 0
    earned = 0.0
    for r in results:
        w = SCORE_WEIGHTS.get(r["name"], 5)
        total_weight += w
        earned += w * LEVEL_SCORE.get(r["level"], 1.0)
    if total_weight == 0:
        return 100
    return round(earned / total_weight * 100)


def score_bar(score, width=30):
    filled = round(width * score / 100)
    color = C.GREEN if score >= 80 else C.YELLOW if score >= 50 else C.RED
    bar = "█" * filled + "░" * (width - filled)
    return f"{color}{bar}{C.RESET} {score}/100"


# ----------------------------------------------------------------------
# History tracking
# ----------------------------------------------------------------------
def log_history(info, results, score):
    entry = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "hostname": info["hostname"],
        "score": score,
        "worst_level": _worst_level(results),
        "checks": {r["name"]: r["level"] for r in results},
    }
    lines = []
    if HISTORY_PATH.exists():
        try:
            with open(HISTORY_PATH, "r") as f:
                lines = f.readlines()
        except OSError:
            lines = []
    lines.append(json.dumps(entry) + "\n")
    lines = lines[-HISTORY_MAX_ENTRIES:]
    with open(HISTORY_PATH, "w") as f:
        f.writelines(lines)


def load_history(limit=10):
    if not HISTORY_PATH.exists():
        return []
    entries = []
    with open(HISTORY_PATH, "r") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return entries[-limit:]


def _worst_level(results):
    rank = {"OK": 0, "INFO": 0, "WARN": 1, "CRIT": 2}
    worst = "OK"
    for r in results:
        if rank.get(r["level"], 0) > rank.get(worst, 0):
            worst = r["level"]
    return worst


def print_history(limit=10):
    entries = load_history(limit=limit)
    print(f"\n{C.BOLD}{C.CYAN}== Diagnostic History (last {len(entries)}) =={C.RESET}\n")
    if not entries:
        print(f"  {C.GRAY}No history yet — run `diagnose` a few times first.{C.RESET}\n")
        return

    for e in entries:
        lvl = e.get("worst_level", "OK")
        print(f"  {status_tag(lvl):<8} {e['timestamp']}   score={e['score']:>3}/100   {score_bar(e['score'], width=20)}")

    scores = [e["score"] for e in entries]
    trend = ""
    if len(scores) >= 2:
        delta = scores[-1] - scores[0]
        if delta > 5:
            trend = f"{C.GREEN}improving (+{delta}){C.RESET}"
        elif delta < -5:
            trend = f"{C.RED}declining ({delta}){C.RESET}"
        else:
            trend = f"{C.GRAY}stable ({delta:+d}){C.RESET}"
        print(f"\n  Trend across recorded runs: {trend}")
    print()


# ----------------------------------------------------------------------
# Process monitor
# ----------------------------------------------------------------------
def top_processes(n=5):
    if not HAS_PSUTIL:
        return None, None
    procs = []
    for p in psutil.process_iter(["pid", "name", "cpu_percent", "memory_percent"]):
        try:
            procs.append(p.info)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    # prime cpu_percent (first call after process_iter is often 0.0)
    time.sleep(0.3)
    for p in psutil.process_iter(["pid", "cpu_percent"]):
        try:
            p.cpu_percent(None)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    time.sleep(0.3)
    procs = []
    for p in psutil.process_iter(["pid", "name", "memory_percent"]):
        try:
            info = p.info
            info["cpu_percent"] = p.cpu_percent(None)
            procs.append(info)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    top_cpu = sorted(procs, key=lambda x: x.get("cpu_percent") or 0, reverse=True)[:n]
    top_mem = sorted(procs, key=lambda x: x.get("memory_percent") or 0, reverse=True)[:n]
    return top_cpu, top_mem


def print_processes(n=5):
    print(f"\n{C.BOLD}{C.CYAN}== Top {n} Processes =={C.RESET}")
    if not HAS_PSUTIL:
        print(f"  {status_tag('CRIT')} Requires psutil (pip install psutil).\n")
        return
    top_cpu, top_mem = top_processes(n)

    print(f"\n  {C.BOLD}By CPU:{C.RESET}")
    for p in top_cpu:
        print(f"    PID {p['pid']:<7} {p.get('cpu_percent', 0):>5.1f}%   {p.get('name', '?')}")

    print(f"\n  {C.BOLD}By Memory:{C.RESET}")
    for p in top_mem:
        print(f"    PID {p['pid']:<7} {p.get('memory_percent', 0):>5.1f}%   {p.get('name', '?')}")
    print()


# ----------------------------------------------------------------------
# Network diagnostics
# ----------------------------------------------------------------------
def check_network():
    checks = []

    # DNS resolution
    try:
        socket.gethostbyname("www.google.com")
        checks.append(("DNS resolution", "OK", "resolved www.google.com"))
    except socket.gaierror:
        checks.append(("DNS resolution", "CRIT", "could not resolve www.google.com — check DNS/network"))

    # Raw socket reachability (avoids ICMP permission issues of ping)
    targets = [("8.8.8.8", 53, "Google DNS"), ("1.1.1.1", 53, "Cloudflare DNS")]
    reachable_any = False
    for host, port, label in targets:
        try:
            start = time.time()
            with socket.create_connection((host, port), timeout=2) as s:
                elapsed_ms = round((time.time() - start) * 1000, 1)
            checks.append((f"Reach {label}", "OK", f"{host}:{port} connected in {elapsed_ms} ms"))
            reachable_any = True
        except OSError:
            checks.append((f"Reach {label}", "WARN", f"{host}:{port} unreachable"))

    if not reachable_any:
        checks.append(("Internet access", "CRIT", "no external host was reachable — likely offline"))
    else:
        checks.append(("Internet access", "OK", "at least one external host reachable"))

    return checks


def print_network():
    print(f"\n{C.BOLD}{C.CYAN}== Network Diagnostics =={C.RESET}\n")
    checks = check_network()
    for name, level, msg in checks:
        print(f"  {status_tag(level):<8} {name:<20} {msg}")
    print()


# ----------------------------------------------------------------------
# Report rendering / export
# ----------------------------------------------------------------------
def print_report(info, results, cfg, score):
    tier = cfg["_meta"]["detected_tier"]
    print(f"\n{C.BOLD}{C.CYAN}== Adaptive System Diagnostics =={C.RESET}")
    print(f"{C.GRAY}Host:{C.RESET} {info['hostname']}   "
          f"{C.GRAY}OS:{C.RESET} {info['os']} {info['os_release']}   "
          f"{C.GRAY}Tier:{C.RESET} {tier}\n")

    for r in results:
        print(f"  {status_tag(r['level']):<8} {r['name']:<22} {r['message']}")
        if r["tip"]:
            print(f"           {C.GRAY}↳ tip: {r['tip']}{C.RESET}")

    worst = _worst_level(results)
    print(f"\n  {C.BOLD}Health score:{C.RESET} {score_bar(score)}")

    print()
    if worst == "CRIT":
        print(f"{C.RED}{C.BOLD}Overall: CRITICAL issues detected — attention needed.{C.RESET}")
    elif worst == "WARN":
        print(f"{C.YELLOW}{C.BOLD}Overall: warnings present — worth a look.{C.RESET}")
    else:
        print(f"{C.GREEN}{C.BOLD}Overall: system healthy.{C.RESET}")
    print()


def export_report(info, results, cfg, score, path):
    path = Path(path)
    ext = path.suffix.lower()
    worst = _worst_level(results)

    if ext == ".json":
        payload = {
            "generated": datetime.now().isoformat(timespec="seconds"),
            "system": info,
            "tier": cfg["_meta"]["detected_tier"],
            "health_score": score,
            "overall": worst,
            "checks": results,
        }
        with open(path, "w") as f:
            json.dump(payload, f, indent=2)

    elif ext == ".md":
        lines = [
            f"# System Diagnostic Report",
            f"",
            f"- **Generated:** {datetime.now().isoformat(timespec='seconds')}",
            f"- **Host:** {info['hostname']}",
            f"- **OS:** {info['os']} {info['os_release']}",
            f"- **Detected tier:** {cfg['_meta']['detected_tier']}",
            f"- **Health score:** {score}/100",
            f"- **Overall status:** {worst}",
            f"",
            f"| Check | Status | Detail |",
            f"|---|---|---|",
        ]
        for r in results:
            lines.append(f"| {r['name']} | {r['level']} | {r['message']} |")
        if any(r["tip"] for r in results):
            lines.append("\n## Recommendations\n")
            for r in results:
                if r["tip"]:
                    lines.append(f"- **{r['name']}**: {r['tip']}")
        with open(path, "w") as f:
            f.write("\n".join(lines) + "\n")

    else:  # plain text default
        lines = [
            "=== System Diagnostic Report ===",
            f"Generated: {datetime.now().isoformat(timespec='seconds')}",
            f"Host: {info['hostname']}   OS: {info['os']} {info['os_release']}   Tier: {cfg['_meta']['detected_tier']}",
            "",
        ]
        for r in results:
            lines.append(f"[{r['level']}] {r['name']}: {r['message']}")
            if r["tip"]:
                lines.append(f"    tip: {r['tip']}")
        lines += ["", f"Health score: {score}/100", f"Overall: {worst}"]
        with open(path, "w") as f:
            f.write("\n".join(lines) + "\n")

    return path


def print_info(info):
    print(f"\n{C.BOLD}{C.CYAN}== System Information =={C.RESET}")
    rows = [
        ("Hostname", info["hostname"]),
        ("OS", f"{info['os']} {info['os_release']}"),
        ("OS Version", info["os_version"]),
        ("Architecture", info["arch"]),
        ("Python", info["python"]),
        ("Logical cores", info["cpu_cores_logical"]),
        ("Physical cores", info["cpu_cores_physical"]),
        ("RAM total", f"{info['ram_total_gb']} GB" if info["ram_total_gb"] else "unknown (psutil missing)"),
        ("Disk total", f"{info['disk_total_gb']} GB"),
        ("Disk free", f"{info['disk_free_gb']} GB"),
        ("Disk used", f"{info['disk_used_pct']}%"),
        ("Boot time", info["boot_time"] or "unknown"),
    ]
    width = max(len(r[0]) for r in rows)
    for label, val in rows:
        print(f"  {C.GRAY}{label:<{width}}{C.RESET} : {val}")
    print()


def print_config(cfg):
    print(f"\n{C.BOLD}{C.CYAN}== Current Configuration =={C.RESET}")
    print(f"{C.GRAY}Path: {CONFIG_PATH}{C.RESET}")
    print(f"{C.GRAY}Detected tier: {cfg['_meta']['detected_tier']}{C.RESET}\n")
    for section in ("thresholds", "preferences"):
        print(f"  {C.BOLD}[{section}]{C.RESET}")
        for k, v in cfg[section].items():
            print(f"    {k:<26} = {v}")
        print()


# ----------------------------------------------------------------------
# Live monitor
# ----------------------------------------------------------------------
def live_monitor(cfg, duration=None):
    if not HAS_PSUTIL:
        print(f"{status_tag('CRIT')} Live monitor requires psutil (pip install psutil).")
        return
    refresh = cfg["preferences"].get("monitor_refresh_seconds", 2)
    print(f"{C.GRAY}Monitoring every {refresh}s. Press Ctrl+C to stop.{C.RESET}\n")
    start = time.time()
    try:
        while True:
            cpu = psutil.cpu_percent(interval=None)
            vm = psutil.virtual_memory()
            du_total, du_used, du_free = shutil.disk_usage(os.path.abspath(os.sep))
            disk_pct = round(du_used / du_total * 100, 1)
            ts = datetime.now().strftime("%H:%M:%S")
            print(f"\r[{ts}] CPU {cpu:5.1f}%   RAM {vm.percent:5.1f}%   Disk {disk_pct:5.1f}%   ", end="", flush=True)
            time.sleep(refresh)
            if duration and (time.time() - start) >= duration:
                print()
                break
    except KeyboardInterrupt:
        print("\nStopped.")


# ----------------------------------------------------------------------
# Interactive menu
# ----------------------------------------------------------------------
def interactive_menu():
    info = get_system_info()
    cfg = load_config(info)

    while True:
        print(f"\n{C.BOLD}{C.CYAN}Adaptive System Diagnostics — Menu{C.RESET}")
        print("  1) Show system info")
        print("  2) Run diagnostics")
        print("  3) Show configuration")
        print("  4) Set a configuration value")
        print("  5) Reset configuration to adaptive defaults")
        print("  6) Live monitor")
        print("  7) Top processes")
        print("  8) Network check")
        print("  9) Diagnostic history")
        print("  0) Exit")
        choice = input(f"{C.GRAY}> {C.RESET}").strip()

        if choice == "1":
            print_info(info)
        elif choice == "2":
            results = run_diagnostics(info, cfg)
            score = compute_health_score(results)
            print_report(info, results, cfg, score)
            log_history(info, results, score)
        elif choice == "3":
            print_config(cfg)
        elif choice == "4":
            kv = input("Enter KEY=VALUE: ").strip()
            cfg = set_config_value(cfg, kv)
        elif choice == "5":
            cfg = default_config_for(info)
            save_config(cfg)
            print(f"{status_tag('OK')} Configuration reset to adaptive defaults.")
        elif choice == "6":
            secs = input("Duration in seconds (blank = until Ctrl+C): ").strip()
            live_monitor(cfg, duration=int(secs) if secs else None)
        elif choice == "7":
            print_processes()
        elif choice == "8":
            print_network()
        elif choice == "9":
            print_history()
        elif choice == "0":
            print("Bye.")
            break
        else:
            print(f"{status_tag('WARN')} Unrecognized choice.")


# ----------------------------------------------------------------------
# CLI entry point
# ----------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(
        description="Adaptive CLI System Diagnostics & Configuration Tool"
    )
    parser.add_argument("--version", action="version", version=f"sysdiag {VERSION}")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("info", help="Show system information")

    p_diag = sub.add_parser("diagnose", help="Run adaptive diagnostics")
    p_diag.add_argument("--export", metavar="FILE", help="Also save report to FILE (.txt/.json/.md)")

    p_cfg = sub.add_parser("config", help="View or edit configuration")
    p_cfg.add_argument("--show", action="store_true", help="Show current configuration")
    p_cfg.add_argument("--set", metavar="KEY=VALUE", help="Set a configuration value")
    p_cfg.add_argument("--reset", action="store_true", help="Reset to adaptive defaults")

    p_mon = sub.add_parser("monitor", help="Live monitor CPU/RAM/Disk")
    p_mon.add_argument("--seconds", type=int, default=None, help="Duration in seconds")

    p_proc = sub.add_parser("processes", help="Show top resource-consuming processes")
    p_proc.add_argument("--top", type=int, default=5, help="Number of processes to show (default 5)")

    sub.add_parser("network", help="Check DNS + internet reachability")

    p_hist = sub.add_parser("history", help="Show diagnostic history and trend")
    p_hist.add_argument("--limit", type=int, default=10, help="Number of past runs to show (default 10)")

    args = parser.parse_args()

    if args.command is None:
        interactive_menu()
        return

    info = get_system_info()
    cfg = load_config(info)

    if args.command == "info":
        print_info(info)
    elif args.command == "diagnose":
        results = run_diagnostics(info, cfg)
        score = compute_health_score(results)
        print_report(info, results, cfg, score)
        log_history(info, results, score)
        if args.export:
            out = export_report(info, results, cfg, score, args.export)
            print(f"{status_tag('OK')} Report saved to {out}\n")
    elif args.command == "config":
        if args.set:
            cfg = set_config_value(cfg, args.set)
        elif args.reset:
            cfg = default_config_for(info)
            save_config(cfg)
            print(f"{status_tag('OK')} Configuration reset to adaptive defaults.")
        else:
            print_config(cfg)
    elif args.command == "monitor":
        live_monitor(cfg, duration=args.seconds)
    elif args.command == "processes":
        print_processes(n=args.top)
    elif args.command == "network":
        print_network()
    elif args.command == "history":
        print_history(limit=args.limit)


if __name__ == "__main__":
    main()
