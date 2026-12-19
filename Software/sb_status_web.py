#!/usr/bin/env python3
"""
sb_status_web.py — Status web server for Switchberry.

Serves an auto-refreshing HTML dashboard on port 8080 (HTTP) and 8443 (HTTPS).
Shows system identity, configuration, service status with log tails,
DPLL hardware, PTP sync status, and SMA configuration.

Uses only Python stdlib. HTTPS uses a self-signed certificate
auto-generated on first run.

Usage:
    sudo python3 sb_status_web.py [--port 8080] [--https-port 8443]
"""
from http import HTTPStatus
import http.server
import ssl
import subprocess
import socket
import json
import os
import argparse
import html
import threading
import tempfile
import stat
from pathlib import Path
from urllib.parse import parse_qs

if (Path(__file__).parent / "clockmatrix" / "config.py").is_file():
    from clockmatrix import config as timing_config
else:
    import config as timing_config

DEFAULT_PORT = 8080
DEFAULT_HTTPS_PORT = 8443
CONFIG_PATH = "/etc/startup-dpll.json"
DPLLTOOL = "/usr/local/sbin/dplltool"
CERT_DIR = "/etc/switchberry"
CERT_FILE = os.path.join(CERT_DIR, "status-web.pem")
CONFIG_WRITE_LOCK = threading.Lock()

SERVICES = [
    "switchberry-sanity.service",
    "switchberry-apply-network.service",
    "ptp4l-switchberry-client.service",
    "ptp4l-switchberry-gm.service",
    "switchberry-cm4-pps-monitor.service",
    "switchberry-dpll-monitor.service",
    "switchberry-ptp-role.service",
    "ts2phc-switchberry.service",
    "switchberry-phc2sys.service",
    "switchberry-chrony.service",
    "switchberry-dhcp-watchdog.service",
    "switchberry-status-web.service",
]

LOG_LINES = 10  # Number of journal lines per service
COMBINED_LOG_LINES = 30  # Number of lines in the combined log view


def run_cmd(cmd, timeout=5):
    """Run a command and return stdout, or error string."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip()
    except Exception as e:
        return f"Error: {e}"


def esc(val):
    """html.escape that handles None gracefully."""
    if val is None:
        return "N/A"
    return html.escape(str(val))


def read_timing_config(path):
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict) or not isinstance(config.get("gps"), dict):
        raise ValueError("The timing configuration has no GPS settings.")
    smas = config.get("smas", [])
    if (any(not isinstance(config.get(key, {}), dict) for key in ("ptp", "cm4", "synce", "network"))
            or not isinstance(smas, list) or any(not isinstance(sma, dict) for sma in smas)):
        raise ValueError("The timing configuration has invalid device settings.")
    return config


def write_timing_config(path, config, revision):
    original = path.stat()
    file = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                       prefix=f".{path.name}.", delete=False)
    temp_path = Path(file.name)
    try:
        with file:
            json.dump(config, file, indent=2)
            file.write("\n")
            file.flush()
            temporary = temp_path.stat()
            if (original.st_uid, original.st_gid) != (temporary.st_uid, temporary.st_gid):
                os.chown(temp_path, original.st_uid, original.st_gid)
            temp_path.chmod(stat.S_IMODE(original.st_mode))
            os.fsync(file.fileno())
        if path.stat().st_mtime_ns != revision:
            raise ValueError("Settings changed while saving. Review the latest values and try again.")
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def read_verified_cable_delay():
    try:
        return timing_config.parse_gps_cable_delay(
            Path(timing_config.GPS_CABLE_DELAY_READBACK).read_text(encoding="ascii")
        )
    except (OSError, ValueError):
        return None


def navigation(active):
    tabs = (("Status", "/status"), ("Configuration", "/config"))
    links = []
    for label, path in tabs:
        selected = ' aria-current="page"' if label == active else ""
        links.append(f'<a href="{path}"{selected}>{label}</a>')
    return '<nav aria-label="Switchberry">' + "".join(links) + '</nav>'


NAV_STYLE = """
nav { display: flex; gap: 8px; margin: 16px 0; }
nav a { display: block; padding: 8px 14px; border: 1px solid #46547b;
        border-radius: 5px; color: #c3cdf1; text-decoration: none; }
nav a[aria-current=page] { background: #0f3460; border-color: #4382ab; color: #fff; }
"""


def ensure_self_signed_cert():
    """Generate a self-signed cert if one doesn't exist."""
    if os.path.isfile(CERT_FILE):
        return CERT_FILE
    try:
        os.makedirs(CERT_DIR, exist_ok=True)
        hostname = socket.gethostname()
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048",
            "-keyout", CERT_FILE, "-out", CERT_FILE,
            "-days", "3650", "-nodes",
            "-subj", f"/CN={hostname}"
        ], check=True, capture_output=True)
        os.chmod(CERT_FILE, 0o600)
        print(f"Generated self-signed certificate: {CERT_FILE}")
    except Exception as e:
        print(f"Warning: Could not generate HTTPS cert: {e}")
        return None
    return CERT_FILE


def get_hostname():
    return socket.gethostname()


