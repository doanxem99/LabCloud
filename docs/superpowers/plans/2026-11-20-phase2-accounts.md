# Phase 2 Accounts, SSH Keys, Tailscale Host and Backups Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add invited user accounts with one-time passwords and session-epoch revocation, per-user SSH key management with multi-key machine snapshots, Tailscale SSH command display, admin user and audit pages, and automated SQLite backups.

**Architecture:** Extend the existing SQLite schema with additive migrations (`users.must_change_password`, `users.session_epoch`, `ssh_keys`, `machines.authorized_keys`). Enforce first-login password changes and session epochs in FastAPI session middleware, snapshot selected SSH keys into `machines.authorized_keys` at create time (keeping `machines.pubkey` for phase-1 compatibility), and add a daily systemd backup timer using SQLite's online backup API.

**Tech Stack:** Python 3.12, FastAPI, Jinja2, SQLite (WAL + `sqlite3` backup API), Argon2id, itsdangerous, cloud-init NoCloud, systemd timer, Tailscale Serve.

**Spec:** `docs/superpowers/specs/2026-11-20-phase2-laptop-tailscale-design.md`

## Global Constraints

- Python 3.12, stdlib plus the installed `.venv` only. No new dependencies.
- Additive DB migrations only, idempotent, upgrading a phase-1/phase-1.5 database in place.
- Existing 307 unit tests must keep passing without phase-1 behavior regressions.
- Checks use `cd ~/programming/project/LabCloud && .venv/bin/pytest -q` and `bash -n <script>`. No check may require root, network, Tailscale, or libvirt.
- One-time passwords: app-generated 20 random characters (`secrets`), shown once to admin, never stored in plaintext or sent via email/Telegram.
- User-chosen passwords: at least 12 characters and must differ from the current/one-time password.
- Session cookies carry `epoch` (`users.session_epoch`), bumped on password change and admin reset; `secure` flag follows `[network] cookie_secure` (default `False`).
- Per-user quota stays 2 machines (`creating`, `running`, `stopped`); global guest RAM budget stays 8192 MB (`creating`, `running`).
- `machines.pubkey` stays populated (first selected key or legacy value) alongside `machines.authorized_keys` (JSON list of key lines).
- No emoji or icons in code, templates, logs, or scripts.

## Review Focus

- Forced password change bypass: a user with `must_change_password == 1` requesting `/machines`, `/account/keys`, or `POST /machines` is redirected (`303`) to `/account/password`; only `/account/password`, `/logout`, and `/static/*` are reachable.
- Reusing the one-time password as the new password, or submitting fewer than 12 characters: rejected with `400`, flag stays `1`, epoch unchanged.
- Stale cookie after password change or admin reset: a cookie carrying an older `epoch` is ignored by middleware and treated as logged out (`303` to `/login`), including on `/machines/{id}/console/ws` (`4401`).
- Key ownership and deletion snapshot: user A cannot select or delete user B's SSH key (`400`/`404`), and deleting a key from `/account/keys` leaves `machines.authorized_keys` on already-created machines untouched.
- Oversized or duplicate SSH public key: keys over 8192 bytes or with a duplicate `(user_id, fingerprint)` return `400` with a clear field error instead of `500`.

## Sequencing and Interfaces

- **Task 1** produces:
  - Schema columns `users.must_change_password INTEGER NOT NULL DEFAULT 0`, `users.session_epoch INTEGER NOT NULL DEFAULT 0`, `machines.authorized_keys TEXT`, and table `ssh_keys(id, user_id, name, pubkey, fingerprint, created_at)` with `UNIQUE (user_id, fingerprint)`.
  - `Settings.ssh_host: str = ""` (from `[network] ssh_host`) and `Settings.cookie_secure: bool = False` (from `[network] cookie_secure`).
- **Task 2** consumes Task 1's user columns and `Settings.cookie_secure`; produces:
  - `repo.update_user_password(conn, user_id: int, password_hash: str, *, must_change: bool = False) -> int` (increments `session_epoch`, sets `must_change_password`, returns new `session_epoch`).
  - `security.encode_session(secret: str, user_id: int, csrf: str, now: int | None = None, *, epoch: int = 0) -> str` and `decode_session(...) -> dict | None` returning `{"uid": int, "csrf": str, "epoch": int}`.
  - Middleware gate redirecting `must_change_password == 1` users to `/account/password`, and routes `GET /account/password`, `POST /account/password`.
- **Task 3** consumes Task 2's `encode_session`/`decode_session` and `repo.update_user_password`; produces:
  - Session epoch check in HTTP middleware and WebSocket console handler (`data["epoch"] == user["session_epoch"]`).
  - `security.generate_one_time_password(length: int = 20) -> str`.
  - `repo.create_user(conn, username: str, password_hash: str, role: str = "user", now: int | None = None, *, must_change_password: bool = False) -> int`.
  - Admin routes `POST /admin/users` (create user with 20-char one-time password) and `POST /admin/users/{user_id}/reset-password` (reset to new 20-char one-time password, `must_change=True`, epoch bumped).
- **Task 4** consumes Task 1's `ssh_keys` table; produces:
  - `keys.MAX_PUBKEY_LEN = 8192` enforced in `normalize_pubkey`, plus `validate.validate_key_name(name: str) -> str` (1-64 printable non-control chars after strip).
  - `repo.DuplicateKey(Exception)`, `repo.add_ssh_key(conn, *, user_id: int, name: str, pubkey: str, fingerprint: str, now: int | None = None) -> int`, `repo.list_ssh_keys(conn, user_id: int) -> list[sqlite3.Row]`, `repo.get_ssh_keys_by_ids(conn, user_id: int, key_ids: list[int]) -> list[sqlite3.Row]`, `repo.delete_ssh_key(conn, *, user_id: int, key_id: int) -> None`.
  - Routes `GET /account/keys`, `POST /account/keys`, `POST /account/keys/{key_id}/delete`.
- **Task 5** consumes Task 4's `repo.list_ssh_keys` and `repo.get_ssh_keys_by_ids`; produces:
  - `cloudinit.render_user_data(*, hostname: str, ssh_user: str, pubkeys: list[str] | None = None, pubkey: str | None = None, management_pubkey: str, ports: list[int], ready_path: str = DEFAULT_READY_PATH) -> str`.
  - `repo.create_machine(..., pubkey: str, fingerprint: str, authorized_keys: list[str] | None = None, ...)` storing JSON list in `machines.authorized_keys`.
  - Provisioner reading `json.loads(row["authorized_keys"])` when non-null, falling back to `[row["pubkey"]]`.
  - `GET /machines/new` and `POST /machines` accepting `key_ids: list[int]` checkboxes (with fallback to `pubkey` form field only when `key_ids` is omitted and `pubkey` is provided, preserving phase-1 test helpers).
- **Task 6** consumes Task 3's admin user routes and Task 5's machine creation; produces:
  - `repo.list_audit(conn, limit: int = 200) -> list[sqlite3.Row]` joining `users.username` and `machines.name`.
  - Updated `GET /admin/users` (role, machine count, `must_change_password` flag, create-user form, reset-password button, one-time password banner) and `GET /admin/audit` (last 200 audit rows).
- **Task 7** consumes Task 1's `Settings.ssh_host` and Task 6's `repo.list_audit`; produces:
  - `GET /machines/{machine_id}` rendering `ssh -i <your-key> <ssh_user>@<ssh_host> -p <port>` when `settings.ssh_host` is non-empty, or `localhost` plus a host-only warning when empty.
  - Complete audit trail across `login`, `password_change`, `user_create`, `password_reset`, `key_add`, `key_delete`, `create`, `delete`, `console_open`.
- **Task 8** consumes Task 1's `[network]` config keys; produces:
  - `scripts/backup.sh`, `systemd/labcloud-backup.service`, `systemd/labcloud-backup.timer`, `tests/test_backup.py`.
  - `scripts/install.sh` propagation of `[network]` to `web.toml` and enabling `labcloud-backup.timer`.
  - `README.md` phase 2 operations and gate test instructions.

---

### Task 1: Schema, config and additive migration

