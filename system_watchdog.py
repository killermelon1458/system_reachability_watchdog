#!/usr/bin/env python3
"""
system_watchdog_3.py

General-purpose, single-run reachability watchdog driven by an INI config file.

Core properties:
- One run = one decision. No loops. No sleeps.
- Network-level signals only (ping and/or TCP connect).
- Optional state file enables consecutive-failure counting + edge-triggered notifications.
- Missing state file is ALWAYS logged (if logging enabled) but is NOT inherently a notification trigger.
  Behavior on missing state is controlled by `no_state_policy`.

Exit codes:
- 0: watchdog ran successfully (target may be UP or DOWN)
- 1: internal error (only if exit_nonzero_on_internal_error=true)

Usage:
  system_watchdog.py --config /path/to/watchdog.ini
  system_watchdog.py --config /path/to/watchdog.ini --check-config
"""

from __future__ import annotations

import argparse
import configparser
import json
import logging
import os
import smtplib
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Optional, Tuple

# -----------------------------
# Models
# -----------------------------

STATUS_UP = "UP"
STATUS_DOWN = "DOWN"
STATUS_UNKNOWN = "UNKNOWN"


@dataclass
class State:
    last_status: str = STATUS_UNKNOWN
    failure_count: int = 0
    last_update_utc: str = ""          # ISO8601
    last_notify_utc: str = ""          # ISO8601
    last_notify_status: str = ""       # UP/DOWN/RECOVERY marker (optional)


@dataclass(frozen=True)
class SystemCfg:
    name: str
    target_host: str
    target_port: int = 22
    prefer_ipv4: bool = True


@dataclass(frozen=True)
class ChecksCfg:
    check_mode: str = "tcp+ping"                 # tcp | ping | tcp+ping
    authoritative_signal: str = "tcp"            # tcp | ping
    dns_timeout_sec: int = 1
    ping_timeout_sec: int = 1
    tcp_timeout_sec: int = 2
    overall_budget_sec: int = 8
    include_tcp_banner: bool = False


@dataclass(frozen=True)
class StateCfg:
    use_state_file: bool = True
    state_file: str = "/tmp/system_watchdog_state.json"
    no_state_policy: str = "unchanged"           # unchanged | up | down
    miss_threshold: int = 2
    max_failure_count: int = 999
    cooldown_sec: int = 0                        # minimum seconds between repeated notifications


@dataclass(frozen=True)
class LoggingCfg:
    enabled: bool = False
    level: str = "INFO"
    log_to_stdout: bool = True
    log_file: str = ""                           # optional file path
    rotate: str = "none"                          # none | size | daily
    rotate_max_bytes: int = 1_000_000
    rotate_backup_count: int = 3
    rotate_when: str = "midnight"                 # for daily rotation
    rotate_interval: int = 1
    rotate_utc: bool = True


@dataclass(frozen=True)
class NotifyCfg:
    email_enabled: bool = False
    notification_mode: str = "edge"               # edge | always | none
    notify_on_recovery: bool = True
    subject_prefix: str = "[System Watchdog]"
    email_extra_notes: str = ""
    exit_nonzero_on_internal_error: bool = True


@dataclass(frozen=True)
class EmailCfg:
    smtp_server: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""                       # discouraged; prefer env/file
    smtp_password_env: str = ""
    smtp_password_file: str = ""
    mail_from: str = ""
    to: str = ""                                  # comma-separated
    cc: str = ""
    bcc: str = ""
    starttls: bool = True
    smtp_timeout_sec: int = 10


@dataclass(frozen=True)
class Config:
    system: SystemCfg
    checks: ChecksCfg
    state: StateCfg
    logging: LoggingCfg
    notify: NotifyCfg
    email: EmailCfg


# -----------------------------
# Helpers: parsing / validation
# -----------------------------

def _parse_bool(v: str, default: bool = False) -> bool:
    if v is None:
        return default
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "y", "on"):
        return True
    if s in ("0", "false", "no", "n", "off"):
        return False
    return default