def get_eth0_info():
    """Get eth0 MAC and IP address."""
    mac = "Unknown"
    ip = "Unknown"
    try:
        out = run_cmd(["ip", "-br", "addr", "show", "eth0"])
        parts = out.split()
        if len(parts) >= 3:
            ip = parts[2]
    except Exception:
        pass
    try:
        mac_path = "/sys/class/net/eth0/address"
        if os.path.isfile(mac_path):
            with open(mac_path) as f:
                mac = f.read().strip()
    except Exception:
        pass
    return mac, ip


def get_config_summary():
    """Parse and summarize the JSON config."""
    if not os.path.isfile(CONFIG_PATH):
        return {"error": f"{CONFIG_PATH} not found"}
    try:
        with open(CONFIG_PATH) as f:
            d = json.load(f)
        return {
            "ptp_role": d.get("ptp_role", "Unknown"),
            "ptp_transport": d.get("ptp", {}).get("transport", "UNICAST"),
            "ptp_master_ip": d.get("ptp", {}).get("master_ip") or "N/A",
            "gps_present": d.get("gps", {}).get("present", False),
            "gps_role": d.get("gps", {}).get("role") or "N/A",
            "cm4_used": d.get("cm4", {}).get("used_as_source", False),
            "synce_used": d.get("synce", {}).get("used_as_source", False),
            "network_mode": d.get("network", {}).get("mode", "DHCP"),
            "network_ip": d.get("network", {}).get("ip_address") or "N/A",
        }
    except Exception as e:
        return {"error": str(e)}


def get_sma_config():
    """Parse SMA configuration from JSON config.

    The JSON stores SMAs by hardware name (SMA1..SMA4), but the user sees
    rear-panel labels which are reversed: User SMA# = 5 - HW SMA#.
    This function maps to User names and sorts accordingly.
    """
    if not os.path.isfile(CONFIG_PATH):
        return []
    try:
        with open(CONFIG_PATH) as f:
            d = json.load(f)
        smas = d.get("smas", [])
        results = []
        for i, sma in enumerate(smas):
            hw_name = sma.get("name", f"SMA{i + 1}")
            try:
                hw_num = int(hw_name.replace("SMA", ""))
                user_num = 5 - hw_num
            except ValueError:
                user_num = i + 1
            label = f"SMA{user_num}"
            direction = sma.get("direction", "N/A")
            freq = sma.get("frequency_hz")
            freq_str = f"{freq} Hz" if freq else "N/A"
            results.append((user_num, label, direction, freq_str))
        # Sort by user SMA number for intuitive display
        results.sort(key=lambda x: x[0])
        return [(label, direction, freq_str) for _, label, direction, freq_str in results]
    except Exception:
        return []


STATUS_FILES = {
    "ts2phc": "/tmp/switchberry-ts2phc.status",
    "phc2sys": "/tmp/switchberry-phc2sys.status",
    "chrony (NTP)": "/tmp/switchberry-chrony.status",
}

def get_timesync_status():
    """Read guard-script status files for ts2phc, phc2sys, and chrony."""
    results = []
    for label, path in STATUS_FILES.items():
        try:
            with open(path) as f:
                lines = f.read().strip().split("\n")
            state = lines[0] if len(lines) > 0 else "UNKNOWN"
            ts = lines[1] if len(lines) > 1 else ""
            detail = lines[2] if len(lines) > 2 else ""
            results.append((label, state, ts, detail))
        except FileNotFoundError:
            results.append((label, "NOT_RUNNING", "", "status file not found"))
        except Exception:
            results.append((label, "UNKNOWN", "", ""))
    return results


def get_service_status():
    """Get status and recent log lines of all monitored services.
       Returns (active_list, inactive_list) where each item is (svc, status, logs)."""
    active = []
    inactive = []
    for svc in SERVICES:
        status = run_cmd(["systemctl", "is-active", svc])
        logs = ""
        if status == "active":
            logs = run_cmd(["journalctl", "-u", svc, "-n", str(LOG_LINES),
                            "--no-pager", "--output=short"])
            active.append((svc, status, logs))
        else:
            inactive.append((svc, status, logs))
    return active, inactive


def get_dpll_status():
    """Query DPLL channel states."""
    if not os.path.isfile(DPLLTOOL):
        return [("DPLL", "dplltool not found", "")]
    results = []
    for ch in [5, 6]:
        label = "Ch5 (Freq)" if ch == 5 else "Ch6 (Time)"
        state = run_cmd(["sudo", DPLLTOOL, "get-state", str(ch)])
        combo = run_cmd(["sudo", DPLLTOOL, "get-combo-slave", str(ch)])
        results.append((label, state, combo))
    return results


def get_ptp_role():
    """Read configured PTP role from config JSON."""
    try:
        if os.path.isfile(CONFIG_PATH):
            with open(CONFIG_PATH) as f:
                d = json.load(f)
            return d.get("ptp_role", "NONE").upper()
    except Exception:
        pass
    return "NONE"