**Files:**
- Modify: `labcloud/schema.sql`, `labcloud/db.py`, `labcloud/config.py`
- Test: `tests/test_db.py`

**Interfaces:**
- Consumes: existing `schema.sql`, `db.migrate`, `config.Settings`.
- Produces:
  - `users.must_change_password INTEGER NOT NULL DEFAULT 0`
  - `users.session_epoch INTEGER NOT NULL DEFAULT 0`
  - `ssh_keys(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id), name TEXT NOT NULL, pubkey TEXT NOT NULL, fingerprint TEXT NOT NULL, created_at INTEGER NOT NULL, UNIQUE (user_id, fingerprint))`
  - `idx_ssh_keys_user ON ssh_keys(user_id)`
  - `machines.authorized_keys TEXT` (nullable JSON list)
  - `Settings.ssh_host: str = ""` (loaded from `[network] ssh_host`, stripped)
  - `Settings.cookie_secure: bool = False` (loaded from `[network] cookie_secure`, `bool(...)`)

- [ ] **Step 1: Write the failing tests in `tests/test_db.py`**

```python
PHASE1_USERS = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('admin', 'user')),
    created_at INTEGER NOT NULL
)
"""


def test_migration_adds_phase2_users_machines_and_ssh_keys(tmp_path):
    conn = connect(tmp_path / "phase1.db")
    conn.execute(PHASE1_USERS)
    conn.execute(PHASE1_MACHINES)
    conn.execute(
        "INSERT INTO users (id, username, password_hash, role, created_at)"
        " VALUES (1, 'admin', 'h', 'admin', 0)"
    )
    insert_machine(conn, 1, "old-vm")

    init_db(conn)
    init_db(conn)  # idempotent on second run

    ucols = columns(conn, "users")
    assert {"must_change_password", "session_epoch"} <= ucols.keys()
    user = conn.execute(
        "SELECT must_change_password, session_epoch FROM users WHERE id = 1"
    ).fetchone()
    assert (user["must_change_password"], user["session_epoch"]) == (0, 0)

    mcols = columns(conn, "machines")
    assert "authorized_keys" in mcols
    old_vm = conn.execute(
        "SELECT authorized_keys, pubkey FROM machines WHERE name = 'old-vm'"
    ).fetchone()
    assert old_vm["authorized_keys"] is None and old_vm["pubkey"] == "k"

    kcols = columns(conn, "ssh_keys")
    assert {"id", "user_id", "name", "pubkey", "fingerprint", "created_at"} <= kcols.keys()
    assert "idx_ssh_keys_user" in indexes(conn, "ssh_keys")


def test_network_settings_defaults_and_toml(tmp_path):
    s_default = load_settings(write_config(tmp_path))
    assert s_default.ssh_host == ""
    assert s_default.cookie_secure is False

    cfg = tmp_path / "net.toml"
    cfg.write_text(
        '[web]\nsession_secret = "x"\n'
        '[network]\nssh_host = "labcloud-laptop.tailnet.ts.net"\ncookie_secure = true\n',
        encoding="utf-8",
    )
    s_net = load_settings(cfg)
    assert s_net.ssh_host == "labcloud-laptop.tailnet.ts.net"
    assert s_net.cookie_secure is True
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd ~/programming/project/LabCloud && .venv/bin/pytest tests/test_db.py -q`
Expected: FAIL with `AssertionError` on missing `must_change_password` / `ssh_keys` and `AttributeError: 'Settings' object has no attribute 'ssh_host'`.

- [ ] **Step 3: Implement schema, migration and network settings**

1. In `labcloud/schema.sql`:
   - Add `must_change_password INTEGER NOT NULL DEFAULT 0` and `session_epoch INTEGER NOT NULL DEFAULT 0` to `users`.
   - Add `authorized_keys TEXT` to `machines`.
   - Add `CREATE TABLE IF NOT EXISTS ssh_keys (...)` with `UNIQUE (user_id, fingerprint)` and `CREATE INDEX IF NOT EXISTS idx_ssh_keys_user ON ssh_keys(user_id)`.
2. In `labcloud/db.py`:
   - In `migrate(conn)`, check `PRAGMA table_info(users)` and add `must_change_password INTEGER NOT NULL DEFAULT 0` and `session_epoch INTEGER NOT NULL DEFAULT 0` when missing.
   - Check `PRAGMA table_info(machines)` and add `authorized_keys TEXT` when missing.
3. In `labcloud/config.py`:
   - Add `ssh_host: str = ""` and `cookie_secure: bool = False` to `Settings`.
   - In `load_settings`, read `network = data.get("network", {})`, set `ssh_host=str(network.get("ssh_host", "")).strip()`, and `cookie_secure=bool(network.get("cookie_secure", False))`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd ~/programming/project/LabCloud && .venv/bin/pytest tests/test_db.py -q && .venv/bin/pytest -q`
Expected: `tests/test_db.py` passes and the full suite reports all tests passing.

- [ ] **Step 5: Commit**

```bash
git add labcloud/schema.sql labcloud/db.py labcloud/config.py tests/test_db.py
git commit -m "feat: add phase 2 account, ssh_keys and network schema/settings"
```

---

### Task 2: Login gate, password change and cookie_secure

**Files:**
- Modify: `labcloud/security.py`, `labcloud/repo.py`, `labcloud/web/app.py`, `labcloud/web/templates/base.html`
- Create: `labcloud/web/templates/account_password.html`
- Test: `tests/test_security.py`, `tests/test_web_auth.py`

**Interfaces:**
- Consumes: `users.must_change_password`, `users.session_epoch`, `Settings.cookie_secure` from Task 1.
- Produces:
  - `security.MIN_PASSWORD_LEN = 12`
  - `security.encode_session(secret: str, user_id: int, csrf: str, now: int | None = None, *, epoch: int = 0) -> str`
  - `security.decode_session(secret: str, token: str, max_age_s: int = SESSION_MAX_AGE_S, now: int | None = None) -> dict | None` returning `{"uid": data["uid"], "csrf": data["csrf"], "epoch": int(data.get("epoch", 0))}`
  - `repo.update_user_password(conn: sqlite3.Connection, user_id: int, password_hash: str, *, must_change: bool = False) -> int` (increments `session_epoch = session_epoch + 1`, sets `must_change_password = 1 if must_change else 0`, returns the new `session_epoch`)
  - Middleware gate: when `request.state.user["must_change_password"] == 1` and `request.url.path` is not in `("/account/password", "/logout")` and does not start with `"/static/"`, return `RedirectResponse("/account/password", status_code=303)`.
  - `GET /account/password` and `POST /account/password`:
    - When `user["must_change_password"] == 0`, `current_password` is required and verified against `user["password_hash"]`.
    - When `user["must_change_password"] == 1`, `current_password` is not required.
    - `new_password` must be at least 12 characters (`len(new_password) >= 12`), match `confirm_password`, and satisfy `not verify_password(new_password, user["password_hash"])` (differs from the one-time or current password).
    - On success: calls `repo.update_user_password(conn, user["id"], hash_password(new_password), must_change=False)`, writes `add_audit(conn, user["id"], "password_change")`, mints a fresh session cookie with the new `epoch` and `secure=settings.cookie_secure`, and redirects `303` to `/machines`.

- [ ] **Step 1: Write the failing tests in `tests/test_security.py` and `tests/test_web_auth.py`**

In `tests/test_security.py`:
```python
def test_session_carries_epoch_with_zero_default():
    t0 = encode_session("secret", 7, "csrf", now=1000)
    assert decode_session("secret", t0, now=1001) == {"uid": 7, "csrf": "csrf", "epoch": 0}
    t3 = encode_session("secret", 7, "csrf", now=1000, epoch=3)
    assert decode_session("secret", t3, now=1001) == {"uid": 7, "csrf": "csrf", "epoch": 3}
