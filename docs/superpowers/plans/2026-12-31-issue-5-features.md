# Issue #5 features — implementation plan

Source: GitHub issue #5 (9 features from the 2026-12-26 audit page 9). Base: `main` @ `486406d`. Branch: `feat/issue-5-features`.
Checks: `cd ~/programming/project/LabCloud && .venv/bin/pytest -q` (418 passing at base), `bash -n scripts/install.sh scripts/backup.sh scripts/e2e.sh`.
TDD for every behaviour; commit per task.

## Data model (Task 1)

Additive migrations in `schema.sql` + `db.migrate`:
- `machines.checked_at INTEGER`, `machines.disk_pct INTEGER` (feature 3)
- `machines.restart_requested INTEGER NOT NULL DEFAULT 0` (feature 1)
- `users.disabled INTEGER NOT NULL DEFAULT 0` (feature 8)
No new machine state names; reuse `stopped` and `autostart` per issue: `autostart=0` means intentional stop, `autostart=1` means run/auto-recover.

## Task 1 — Backend: lifecycle, health, heartbeat, disabled users, name reuse

Files: `labcloud/schema.sql`, `db.py`, `driver.py`, `libvirt_driver.py`, `provisioner.py`, `repo.py`, `poller.py`, `guest.py`, `web/app.py` (auth checks), tests.
1. **Start/Stop/Restart (feature 1).**
   - `ProvisionerDriver` gains `stop(spec)` (destroy the running domain, keep it defined and autostart off). `FakeDriver` gets `stop_calls`.
   - `repo.RAM_STATES` = creating/running only; stopped frees RAM.
   - `repo.request_stop(conn, machine_id)` sets `autostart=0` on a running row. `repo.request_start(conn, machine_id, limits)` returns/raises `QuotaExceeded` when `reserved_ram_mb + row.ram_mb > ram_budget`; sets `autostart=1`. `repo.request_restart` sets `autostart=1, restart_requested=1`.
   - Provisioner `reconcile`: running + `autostart=0` → `driver.stop`, state `stopped`; running + `restart_requested=1` → stop then start, clear flag, state running; stopped + `autostart=1` → existing budget check then `driver.start` with backoff; stopped + `autostart=0` → leave alone (no retry, no alert). Matrix of old tests stays green.
2. **Health in the list (feature 3).** Poller records `checked_at = now`, `disk_pct = probe.disk_pct` after every probe of a running machine (`repo.record_health`). Stopped rows keep last values.
3. **Heartbeat (feature 6).** `repo.set_meta(conn, "provisioner_heartbeat"/"poller_heartbeat", str(now))` each loop; helper `repo.heartbeat_age(conn, name, now)` in web.
4. **Disabled accounts (feature 8).** `users.disabled`; middleware rejects cookies when `disabled` (`request.state.user=None`); console WebSocket closes 4401; login route refuses disabled users with the same generic "Invalid username or password." (after the dummy Argon2 timing path); `repo.set_user_disabled(conn, user_id, disabled)`; admin cannot disable self.
5. **Reuse deleted name + Create again (feature 7).**
   - On delete completion (`_delete_job` after domain/files removed and state set `deleted`) rename the row to `name-id` (`repo.rename_deleted_machine`; suffix `-<id>`).
   - `repo.release_failed_name(conn, machine_id)` renames a failed row to `name-id`; route `POST /machines/{id}/create-again` does that and redirects to `/machines/new?name=<old>&size=<old>`.

Tests: `tests/test_lifecycle.py`, extend `test_provisioner_create.py`, `test_poller.py`, `test_repo.py`, `test_web_auth.py`, `test_console_bridge.py`.

## Task 2 — Web and UI

Files: `labcloud/web/app.py`, templates (`machines.html`, `machine_new.html`, `machine_detail.html`, `account_keys.html`, `admin_users.html`, `base.html`), `app.css`, `labcloud/cloudinit.py`, tests.
1. **Feature 1 UI.** Machine detail buttons Stop / Start / Restart (POST routes with CSRF, owner/admin only); labels depend on state/autostart; `create_again` form on failed rows; flash messages.
2. **Feature 2.** `machines()` and `_new_form_response` pass per-user count (`machine_count_for_user`), limit, reserved RAM and free RAM; list and New machine show `You use N of 2 machines. X of 8 GB RAM is free.`; on the New form sizes whose `ram_mb > free` are disabled with a note (`resolve_size` check stays server-side).
3. **Feature 3.** Machines list shows `Checked 40 s ago, disk 43 %` from `checked_at`/`disk_pct` (blank when never checked).
4. **Feature 4.** New machine and SSH keys pages show key help: `ssh-keygen -t ed25519` + how to print the public key for Windows PowerShell and macOS/Linux.
5. **Feature 5.** Machine detail lists one tunnel command per extra guest port: `ssh -N -L <port>:localhost:<port> -p <ssh_port> <user>@<host>`.
6. **Feature 6.** `base.html` renders a warning banner when the provisioner or poller heartbeat is older than 300 s (or missing), e.g. `Provisioner last seen 6 min ago.`.
7. **Feature 8 UI.** Admin Users page: Disable/Enable button per non-self account; disabled rows show `Disabled`. Login page error for disabled users uses the generic message.
8. **Feature 9 rescue login.** `cloudinit.render_user_data` writes `/etc/systemd/system/getty@tty1.service.d/autologin.conf` with `ExecStart=-/sbin/agetty --autologin <ssh_user> --noclear %I $TERM` and `systemctl daemon-reload`, so the VNC/serial tty1 console lands in the user's shell when SSH is broken. SSH stays key-only. Document the tradeoff in README.

Tests: `tests/test_web_features.py`, `test_cloudinit.py`, `test_web_machines.py`, `test_web_auth.py`.

## Task 3 — Docs, installer wording, end-to-end script touch-ups

Files: `README.md`, `docs/impl/2026-12-31-issue-5-features.md`, `scripts/e2e.sh` only if a renamed/checked field affects assertions, tests for docs claims if useful.
- README: Start/Stop/Restart, quota line, health, key help, tunnel commands, heartbeat warning, Create again, disabled accounts, tty1 rescue autologin and its risk.
- Confirm `bash -n` and full pytest.

## Verification

- `.venv/bin/pytest -q` all green.
- `bash -n scripts/install.sh scripts/backup.sh scripts/e2e.sh` exit 0.
- Cross-model review `opencode-go/qwen3.7-plus`; fix P0/P1; one re-review; PR; merge.