def _parse_int(v: str, default: int) -> int:
    try:
        return int(str(v).strip())
    except Exception:
        return default


def _parse_list_csv(v: str) -> list[str]:
    if not v:
        return []
    return [x.strip() for x in v.split(",") if x.strip()]


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _iso_to_epoch(iso_str: str) -> Optional[int]:
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return int(dt.timestamp())
    except Exception:
        return None


def load_config(path: str) -> Config:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    cp = configparser.ConfigParser(interpolation=None)
    cp.read(path, encoding="utf-8")

    def req(section: str, key: str) -> str:
        if section not in cp or key not in cp[section]:
            raise ValueError(f"Missing required config: [{section}] {key}")
        return cp[section][key].strip()

    def opt(section: str, key: str, default: str = "") -> str:
        return cp.get(section, key, fallback=default).strip()

    system = SystemCfg(
        name=req("system", "name"),
        target_host=req("system", "target_host"),
        target_port=_parse_int(opt("system", "target_port", "22"), 22),
        prefer_ipv4=_parse_bool(opt("system", "prefer_ipv4", "true"), True),
    )

    checks = ChecksCfg(
        check_mode=opt("checks", "check_mode", "tcp+ping").lower(),
        authoritative_signal=opt("checks", "authoritative_signal", "tcp").lower(),
        dns_timeout_sec=_parse_int(opt("checks", "dns_timeout_sec", "1"), 1),
        ping_timeout_sec=_parse_int(opt("checks", "ping_timeout_sec", "1"), 1),
        tcp_timeout_sec=_parse_int(opt("checks", "tcp_timeout_sec", "2"), 2),
        overall_budget_sec=_parse_int(opt("checks", "overall_budget_sec", "8"), 8),
        include_tcp_banner=_parse_bool(opt("checks", "include_tcp_banner", "false"), False),
    )

    state = StateCfg(
        use_state_file=_parse_bool(opt("state", "use_state_file", "true"), True),
        state_file=opt("state", "state_file", "/tmp/system_watchdog_state.json"),
        no_state_policy=opt("state", "no_state_policy", "unchanged").lower(),
        miss_threshold=_parse_int(opt("state", "miss_threshold", "2"), 2),
        max_failure_count=_parse_int(opt("state", "max_failure_count", "999"), 999),
        cooldown_sec=_parse_int(opt("state", "cooldown_sec", "0"), 0),
    )

    logging_cfg = LoggingCfg(
        enabled=_parse_bool(opt("logging", "enabled", "false"), False),
        level=opt("logging", "level", "INFO").upper(),
        log_to_stdout=_parse_bool(opt("logging", "log_to_stdout", "true"), True),
        log_file=opt("logging", "log_file", ""),
        rotate=opt("logging", "rotate", "none").lower(),
        rotate_max_bytes=_parse_int(opt("logging", "rotate_max_bytes", "1000000"), 1_000_000),
        rotate_backup_count=_parse_int(opt("logging", "rotate_backup_count", "3"), 3),
        rotate_when=opt("logging", "rotate_when", "midnight"),
        rotate_interval=_parse_int(opt("logging", "rotate_interval", "1"), 1),
        rotate_utc=_parse_bool(opt("logging", "rotate_utc", "true"), True),
    )

    notify = NotifyCfg(
        email_enabled=_parse_bool(opt("notifications", "email_enabled", "false"), False),
        notification_mode=opt("notifications", "notification_mode", "edge").lower(),
        notify_on_recovery=_parse_bool(opt("notifications", "notify_on_recovery", "true"), True),
        subject_prefix=opt("notifications", "subject_prefix", "[System Watchdog]"),
        email_extra_notes=opt("notifications", "email_extra_notes", ""),
        exit_nonzero_on_internal_error=_parse_bool(
            opt("notifications", "exit_nonzero_on_internal_error", "true"), True
        ),
    )

    email = EmailCfg(
        smtp_server=opt("email", "smtp_server", ""),
        smtp_port=_parse_int(opt("email", "smtp_port", "587"), 587),
        smtp_user=opt("email", "smtp_user", ""),
        smtp_password=opt("email", "smtp_password", ""),
        smtp_password_env=opt("email", "smtp_password_env", ""),
        smtp_password_file=opt("email", "smtp_password_file", ""),
        mail_from=opt("email", "from", ""),
        to=opt("email", "to", ""),
        cc=opt("email", "cc", ""),
        bcc=opt("email", "bcc", ""),
        starttls=_parse_bool(opt("email", "starttls", "true"), True),
        smtp_timeout_sec=_parse_int(opt("email", "smtp_timeout_sec", "10"), 10),
    )

    cfg = Config(system=system, checks=checks, state=state, logging=logging_cfg, notify=notify, email=email)
    validate_config(cfg)
    return cfg