```

In `tests/test_web_auth.py`:
```python
def test_forced_password_change_gate_and_first_change(client, conn):
    from labcloud.repo import create_user, get_user
    from labcloud.security import hash_password

    uid = create_user(conn, "invitee", hash_password("onetime-pass-1234"), role="user")
    conn.execute("UPDATE users SET must_change_password = 1 WHERE id = ?", (uid,))

    r = login(client, "invitee", "onetime-pass-1234")
    assert r.status_code == 303 and r.headers["location"] == "/account/password"

    # Gate blocks other routes until password is changed
    assert client.get("/machines", follow_redirects=False).headers["location"] == "/account/password"
    page = client.get("/account/password")
    assert page.status_code == 200
    token = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)

    # Rejects short password
    short = client.post(
        "/account/password",
        data={"new_password": "short", "confirm_password": "short", "csrf": token},
    )
    assert short.status_code == 400 and "12 characters" in short.text

    # Rejects reusing the one-time password
    same = client.post(
        "/account/password",
        data={
            "new_password": "onetime-pass-1234",
            "confirm_password": "onetime-pass-1234",
            "csrf": token,
        },
    )
    assert same.status_code == 400 and "differ" in same.text

    # Forced first change succeeds without current_password
    ok = client.post(
        "/account/password",
        data={
            "new_password": "fresh-long-password-99",
            "confirm_password": "fresh-long-password-99",
            "csrf": token,
        },
        follow_redirects=False,
    )
    assert ok.status_code == 303 and ok.headers["location"] == "/machines"
    updated = get_user(conn, uid)
    assert updated["must_change_password"] == 0
    assert updated["session_epoch"] == 1
    assert client.get("/machines").status_code == 200


def test_voluntary_password_change_requires_current_password(client, normal_user, conn):
    login(client, "alice")
    token = csrf(client)
    bad = client.post(
        "/account/password",
        data={
            "current_password": "wrong-current",
            "new_password": "another-valid-password-12",
            "confirm_password": "another-valid-password-12",
            "csrf": token,
        },
    )
    assert bad.status_code == 400 and "Current password is incorrect" in bad.text

    ok = client.post(
        "/account/password",
        data={
            "current_password": "test-pass",
            "new_password": "another-valid-password-12",
            "confirm_password": "another-valid-password-12",
            "csrf": token,
        },
        follow_redirects=False,
    )
    assert ok.status_code == 303 and ok.headers["location"] == "/machines"


def test_cookie_secure_follows_settings(settings, conn, seeded_user):
    from fastapi.testclient import TestClient

    settings.cookie_secure = True
    with TestClient(create_app(settings), base_url="https://labcloud.tailnet.ts.net") as c:
        r = login(c, "admin")
        assert "secure" in r.headers["set-cookie"].lower()
```

(Add `import re` at the top of `tests/test_web_auth.py` if not already imported.)

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd ~/programming/project/LabCloud && .venv/bin/pytest tests/test_security.py tests/test_web_auth.py -q`
Expected: FAIL on `encode_session` unexpected keyword `epoch`, login redirecting to `/machines` instead of `/account/password`, and missing `/account/password` route.

- [ ] **Step 3: Implement session epoch encoding, password update, gate and password page**

1. In `labcloud/security.py`:
   - Add `MIN_PASSWORD_LEN = 12`.
   - Update `encode_session(secret: str, user_id: int, csrf: str, now: int | None = None, *, epoch: int = 0) -> str` to dump `{"uid": user_id, "csrf": csrf, "epoch": epoch}`.
   - Update `decode_session` to return `{"uid": data["uid"], "csrf": data["csrf"], "epoch": int(data.get("epoch", 0))}` (reject if `"epoch"` is present and not an `int`).
2. In `labcloud/repo.py`:
   - Add `update_user_password(conn: sqlite3.Connection, user_id: int, password_hash: str, *, must_change: bool = False) -> int` using:
     ```sql
     UPDATE users
     SET password_hash = ?, must_change_password = ?, session_epoch = session_epoch + 1
     WHERE id = ?
     RETURNING session_epoch
     ```
     Raise `NotFound(f"user {user_id} not found")` if `fetchone()` is `None`.
3. In `labcloud/web/app.py`:
   - Add helper `_set_session_cookie(response, settings: Settings, user_id: int, csrf: str, epoch: int) -> None` that calls `response.set_cookie(COOKIE_NAME, encode_session(settings.session_secret, user_id, csrf, epoch=epoch), max_age=SESSION_MAX_AGE_S, httponly=True, samesite="lax", secure=settings.cookie_secure)`.
   - In `login_submit`, redirect to `"/account/password" if user["must_change_password"] else "/machines"`, and use `_set_session_cookie(..., epoch=user["session_epoch"])`.
   - In `load_session` middleware, when `request.state.user is not None` and `request.state.user["must_change_password"] == 1`: if `request.url.path not in ("/account/password", "/logout") and not request.url.path.startswith("/static/")`, return `RedirectResponse("/account/password", status_code=303)`.
   - Add `GET /account/password` and `POST /account/password` rendering `account_password.html` with `forced = bool(user["must_change_password"])`. Validate current password (when not forced), length >= 12, confirmation match, and `not verify_password(new_password, user["password_hash"])`. On success, call `repo.update_user_password`, `add_audit(conn, user["id"], "password_change")`, set fresh cookie with new epoch, redirect `303` to `/machines`.
4. Create `labcloud/web/templates/account_password.html` extending `base.html` and add a `Password` link in `labcloud/web/templates/base.html` nav.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd ~/programming/project/LabCloud && .venv/bin/pytest tests/test_security.py tests/test_web_auth.py -q && .venv/bin/pytest -q`
Expected: PASS across both test files and the full suite.

- [ ] **Step 5: Commit**

```bash
git add labcloud/security.py labcloud/repo.py labcloud/web/app.py labcloud/web/templates/base.html labcloud/web/templates/account_password.html tests/test_security.py tests/test_web_auth.py
git commit -m "feat: enforce first-login password change and cookie_secure setting"
```

---

### Task 3: Session epoch enforcement, admin user creation and password reset

**Files:**
- Modify: `labcloud/security.py`, `labcloud/repo.py`, `labcloud/web/app.py`, `labcloud/web/templates/admin_users.html`
- Test: `tests/test_web_auth.py`, `tests/test_repo.py`

**Interfaces:**
- Consumes: `encode_session`/`decode_session` with `epoch` and `repo.update_user_password` from Task 2.
- Produces:
  - `security.OTP_LENGTH = 20`, `security.OTP_ALPHABET = string.ascii_letters + string.digits`, `security.generate_one_time_password(length: int = OTP_LENGTH) -> str`.
  - `repo.DuplicateUser(Exception)`
  - `repo.create_user(conn, username: str, password_hash: str, role: str = "user", now: int | None = None, *, must_change_password: bool = False) -> int` (raises `DuplicateUser` on `sqlite3.IntegrityError`).
  - Session epoch enforcement in `load_session` middleware and `machine_console_ws`: a decoded cookie is valid only when `data["epoch"] == user["session_epoch"]`.
  - `POST /admin/users` (admin only, CSRF required): validates `username` via `validate_username`, generates a 20-char one-time password via `generate_one_time_password()`, hashes and stores user with `must_change_password=True`, records `add_audit(conn, admin["id"], "user_create")`, and renders `admin_users.html` showing the generated plaintext password once (`created_credentials = {"username": clean_username, "password": otp}`).
  - `POST /admin/users/{target_id}/reset-password` (admin only, CSRF required): generates a new 20-char one-time password, calls `repo.update_user_password(conn, target_id, hash_password(otp), must_change=True)`, records `add_audit(conn, admin["id"], "password_reset")`, and renders `admin_users.html` showing `created_credentials = {"username": target["username"], "password": otp}` once.

- [ ] **Step 1: Write the failing tests in `tests/test_web_auth.py`**

```python
def test_old_session_cookie_rejected_after_epoch_bump(settings, conn, normal_user):
    from fastapi.testclient import TestClient

    with TestClient(create_app(settings)) as client_a, TestClient(create_app(settings)) as client_b:
        login(client_a, "alice")
        login(client_b, "alice")
        assert client_a.get("/machines").status_code == 200
        assert client_b.get("/machines").status_code == 200

        # Change password in client_a -> bumps epoch
        token_a = csrf(client_a)
        r = client_a.post(
            "/account/password",
            data={
                "current_password": "test-pass",
                "new_password": "brand-new-password-123",
                "confirm_password": "brand-new-password-123",
                "csrf": token_a,
            },
            follow_redirects=False,
        )
        assert r.status_code == 303
        # client_a has the re-issued cookie and stays logged in
        assert client_a.get("/machines").status_code == 200
        # client_b still has the epoch-0 cookie and is immediately rejected
        r_b = client_b.get("/machines", follow_redirects=False)
        assert r_b.status_code == 303 and r_b.headers["location"] == "/login"


