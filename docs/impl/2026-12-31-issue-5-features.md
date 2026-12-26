# Issue #5 features — implementation record

Goal: implement the 9 features in GitHub issue #5 on `feat/issue-5-features`.
Plan: `docs/superpowers/plans/2026-12-31-issue-5-features.md`
Issue: https://github.com/doanxem99/LabCloud/issues/5

## Files

| File | Responsibility |
|---|---|
| `schema.sql`, `db.py` | checked_at, disk_pct, restart_requested, users.disabled |
| `driver.py`, `libvirt_driver.py`, `provisioner.py` | stop/start/restart reconcile, health, heartbeat |
| `repo.py`, `poller.py`, `cloudinit.py` | lifecycle repo, health record, autologin tty1 |
| `web/app.py`, templates, `app.css` | buttons, quota, health, key help, tunnels, heartbeat banner, admin disable |
| `README.md` | feature docs and rescue-login tradeoff |

## Tasks

1. [x] Backend: lifecycle, health, heartbeat, disabled users, name reuse — `5d41f91`
2. [x] Web and UI: buttons, quota, health, key help, tunnels, heartbeat banner, admin disable, tty1 autologin — `2745352`
3. [x] Docs and verification

Tests after tasks 1-2: 462 passed.

## Verification

- `.venv/bin/pytest -q`
- `bash -n scripts/install.sh scripts/backup.sh scripts/e2e.sh`

## Accepted risks

- Rescue autologin on tty1 gives console access without a password; host/console access is the trust boundary.
- Live libvirt stop/start only unit-tested with FakeDriver.