def validate_config(cfg: Config) -> None:
    cm = cfg.checks.check_mode
    if cm not in ("tcp", "ping", "tcp+ping"):
        raise ValueError("Invalid [checks] check_mode. Use: tcp | ping | tcp+ping")

    auth = cfg.checks.authoritative_signal
    if auth not in ("tcp", "ping"):
        raise ValueError("Invalid [checks] authoritative_signal. Use: tcp | ping")

    if auth == "tcp" and cm == "ping":
        raise ValueError("authoritative_signal=tcp requires check_mode to include tcp")
    if auth == "ping" and cm == "tcp":
        raise ValueError("authoritative_signal=ping requires check_mode to include ping")

    if cfg.state.no_state_policy not in ("unchanged", "up", "down"):
        raise ValueError("Invalid [state] no_state_policy. Use: unchanged | up | down")

    if cfg.state.miss_threshold < 1:
        raise ValueError("[state] miss_threshold must be >= 1")

    if cfg.notify.notification_mode not in ("edge", "always", "none"):
        raise ValueError("Invalid [notifications] notification_mode. Use: edge | always | none")

    if cfg.notify.email_enabled:
        # Minimal requirements
        if not cfg.email.smtp_server:
            raise ValueError("email_enabled=true but [email] smtp_server is empty")
        if not (cfg.email.to or cfg.email.cc or cfg.email.bcc):
            raise ValueError("email_enabled=true but no recipients configured in [email] to/cc/bcc")


# -----------------------------
# Logging
# -----------------------------

def setup_logging(cfg: LoggingCfg) -> logging.Logger:
    logger = logging.getLogger("system_watchdog")
    logger.setLevel(logging.DEBUG)  # handlers filter; keep logger open

    # Avoid duplicate handlers if script is invoked in-process (rare but safe)
    if logger.handlers:
        return logger

    if not cfg.enabled:
        # Keep a NullHandler so library calls won't complain.
        logger.addHandler(logging.NullHandler())
        return logger

    level = getattr(logging, cfg.level, logging.INFO)
    fmt = logging.Formatter("[%(asctime)s UTC] %(levelname)s | %(message)s", "%Y-%m-%d %H:%M:%S")

    if cfg.log_to_stdout:
        sh = logging.StreamHandler(stream=sys.stdout)
        sh.setLevel(level)
        sh.setFormatter(fmt)
        logger.addHandler(sh)

    if cfg.log_file:
        try:
            from logging.handlers import RotatingFileHandler, TimedRotatingFileHandler
            Path(cfg.log_file).parent.mkdir(parents=True, exist_ok=True)

            if cfg.rotate == "size":
                fh = RotatingFileHandler(
                    cfg.log_file, maxBytes=cfg.rotate_max_bytes, backupCount=cfg.rotate_backup_count, encoding="utf-8"
                )
            elif cfg.rotate == "daily":
                fh = TimedRotatingFileHandler(
                    cfg.log_file,
                    when=cfg.rotate_when,
                    interval=cfg.rotate_interval,
                    backupCount=cfg.rotate_backup_count,
                    utc=cfg.rotate_utc,
                    encoding="utf-8",
                )
            else:
                fh = logging.FileHandler(cfg.log_file, encoding="utf-8")

            fh.setLevel(level)
            fh.setFormatter(fmt)
            logger.addHandler(fh)
        except Exception as e:
            # If file logging fails, keep stdout logging if present.
            logger.error(f"Failed to set up file logging: {e}")

    return logger