def test_admin_creates_user_with_20_char_otp_and_resets_password(
    settings, conn, seeded_user
):
    from fastapi.testclient import TestClient
    from labcloud.repo import get_user_by_username

    with TestClient(create_app(settings)) as admin_client, TestClient(
        create_app(settings)
    ) as user_client:
        login(admin_client, "admin")
        r = admin_client.post(
            "/admin/users",
            data={"username": "bob", "csrf": csrf(admin_client)},
        )
        assert r.status_code == 200
        match = re.search(r'data-one-time-password="([A-Za-z0-9]{20})"', r.text)
        assert match is not None
        otp1 = match.group(1)

        bob = get_user_by_username(conn, "bob")
        assert bob["must_change_password"] == 1 and bob["session_epoch"] == 0

        # Bob logs in with the one-time password and changes it
        login_r = login(user_client, "bob", otp1)
        assert login_r.headers["location"] == "/account/password"
        pw_page = user_client.get("/account/password").text
        bob_csrf = re.search(r'name="csrf" value="([^"]+)"', pw_page).group(1)
        user_client.post(
            "/account/password",
            data={
                "new_password": "bobs-chosen-password-1",
                "confirm_password": "bobs-chosen-password-1",
                "csrf": bob_csrf,
            },
        )
        assert user_client.get("/machines").status_code == 200

        # Admin resets Bob's password: sets flag, bumps epoch, invalidates Bob's session
        reset_r = admin_client.post(
            f"/admin/users/{bob['id']}/reset-password",
            data={"csrf": csrf(admin_client)},
        )
        assert reset_r.status_code == 200
        match2 = re.search(r'data-one-time-password="([A-Za-z0-9]{20})"', reset_r.text)
        assert match2 is not None
        otp2 = match2.group(1)
        assert otp2 != otp1

        bob_after = get_user_by_username(conn, "bob")
        assert bob_after["must_change_password"] == 1
        assert bob_after["session_epoch"] == 2

        # Bob's existing cookie is immediately dead
        assert (
            user_client.get("/machines", follow_redirects=False).headers["location"]
            == "/login"
        )


def test_normal_user_cannot_create_or_reset_users(client, seeded_user, normal_user):
    login(client, "alice")
    token = csrf(client)
    assert (
        client.post("/admin/users", data={"username": "eve", "csrf": token}).status_code
        == 403
    )
    assert (
        client.post(
            f"/admin/users/{seeded_user}/reset-password", data={"csrf": token}
        ).status_code
        == 403
    )
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd ~/programming/project/LabCloud && .venv/bin/pytest tests/test_web_auth.py -q`
Expected: FAIL (`client_b` still gets `200`, `POST /admin/users` returns `405`).

- [ ] **Step 3: Implement epoch verification, OTP generator and admin user create/reset**

1. In `labcloud/security.py`:
   - Add `OTP_LENGTH = 20`, `OTP_ALPHABET = string.ascii_letters + string.digits`, and `generate_one_time_password(length: int = OTP_LENGTH) -> str` returning `"".join(secrets.choice(OTP_ALPHABET) for _ in range(length))`.
2. In `labcloud/repo.py`:
   - Add `class DuplicateUser(Exception): pass`.
   - Extend `create_user` with `*, must_change_password: bool = False` and catch `sqlite3.IntegrityError` to raise `DuplicateUser(f"user {username!r} already exists")`.
3. In `labcloud/web/app.py`:
   - In `load_session` middleware: only populate `request.state.user` and `request.state.csrf` when `user is not None and data["epoch"] == user["session_epoch"]`.
   - In `machine_console_ws`: treat `user` as `None` (reject `4401`) when `data is None or user is None or data["epoch"] != user["session_epoch"]`.
   - Add `POST /admin/users` and `POST /admin/users/{target_id}/reset-password`. Render the one-time password in `admin_users.html` inside `<code data-one-time-password="{{ created_credentials.password }}">{{ created_credentials.password }}</code>`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd ~/programming/project/LabCloud && .venv/bin/pytest tests/test_web_auth.py tests/test_repo.py -q && .venv/bin/pytest -q`
Expected: PASS across both files and the full suite.

- [ ] **Step 5: Commit**

```bash
git add labcloud/security.py labcloud/repo.py labcloud/web/app.py labcloud/web/templates/admin_users.html tests/test_web_auth.py tests/test_repo.py
git commit -m "feat: enforce session_epoch and add admin one-time password create/reset"
```

---

### Task 4: SSH keys management (`/account/keys`)

**Files:**
- Modify: `labcloud/keys.py`, `labcloud/validate.py`, `labcloud/repo.py`, `labcloud/web/app.py`, `labcloud/web/templates/base.html`
- Create: `labcloud/web/templates/account_keys.html`, `tests/test_web_keys.py`
- Test: `tests/test_keys.py`, `tests/test_web_keys.py`

**Interfaces:**
- Consumes: `ssh_keys` table from Task 1.
- Produces:
  - `keys.MAX_PUBKEY_LEN = 8192`: `normalize_pubkey(text: str)` raises `ValueError("public key is too long")` when `len(text) > MAX_PUBKEY_LEN`.
  - `validate.MAX_KEY_NAME_LEN = 64`, `validate.validate_key_name(name: str) -> str`: strips `name`, rejects empty, `> 64` chars, or control characters (`[\x00-\x1f\x7f]`).
  - `repo.DuplicateKey(Exception)`
  - `repo.add_ssh_key(conn: sqlite3.Connection, *, user_id: int, name: str, pubkey: str, fingerprint: str, now: int | None = None) -> int` (raises `DuplicateKey` on `sqlite3.IntegrityError`).
  - `repo.list_ssh_keys(conn: sqlite3.Connection, user_id: int) -> list[sqlite3.Row]` (ordered by `id`).
  - `repo.get_ssh_keys_by_ids(conn: sqlite3.Connection, user_id: int, key_ids: list[int]) -> list[sqlite3.Row]` (returns rows owned by `user_id` matching `key_ids`, ordered by `id`).
  - `repo.delete_ssh_key(conn: sqlite3.Connection, *, user_id: int, key_id: int) -> None` (deletes `WHERE id = ? AND user_id = ?`, raises `NotFound` if `rowcount == 0`).
  - Routes:
    - `GET /account/keys`: lists the logged-in user's keys (`name`, `fingerprint`, `created`) and displays the warning `"Existing machines keep this key until deleted."`
    - `POST /account/keys`: validates `name` (`validate_key_name`) and `pubkey` (`normalize_pubkey`), stores key, writes `add_audit(conn, user["id"], "key_add")`, redirects `303` to `/account/keys`; on `ValueError` or `DuplicateKey`, returns `400` with the error on `account_keys.html`.
    - `POST /account/keys/{key_id}/delete`: deletes the user's own key, writes `add_audit(conn, user["id"], "key_delete")`, redirects `303` to `/account/keys`; returns `404` if the key does not exist or belongs to another user.

- [ ] **Step 1: Write the failing tests in `tests/test_keys.py` and `tests/test_web_keys.py`**

In `tests/test_keys.py`:
```python
def test_oversized_key_rejected():
    huge = f"ssh-ed25519 {ED25519_BODY} " + ("a" * 9000)
    with pytest.raises(ValueError, match="too long"):
        normalize_pubkey(huge)
```

