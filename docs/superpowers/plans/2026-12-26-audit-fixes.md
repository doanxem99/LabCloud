# Audit 2026-12-26 fixes — implementation plan

Source: GitHub issue #6 (verified findings, items 1-22, small fixes, UI polish).
Base: `main` @ `a31eaa5`. Branch: `fix/audit-2026-12-26`.
Verification: `cd ~/programming/project/LabCloud && .venv/bin/pytest -q` (331 passing at base) and `bash -n scripts/install.sh scripts/backup.sh scripts/e2e.sh`.

TDD: failing test first for every behavioural change; commit per task group.

## Task 1 — Installer, backups, docs, repo hygiene (items 1, 8, 9, 10, 16, 19; small fixes; README items)

Files: `scripts/install.sh`, `scripts/backup.sh`, `scripts/build-desktop-image.sh`, `README.md`, `.gitattributes`, `tests/test_db.py`, `tests/test_backup.py`, `tests/test_install_scripts.py` (new shell-content tests).
- Never replace an existing base image: download to `.part`, verify checksum against the freshly downloaded SHA256SUMS, `mv` only when no image exists; skip download when the image exists. README: desktop rebuild under new file name, then switch `[images] desktop`.
- `$IMAGES_DIR` owner `libvirt-qemu`, group `libvirt`, mode 2770.
- `web.toml` copies `[quota] ram_budget_mb`, `per_user`, `[ssh] port_start`, `port_end` when present; README notes these need installer rerun.
- Restore doc: `-m 0660` for DB; add off-host copy step with privacy warning.
- `backup.sh`: when `LABCLOUD_DB_PATH` is unset, read `[db] path` from `$LABCLOUD_CONFIG` via Python tomllib, fall back to default.
- `.gitattributes`: `* text=auto eol=lf`.
- `install.sh`: `%UserProfile%\.wslconfig` in message; `[boot] systemd=true` belongs in `/etc/wsl.conf`; README same; document `[general] instanceIdleTimeout=-1` in `.wslconfig` and `wsl --shutdown` warning; `powercfg /setactive SCHEME_CURRENT`; e2e needs root + `LABCLOUD_ADMIN_PASSWORD`; test accounts: Reset password note; memory text keep 10 GB.
Checks: `bash -n`, pytest for backup config path and install-base-image behaviour.

## Task 2 — VNC security (item 2)

Files: `labcloud/schema.sql`, `labcloud/db.py`, `labcloud/repo.py`, `labcloud/driver.py`, `labcloud/domainxml.py`, `labcloud/provisioner.py`, `labcloud/web/templates/console.html`, `systemd/labcloud-vnc.nft`, `systemd/labcloud-firewall.service`, `scripts/install.sh`, tests `tests/test_db.py`, `tests/test_domainxml.py`, `tests/test_web_console.py`, `tests/test_console_tokens.py`.
- New column `machines.vnc_password TEXT` (additive migration). `repo.create_machine` stores `secrets.token_urlsafe(6)`.
- `MachineSpec.vnc_password: str = ""`, `spec_from_row` fills it; `domainxml` adds `passwd=` only when non-empty.
- console page passes `machine["vnc_password"] or ""` as RFB `password` option with `tojson`.
- Firewall: nft table `inet labcloud`, output chain rejecting `oifname "lo" tcp dport 5900-5999 meta skuid != "labcloud-web"`; systemd oneshot unit before `labcloud-web`; installer installs `nftables`, copies both, enables unit.

## Task 3 — Console canvas, vendored noVNC, UI polish

