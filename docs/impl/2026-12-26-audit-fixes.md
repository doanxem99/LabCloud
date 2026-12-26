# Audit 2026-12-26 fixes — implementation record

Goal: close GitHub issue #6 (items 1-22, small fixes, UI polish) on `fix/audit-2026-12-26`.
Plan: `docs/superpowers/plans/2026-12-26-audit-fixes.md`
Issue: https://github.com/doanxem99/LabCloud/issues/6

## Files

| File | Responsibility |
|---|---|
| `scripts/install.sh`, `scripts/backup.sh`, `scripts/build-desktop-image.sh`, `.gitattributes` | installer safety, backup path, docs claims |
| `labcloud/schema.sql`, `db.py`, `repo.py`, `driver.py`, `domainxml.py`, `provisioner.py` | VNC password, paths, free port, stopped/stale reconcile, worker split |
| `labcloud/libvirt_driver.py`, `guest.py`, `alerts.py`, `poller.py`, `telegram.py` | reconnect, bounded output, alert hysteresis, retries |
| `labcloud/web/app.py`, templates, `app.css`, `static/novnc/` | console target, forms, confirms, errors, headers, UX |
| `systemd/` | nft firewall unit, PYTHONNOUSERSITE |
| `tests/` | failing tests per item |

## Interfaces

- `MachineSpec.vnc_password: str = ""`; `machines.vnc_password TEXT`
- `Provisioner.reconcile(lease_s=JOB_LEASE_S)`; `_await_guest(job, row, spec)`
- `security` hash/verify semaphore; `db.connect(check_same_thread=False)`

## Tasks

1. [x] Installer/backup/docs/gitattributes — `ddd9ffa`
2. [x] VNC password + nft firewall — `b5c3570`
3. [x] Console canvas, noVNC app removal, UI polish, forms, errors, headers, logout epoch, status headers — `e2e15e4`
4. [x] Provisioner/libvirt/DB/alerts/guest/audit/worker split — `0735f3b`

Test count after tasks: 417 passed. `bash -n` and `shellcheck` clean. Cross-model review (`opencode-go/qwen3.7-plus`): 2 P1 (limiter timing, missing self-reset guard), fixed in `2d18655`; re-review ADDRESSED, no new P0/P1. Final tests: 418 passed.

P2/P3 reported, not fixed: poller alerts stopped/failed machines as unreachable after two misses; overflow handler is global; in-memory stopped-retry backoff resets on restart; Phase-1 migration fixture lacks a pre-volume_path DB case; firewall unit has no network-pre ordering; HTTPException detail is rendered directly; VNC password stored plaintext in DB; installer keeps a corrupted existing base image by design.

## Verification

- `.venv/bin/pytest -q` -> 417 passed, 1 warning
- `bash -n scripts/install.sh scripts/backup.sh scripts/e2e.sh scripts/build-desktop-image.sh` -> exit 0
- `shellcheck scripts/install.sh scripts/backup.sh` -> exit 0

## Accepted risks

- Live libvirt/nft/passt behaviour is not available in tests; covered by fake drivers and unit checks.
- Item 2 guest-to-loopback path needs a host test after merge.