def get_ptp_status():
    """Query PTP status via pmc. Returns a dict with role and parsed fields."""
    role = get_ptp_role()
    result = {"role": role}

    try:
        # ptp4l creates a UDS socket at /var/run/ptp4l.
        # Check both paths since /var/run may be a symlink to /run.
        sock = None
        for candidate in ["/var/run/ptp4l", "/run/ptp4l"]:
            if os.path.exists(candidate):
                sock = candidate
                break

        if not sock:
            if role == "GM":
                result["status"] = "ptp4l not running \u2014 waiting for DPLL + ts2phc convergence"
            elif role == "CLIENT":
                result["status"] = "ptp4l not running \u2014 ptp4l-client may not be started yet"
            else:
                result["status"] = "PTP not configured (role=NONE)"
            return result

        # Query port state
        port_out = run_cmd(["sudo", "pmc", "-u", "-s", sock, "-b", "0", "GET PORT_DATA_SET"])
        for line in port_out.split("\n"):
            line = line.strip()
            if "portState" in line:
                parts = line.split()
                if len(parts) >= 2:
                    result["port_state"] = parts[1]

        # Query time status
        out = run_cmd(["sudo", "pmc", "-u", "-s", sock, "-b", "0", "GET TIME_STATUS_NP"])
        for line in out.split("\n"):
            line = line.strip()
            if "master_offset" in line:
                parts = line.split()
                if len(parts) >= 2:
                    result["master_offset"] = parts[1]
            if "gmIdentity" in line:
                parts = line.split()
                if len(parts) >= 2:
                    result["gm_identity"] = parts[1]

        return result
    except Exception as e:
        result["status"] = f"Error: {e}"
        return result


def get_combined_logs():
    """Get combined recent logs from all active Switchberry services."""
    cmd = ["journalctl", "--no-pager", "--output=short",
           "-n", str(COMBINED_LOG_LINES), "--reverse"]
    for svc in SERVICES:
        cmd.extend(["-u", svc])
    return run_cmd(cmd, timeout=5)


def get_system_summary(config, dpll, ptp, timesync):
    """Generate a human-readable system status summary from collected data."""
    config_lines = []
    status_lines = []
    issues = []

    # --- PTP Role ---
    ptp_role = config.get("ptp_role", "NONE") if isinstance(config, dict) else "NONE"
    gps_present = config.get("gps_present", False) if isinstance(config, dict) else False
    gps_role = config.get("gps_role", "None") if isinstance(config, dict) else "None"

    if ptp_role == "GM" and gps_present and gps_role not in ("None", None):
        config_lines.append("\U0001f4e1 <b>PTP Grandmaster</b> with GPS reference")
    elif ptp_role == "GM":
        config_lines.append("\U0001f4e1 <b>PTP Grandmaster</b> (no GPS)")
    elif ptp_role == "CLIENT":
        config_lines.append("\U0001f4e1 <b>PTP Client</b> \u2014 syncing from network master")
    else:
        config_lines.append("\u26a0\ufe0f <b>PTP not configured</b> (role=NONE)")

    # --- DPLL State ---
    dpll_locked = False
    dpll_freerun = False
    for label, state, combo in dpll:
        state_lower = state.lower() if state else ""
        if "locked" in state_lower or "lock_acq" in state_lower:
            dpll_locked = True
        if "freerun" in state_lower:
            dpll_freerun = True

    if dpll_locked:
        status_lines.append("\u2705 DPLL is <b>locked</b> to a reference")
    elif dpll_freerun:
        status_lines.append("\U0001f7e1 DPLL is in <b>freerun</b> — no external reference")
        issues.append("DPLL has no reference")
    else:
        dpll_states = ", ".join(s for _, s, _ in dpll)
        status_lines.append(f"\u26a0\ufe0f DPLL state: <b>{esc(dpll_states)}</b>")

    # --- Time sync chain ---
    ts_status = {}  # label -> (state, detail)
    for label, state, ts, detail in timesync:
        ts_status[label] = (state, detail)

    ts2phc_state = ts_status.get("ts2phc", ("UNKNOWN", ""))[0]
    phc2sys_state = ts_status.get("phc2sys", ("UNKNOWN", ""))[0]
    chrony_state = ts_status.get("chrony (NTP)", ("UNKNOWN", ""))[0]

    if ptp_role == "GM":
        if ts2phc_state == "OK":
            status_lines.append("\u2705 ts2phc: PHC is <b>synced from GPS</b>")
        elif ts2phc_state == "NOT_OK":
            detail = ts_status.get("ts2phc", ("", ""))[1]
            status_lines.append(f"\U0001f534 ts2phc: <b>not converged</b> — {esc(detail)}")
            issues.append("ts2phc not converged")
        elif ts2phc_state != "NOT_RUNNING":
            status_lines.append(f"\u26a0\ufe0f ts2phc: {esc(ts2phc_state)}")

    if phc2sys_state == "OK":
        status_lines.append("\u2705 System clock is <b>synced from PHC</b>")
    elif phc2sys_state == "NOT_OK":
        status_lines.append("\U0001f534 System clock is <b>not synced</b> from PHC")
        issues.append("System clock not synced")
    elif phc2sys_state != "NOT_RUNNING":
        pass  # Don't clutter with unknown states

    # -- NTP serving --
    if ptp_role == "GM":
        if chrony_state == "OK":
            status_lines.append("\u2705 <b>NTP server</b> is active (Stratum 1)")
        elif chrony_state == "NOT_OK":
            status_lines.append("\U0001f534 NTP server is <b>not ready</b>")
            issues.append("NTP not serving")
        elif chrony_state == "NOT_RUNNING":
            status_lines.append("\u26a0\ufe0f NTP server is <b>not running</b>")

    # --- PTP port state ---
    port_state = ptp.get("port_state", "")
    if port_state:
        if port_state == "MASTER":
            status_lines.append("\u2705 PTP port: <b>MASTER</b>")
        elif port_state == "SLAVE":
            offset = ptp.get("master_offset", "?")
            status_lines.append(f"\u2705 PTP port: <b>SLAVE</b> (offset: {esc(str(offset))} ns)")
        elif port_state == "LISTENING":
            status_lines.append("\U0001f7e1 PTP port: <b>LISTENING</b> (waiting for sync)")
        else:
            status_lines.append(f"\u26a0\ufe0f PTP port: <b>{esc(port_state)}</b>")

    # --- Overall verdict ---
    if not issues:
        if dpll_freerun and ptp_role == "NONE":
            overall = "\U0001f7e1 System is running in <b>standalone mode</b> (no PTP, no GPS)"
        elif dpll_freerun:
            overall = "\U0001f7e1 Waiting for DPLL lock..."
        else:
            overall = "\u2705 All systems <b>nominal</b>"
    elif len(issues) == 1:
        overall = f"\u26a0\ufe0f Issue: {issues[0]}"
    else:
        overall = f"\u26a0\ufe0f {len(issues)} issues: {', '.join(issues)}"

    return overall, config_lines, status_lines