Files: `labcloud/web/templates/console.html`, `labcloud/web/static/novnc/` (delete `app/`), `tests/test_web_console.py`, `labcloud/web/static/app.css`, `labcloud/web/templates/machines.html`, `machine_new.html`, `machine_detail.html`, `admin_users.html`, `login.html`, `account_password.html`, `account_keys.html`, `base.html`, `labcloud/web/app.py`, `tests/test_web_machines.py`, `tests/test_web_auth.py`.
- Console target becomes `<div id="console-canvas" class="console-frame" data-ws="{{ ws_path }}" aria-label="Remote screen"></div>`; test asserts no `<canvas`.
- Delete `novnc/app/` (46 unused files); keep LICENSE and VERSION.
- CSS: `.credential-once` yellow box, `.inline-form` flex, `.key-options` grid, `--border-strong: #8c959f`, spacing and overflow rules.
- `machines.html`: wrapper `id="machine-list"`, poll while creating/deleting, firing-alert badges, "Running, but SSH does not answer" when reachable alert.
- SSH command without `-i <your-key>`: `ssh -p <port> -o HostKeyAlias=labcloud-<id> <user>@<host>` plus Copy button; update tests.
- Flash after password change and key add/remove; errors use `<p class="form-error" role="alert">`.
- Form fixes (item 12): merge ticked keys and pasted key by fingerprint; choose image from size before dev_mode; Desktop requires `size == desktop` only; tick keys on error from submitted ids; disable dev inputs when hidden; `hx-trigger="input changed delay:400ms"`; keep valid pattern.
- Confirm dialogs (item 11): delete machine, admin password reset; disable Create user button on submit.
- Error UX (item 20): handlers for `HTTPException` (303 stays redirect, others `error.html`), `RequestValidationError` 400, `OverflowError` 400; `login_required` returns 401/`HX-Redirect: /login` for `HX-Request`; `verify_csrf` encodes to bytes; 429 text tells to wait 5 minutes.
- Security headers: `X-Frame-Options: DENY`; `FastAPI(..., openapi_url=None)` hides docs.
- Logout bumps session epoch; stale cookies die.
- `machine_status`: `HX-Redirect: /machines` on deleted, `HX-Refresh: true` on other terminal states.

## Task 4 — Provisioner, libvirt, DB, alerts, guest, audit (items 4, 5, 7, 14, 15, 17, 18, 21; small fixes)

Files: `labcloud/db.py`, `labcloud/security.py`, `labcloud/libvirt_driver.py`, `labcloud/provisioner.py`, `labcloud/repo.py`, `labcloud/alerts.py`, `labcloud/poller.py`, `labcloud/guest.py`, `labcloud/telegram.py`, `systemd/*.service`, tests `tests/test_db.py`, `tests/test_security.py`, `tests/test_provisioner_create.py`, `tests/test_poller.py`, `tests/test_repo.py`, `tests/test_guest.py`.
- `db.connect(..., check_same_thread=False)`; `security` bounded semaphore(4) around hash/verify; login records `limiter.fail` immediately after `allow`.
- `LibvirtDriver`: `_conn_live()` reopens on `getLibVersion()` failure; use in create/_lookup; `destroy()` raises if domain still active after error; state map drops BLOCKED/PAUSED/SHUTDOWN/PMSUSPENDED (→ unknown); `guest` ssh adds `-o LogLevel=ERROR`.
- `provisioner`: store `volume_path`/`seed_path` at create and use at delete; `_find_free_port` also probes bind on `0.0.0.0`; reconcile calls `reconcile(lease_s=...)`, checks running domain for stale create (await guest else cleanup); `stopped` rows reconciled: retry start after backoff, clear `last_error` when running; `_delete_job` accepts `stopped`/`failed`.
- Service units add `Environment=PYTHONNOUSERSITE=1`.
- Alerts: hysteresis (disk clears <80, auth clears <2; 80-84 and 2-4 leave state unchanged), `detail` updated every poll, `last_sent` on message only; two consecutive misses for unreachable (set of ids); text `[LabCloud] CRITICAL <owner>/<name> unreachable: <detail>` and recovered; owner from `ssh_user`; poller retries failed send next poll.
- `audit`: write `detail` for user_create/password_reset (username) and key_add/key_delete (fingerprint, read before delete); new `login_failed` with client address; `console_tokens` expired prune on create.
- `guest.py`: ssh output to temp file capped at 64 KB via `RLIMIT_FSIZE` preexec; decode `errors="replace"`; login-failure regex adds Disconnected from / Disconnecting / Connection reset by.
- `telegram.py`: log reply description; poller retry on failure.
- `validate.py`: reserve system names.
- `provisioner` worker decoupling (item 22): `_create` returns after domain start; `reconcile` performs one short ready check for creating rows with running domain. Update ~9 tests.

## Checks

- `.venv/bin/pytest -q` all green (new tests in `tests/test_audit_fixes.py` where needed).
- `bash -n scripts/*.sh` exit 0; `shellcheck` clean.
- Cross-model review (`opencode-go/qwen3.7-plus`) before PR; P0/P1 fixed and re-reviewed once.
