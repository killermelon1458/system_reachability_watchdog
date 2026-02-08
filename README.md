# System Reachability Watchdog

Infrastructure‑grade watchdog for monitoring **host availability** from a PiKVM appliance.

This project implements a **single‑run, fail‑safe reachability watchdog** that determines whether a target machine ("obtuse") is *UP* or *DOWN* using **only network‑level signals**. It is designed to run unattended on a **read‑only PiKVM OS** with all mutable state stored on external media.

---

## Design Goals

* **Appliance‑safe**: never blocks boot, never restarts itself, never destabilizes PiKVM
* **Deterministic**: one execution = one decision
* **Fail‑closed**: ambiguity resolves to DOWN
* **Edge‑triggered alerting**: no spam, no polling loops
* **Zero coupling** to application‑level health or remote filesystem state
* **Portable**: reproducible on any PiKVM‑like Linux system

This watchdog answers one question only:

> *Is the target machine reachable right now?*

---

## What This Watchdog Is (and Is Not)

### ✅ This watchdog **does**:

* Check **ICMP reachability** (1 probe)
* Check **SSH TCP accept** (connect only, no authentication)
* Decide **UP / DOWN** based solely on SSH accept
* Persist state atomically
* Send **edge‑triggered email alerts** on failure and recovery
* Run safely every 30–60 seconds via `systemd.timer`

### ❌ This watchdog **does NOT**:

* Inspect files on the target host
* Authenticate over SSH
* Execute remote commands
* Monitor services or applications
* Retry or loop internally
* Restart itself on failure

Application‑level health belongs in **separate watchdogs**.

---

## Repository Layout

```text
pikvm-obtuse-watchdog/
├── README.md
├── pikvm_obtuse_watchdog.py      # Watchdog script (single-run)
├── systemd/
│   ├── obtuse-watchdog.service   # oneshot service
│   └── obtuse-watchdog.timer     # scheduler
└── examples/
    └── obtuse_state.json         # example persisted state
```

---

## Runtime Architecture

```text
systemd timer (60s)
        ↓
obtuse-watchdog.service (oneshot)
        ↓
pikvm_obtuse_watchdog.py
        ↓
[ ICMP ping ] + [ SSH TCP connect ]
        ↓
UP / DOWN decision
        ↓
Atomic state write + optional email
```

* **Exit code is always 0** — watchdog failure must never cascade
* Alerting is **edge‑triggered**, not continuous

---

## State Model

Persistent state is stored as JSON and written atomically:

```json
{
  "last_status": "UP",
  "failure_count": 0,
  "last_update_utc": "2026-02-08T05:23:14+00:00"
}
```

This file is authoritative for:

* Failure threshold detection
* Recovery detection
* Alert suppression

---

## Alerting Model

Alerts are sent **only on transitions**:

* **DOWN alert**: when consecutive failures reach threshold
* **RECOVERY alert**: first UP after DOWN

No periodic reminders. No retries. No noise.

Email delivery is **best‑effort** and never affects watchdog outcome.

---

## Configuration

All configuration lives at the top of the script in a single block:

```python
CONFIG = {
    "OBTUSE_HOST": "192.168.1.189",
    "SSH_PORT": 22,
    "PING_TIMEOUT_SEC": 1,
    "SSH_CONNECT_TIMEOUT_SEC": 2,
    "MISS_THRESHOLD": 2,
    "STATE_FILE": "/mnt/usb/scripts/obtuse_state.json",
    "ENV_FILE": "/mnt/usb/scripts/pikvm_obtuse_watchdog.env",
    "EMAIL_ENABLED": True,
}
```

**No hidden defaults. No magic behavior.**

---

## Email Requirements

Email credentials are loaded from an **env file** (not the OS):

```env
OBTUSE_SMTP_SERVER=smtp.example.com
OBTUSE_SMTP_PORT=587
OBTUSE_EMAIL_USERNAME=alerts@example.com
OBTUSE_EMAIL_PASSWORD=app_password
OBTUSE_EMAIL_DEFAULT_RECIPIENT=you@example.com
```

The script supports either:

* `python_email_notify.EmailSender` (preferred package)
* local `pythonEmailNotify.py` fallback

---

## systemd Units

### Service (`obtuse-watchdog.service`)

```ini
[Unit]
Description=PiKVM Watchdog – obtuse reachability
After=network-online.target
Wants=network-online.target
RequiresMountsFor=/mnt/usb

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 /mnt/usb/scripts/pikvm_obtuse_watchdog.py
Nice=10
IOSchedulingClass=best-effort
TimeoutStartSec=5
SuccessExitStatus=0
Restart=no

[Install]
WantedBy=multi-user.target
```

### Timer (`obtuse-watchdog.timer`)

```ini
[Unit]
Description=Run obtuse watchdog every minute

[Timer]
OnBootSec=60s
OnUnitActiveSec=60s
AccuracySec=1s
Persistent=false
Unit=obtuse-watchdog.service

[Install]
WantedBy=timers.target
```

---

## Installation (New System)

### 1. Copy Files

```bash
mkdir -p /mnt/usb/scripts
cp pikvm_obtuse_watchdog.py /mnt/usb/scripts/
chmod +x /mnt/usb/scripts/pikvm_obtuse_watchdog.py
```

### 2. Create Env File

```bash
nano /mnt/usb/scripts/pikvm_obtuse_watchdog.env
```

Populate SMTP credentials (see above).

### 3. Install systemd Units

```bash
cp systemd/obtuse-watchdog.service /etc/systemd/system/
cp systemd/obtuse-watchdog.timer   /etc/systemd/system/
```

### 4. Enable Timer

```bash
systemctl daemon-reload
systemctl enable --now obtuse-watchdog.timer
```

### 5. Verify

```bash
systemctl status obtuse-watchdog.service
systemctl list-timers | grep obtuse
cat /mnt/usb/scripts/obtuse_state.json
```

---

## Operational Guarantees

* Safe to run on **read‑only root filesystems**
* Safe to lose power at any point
* Safe if email is misconfigured
* Safe if DNS is slow or broken
* Safe if SSH banner changes

If the watchdog misbehaves, it fails **quietly and locally**.

---

## Scope Boundaries (Intentional)

This project intentionally does **not** attempt to answer:

* Is the OS healthy?
* Are services running?
* Is an application responding?

Those belong in **separate watchdogs** with separate failure domains.

---

## License

MIT (or project‑level license if defined elsewhere)

---

## Author / Maintainer

Designed for long‑running, unattended PiKVM deployments where **predictability beats cleverness**.