# -----------------------------
# State IO (atomic)
# -----------------------------

def load_state(path: str) -> Tuple[State, bool]:
    p = Path(path)
    if not p.exists():
        return State(), False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        st = State(
            last_status=str(data.get("last_status", STATUS_UNKNOWN)),
            failure_count=int(data.get("failure_count", 0)),
            last_update_utc=str(data.get("last_update_utc", "")),
            last_notify_utc=str(data.get("last_notify_utc", "")),
            last_notify_status=str(data.get("last_notify_status", "")),
        )
        return st, True
    except Exception:
        # Treat unreadable state as missing; caller decides bootstrap behavior.
        return State(), False


def atomic_write_json(path: str, obj: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)

    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".tmp_state_", dir=str(p.parent))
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


# -----------------------------
# Network checks
# -----------------------------

def _time_left(start_monotonic: float, budget_sec: int) -> float:
    return budget_sec - (time.monotonic() - start_monotonic)


def resolve_host_prefer_ipv4(host: str, dns_timeout_sec: int, start_monotonic: float, budget_sec: int) -> str:
    # If already IPv4 literal, return immediately.
    try:
        socket.inet_aton(host)
        return host
    except OSError:
        pass

    # Respect overall budget.
    if _time_left(start_monotonic, budget_sec) <= 0:
        return host

    # Prefer getent ahostsv4 when available (fast, timeoutable).
    try:
        tl = max(1, min(dns_timeout_sec, int(_time_left(start_monotonic, budget_sec))))
        r = subprocess.run(
            ["getent", "ahostsv4", host],
            capture_output=True,
            text=True,
            timeout=tl,
            check=False,
        )
        out = (r.stdout or "").strip().splitlines()
        if out:
            ip = out[0].split()[0].strip()
            socket.inet_aton(ip)
            return ip
    except Exception:
        pass

    return host


def check_ping_once(host: str, timeout_sec: int, start_monotonic: float, budget_sec: int) -> bool:
    if _time_left(start_monotonic, budget_sec) <= 0:
        return False

    # Platform-aware-ish ping
    platform = sys.platform.lower()
    cmd: list[str]

    if platform.startswith("linux"):
        # -W is per-probe timeout in seconds
        cmd = ["ping", "-c", "1", "-W", str(timeout_sec), host]
        proc_timeout = timeout_sec + 1
    elif platform == "darwin":
        # macOS: -W is timeout in ms
        cmd = ["ping", "-c", "1", "-W", str(max(1000, timeout_sec * 1000)), host]
        proc_timeout = timeout_sec + 2
    elif platform.startswith("win"):
        # Windows: -n count, -w timeout in ms
        cmd = ["ping", "-n", "1", "-w", str(max(1000, timeout_sec * 1000)), host]
        proc_timeout = timeout_sec + 2
    else:
        # Best-effort fallback
        cmd = ["ping", "-c", "1", host]
        proc_timeout = timeout_sec + 2

    try:
        tl = max(1, min(proc_timeout, int(_time_left(start_monotonic, budget_sec)) + 1))
        r = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=tl,
            check=False,
        )
        return (r.returncode == 0)
    except Exception:
        return False


