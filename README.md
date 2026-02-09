# system_reachability_watchdog

General-purpose **network reachability watchdog** for Linux systems (including appliance-style deployments like PiKVM).

This project provides a **single-run** watchdog script that answers one question:

> Is the target system reachable at the network level right now?

It is designed to be run by `systemd` as a **oneshot service** triggered by a **timer** (or cron), with optional state persistence for **edge-triggered** notifications.

---

## What it does

* Runs once, exits (no loops, no sleeps)
* Checks reachability using configurable signals:

  * ICMP ping (1 probe)
  * TCP connect (default: SSH port 22)
* Declares **UP/DOWN** based on a configurable **authoritative signal** (TCP or ping)
* Optional state file enables:

  * consecutive failure counting
  * "DOWN threshold reached" notifications
  * recovery notifications
  * cooldown suppression
* Optional logging to stdout and/or file
* Optional email notifications (SMTP) using **stdlib only**

---

## What it intentionally does NOT do

* No application/service-level health checks
* No SSH authentication, no remote commands
* No retries beyond configured timeouts
* No long-running daemon process

If you need application-level health checks, keep that as a separate layer.

---

## Requirements

* Python 3.8+ (stdlib only)
* `ping` available if you enable ping checks
* `systemd` (recommended) or any scheduler that can call the script periodically

Notes:

* Some systems restrict ICMP ping to privileged users. If that’s a problem, set `check_mode=tcp`.

---

## Repository layout

```text
system_reachability_watchdog/
├── README.md
├── system_watchdog.py
├── configs/
│   ├── example.ini
│   └── ... per-system configs ...
└── systemd/
    ├── system-watchdog@.service
    └── system-watchdog@.timer
```

You can place configs anywhere; `configs/` is the recommended repo layout.

---

## Quick start

### 1) Create a config

Create a config file (INI format). Example:

```ini
[system]
name = nathan-server
target_host = 100.126.102.121
target_port = 22
prefer_ipv4 = true

[checks]
check_mode = tcp+ping
authoritative_signal = tcp
ping_timeout_sec = 1
tcp_timeout_sec = 2
overall_budget_sec = 8
include_tcp_banner = false

[state]
use_state_file = true
state_file = /mnt/usb/scripts/nathan_server_state.json
no_state_policy = unchanged
miss_threshold = 2
cooldown_sec = 0

[logging]
enabled = true
level = INFO
log_to_stdout = true
log_file = /mnt/usb/logs/nathan_server_watchdog.log
rotate = size
rotate_max_bytes = 200000
rotate_backup_count = 3

[notifications]
email_enabled = true
notification_mode = edge
notify_on_recovery = true
subject_prefix = [System Watchdog]
email_extra_notes = This system runs Minecraft + Discord bots.
exit_nonzero_on_internal_error = true

[email]
smtp_server = smtp.gmail.com
smtp_port = 587
smtp_user = youracct@gmail.com
smtp_password_env = WATCHDOG_SMTP_PASSWORD
from = youracct@gmail.com
to = you@gmail.com
starttls = true
smtp_timeout_sec = 10
```

### 2) Run once (manual test)

```bash
python3 system_watchdog.py --config /path/to/config.ini
```

Validate config without running checks:

```bash
python3 system_watchdog.py --config /path/to/config.ini --check-config
```

---

## systemd integration (recommended)

### Templated unit files

Use `@` units so one service definition can monitor many systems, each with its own config.

#### `system-watchdog@.service`

```ini
[Unit]
Description=System Reachability Watchdog (%i)
After=network-online.target
Wants=network-online.target

# Optional: if your targets require Tailscale routing
After=tailscaled.service
Wants=tailscaled.service

# Optional: ensure external storage is mounted if you store state/logs there
# RequiresMountsFor=/mnt/usb

# Recommended: notify if the watchdog itself fails (bad config, crash, state write failure)
OnFailure=service-failure-notify@%n.service

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 /opt/system_reachability_watchdog/system_watchdog.py --config /etc/system_watchdog/%i.ini

# Keep watchdog low priority; it must never harm system health
Nice=10
IOSchedulingClass=best-effort
TimeoutStartSec=10
Restart=no

[Install]
WantedBy=multi-user.target
```

#### `system-watchdog@.timer`

```ini
[Unit]
Description=Run system reachability watchdog (%i) every minute

[Timer]
OnBootSec=60s
OnUnitActiveSec=60s
AccuracySec=1s
Persistent=false
Unit=system-watchdog@%i.service

[Install]
WantedBy=timers.target
```

### Install units

```bash
sudo cp systemd/system-watchdog@.service /etc/systemd/system/
sudo cp systemd/system-watchdog@.timer   /etc/systemd/system/

sudo mkdir -p /etc/system_watchdog
sudo cp configs/example.ini /etc/system_watchdog/nathan-server.ini

sudo systemctl daemon-reload
sudo systemctl enable --now system-watchdog@nathan-server.timer
```

### Verify

```bash
systemctl status system-watchdog@nathan-server.service
systemctl list-timers | grep system-watchdog
journalctl -u system-watchdog@nathan-server.service -n 50 --no-pager
```

---

## Configuration reference

The script is driven entirely by INI configuration. These sections are supported:

* `[system]` — identity and target
* `[checks]` — which signals to run and which one is authoritative
* `[state]` — state file behavior, thresholding, cooldown
* `[logging]` — stdout/file logging and rotation
* `[notifications]` — notification policy + extra notes
* `[email]` — SMTP settings and recipients

### Important behavior: missing state file

Missing state file is **always logged** (if logging is enabled) and is **not** a notification trigger.

`no_state_policy` controls only what the script *assumes* for alert logic when state is missing:

* `unchanged` (recommended for RAM-backed state): suppress notifications on the first run and start counting fresh
* `up`: assume last state was UP
* `down`: assume last state was DOWN (can cause recovery alerts if enabled)

---

## Security notes

* Do **not** store SMTP passwords in the INI if you plan to commit configs.
* Prefer:

  * `smtp_password_env=ENV_VAR_NAME`
  * or `smtp_password_file=/path/to/secret`

---

## Operational guidance

* If you see systemd start timeouts, increase `TimeoutStartSec` and/or reduce `tcp_timeout_sec` / `overall_budget_sec`.
* If ICMP is blocked or requires privileges, set `check_mode=tcp`.
* For Tailscale-only targets, add `After=tailscaled.service` and `Wants=tailscaled.service`.

---

## License

MIT (or project-level license if defined elsewhere).