Create `tests/test_web_keys.py`:
```python
from conftest import TEST_PUBKEY, csrf, login

SECOND_PUBKEY = (
    "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBJFm"
    "On5f27S5peHzAfxaeHqxPWfizOFw1ipwEge9bzwsSt5dZ0VVFK9KLJtouAuqSRSqZIIUAT9kympW"
    "kUTKcg8= carol@pc"
)


def test_add_list_and_delete_ssh_key(client, normal_user, conn):
    login(client, "alice")
    page = client.get("/account/keys")
    assert page.status_code == 200
    assert "existing machines keep this key until deleted" in page.text.lower()

    r = client.post(
        "/account/keys",
        data={"name": "Laptop", "pubkey": TEST_PUBKEY, "csrf": csrf(client)},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/account/keys"

    listed = client.get("/account/keys").text
    assert "Laptop" in listed and "SHA256:" in listed
    key_id = conn.execute("SELECT id FROM ssh_keys").fetchone()["id"]

    del_r = client.post(
        f"/account/keys/{key_id}/delete",
        data={"csrf": csrf(client)},
        follow_redirects=False,
    )
    assert del_r.status_code == 303
    assert "Laptop" not in client.get("/account/keys").text


def test_duplicate_key_per_user_rejected_but_other_user_allowed(
    client, seeded_user, normal_user
):
    login(client, "alice")
    token = csrf(client)
    assert (
        client.post(
            "/account/keys",
            data={"name": "k1", "pubkey": TEST_PUBKEY, "csrf": token},
            follow_redirects=False,
        ).status_code
        == 303
    )
    dup = client.post(
        "/account/keys",
        data={"name": "k2", "pubkey": TEST_PUBKEY, "csrf": token},
    )
    assert dup.status_code == 400 and "already added" in dup.text.lower()

    # Another user may add the same key material
    client.post("/logout", data={"csrf": token})
    login(client, "admin")
    assert (
        client.post(
            "/account/keys",
            data={"name": "admin-k", "pubkey": TEST_PUBKEY, "csrf": csrf(client)},
            follow_redirects=False,
        ).status_code
        == 303
    )


def test_user_cannot_see_or_delete_another_users_key(
    client, seeded_user, normal_user, conn
):
    login(client, "admin")
    client.post(
        "/account/keys",
        data={"name": "admin-secret-key", "pubkey": SECOND_PUBKEY, "csrf": csrf(client)},
    )
    admin_key_id = conn.execute(
        "SELECT id FROM ssh_keys WHERE user_id = ?", (seeded_user,)
    ).fetchone()["id"]
    client.post("/logout", data={"csrf": csrf(client)})

    login(client, "alice")
    assert "admin-secret-key" not in client.get("/account/keys").text
    r = client.post(
        f"/account/keys/{admin_key_id}/delete",
        data={"csrf": csrf(client)},
    )
    assert r.status_code == 404
    assert (
        conn.execute("SELECT COUNT(*) FROM ssh_keys WHERE id = ?", (admin_key_id,)).fetchone()[0]
        == 1
    )
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd ~/programming/project/LabCloud && .venv/bin/pytest tests/test_keys.py tests/test_web_keys.py -q`
Expected: FAIL (`test_oversized_key_rejected` fails, `/account/keys` returns `404`).

- [ ] **Step 3: Implement key size cap, repo key CRUD, routes and template**

1. In `labcloud/keys.py`:
   - Add `MAX_PUBKEY_LEN = 8192` and raise `ValueError("public key is too long")` at the top of `normalize_pubkey` when `len(text) > MAX_PUBKEY_LEN`.
2. In `labcloud/validate.py`:
   - Add `MAX_KEY_NAME_LEN = 64` and `validate_key_name(name: str) -> str` checking `1 <= len(clean) <= MAX_KEY_NAME_LEN` and no control chars (`re.search(r"[\x00-\x1f\x7f]", clean)`).
3. In `labcloud/repo.py`:
   - Add `DuplicateKey`, `add_ssh_key`, `list_ssh_keys`, `get_ssh_keys_by_ids`, and `delete_ssh_key`.
4. In `labcloud/web/app.py` and `labcloud/web/templates/account_keys.html`:
   - Add `GET /account/keys`, `POST /account/keys`, `POST /account/keys/{key_id}/delete`.
   - Add `<a href="/account/keys">SSH keys</a>` to `labcloud/web/templates/base.html`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd ~/programming/project/LabCloud && .venv/bin/pytest tests/test_keys.py tests/test_web_keys.py -q && .venv/bin/pytest -q`
Expected: PASS across both files and the full suite.

- [ ] **Step 5: Commit**

```bash
git add labcloud/keys.py labcloud/validate.py labcloud/repo.py labcloud/web/app.py labcloud/web/templates/base.html labcloud/web/templates/account_keys.html tests/test_keys.py tests/test_web_keys.py
git commit -m "feat: add per-user SSH key management page and validation"
```

---

### Task 5: Multi-key create flow and cloud-init key snapshots

**Files:**
- Modify: `labcloud/cloudinit.py`, `labcloud/repo.py`, `labcloud/provisioner.py`, `labcloud/web/app.py`, `labcloud/web/templates/machine_new.html`, `labcloud/web/templates/machine_detail.html`
- Test: `tests/test_cloudinit.py`, `tests/test_provisioner_create.py`, `tests/test_web_machines.py`

**Interfaces:**
- Consumes: `repo.list_ssh_keys` and `repo.get_ssh_keys_by_ids` from Task 4.
- Produces:
  - `cloudinit.render_user_data(*, hostname: str, ssh_user: str, pubkeys: list[str] | None = None, pubkey: str | None = None, management_pubkey: str, ports: list[int], ready_path: str = DEFAULT_READY_PATH) -> str`:
    - Accepts `pubkeys: list[str]` (or single `pubkey: str` for backwards compatibility with existing callers/tests; raises `ValueError("at least one SSH public key is required")` if neither yields a non-empty list).
    - Emits `ssh_authorized_keys: [<quoted key 1>, ..., <quoted management_pubkey>]` with management key appended last.
  - `repo.create_machine(..., pubkey: str, fingerprint: str, authorized_keys: list[str] | None = None, ...)`:
    - Stores `json.dumps(authorized_keys if authorized_keys is not None else [pubkey])` in `machines.authorized_keys`, while keeping `machines.pubkey = pubkey` and `machines.pubkey_fingerprint = fingerprint` (comma-joined fingerprints when multiple keys are selected).
  - `provisioner.Provisioner._create`:
    - Resolves `keys = json.loads(row["authorized_keys"]) if row["authorized_keys"] else [row["pubkey"]]` and passes `pubkeys=keys` to `render_user_data`.
  - `GET /machines/new` and `POST /machines`:
    - Passes `ssh_keys = repo.list_ssh_keys(conn, user["id"])` to `machine_new.html`, which renders a checkbox `<input type="checkbox" name="key_ids" value="{{ k.id }}">` for each saved key and a link to `/account/keys`.
    - `POST /machines` reads `key_ids: list[int] = Form([])` (and optional legacy `pubkey: str = Form("")`).
    - When `key_ids` is non-empty: loads `rows = repo.get_ssh_keys_by_ids(conn, user["id"], key_ids)`; if `len(rows) != len(set(key_ids))`, raises `ValueError("Select from your own saved SSH keys")`. Snapshots `[r["pubkey"] for r in rows]` into `authorized_keys`, `rows[0]["pubkey"]` into `pubkey`, and `", ".join(r["fingerprint"] for r in rows)` into `fingerprint`.
    - When `key_ids` is empty and `pubkey.strip()` is non-empty: normalizes `pubkey` and snapshots `[key_line]` (keeps phase-1 `_create` test helper working).
    - When both `key_ids` and `pubkey.strip()` are empty: returns `400` with `"Select at least one SSH key"`.

- [ ] **Step 1: Write the failing tests in `tests/test_cloudinit.py`, `tests/test_provisioner_create.py` and `tests/test_web_machines.py`**

In `tests/test_cloudinit.py`:
```python
def test_user_data_accepts_multiple_pubkeys_and_keeps_management_key():
    ud = render_user_data(
        hostname="alice-01",
        ssh_user="alice",
        pubkeys=["ssh-ed25519 AAAA k1", "ssh-ed25519 CCCC k2"],
        management_pubkey=MGMT,
        ports=[22],
    )
    assert (
        'ssh_authorized_keys: ["ssh-ed25519 AAAA k1", "ssh-ed25519 CCCC k2", "ssh-ed25519 BBBB lab"]'
        in ud
    )