def check_tcp_connect(host: str, port: int, timeout_sec: int, include_banner: bool,
                      start_monotonic: float, budget_sec: int) -> Tuple[bool, Optional[str], Optional[str]]:
    """
    Returns: (ok, banner, error_str)
    """
    if _time_left(start_monotonic, budget_sec) <= 0:
        return False, None, "budget_exhausted"

    try:
        tl = max(1, min(timeout_sec, int(_time_left(start_monotonic, budget_sec))))
        conn = socket.create_connection((host, port), timeout=tl)
        try:
            conn.settimeout(tl)
            banner = None
            if include_banner:
                try:
                    data = conn.recv(128)
                    if data:
                        banner = data.decode(errors="ignore").strip()
                except Exception:
                    banner = None
            return True, banner, None
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception as e:
        return False, None, str(e)


# -----------------------------
# Email
# -----------------------------

def resolve_smtp_password(email: EmailCfg) -> str:
    if email.smtp_password_env:
        v = os.getenv(email.smtp_password_env, "")
        if v:
            return v

    if email.smtp_password_file:
        try:
            p = Path(email.smtp_password_file).expanduser()
            if p.exists():
                return p.read_text(encoding="utf-8").strip()
        except Exception:
            pass

    return email.smtp_password or ""


def send_email(cfg: Config, subject: str, body: str, logger: logging.Logger) -> bool:
    email = cfg.email
    pwd = resolve_smtp_password(email)
    if cfg.notify.email_enabled and email.smtp_user and not pwd:
        logger.warning("Email enabled but SMTP password could not be resolved (env/file/plain).")
        return False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = email.mail_from or email.smtp_user or "watchdog@localhost"
    msg["To"] = ", ".join(_parse_list_csv(email.to))
    if email.cc:
        msg["Cc"] = ", ".join(_parse_list_csv(email.cc))
    recipients = _parse_list_csv(email.to) + _parse_list_csv(email.cc) + _parse_list_csv(email.bcc)
    msg.set_content(body)

    try:
        with smtplib.SMTP(email.smtp_server, email.smtp_port, timeout=email.smtp_timeout_sec) as s:
            s.ehlo()
            if email.starttls:
                s.starttls()
                s.ehlo()
            if email.smtp_user:
                s.login(email.smtp_user, pwd)
            s.send_message(msg, to_addrs=recipients)
        return True
    except Exception as e:
        logger.error(f"Email send failed: {e}")
        return False


# -----------------------------
# Decision logic
# -----------------------------

# def should_notify_with_cooldown(cfg: Config, prev: State, now_epoch: int, want_status: str) -> bool:
#     cd = cfg.state.cooldown_sec
#     if cd <= 0:
#         return True
#     last = _iso_to_epoch(prev.last_notify_utc) or 0
#     if (now_epoch - last) < cd and prev.last_notify_status == want_status:
#         return False
#     return True


