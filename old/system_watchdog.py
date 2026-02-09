#!/usr/bin/env python3
"""
pikvm_obtuse_watchdog.py

Single-run watchdog for PiKVM:
- ICMP ping (1 probe) + SSH TCP accept (connect only, no auth)
- Edge-triggered alerts:
    * Alert once when consecutive DOWN reaches threshold
    * Alert once on recovery (DOWN -> UP)
- State persisted locally (atomic writes)
- Safe to run frequently (e.g., every 30–60s)
- Exits 0 always (never blocks boot/services)
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Tuple


# =============================================================================
# CONFIG (NO HARDCODED VALUES OUTSIDE THIS BLOCK)
# =============================================================================

CONFIG = {
    # Target
    "OBTUSE_HOST": "192.168.1.189",      # Prefer IP to avoid DNS stalls
    "SSH_PORT": 22,

    # Timeouts (hard)
    "PING_TIMEOUT_SEC": 1,               # <= 1s recommended
    "SSH_CONNECT_TIMEOUT_SEC": 2,        # <= 2s recommended

    # Scheduling (documented, not enforced here)
    "CHECK_INTERVAL_SEC": 60,            # documentation only

    # Alerting
    "MISS_THRESHOLD": 2,                 # consecutive DOWN required to alert
    "MAX_FAILURE_COUNT": 999,            # cap; prevents unbounded growth

    # Paths
    "STATE_FILE": "/mnt/usb/scripts/obtuse_state.json",
    "LOG_FILE": "",#"/mnt/usb/logs/obtuse_watchdog.log",  # optional, minimal

    # Env loading (email secrets)
    # If you already source env in the systemd service, you can set this to None/"".
    "ENV_FILE": "/mnt/usb/scripts/pikvm_obtuse_watchdog.env",

    # Email toggles
    "EMAIL_ENABLED": True,
}


# =============================================================================
# EMAIL IMPORT (uses your project file; supports optional package name)
# =============================================================================

def _import_email_sender():
    """
    Prefer your installed package name if present; otherwise fall back to a local pythonEmailNotify.py.
    """
    try:
        from python_email_notify import EmailSender  # type: ignore
        return EmailSender
    except Exception:
        pass

    # Fallback: same directory as this script
    try:
        script_dir = Path(__file__).resolve().parent
        if str(script_dir) not in sys.path:
            sys.path.insert(0, str(script_dir))
        from pythonEmailNotify import EmailSender  # type: ignore
        return EmailSender
    except Exception:
        return None


# =============================================================================
# STATE MODEL
# =============================================================================

@dataclass
class State:
    last_status: str = "UNKNOWN"   # UNKNOWN | UP | DOWN
    failure_count: int = 0         # consecutive DOWN count
    last_update_utc: str = ""      # ISO timestamp


# =============================================================================
# ENV LOADER (SAFE PARSER; NO SHELL EXECUTION)
# =============================================================================

def load_env_file(path: str) -> None:
    """
    Load KEY=VALUE lines into os.environ (does NOT overwrite existing env vars).
    Supports optional 'export ' prefix and quoted values.
    """
    if not path:
        return

    p = Path(path).expanduser()
    if not p.exists():
        return

    try:
        for raw in p.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
                v = v[1:-1]
            if k and k not in os.environ:
                os.environ[k] = v
    except Exception:
        # Never fail due to env parsing
        return


# =============================================================================
# MINIMAL LOGGING
# =============================================================================

def log_line(msg: str) -> None:
    lf = CONFIG.get("LOG_FILE") or ""
    if not lf:
        return
    try:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        Path(lf).parent.mkdir(parents=True, exist_ok=True)
        with open(lf, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        # Never fail due to logging
        return


# =============================================================================
# STATE IO (ATOMIC WRITE)
# =============================================================================

def load_state(path: str) -> State:
    p = Path(path)
    if not p.exists():
        return State(last_status="UNKNOWN", failure_count=0, last_update_utc="")

    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return State(
            last_status=str(data.get("last_status", "UNKNOWN")),
            failure_count=int(data.get("failure_count", 0)),
            last_update_utc=str(data.get("last_update_utc", "")),
        )
    except Exception:
        # Corrupt/unreadable state should not break the watchdog
        return State(last_status="UNKNOWN", failure_count=0, last_update_utc="")

def atomic_write_json(path: str, obj: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)

    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".tmp_obtuse_state_", dir=str(p.parent))
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, str(p))
    finally:
        try:
            if os.path.exists(tmp_name):
                os.remove(tmp_name)
        except Exception:
            pass


# =============================================================================
# NETWORK CHECKS (ONLY TWO SIGNALS)
# =============================================================================

def resolve_host_to_ipv4(host: str, timeout_sec: int) -> str:
    """
    Avoid blocking on DNS by:
    - returning immediately if host is already an IPv4 literal
    - otherwise, using getent with a subprocess timeout
    If resolution fails, return the original host (ping/ssh may still handle it).
    """
    try:
        socket.inet_aton(host)
        return host
    except OSError:
        pass

    try:
        r = subprocess.run(
            ["getent", "ahostsv4", host],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        out = (r.stdout or "").strip().splitlines()
        if out:
            # Format: "<ip> <...> <name>"
            ip = out[0].split()[0].strip()
            socket.inet_aton(ip)
            return ip
    except Exception:
        pass

    return host

def check_ping_once(host: str, timeout_sec: int) -> bool:
    """
    One ICMP echo. No retries. Hard timeout enforced by subprocess timeout.
    Linux ping:
      -c 1 : one probe
      -W   : per-probe timeout in seconds (implementation-dependent but OK)
    """
    try:
        r = subprocess.run(
            ["ping", "-c", "1", "-W", str(timeout_sec), host],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout_sec + 1,   # hard ceiling for the process itself
            check=False,
        )
        return (r.returncode == 0)
    except Exception:
        return False

def check_ssh_tcp_accept(host: str, port: int, timeout_sec: int) -> Tuple[bool, Optional[str]]:
    """
    TCP connect only. No auth. Optional banner read (best-effort; no blocking beyond timeout).
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.settimeout(timeout_sec)
        s.connect((host, port))

        # Optional banner read; do not block longer than the same socket timeout.
        banner = None
        try:
            data = s.recv(128)
            if data:
                banner = data.decode(errors="ignore").strip()
        except Exception:
            banner = None

        return True, banner
    except Exception:
        return False, None
    finally:
        try:
            s.close()
        except Exception:
            pass