```

In `tests/test_provisioner_create.py`:
```python
def test_create_uses_authorized_keys_list_and_falls_back_to_legacy_pubkey(
    conn, settings, user_id, fake_storage
):
    k2 = "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBJFmOn5f27S5peHzAfxaeHqxPWfizOFw1ipwEge9bzwsSt5dZ0VVFK9KLJtouAuqSRSqZIIUAT9kympWkUTKcg8= k2"
    mid, _ = make_machine(conn, user_id, "multi-key")
    conn.execute(
        "UPDATE machines SET authorized_keys = ? WHERE id = ?",
        (json.dumps([TEST_PUBKEY, k2]), mid),
    )
    Provisioner(conn, FakeDriver(), settings, wait_ready=lambda **kw: True).run_once()
    assert TEST_PUBKEY in fake_storage["user_data"][0]
    assert k2 in fake_storage["user_data"][0]

    # Legacy row with authorized_keys = NULL still provisions using machines.pubkey
    mid2, _ = make_machine(conn, user_id, "legacy-key")
    conn.execute("UPDATE machines SET authorized_keys = NULL WHERE id = ?", (mid2,))
    Provisioner(conn, FakeDriver(), settings, wait_ready=lambda **kw: True).run_once()
    assert TEST_PUBKEY in fake_storage["user_data"][1]