def build_html():
    """Build the complete status HTML page."""
    hostname = esc(get_hostname())
    mac, ip = get_eth0_info()
    config = get_config_summary()
    active_svcs, inactive_svcs = get_service_status()
    dpll = get_dpll_status()
    ptp = get_ptp_status()
    smas = get_sma_config()
    timesync = get_timesync_status()
    combined_logs = get_combined_logs()
    overall_status, config_lines, status_lines = get_system_summary(config, dpll, ptp, timesync)

    # Active service rows with log tails
    active_svc_rows = ""
    for svc, status, logs in active_svcs:
        log_block = ""
        if logs:
            log_block = f'<pre class="logs">{esc(logs)}</pre>'
        active_svc_rows += f'''<tr>
            <td>🟢 {esc(svc)}</td>
            <td style="color:#4caf50;font-weight:bold">{esc(status)}</td>
        </tr>\n'''
        if log_block:
            active_svc_rows += f'<tr><td colspan="2">{log_block}</td></tr>\n'

    # Inactive service rows (no logs)
    inactive_svc_rows = ""
    for svc, status, logs in inactive_svcs:
        inactive_svc_rows += f'''<tr>
            <td style="color:#666">⚫ {esc(svc)}</td>
            <td style="color:#666">{esc(status)}</td>
        </tr>\n'''

    # DPLL rows
    dpll_rows = ""
    for label, state, combo in dpll:
        dpll_rows += f'<tr><td>{esc(label)}</td><td>{esc(state)}</td><td>{esc(combo)}</td></tr>\n'

    # Time sync rows (ts2phc, phc2sys, chrony)
    timesync_rows = ""
    for label, state, ts, detail in timesync:
        color = "#4caf50" if state == "OK" else "#f44336" if state == "NOT_OK" else "#666"
        dot = "🟢" if state == "OK" else "🔴" if state == "NOT_OK" else "⚫"
        timesync_rows += f'<tr><td>{dot} {esc(label)}</td><td style="color:{color}">{esc(state)}</td><td>{esc(detail)}</td></tr>\n'

    # PTP info — role-aware display
    ptp_role = ptp.get("role", "NONE")
    if "status" in ptp:
        ptp_block = f'<p>{esc(ptp.get("status"))}</p>'
    elif ptp_role == "GM":
        ptp_block = f"""
        <table>
            <tr><td>Role</td><td><strong>Grandmaster</strong></td></tr>
            <tr><td>Port State</td><td>{esc(ptp.get("port_state"))}</td></tr>
            <tr><td>GM Identity</td><td>{esc(ptp.get("gm_identity"))}</td></tr>
        </table>"""
    elif ptp_role == "CLIENT":
        ptp_block = f"""
        <table>
            <tr><td>Role</td><td><strong>Client</strong></td></tr>
            <tr><td>Port State</td><td>{esc(ptp.get("port_state"))}</td></tr>
            <tr><td>Master Offset</td><td>{esc(ptp.get("master_offset"))} ns</td></tr>
            <tr><td>GM Identity</td><td>{esc(ptp.get("gm_identity"))}</td></tr>
        </table>"""
    else:
        ptp_block = '<p>PTP not configured (role=NONE)</p>'

    # Config info
    if "error" in config:
        cfg_block = f'<p>Error: {esc(config["error"])}</p>'
    else:
        cfg_block = f"""
        <table>
            <tr><td>PTP Role</td><td><strong>{esc(config.get("ptp_role"))}</strong></td></tr>
            <tr><td>PTP Transport</td><td>{esc(config.get("ptp_transport"))}</td></tr>
            <tr><td>PTP Master IP</td><td>{esc(config.get("ptp_master_ip"))}</td></tr>
            <tr><td>GPS</td><td>Present={config.get("gps_present")} Role={esc(config.get("gps_role"))}</td></tr>
            <tr><td>CM4 Source</td><td>{config.get("cm4_used")}</td></tr>
            <tr><td>SyncE</td><td>{config.get("synce_used")}</td></tr>
            <tr><td>Network</td><td>{esc(config.get("network_mode"))} {esc(config.get("network_ip"))}</td></tr>
        </table>"""

    # SMA config
    sma_block = ""
    if smas:
        sma_rows = ""
        for label, direction, freq in smas:
            sma_rows += f'<tr><td>{esc(label)}</td><td>{esc(direction)}</td><td>{esc(freq)}</td></tr>\n'
        sma_block = f"""
    <div class="card">
        <h2>SMA Ports</h2>
        <table>
            <tr><th>Port</th><th>Direction</th><th>Frequency</th></tr>
            {sma_rows}
        </table>
    </div>"""

    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">

    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Switchberry Status — {hostname}</title>
    <style>
        {NAV_STYLE}
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif;
            background: #1a1a2e; color: #e0e0e0; padding: 20px;
        }}
        h1 {{ color: #00d4ff; margin-bottom: 5px; font-size: 1.8em; }}
        h2 {{
            color: #7b8cde; margin: 20px 0 10px 0; font-size: 1.1em;
            border-bottom: 1px solid #333; padding-bottom: 5px;
        }}
        .subtitle {{ color: #888; font-size: 0.85em; margin-bottom: 15px; }}
        .card {{
            background: #16213e; border-radius: 8px; padding: 15px;
            margin-bottom: 15px; border: 1px solid #0f3460;
        }}
        table {{ border-collapse: collapse; width: 100%; }}
        th {{ text-align: left; padding: 4px 10px; color: #7b8cde; font-size: 0.8em;
             border-bottom: 1px solid #333; }}
        td {{ padding: 4px 10px; border-bottom: 1px solid #222; font-size: 0.9em; }}
        td:first-child {{ color: #aaa; white-space: nowrap; }}
        .identity {{ display: flex; gap: 30px; flex-wrap: wrap; }}
        .identity span {{ color: #aaa; font-size: 0.85em; }}
        .identity strong {{ color: #e0e0e0; }}
        .refresh {{ color: #888; font-size: 0.9em; display: flex; align-items: center; gap: 8px; margin-bottom: 15px; }}
        .refresh select {{
            background: #16213e; color: #7b8cde; border: 1px solid #333;
            border-radius: 4px; padding: 4px 8px; font-size: 0.9em;
            cursor: pointer;
        }}
        .summary {{ font-size: 0.95em; line-height: 1.7; }}
        .summary-overall {{ font-size: 1.1em; font-weight: bold; margin-bottom: 8px;
            padding: 8px 12px; background: #0d1b2a; border-radius: 6px; }}
        .summary-detail {{ padding-left: 8px; }}
        pre.logs {{
            background: #0d1b2a; color: #8892b0; padding: 8px; margin: 4px 0;
            border-radius: 4px; font-size: 0.75em; line-height: 1.4;
            overflow-x: auto; white-space: pre-wrap; word-break: break-all;
            border: 1px solid #1e3a5f;
        }}
        pre.combined-logs {{
            background: #0d1b2a; color: #8892b0; padding: 10px; margin: 4px 0;
            border-radius: 4px; font-size: 0.75em; line-height: 1.5;
            overflow-x: auto;
            white-space: pre-wrap; word-break: break-all;
            border: 1px solid #1e3a5f;
        }}
    </style>
</head>
<body>
    <h1>🍓 Switchberry</h1>
    <p class="subtitle">Timing Appliance Status Dashboard</p>
    {navigation("Status")}
    <p class="refresh">
        Auto-refresh:
        <select id="refreshRate" onchange="setRefresh(this.value)">
            <option value="1">1s</option>
            <option value="2">2s</option>
            <option value="5" selected>5s</option>
            <option value="10">10s</option>
            <option value="30">30s</option>
            <option value="60">60s</option>
        </select>
    </p>

    <div class="card">
        <h2>System Summary</h2>
        <div class="summary">
            <div class="summary-overall">{overall_status}</div>
            <div class="summary-detail"><b style="color:#7b8cde">Config:</b><br>{'<br>'.join(config_lines)}</div>
            <div class="summary-detail" style="margin-top:6px"><b style="color:#7b8cde">Live Status:</b><br>{'<br>'.join(status_lines)}</div>
        </div>
    </div>

    <div class="card">
        <h2>System Identity</h2>
        <div class="identity">
            <div><span>Hostname:</span> <strong>{hostname}</strong></div>
            <div><span>eth0 MAC:</span> <strong>{esc(mac)}</strong></div>
            <div><span>eth0 IP:</span> <strong>{esc(ip)}</strong></div>
        </div>
    </div>

    <div class="card">
        <h2>Active Configuration</h2>
        {cfg_block}
    </div>

    {sma_block}

    <div class="card">
        <h2>Active Services</h2>
        <table>{active_svc_rows}</table>
    </div>

    <div class="card">
        <h2>Inactive Services</h2>
        <table>{inactive_svc_rows}</table>
    </div>

    <div class="card">
        <h2>DPLL Hardware</h2>
        <table>
            <tr><th>Channel</th><th>State</th><th>Combo Slave</th></tr>
            {dpll_rows}
        </table>
    </div>

    <div class="card">
        <h2>PTP Status</h2>
        {ptp_block}
    </div>

    <div class="card">
        <h2>Time Sync &amp; NTP</h2>
        <table>
            <tr><th>Component</th><th>Status</th><th>Detail</th></tr>
            {timesync_rows}
        </table>
    </div>

    <div class="card">
        <h2>Combined Service Log</h2>
        <pre class="combined-logs">{esc(combined_logs)}</pre>
    </div>

    <script>
        function setRefresh(sec) {{
            localStorage.setItem('sb_refresh', sec);
            clearTimeout(window._refreshTimer);
            window._refreshTimer = setTimeout(function() {{ location.reload(); }}, sec * 1000);
        }}
        (function() {{
            var saved = localStorage.getItem('sb_refresh') || '5';
            var sel = document.getElementById('refreshRate');
            sel.value = saved;
            setRefresh(saved);
        }})();
    </script>
</body>
</html>"""
    return page


TIME_ROLES = (("", "Ignored"), ("TIME_ONLY", "Time only"), ("TIME_AND_FREQ", "Time and frequency"))
INPUT_ROLES = (*TIME_ROLES, ("FREQ_ONLY", "Frequency only"))
YES_NO = ((False, "No"), (True, "Yes"))
PRIORITY = (0, timing_config.MAX_INPUT_PRIORITY)
FREQUENCY = (1, timing_config.MAX_SMA_FREQUENCY_HZ)
DELAY = (timing_config.GPS_CABLE_DELAY_MIN_NS, timing_config.GPS_CABLE_DELAY_MAX_NS)

CONFIG_FIELDS = (
    ("GPS receiver", (
        ("gps.present", "Onboard GPS present", YES_NO, False),
        ("gps.role", "Timing role", TIME_ROLES, None),
        ("gps.priority", "Priority (0 is highest)", PRIORITY, None),
        ("gps.cable_delay_ns", "Antenna cable delay (ns)", DELAY, None),
    )),
    ("PTP", (
        ("ptp_role", "Role", (("NONE", "Disabled"), ("GM", "Grandmaster"), ("CLIENT", "Client")), "NONE"),
        ("ptp.transport", "Transport", (("UNICAST", "Unicast"), ("MULTICAST", "Multicast"), ("L2", "Layer 2")), "UNICAST"),
        ("ptp.master_ip", "Unicast grandmaster IPv4 address", "text", None),
        ("ptp.time_traceable", "Advertise time traceable", YES_NO, True),
    )),
    ("Timing sources", (
        ("cm4.used_as_source", "Use CM4 PPS", YES_NO, False),
        ("cm4.role", "CM4 role", TIME_ROLES, None),
        ("cm4.priority", "CM4 priority", PRIORITY, None),
        ("synce.used_as_source", "Use SyncE", YES_NO, False),
        ("synce.recover_port", "SyncE recovery port", (1, 5), None),
        ("synce.priority", "SyncE priority", PRIORITY, None),
    )),
    ("Ethernet", (
        ("network.mode", "Address mode", (("DHCP", "DHCP"), ("STATIC", "Static")), "DHCP"),
        ("network.ip_address", "Static IPv4 address", "text", None),
        ("network.cidr", "Static prefix length", (0, 32), 24),
        ("network.gateway", "Static gateway", "text", None),
        ("network.dns", "Static DNS servers", "text", None),
    )),
)


def config_groups():
    groups = list(CONFIG_FIELDS)
    for port in range(1, 5):
        directions = [("UNUSED", "Unused"), ("INPUT", "Input")]
        if port != 1:
            directions.append(("OUTPUT", "Output"))
        if port == 3:
            directions.append(("CM4_PPS", "Raw CM4 PPS (debug)"))
        name = timing_config.user_to_hw_sma(f"SMA{port}")
        groups.append((f"User SMA{port}", (
            (f"{name}.direction", "Direction", tuple(directions), "UNUSED"),
            (f"{name}.role", "Input role", INPUT_ROLES, None),
            (f"{name}.priority", "Input priority", PRIORITY, None),
            (f"{name}.frequency_hz", "Frequency (Hz)", FREQUENCY, None),
        )))
    return groups


def field_source(config):
    return dict(config, **{sma["name"]: sma for sma in config.get("smas", [])})


def field_value(source, key, default):
    section, separator, field = key.partition(".")
    return source.get(section, {}).get(field, default) if separator else source.get(section, default)


def render_field(field, source, submitted):
    key, label, kind, default = field
    value = field_value(source, key, default)
    value = submitted.get(key, "" if value is None else str(value))
    if kind == "text":
        control = f'<input id="{key}" name="{key}" value="{esc(value)}" maxlength="128">'
    elif isinstance(kind[0], int):
        low, high = kind
        control = (f'<input id="{key}" name="{key}" type="number" step="1" '
                   f'min="{low}" max="{high}" value="{esc(value)}">')
    else:
        options = "".join(
            f'<option value="{esc(option)}"{" selected" if str(option) == value else ""}>{esc(text)}</option>'
            for option, text in kind
        )
        control = f'<select id="{key}" name="{key}">{options}</select>'
    return f'<div class="field"><label for="{key}">{label}</label>{control}</div>'


def parse_field(field, raw):
    key, label, kind, _ = field
    text = raw.strip()
    if key == "gps.cable_delay_ns":
        return timing_config.parse_gps_cable_delay(text)
    if kind == "text":
        if len(text) > 128:
            raise ValueError(f"{label} is too long.")
        return text or None
    if isinstance(kind[0], int):
        if not text:
            return None
        low, high = kind
        try:
            value = int(text)
        except ValueError:
            value = low - 1
        if not low <= value <= high:
            raise ValueError(f"{label} must be a whole number between {low} and {high}.")
        return value
    for value, _ in kind:
        if text == str(value):
            return value if value != "" else None
    raise ValueError(f"Choose a valid value for {label}.")


def config_from_form(original, form):
    config = field_source(original)
    for _, fields in config_groups():
        for field in fields:
            key = field[0]
            section, separator, name = key.partition(".")
            value = parse_field(field, form[key])
            if separator:
                config[section] = {**config.get(section, {}), name: value}
            else:
                config[section] = value
    config["smas"] = []
    for name in ("SMA1", "SMA2", "SMA3", "SMA4"):
        sma = config.pop(name)
        sma["name"] = name
        if sma["direction"] != "INPUT":
            sma.update(role=None, priority=None)
        if sma["direction"] == "CM4_PPS":
            sma["frequency_hz"] = 1
        elif sma["direction"] == "UNUSED":
            sma["frequency_hz"] = None
        config["smas"].append(sma)
    if config["cm4"]["used_as_source"] and config["cm4"]["role"] is None:
        config["cm4"]["role"] = "TIME_ONLY"
    if config["network"]["mode"] == "STATIC" and config["network"]["cidr"] is None:
        config["network"]["cidr"] = 24
    if config["ptp_role"] == "CLIENT" and config["ptp"]["transport"] == "UNICAST":
        config["ptp"]["master_ip"] = config["ptp"]["master_ip"] or "10.1.1.11"
    if (original.get("ptp_role"), timing_config.PtpConfig(**original.get("ptp", {}))) != (
        config["ptp_role"], timing_config.PtpConfig(**config["ptp"])
    ):
        config["manage_ptp_config"] = True
    return config


def validate_saved_config(config):
    return timing_config.check_config(timing_config.config_from_json_dict(config))


def build_config_page(message="", is_error=False, submitted=None, show_warnings=False):
    try:
        path = Path(CONFIG_PATH)
        stamp = path.stat().st_mtime_ns
        config = read_timing_config(path)
        saved_delay = config["gps"].get("cable_delay_ns")
    except (OSError, ValueError):
        content = "<p>Could not read /etc/startup-dpll.json.</p>"
    else:
        verified = read_verified_cable_delay()
        applied = "No verified readback this boot" if verified is None else f"{verified} ns"
        saved = "Use receiver setting" if saved_delay is None else f"{saved_delay} ns"
        source = field_source(config)
        cards = []
        for title, fields in config_groups():
            controls = "".join(render_field(field, source, submitted or {}) for field in fields)
            cards.append(f"<fieldset><legend>{title}</legend>{controls}</fieldset>")
        warning_text = ""
        if show_warnings:
            try:
                warnings = validate_saved_config(config).warnings
            except (KeyError, TypeError, ValueError):
                warnings = []
            if warnings:
                warning_text = "<ul>" + "".join(f"<li>{esc(item)}</li>" for item in warnings) + "</ul>"
        content = f"""
        {warning_text}
        <p>GPS cable delay verified at startup <strong>{applied}</strong> · Saved <strong>{esc(saved)}</strong></p>
        <form method="post" action="/config">
            <input type="hidden" name="revision" value="{stamp}">
            <p>Leave cable delay blank to use the receiver's own setting. SMA input role and priority apply in Input mode.</p>
            <div class="config-grid">{''.join(cards)}</div>
            <button type="submit">Save settings</button>
        </form>
        <section class="restart">
            <h2>Apply saved settings</h2>
            <p>Restarting Switchberry interrupts PPS, PTP, network access and SSH. If the Ethernet IP changes,
               reconnect at the new address after boot.</p>
            <form method="post" action="/config/restart">
                <input type="hidden" name="revision" value="{stamp}">
                <label class="confirm"><input type="checkbox" name="confirm" value="restart" required>
                    I’m ready to interrupt timing and network access.</label>
                <button type="submit">Restart Switchberry</button>
            </form>
        </section>"""
    role = "alert" if is_error else "status"
    feedback = f'<p class="feedback" role="{role}">{esc(message)}</p>' if message else ""
    return f"""<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Switchberry Configuration</title>
    <style>
        {NAV_STYLE}
        * {{ box-sizing: border-box; }}
        body {{ font: 1rem system-ui, sans-serif; background: #1a1a2e; color: #e0e0e0;
                margin: 0; padding: 20px; }}
        h1 {{ margin: 0; color: #00d4ff; font-size: 1.8rem; }}
        main {{ max-width: 1030px; }}
        h2, legend {{ color: #a9b6ee; font-size: 1.15rem; }}
        fieldset, section {{ border: 1px solid #46547b; border-radius: 8px; min-width: 0;
                             background: #16213e; padding: 16px; }}
        fieldset {{ margin: 0; }}
        .config-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 285px), 1fr));
                        gap: 14px; margin: 16px 0; }}
        .field + .field {{ margin-top: 10px; }}
        label {{ display: block; margin-bottom: 5px; }}
        input, select, button {{ font: inherit; padding: 8px 10px; border-radius: 5px; }}
        .field input, .field select {{ width: 100%; background: #0d1b2a; color: #fff; border: 1px solid #6477a0; }}
        button {{ background: #00d4ff; color: #101728; border: 0; cursor: pointer; font-weight: 600; }}
        .restart {{ margin-top: 24px; max-width: 600px; }}
        .restart h2 {{ margin-top: 0; }}
        .confirm {{ margin-bottom: 14px; }}
        .restart button {{ background: #ffd49b; }}
        .feedback {{ padding: 9px; background: #0d1b2a; border-left: 3px solid #00d4ff; }}
        .feedback[role=alert] {{ border-color: #ffa49d; }}
    </style>
</head>
<body>
    <h1>🍓 Switchberry</h1>
    {navigation("Configuration")}
    <main>{feedback}{content}</main>
</body>
</html>"""


class StatusHandler(http.server.BaseHTTPRequestHandler):
    def config_response(self, status=HTTPStatus.OK, message="", submitted=None, show_warnings=False):
        content = build_config_page(message, status >= 400, submitted, show_warnings).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                         "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        if self.path == "/" or self.path == "/status":
            content = build_html()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content.encode())))
            self.end_headers()
            self.wfile.write(content.encode())
        elif self.path == "/config":
            self.config_response()
        elif self.path == "/config?saved=1":
            self.config_response(message="Saved. Restart Switchberry to apply these settings.", show_warnings=True)
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"Not Found")

    def do_POST(self):
        if self.path not in ("/config", "/config/restart"):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        scheme = "https" if isinstance(self.connection, ssl.SSLSocket) else "http"
        host = self.headers.get("Host")
        if not host or self.headers.get("Origin") != f"{scheme}://{host}":
            self.send_error(HTTPStatus.FORBIDDEN, "Open the Configuration tab to submit changes")
            return
        if self.headers.get_content_type() != "application/x-www-form-urlencoded":
            self.send_error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
            return
        try:
            self.connection.settimeout(5)
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 8192:
                raise ValueError
            payload = self.rfile.read(size)
            if len(payload) != size:
                raise ValueError
            fields = parse_qs(payload.decode("utf-8"), keep_blank_values=True, max_num_fields=64)
            form = {}
            for name, values in fields.items():
                form[name], = values
            revision = int(form["revision"])
        except (KeyError, ValueError, OSError):
            self.config_response(HTTPStatus.BAD_REQUEST, "The form could not be read. Please try again.")
            return
        restart = self.path == "/config/restart"
        try:
            with CONFIG_WRITE_LOCK:
                path = Path(CONFIG_PATH).resolve(strict=True)
                if path.stat().st_mtime_ns != revision:
                    self.config_response(HTTPStatus.CONFLICT, "Settings changed. Review the latest values and try again.")
                    return
                config = read_timing_config(path)
                if restart:
                    if form.get("confirm") != "restart":
                        self.config_response(HTTPStatus.BAD_REQUEST, "Confirm the interruption before restarting.")
                        return
                else:
                    config = config_from_form(config, form)
                plan = validate_saved_config(config)
                if plan.errors:
                    raise ValueError(" ".join(plan.errors))
                if restart:
                    schedule_reboot()
                else:
                    write_timing_config(path, config, revision)
        except (KeyError, TypeError, ValueError) as error:
            self.config_response(HTTPStatus.BAD_REQUEST, str(error), None if restart else form)
            return
        except (OSError, subprocess.SubprocessError) as error:
            print(f"Warning: Could not process Switchberry configuration: {error}", flush=True)
            message = "Could not schedule a restart." if restart else "Could not save the settings."
            self.config_response(HTTPStatus.INTERNAL_SERVER_ERROR, message)
            return
        if restart:
            self.config_response(message="Restart scheduled. Reconnect after Switchberry boots.")
            return
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", "/config?saved=1")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format, *args):
        pass


def schedule_reboot():
    # Leave time to send the successful response before systemd shuts down the dashboard.
    subprocess.run(["/usr/bin/systemd-run", "--quiet", "--unit=switchberry-web-reboot",
                    "--on-active=5s", "--timer-property=AccuracySec=1s",
                    "/usr/bin/systemctl", "--no-block", "reboot"],
                   check=True, timeout=5)


def run_https_server(port, cert_file):
    """Run an HTTPS server on a separate port using a self-signed cert."""
    try:
        server = http.server.ThreadingHTTPServer(("0.0.0.0", port), StatusHandler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert_file)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        print(f"HTTPS server running on port {port}")
        server.serve_forever()
    except Exception as e:
        print(f"Warning: HTTPS server failed to start: {e}")


def main():
    parser = argparse.ArgumentParser(description="Switchberry Status Web Server")
    parser.add_argument("--port", "-p", type=int, default=DEFAULT_PORT, help="HTTP port")
    parser.add_argument("--https-port", type=int, default=DEFAULT_HTTPS_PORT, help="HTTPS port")
    parser.add_argument("--no-https", action="store_true", help="Disable HTTPS")
    args = parser.parse_args()

    # Start HTTPS in a background thread
    if not args.no_https:
        cert = ensure_self_signed_cert()
        if cert:
            t = threading.Thread(target=run_https_server, args=(args.https_port, cert),
                                 daemon=True)
            t.start()

    # Start HTTP (main thread)
    server = http.server.ThreadingHTTPServer(("0.0.0.0", args.port), StatusHandler)
    print(f"HTTP server running on port {args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.server_close()


if __name__ == "__main__":
    main()