# =============================================================================
# ALERTING (EDGE-TRIGGERED)
# =============================================================================

def send_email_alert(subject: str, body: str) -> None:
    if not CONFIG.get("EMAIL_ENABLED", True):
        return

    EmailSender = _import_email_sender()
    if EmailSender is None:
        log_line("EmailSender import failed; suppressing alert send.")
        return

    try:
        sender = EmailSender(
            smtp_server=os.getenv("OBTUSE_SMTP_SERVER"),
            port=int(os.getenv("OBTUSE_SMTP_PORT", "0")),
            login=os.getenv("OBTUSE_EMAIL_USERNAME"),
            password=os.getenv("OBTUSE_EMAIL_PASSWORD"),
            default_recipient=os.getenv("OBTUSE_EMAIL_DEFAULT_RECIPIENT"),
        )
        sender.sendEmail(subject=subject, body=body)
    except Exception:
        # Email must never break watchdog
        log_line("Email send failed; suppressed.")
        return


# =============================================================================
# MAIN
# =============================================================================

def main() -> int:
    # Load env vars early (per your requirement: in config section/top-of-script behavior)
    load_env_file(CONFIG.get("ENV_FILE") or "")

    state_path = str(CONFIG["STATE_FILE"])
    prev = load_state(state_path)

    host_raw = str(CONFIG["OBTUSE_HOST"])
    host = resolve_host_to_ipv4(host_raw, timeout_sec=1)

    ping_ok = check_ping_once(host, int(CONFIG["PING_TIMEOUT_SEC"]))
    ssh_ok, ssh_banner = check_ssh_tcp_accept(
        host=host,
        port=int(CONFIG["SSH_PORT"]),
        timeout_sec=int(CONFIG["SSH_CONNECT_TIMEOUT_SEC"]),
    )

    # Status derived ONLY from SSH result
    current_status = "UP" if ssh_ok else "DOWN"

    # Update failure counter
    failure_count = int(prev.failure_count)
    if current_status == "UP":
        failure_count = 0
    else:
        failure_count = min(
            failure_count + 1,
            int(CONFIG["MAX_FAILURE_COUNT"]),
        )

    # Transition detection + threshold crossing
    miss_threshold = int(CONFIG["MISS_THRESHOLD"])

    should_alert_down = (
        (current_status == "DOWN") and
        (failure_count == miss_threshold) and
        (int(prev.failure_count) == miss_threshold - 1)
    )

    should_alert_recovery = (prev.last_status == "DOWN" and current_status == "UP")

    now_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")

    if should_alert_down or should_alert_recovery:
        subject = f"[PiKVM Watchdog] obtuse {current_status}"
        lines = [
            f"Time (UTC): {now_utc}",
            f"Target: {host_raw} (resolved: {host})",
            f"Ping: {'OK' if ping_ok else 'FAIL'}",
            f"SSH TCP Accept: {'OK' if ssh_ok else 'FAIL'}",
            f"Failure count: {failure_count} (threshold: {miss_threshold})",
        ]
        if ssh_banner:
            lines.append(f"SSH banner: {ssh_banner}")

        if should_alert_down:
            lines.append("")
            lines.append("Reason: DOWN threshold reached (edge-triggered).")
        if should_alert_recovery:
            lines.append("")
            lines.append("Reason: Recovery detected (DOWN -> UP).")

        send_email_alert(subject, "\n".join(lines))

    # Persist updated state (atomic)
    new_state = State(
        last_status=current_status,
        failure_count=failure_count,
        last_update_utc=now_utc,
    )
    atomic_write_json(state_path, asdict(new_state))

    # Optional minimal log line (never required for correctness)
    log_line(
        f"status={current_status} ping={'OK' if ping_ok else 'FAIL'} "
        f"ssh={'OK' if ssh_ok else 'FAIL'} failures={failure_count}"
    )

    return 0  # Always exit cleanly


if __name__ == "__main__":
    raise SystemExit(main())