```

(Add `import json` to `tests/test_provisioner_create.py` if needed.)

In `tests/test_web_machines.py`:
```python
def test_create_machine_with_selected_keys_snapshots_authorized_keys(
    client, normal_user, conn
):
    from labcloud.keys import normalize_pubkey
    from labcloud.repo import add_ssh_key, delete_ssh_key, get_machine

    k2_raw = (
        "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBJFm"
        "On5f27S5peHzAfxaeHqxPWfizOFw1ipwEge9bzwsSt5dZ0VVFK9KLJtouAuqSRSqZIIUAT9kympW"
        "kUTKcg8= carol@pc"
    )
    l1, fp1 = normalize_pubkey(TEST_PUBKEY)
    l2, fp2 = normalize_pubkey(k2_raw)
    id1 = add_ssh_key(conn, user_id=normal_user, name="Key1", pubkey=l1, fingerprint=fp1)
    id2 = add_ssh_key(conn, user_id=normal_user, name="Key2", pubkey=l2, fingerprint=fp2)

    login(client, "alice")
    form_html = client.get("/machines/new").text
    assert "Key1" in form_html and fp1 in form_html

    r = client.post(
        "/machines",
        data={
            "name": "alice-box",
            "size": "small",
            "key_ids": [str(id1), str(id2)],
            "csrf": csrf(client),
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    mid = int(r.headers["location"].rsplit("/", 1)[1])

    # Deleting Key1 later does not alter the machine's snapshotted authorized_keys
    delete_ssh_key(conn, user_id=normal_user, key_id=id1)
    row = get_machine(conn, mid)
    import json

    assert json.loads(row["authorized_keys"]) == [l1, l2]
    assert row["pubkey"] == l1


def test_create_requires_at_least_one_key_and_forbids_other_users_key(
    client, seeded_user, normal_user, conn
):
    from labcloud.keys import normalize_pubkey
    from labcloud.repo import add_ssh_key

    l1, fp1 = normalize_pubkey(TEST_PUBKEY)
    admin_key_id = add_ssh_key(
        conn, user_id=seeded_user, name="AdminKey", pubkey=l1, fingerprint=fp1
    )

    login(client, "alice")
    no_key = client.post(
        "/machines",
        data={"name": "alice-box", "size": "small", "csrf": csrf(client)},
    )
    assert no_key.status_code == 400 and "at least one ssh key" in no_key.text.lower()

    foreign_key = client.post(
        "/machines",
        data={
            "name": "alice-box",
            "size": "small",
            "key_ids": [str(admin_key_id)],
            "csrf": csrf(client),
        },
    )
    assert foreign_key.status_code == 400
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd ~/programming/project/LabCloud && .venv/bin/pytest tests/test_cloudinit.py tests/test_provisioner_create.py tests/test_web_machines.py -q`
Expected: FAIL (`render_user_data` unexpected keyword `pubkeys`, `authorized_keys` is `None`).

- [ ] **Step 3: Implement multi-key `render_user_data`, repo snapshot, provisioner and form checkboxes**

1. In `labcloud/cloudinit.py`:
   - Update `render_user_data` to accept `pubkeys: list[str] | None = None` and `pubkey: str | None = None`. Build `key_list = list(pubkeys) if pubkeys is not None else ([pubkey] if pubkey else [])`; raise `ValueError("at least one SSH public key is required")` if `not key_list`.
   - Format `all_keys = ", ".join(_q(k) for k in [*key_list, management_pubkey])` and emit `f"    ssh_authorized_keys: [{all_keys}]"`.
2. In `labcloud/repo.py`:
   - Add `authorized_keys: list[str] | None = None` to `create_machine`. Default `keys_json = json.dumps(authorized_keys if authorized_keys is not None else [pubkey])` and insert into `authorized_keys`.
3. In `labcloud/provisioner.py`:
   - In `_create`, compute `pubkeys = json.loads(row["authorized_keys"]) if row["authorized_keys"] else [row["pubkey"]]` and call `render_user_data(..., pubkeys=pubkeys, ...)`.
4. In `labcloud/web/app.py` and `labcloud/web/templates/machine_new.html`:
   - Pass `ssh_keys = repo.list_ssh_keys(conn, user["id"])` and `selected_key_ids` in `_new_form_response`.
   - Render key checkboxes in `machine_new.html` (with a link to `/account/keys` when the user has no saved keys).
   - In `machine_create`, accept `key_ids: list[str] = Form([])` and `pubkey: str = Form("")`, validate ownership via `repo.get_ssh_keys_by_ids`, require at least one key, and pass `authorized_keys` to `repo.create_machine`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd ~/programming/project/LabCloud && .venv/bin/pytest tests/test_cloudinit.py tests/test_provisioner_create.py tests/test_web_machines.py -q && .venv/bin/pytest -q`
Expected: PASS across all three files and the full suite.

- [ ] **Step 5: Commit**

```bash
git add labcloud/cloudinit.py labcloud/repo.py labcloud/provisioner.py labcloud/web/app.py labcloud/web/templates/machine_new.html labcloud/web/templates/machine_detail.html tests/test_cloudinit.py tests/test_provisioner_create.py tests/test_web_machines.py
git commit -m "feat: select saved SSH keys on create and snapshot into authorized_keys"
```

---

### Task 6: Quotas and admin users and audit pages

**Files:**
- Modify: `labcloud/repo.py`, `labcloud/web/app.py`, `labcloud/web/templates/admin_users.html`, `labcloud/web/templates/base.html`
- Create: `labcloud/web/templates/admin_audit.html`
- Test: `tests/test_web_machines.py`, `tests/test_web_auth.py`

**Interfaces:**
- Consumes: Task 3's admin user create/reset routes and Task 5's machine creation.
- Produces:
  - Server-side quota enforcement on `POST /machines`: per-user 2 machines (including for invited users) and global 8192 MB guest RAM (one 4096 MB Desktop leaves room for two 1024 MB Small machines or zero second Desktops).
  - `repo.list_audit(conn: sqlite3.Connection, limit: int = 200) -> list[sqlite3.Row]`:
    ```sql
    SELECT a.id, a.user_id, u.username, a.action, a.machine_id, m.name AS machine_name, a.at, a.detail
    FROM audit a
    LEFT JOIN users u ON u.id = a.user_id
    LEFT JOIN machines m ON m.id = a.machine_id
    ORDER BY a.id DESC
    LIMIT ?
    ```
  - `GET /admin/users` shows each user's `username`, `role`, `machines` count, `must_change_password` status (`"Must change"` / `"Active"`), reset-password button, and create-user form.
  - `GET /admin/audit` (admin only) renders `admin_audit.html` with the latest 200 audit rows; returns `403` for non-admin users.

- [ ] **Step 1: Write the failing tests in `tests/test_web_machines.py` and `tests/test_web_auth.py`**

In `tests/test_web_machines.py`:
```python
def test_user_quota_two_machines_and_global_8gb_ram_enforced(
    client, seeded_user, normal_user, conn
):
    from labcloud.repo import set_meta

    set_meta(conn, "desktop_image_ready", "1")
    login(client, "alice")
    assert _create(client, name="alice-1", size="small").status_code == 303
    assert _create(client, name="alice-2", size="small").status_code == 303
    third = _create(client, name="alice-3", size="small")
    assert third.status_code == 400 and "Quota reached" in third.text
    client.post("/logout", data={"csrf": csrf(client)})

    # 2 GB used by Alice; admin can create one 4 GB Desktop (total 6 GB <= 8 GB),
    # then a second 4 GB Desktop exceeds the 8 GB guest RAM budget.
    login(client, "admin")
    assert _create(client, name="desk-1", size="desktop").status_code == 303
    over_ram = _create(client, name="desk-2", size="desktop")
    assert over_ram.status_code == 400 and "Quota reached" in over_ram.text
```

In `tests/test_web_auth.py`:
```python
def test_admin_users_shows_must_change_flag_and_audit_tail_200(
    client, seeded_user, normal_user, conn
):
    from labcloud.repo import add_audit

    conn.execute("UPDATE users SET must_change_password = 1 WHERE id = ?", (normal_user,))
    for i in range(210):
        add_audit(conn, seeded_user, f"evt-{i}", now=1000 + i)

    login(client, "admin")
    users_html = client.get("/admin/users").text
    assert "alice" in users_html and "Must change" in users_html

    audit_page = client.get("/admin/audit")
    assert audit_page.status_code == 200
    assert "evt-209" in audit_page.text
    assert "evt-10" in audit_page.text
    assert "evt-9" not in audit_page.text


def test_user_cannot_reach_admin_audit(client, normal_user):
    login(client, "alice")
    assert client.get("/admin/audit").status_code == 403
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd ~/programming/project/LabCloud && .venv/bin/pytest tests/test_web_machines.py tests/test_web_auth.py -q`
Expected: FAIL (`"Must change"` not in `/admin/users`, `GET /admin/audit` returns `404`).

- [ ] **Step 3: Implement `repo.list_audit`, `/admin/audit`, and update `/admin/users`**

1. In `labcloud/repo.py`:
   - Add `list_audit(conn: sqlite3.Connection, limit: int = 200) -> list[sqlite3.Row]`.
2. In `labcloud/web/app.py`:
   - Include `"id": row["id"]` and `"must_change_password": bool(row["must_change_password"])` in the `admin_users` template context.
   - Add `@app.get("/admin/audit")` guarded by `Depends(admin_required)` that renders `admin_audit.html` with the formatted rows from `repo.list_audit(conn, 200)`.
3. Update `labcloud/web/templates/admin_users.html` to show the `Password status` column (`Must change` vs `Active`) and reset form; create `labcloud/web/templates/admin_audit.html`; add `<a href="/admin/audit">Audit</a>` for admins in `labcloud/web/templates/base.html`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd ~/programming/project/LabCloud && .venv/bin/pytest tests/test_web_machines.py tests/test_web_auth.py -q && .venv/bin/pytest -q`
Expected: PASS across both files and the full suite.

- [ ] **Step 5: Commit**

```bash
git add labcloud/repo.py labcloud/web/app.py labcloud/web/templates/admin_users.html labcloud/web/templates/admin_audit.html labcloud/web/templates/base.html tests/test_web_machines.py tests/test_web_auth.py
git commit -m "feat: add admin audit tail and user password status view"
```

---

### Task 7: Machine detail SSH command and end-to-end audit coverage

**Files:**
- Modify: `labcloud/web/app.py`, `labcloud/web/templates/machine_detail.html`
- Test: `tests/test_web_machines.py`

**Interfaces:**
- Consumes: `Settings.ssh_host` from Task 1, `repo.list_audit` from Task 6.
- Produces:
  - On `GET /machines/{machine_id}`:
    - Target host is `host = settings.ssh_host or "localhost"`.
    - `ssh_command = f"ssh -i <your-key> {machine['ssh_user']}@{host} -p {machine['ssh_port']}"` when `machine["ssh_port"] is not None`, else `""`.
    - `ssh_host_warning: bool = not bool(settings.ssh_host)`. When true, `machine_detail.html` renders a warning: `"ssh_host is not configured; localhost only works on the host."`
  - Audit rows verified for `login`, `password_change`, `key_add`, `key_delete`, `create`, `delete`, and `console_open`.

- [ ] **Step 1: Write the failing tests in `tests/test_web_machines.py`**

```python
def test_machine_detail_ssh_command_uses_ssh_host_or_localhost_warning(
    settings, conn, seeded_user, machine_id
):
    from fastapi.testclient import TestClient

    # Default empty ssh_host -> localhost + host-only warning
    with TestClient(create_app(settings)) as c:
        login(c, "admin")
        html = c.get(f"/machines/{machine_id}").text
        assert "ssh -i &lt;your-key&gt; dev@localhost -p 2201" in html or (
            "ssh -i <your-key> dev@localhost -p 2201" in html
        )
        assert "only works on the host" in html

    # Configured ssh_host -> MagicDNS host, no localhost warning
    settings.ssh_host = "labcloud-laptop.tailnet.ts.net"
    with TestClient(create_app(settings)) as c:
        login(c, "admin")
        html = c.get(f"/machines/{machine_id}").text
        assert "dev@labcloud-laptop.tailnet.ts.net -p 2201" in html
        assert "only works on the host" not in html


def test_audit_records_login_password_key_machine_and_console_events(
    client, seeded_user, normal_user, conn
):
    from labcloud.repo import set_machine

    login(client, "alice")
    # 1. password_change
    client.post(
        "/account/password",
        data={
            "current_password": "test-pass",
            "new_password": "alice-new-password-123",
            "confirm_password": "alice-new-password-123",
            "csrf": csrf(client),
        },
    )
    # 2. key_add
    client.post(
        "/account/keys",
        data={"name": "k1", "pubkey": TEST_PUBKEY, "csrf": csrf(client)},
    )
    key_id = conn.execute(
        "SELECT id FROM ssh_keys WHERE user_id = ?", (normal_user,)
    ).fetchone()["id"]
    # 3. create
    r = client.post(
        "/machines",
        data={
            "name": "alice-vm",
            "size": "small",
            "key_ids": [str(key_id)],
            "csrf": csrf(client),
        },
        follow_redirects=False,
    )
    mid = int(r.headers["location"].rsplit("/", 1)[1])
    # 4. console_open
    set_machine(conn, mid, "running", 0, vnc_port=5907)
    assert client.get(f"/machines/{mid}/console").status_code == 200
    # 5. key_delete
    client.post(f"/account/keys/{key_id}/delete", data={"csrf": csrf(client)})
    # 6. delete
    client.post(f"/machines/{mid}/delete", data={"csrf": csrf(client)})

    actions = [
        row["action"]
        for row in conn.execute(
            "SELECT action FROM audit WHERE user_id = ? ORDER BY id", (normal_user,)
        ).fetchall()
    ]
    assert actions == [
        "login",
        "password_change",
        "key_add",
        "create",
        "console_open",
        "key_delete",
        "delete",
    ]
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd ~/programming/project/LabCloud && .venv/bin/pytest tests/test_web_machines.py -q`
Expected: FAIL (`"only works on the host"` not found, `dev@labcloud-laptop.tailnet.ts.net` not rendered).

- [ ] **Step 3: Implement `ssh_host` formatting and localhost fallback warning**

1. In `labcloud/web/app.py`:
   - In `machine_detail`, compute `ssh_host = settings.ssh_host or "localhost"`, build `ssh_command = f"ssh -i <your-key> {machine['ssh_user']}@{ssh_host} -p {machine['ssh_port']}"` when `machine["ssh_port"] is not None`, and pass `"ssh_host_warning": not bool(settings.ssh_host)` to `machine_detail.html`.
2. In `labcloud/web/templates/machine_detail.html`:
   - When `ssh_command` and `ssh_host_warning`, render `<p class="callout">ssh_host is not configured; this localhost command only works on the host.</p>`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd ~/programming/project/LabCloud && .venv/bin/pytest tests/test_web_machines.py -q && .venv/bin/pytest -q`
Expected: PASS across `tests/test_web_machines.py` and the full suite.

- [ ] **Step 5: Commit**

```bash
git add labcloud/web/app.py labcloud/web/templates/machine_detail.html tests/test_web_machines.py
git commit -m "feat: render configured ssh_host on machine detail with localhost warning"
```

---

### Task 8: SQLite backup script, systemd timer, installer and Phase 2 documentation

**Files:**
- Create: `scripts/backup.sh`, `systemd/labcloud-backup.service`, `systemd/labcloud-backup.timer`, `tests/test_backup.py`
- Modify: `scripts/install.sh`, `README.md`
- Test: `tests/test_backup.py`

**Interfaces:**
- Consumes: `[network] ssh_host` and `[network] cookie_secure` from Task 1.
- Produces:
  - `scripts/backup.sh`:
    - Configurable via env vars for testability without root: `LABCLOUD_DB_PATH` (default `/var/lib/labcloud/labcloud.db`), `LABCLOUD_CONFIG` (default `/etc/labcloud/config.toml`), `LABCLOUD_BACKUP_DIR` (default `/var/lib/labcloud/backups`), `LABCLOUD_BACKUP_RETENTION_DAYS` (default `7`), `LABCLOUD_PYTHON` (default `python3`).
    - Uses Python's `sqlite3.Connection.backup()` API (`src.backup(dst)`) into a temporary staging directory, copies `config.toml` when present, packages both into `$LABCLOUD_BACKUP_DIR/labcloud-backup-<UTC-timestamp>.tar.gz` with mode `0600`, and deletes `labcloud-backup-*.tar.gz` older than `$LABCLOUD_BACKUP_RETENTION_DAYS` days (`find "$BACKUP_DIR" -maxdepth 1 -name 'labcloud-backup-*.tar.gz' -type f -mtime +"$RETENTION_DAYS" -delete`).
  - `systemd/labcloud-backup.service` (`Type=oneshot`, `User=labcloud`, `Group=labcloud`, runs `/opt/labcloud/scripts/backup.sh`) and `systemd/labcloud-backup.timer` (`OnCalendar=daily`, `Persistent=true`).
  - `scripts/install.sh`:
    - Default `config.toml` template includes `[network]` with `ssh_host = ""` and `cookie_secure = false`.
    - `web.toml` generator copies `[network]` (`ssh_host` and `cookie_secure`) alongside `[db]` and `[web]`.
    - Creates `/var/lib/labcloud/backups` (`0750`, `labcloud:labcloud`), installs `labcloud-backup.service` and `labcloud-backup.timer`, enables `labcloud-backup.timer`, and prints Tailscale Serve + backup timer setup hints.
  - `README.md`:
    - Phase 2 section covering the two gate tests (WebSocket upgrade over `tailscale serve` and TCP connection to port `2201` from a tailnet peer + WSL `networkingMode=nat` verification), Tailscale install inside WSL, MagicDNS + HTTPS certificates, `tailscale serve --bg 8000`, tailnet ACL for admin + 2 invitees on TCP `443` and `2201-2299`, Windows `powercfg` sleep/lid settings, Windows Task Scheduler logon startup task, user onboarding order (confirm zero `test*` users in production DB before inviting), and backup/restore notes (database + config backed up daily; VM disks are not backed up).

- [ ] **Step 1: Write the failing test in `tests/test_backup.py`**

```python
import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path

from labcloud.db import connect, init_db
from labcloud.repo import create_user


def test_backup_script_uses_sqlite_backup_and_trims_old_archives(tmp_path):
    db_path = tmp_path / "labcloud.db"
    cfg_path = tmp_path / "config.toml"
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    cfg_path.write_text('[web]\nsession_secret = "s"\n', encoding="utf-8")
    conn = connect(db_path)
    init_db(conn)
    create_user(conn, "backup-alice", "hash-123")
    conn.close()

    # Plant an 8-day-old backup archive that retention should remove
    stale = backup_dir / "labcloud-backup-20200101T000000Z.tar.gz"
    stale.write_bytes(b"old")
    eight_days_ago = time.time() - (8 * 86400)
    os.utime(stale, (eight_days_ago, eight_days_ago))

    script = Path(__file__).resolve().parents[1] / "scripts" / "backup.sh"
    env = {
        **os.environ,
        "LABCLOUD_DB_PATH": str(db_path),
        "LABCLOUD_CONFIG": str(cfg_path),
        "LABCLOUD_BACKUP_DIR": str(backup_dir),
        "LABCLOUD_BACKUP_RETENTION_DAYS": "7",
        "LABCLOUD_PYTHON": sys.executable,
    }
    res = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, check=False
    )
    assert res.returncode == 0, res.stderr
    assert not stale.exists()

    archives = list(backup_dir.glob("labcloud-backup-*.tar.gz"))
    assert len(archives) == 1

    extract_dir = tmp_path / "restored"
    extract_dir.mkdir()
    with tarfile.open(archives[0], "r:gz") as tar:
        tar.extractall(extract_dir, filter="data")

    restored_db = extract_dir / "labcloud.db"
    assert (extract_dir / "config.toml").read_text(encoding="utf-8") == cfg_path.read_text(
        encoding="utf-8"
    )
    rconn = connect(restored_db)
    try:
        row = rconn.execute(
            "SELECT username FROM users WHERE username = 'backup-alice'"
        ).fetchone()
        assert row is not None and row["username"] == "backup-alice"
    finally:
        rconn.close()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd ~/programming/project/LabCloud && .venv/bin/pytest tests/test_backup.py -q`
Expected: FAIL (`scripts/backup.sh: No such file or directory`).

- [ ] **Step 3: Implement `scripts/backup.sh`, systemd units, `scripts/install.sh` updates and `README.md`**

1. Create `scripts/backup.sh` (`chmod +x`):
   - Use `set -euo pipefail` and `umask 077`.
   - Call `"$PYTHON" - "$DB_PATH" "$STAGE_DIR/labcloud.db"` running `src = sqlite3.connect(sys.argv[1]); dst = sqlite3.connect(sys.argv[2]); src.backup(dst); dst.close(); src.close()`.
   - Copy `$CONFIG_PATH` if it exists into `$STAGE_DIR/config.toml`.
   - Archive with `tar -C "$STAGE_DIR" -czf "$ARCHIVE" .` and prune archives with `find "$BACKUP_DIR" -maxdepth 1 -name 'labcloud-backup-*.tar.gz' -type f -mtime +"$RETENTION_DAYS" -delete`.
2. Create `systemd/labcloud-backup.service` and `systemd/labcloud-backup.timer`.
3. Update `scripts/install.sh` to include `[network]` in `config.toml` and `web.toml`, create `$DATA_DIR/backups`, install/enable `labcloud-backup.timer`, and print Tailscale Serve and backup timer instructions.
4. Update `README.md` with the Phase 2 gate checks, Tailscale WSL setup, ACL JSON example, Windows `powercfg` and Task Scheduler commands, user onboarding order (including `sqlite3 /var/lib/labcloud/labcloud.db "SELECT username FROM users;"` check for `test*` accounts), and daily backup documentation.

- [ ] **Step 4: Run tests and shell syntax check**

Run: `cd ~/programming/project/LabCloud && bash -n scripts/backup.sh scripts/install.sh && .venv/bin/pytest tests/test_backup.py -q && .venv/bin/pytest -q`
Expected: `bash -n` exits `0` with no output; `tests/test_backup.py` and the full test suite pass.

- [ ] **Step 5: Commit**

```bash
git add scripts/backup.sh scripts/install.sh systemd/labcloud-backup.service systemd/labcloud-backup.timer tests/test_backup.py README.md
git commit -m "feat: add SQLite backup script, systemd timer and phase 2 operations docs"
```