def main() -> int:
    ap = argparse.ArgumentParser(description="General system reachability watchdog (INI-driven).")
    ap.add_argument("--config", required=True, help="Path to INI config file.")
    ap.add_argument("--check-config", action="store_true", help="Validate config and exit 0 if OK.")
    args = ap.parse_args()

    cfg = load_config(args.config)
    logger = setup_logging(cfg.logging)

    if args.check_config:
        # Print a normalized summary (safe; excludes secrets).
        print("Config OK")
        print(json.dumps({
            "system": asdict(cfg.system),
            "checks": asdict(cfg.checks),
            "state": {**asdict(cfg.state), "state_file": cfg.state.state_file},
            "logging": asdict(cfg.logging),
            "notifications": {**asdict(cfg.notify), "email_extra_notes": ("<set>" if cfg.notify.email_extra_notes else "")},
            "email": {
                "smtp_server": cfg.email.smtp_server,
                "smtp_port": cfg.email.smtp_port,
                "smtp_user": cfg.email.smtp_user,
                "smtp_password_env": cfg.email.smtp_password_env,
                "smtp_password_file": cfg.email.smtp_password_file,
                "from": cfg.email.mail_from,
                "to": cfg.email.to,
                "cc": cfg.email.cc,
                "bcc": "<set>" if cfg.email.bcc else "",
                "starttls": cfg.email.starttls,
                "smtp_timeout_sec": cfg.email.smtp_timeout_sec,
            }
        }, indent=2, sort_keys=True))
        return 0

    start = time.monotonic()
    now_iso = _now_utc_iso()
    now_epoch = int(datetime.now(timezone.utc).timestamp())

    # Load state (optional)
    prev = State()
    state_present = False
    suppress_alerts_this_run = False

    if cfg.state.use_state_file:
        prev, state_present = load_state(cfg.state.state_file)
        if not state_present and cfg.logging.enabled:
            logger.warning(f"No state file present at startup: {cfg.state.state_file}")

    # Resolve host (optional)
    host_raw = cfg.system.target_host
    host_eff = host_raw
    if cfg.system.prefer_ipv4:
        host_eff = resolve_host_prefer_ipv4(
            host_raw,
            dns_timeout_sec=cfg.checks.dns_timeout_sec,
            start_monotonic=start,
            budget_sec=cfg.checks.overall_budget_sec,
        )

    # Run checks
    check_mode = cfg.checks.check_mode
    ping_ok = None
    tcp_ok = None
    tcp_banner = None
    tcp_err = None

    if "ping" in check_mode:
        ping_ok = check_ping_once(
            host_eff,
            timeout_sec=cfg.checks.ping_timeout_sec,
            start_monotonic=start,
            budget_sec=cfg.checks.overall_budget_sec,
        )

    if "tcp" in check_mode:
        tcp_ok, tcp_banner, tcp_err = check_tcp_connect(
            host_eff,
            port=cfg.system.target_port,
            timeout_sec=cfg.checks.tcp_timeout_sec,
            include_banner=cfg.checks.include_tcp_banner,
            start_monotonic=start,
            budget_sec=cfg.checks.overall_budget_sec,
        )

    # Decide status using authoritative signal
    auth = cfg.checks.authoritative_signal
    if auth == "tcp":
        current_status = STATUS_UP if (tcp_ok is True) else STATUS_DOWN
    else:
        current_status = STATUS_UP if (ping_ok is True) else STATUS_DOWN

    # Bootstrap behavior when state file is missing (NOT a notification trigger)
    if cfg.state.use_state_file and (not state_present):
        pol = cfg.state.no_state_policy
        if pol == "up":
            prev = State(last_status=STATUS_UP, failure_count=0)
        elif pol == "down":
            # Treat as already-down at/above threshold to avoid immediate DOWN alert on first run.
            # Recovery alert behavior is controlled by notify_on_recovery.
            prev = State(last_status=STATUS_DOWN, failure_count=max(cfg.state.miss_threshold, 1))
        else:  # unchanged
            # Assume no change for alert purposes on this first run.
            # Start counting fresh from 0 without generating an alert on this run.
            prev = State(last_status=current_status, failure_count=0)
            suppress_alerts_this_run = True

    # Compute new failure_count
    if cfg.state.use_state_file:
        if current_status == STATUS_UP:
            failure_count = 0
        else:
            failure_count = min(prev.failure_count + 1, cfg.state.max_failure_count)
    else:
        # counting is off
        failure_count = 0 if current_status == STATUS_UP else 1

    # Decide notifications (pure threshold model)
    send_down = False
    send_recovery = False
    notify_mode = cfg.notify.notification_mode

    if cfg.notify.email_enabled and notify_mode != "none" and not suppress_alerts_this_run:
        if cfg.state.use_state_file:

            # -----------------------------
            # DOWN logic (count-based)
            # -----------------------------
            if current_status == STATUS_DOWN:
                if failure_count == cfg.state.miss_threshold:
                    send_down = True

            # -----------------------------
            # RECOVERY logic
            # -----------------------------
            if (
                current_status == STATUS_UP
                and cfg.notify.notify_on_recovery
                and prev.last_notify_status == STATUS_DOWN
                and prev.failure_count >= cfg.state.miss_threshold
            ):
                send_recovery = True

        else:
            # No state file => degrade behavior
            if current_status == STATUS_DOWN and notify_mode in ("edge", "always"):
                send_down = True


            # Cooldown suppression (optional)
            # if send_down and not should_notify_with_cooldown(cfg, prev, now_epoch, STATUS_DOWN):
            #     send_down = False
            # if send_recovery and not should_notify_with_cooldown(cfg, prev, now_epoch, STATUS_UP):
            #     send_recovery = False
        else:
            # No state file => no real edge detection.
            # Degrade behavior:
            # - edge -> notify on DOWN immediately (can be noisy)
            # - always -> notify on DOWN
            if current_status == STATUS_DOWN and notify_mode in ("edge", "always"):
                send_down = True
            # recovery cannot be reliably detected with no state

    # Compose and send email
    notified = False
    notify_status_marker = ""
    if send_down or send_recovery:
        reason = "RECOVERY" if send_recovery else "DOWN"
        subject = f"{cfg.notify.subject_prefix} {cfg.system.name} {current_status}"
        lines = [
            f"Time (UTC): {now_iso}",
            f"System: {cfg.system.name}",
            f"Target: {host_raw} (effective: {host_eff})",
            f"Authoritative signal: {cfg.checks.authoritative_signal}",
        ]
        if ping_ok is not None:
            lines.append(f"Ping: {'OK' if ping_ok else 'FAIL'} (timeout={cfg.checks.ping_timeout_sec}s)")
        if tcp_ok is not None:
            lines.append(
                f"TCP:{cfg.system.target_port} accept: {'OK' if tcp_ok else 'FAIL'} "
                f"(timeout={cfg.checks.tcp_timeout_sec}s)"
            )
            if tcp_err and not tcp_ok:
                lines.append(f"TCP error: {tcp_err}")
        if cfg.state.use_state_file:
            lines.append(f"Failure count: {failure_count} (threshold={cfg.state.miss_threshold})")
        else:
            lines.append("Failure counting: disabled (use_state_file=false)")

        if cfg.checks.include_tcp_banner and tcp_banner:
            lines.append(f"TCP banner: {tcp_banner}")

        lines.append("")
        lines.append(f"Reason: {reason}")

        if cfg.notify.email_extra_notes.strip():
            lines.append("")
            lines.append("Extra notes:")
            lines.append(cfg.notify.email_extra_notes.strip())

        notified = send_email(cfg, subject, "\n".join(lines), logger)
        if notified:
            notify_status_marker = STATUS_UP if send_recovery else STATUS_DOWN

    # Persist state if enabled
    if cfg.state.use_state_file:
        new_state = State(
            last_status=current_status,
            failure_count=failure_count if current_status == STATUS_DOWN else 0,
            last_update_utc=now_iso,
            last_notify_utc=(now_iso if notified else prev.last_notify_utc),
            last_notify_status=(notify_status_marker if notified else prev.last_notify_status),
        )
        try:
            atomic_write_json(cfg.state.state_file, asdict(new_state))
        except Exception as e:
            logger.error(f"State write failed: {e}")
            if cfg.notify.exit_nonzero_on_internal_error:
                return 1

    # Always log a summary if logging enabled
    if cfg.logging.enabled:
        logger.info(
            f"status={current_status} "
            f"ping={'NA' if ping_ok is None else ('OK' if ping_ok else 'FAIL')} "
            f"tcp={'NA' if tcp_ok is None else ('OK' if tcp_ok else 'FAIL')} "
            f"failures={failure_count if cfg.state.use_state_file else 'NA'} "
            f"notified={'YES' if notified else 'NO'}"
        )

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as e:
        # Last-ditch guardrail: do not crash silently.
        # If configured, allow systemd OnFailure to trigger via non-zero exit.
        msg = f"Unhandled exception: {e}"
        try:
            # best-effort stderr
            print(msg, file=sys.stderr)
        except Exception:
            pass
        # If we can't load config, default to non-zero (safer).
        raise SystemExit(1)

