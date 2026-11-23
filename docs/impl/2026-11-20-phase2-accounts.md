# Phase 2 accounts, SSH keys, host and backups — implementation record

Goal: invited users get accounts with one-time passwords and session-epoch revocation, manage their own SSH keys, create machines that carry the selected keys, and the host gains backups plus the Tailscale-facing settings.
Plan: `docs/superpowers/plans/2026-11-20-phase2-accounts.md`
Spec: `docs/superpowers/specs/2026-11-20-phase2-laptop-tailscale-design.md`

## Files

| File | Responsibility |
|---|---|
| `labcloud/schema.sql`, `db.py` | phase 2 columns, `ssh_keys`, additive migration |
| `labcloud/config.py` | `[network] ssh_host`, `cookie_secure` |
| `labcloud/security.py` | session epoch, one-time password, password length rule |
| `labcloud/repo.py` | user password/epoch updates, ssh key CRUD, audit list |
| `labcloud/keys.py` | public key length cap |
| `labcloud/validate.py` | key name rule |
| `labcloud/cloudinit.py` | multi-key user-data |
| `labcloud/provisioner.py` | key list from `authorized_keys` |
| `labcloud/web/app.py`, templates | gate, password page, keys page, admin pages, SSH command |
| `scripts/backup.sh`, `systemd/labcloud-backup.*` | daily SQLite backup and retention |
| `scripts/install.sh`, `README.md` | network settings, backup timer, phase 2 operations |

## Interfaces

- `security.decode_session(...) -> {"uid", "csrf", "epoch"}`
- `security.encode_session(..., *, epoch=0)`
- `security.generate_one_time_password(length=20) -> str`
- `repo.update_user_password(conn, user_id, password_hash, *, must_change=False) -> int`
- `repo.add_ssh_key(conn, *, user_id, name, pubkey, fingerprint, now=None) -> int`
- `repo.list_ssh_keys(conn, user_id) -> list[Row]`
- `repo.get_ssh_keys_by_ids(conn, user_id, key_ids) -> list[Row]`
- `repo.delete_ssh_key(conn, *, user_id, key_id) -> None`
- `repo.list_audit(conn, limit=200) -> list[Row]`
- `cloudinit.render_user_data(*, hostname, ssh_user, pubkeys=None, pubkey=None, management_pubkey, ports, ready_path=...)`
- `Settings.ssh_host: str`, `Settings.cookie_secure: bool`

## Tasks

1. [x] Schema, config, migration — test: `tests/test_db.py::test_migration_adds_phase2_users_machines_and_ssh_keys`, `::test_network_settings_defaults_and_toml`
2. [x] Login gate, password change, cookie_secure — tests: `tests/test_security.py`, `tests/test_web_auth.py`
3. [x] Epoch enforcement, OTP, admin create/reset — tests: `tests/test_web_auth.py`, `tests/test_repo.py`
4. [x] SSH key CRUD and validation — tests: `tests/test_keys.py`, `tests/test_web_keys.py`
5. [x] Create flow with selected keys — tests: `tests/test_cloudinit.py`, `tests/test_web_machines.py`
6. [x] Quotas, admin users and audit pages — tests: `tests/test_web_machines.py`, `tests/test_web_auth.py`
7. [x] SSH command on detail page, audit trail — tests: `tests/test_web_machines.py`
8. [x] Backup script, timer, install and README — tests: `tests/test_backup.py`, `bash -n`

## Verification

- `cd ~/programming/project/LabCloud && .venv/bin/pytest -q` -> `331 passed, 1 warning`
- `bash -n scripts/install.sh scripts/backup.sh` -> exit 0, no output
- `shellcheck scripts/install.sh scripts/backup.sh` -> exit 0

## Review outcome (independent, kimi-k3.1-pro)

One P0 and three P1 findings, all fixed in `48abd4d`:

- P0 WebSocket skipped the forced-password gate. Fixed: reject `must_change_password` before consuming a console token; test asserts the token stays unused.
- P1 `install.sh` widened backup archive modes through the recursive chmod. Fixed: backups reset to 0750, archives to 0600.
- P1 README ACL used an undeclared host alias. Fixed: `hosts` map with the tailnet IP.
- P1 README allowed `test*` accounts and used a `sqlite3` CLI the installer lacks. Fixed: require none, read users through the venv.

P2 fixes included: `no-store` on one-time password pages, workable restore steps, corrected known limits, negative exposure test.

Deferred P2, accepted:

- `test_backup.py` exercises an offline database, not a live WAL connection with a concurrent writer.
- Negative authorization tests assert status codes rather than unchanged rows.
- Machine create form does not re-check selected SSH keys after a validation error.

## Accepted risks

- Host gate tests (Serve proxies the console WebSocket, a tailnet peer reaches a WSL listener on 2201) need root and a Tailscale install. They remain manual user steps in `README.md`.
- `machines.authorized_keys` is a JSON snapshot; deleting a key later does not touch existing machines.
- Password reset invalidates sessions through `session_epoch`, not a session table.
- `shortcut:` the desktop e2e pixel check still relies on a lit-pixel bar; the XFCE session check follows it.
