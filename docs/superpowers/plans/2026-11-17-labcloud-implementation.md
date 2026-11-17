# LabCloud Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship phase 1 of LabCloud on the laptop: log in, create a hardened KVM VM in about a minute, SSH in, get Telegram alerts, delete it.

**Architecture:** One Python codebase, three processes. A FastAPI web app writes rows to SQLite. A provisioner claims jobs and drives libvirt as the only component with the libvirt socket. A poller SSHes into running VMs and sends deduplicated Telegram alerts.

**Tech Stack:** Python 3.12, FastAPI, Jinja2 + HTMX, SQLite (WAL), libvirt/QEMU/KVM, cloud-init NoCloud seed ISO, pytest.

**Spec:** `docs/superpowers/specs/2026-11-17-labcloud-design.md`

## Global Constraints

- Python 3.12. Ubuntu 24.04 on WSL2. `svm` and `/dev/kvm` required.
- SQLite in WAL mode. No Postgres, Redis, Node, Celery, Prometheus, or Grafana.
- Web app binds `127.0.0.1` only. No TLS in phase 1.
- Sizes: `small` 1 vCPU / 1024 MB / 10 GB, `medium` 2 / 2048 / 20, `large` 4 / 4096 / 40.
- Developer mode: vCPU 1-4, RAM 512-6144 MB, disk 8-40 GB, at most 8 extra ports.
- Quota: 2 machines per user (`creating`, `running`, `stopped`); global guest RAM 8192 MB (`creating`, `running`). Admin bypasses the per-user count only.
- SSH host ports 2201-2299, lowest free, unique. Guest port 22.
- Create timeout 120 s. Poll interval 60 s. Disk thresholds 85% warn, 92% critical. Failed logins: 5 in 10 min. Alert repeat 6 h.
- Paths: DB `/var/lib/labcloud/labcloud.db`, images `/var/lib/libvirt/images/labcloud`, config `/etc/labcloud/config.toml` (0600), management key `/etc/labcloud/ssh/management_ed25519` (0600).
- Never store or request a private key. Never accept raw libvirt XML or arbitrary cloud-init from the browser.
- The web process never reads the management key and never talks to libvirt.
- Unit tests use a `tmp_path` DB and fake driver/probe/notifier. No network in unit tests.
- Conventional commit per task.

## Review Focus

- **Odd public key paste** (comment, tabs, RSA, garbage): clear 400 message, correct `SHA256:` fingerprint, no shell interpolation.
- **VM never becomes ready**: 120 s timeout, domain destroyed, files removed, port freed, machine `failed` with a reason.
- **Port exhaustion or duplicate name**: explicit error, no orphan machine row, no job row.
- **Journal unreadable in guest**: failed-login check returns "unknown", no crash, no false alert.
- **Delete during a running create**: create completes then delete runs, or queued create is cancelled; no orphan domain, no leaked port after a provisioner restart.

---

### Task 1: Scaffold, settings, schema

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `labcloud/__init__.py`, `labcloud/config.py`, `labcloud/db.py`, `labcloud/log.py`, `labcloud/schema.sql`, `tests/conftest.py`, `tests/test_db.py`
- Modify: none

**Interfaces:**
- Produces: `Settings` dataclass fields exactly `db_path: Path`, `images_dir: Path`, `base_image: Path`, `management_key: Path`, `session_secret: str`, `telegram_bot_token: str | None`, `telegram_chat_id: str | None`, `ssh_port_start: int`, `ssh_port_end: int`, `guest_ram_budget_mb: int`, `per_user_limit: int`, `create_timeout_s: int`, `job_poll_interval_s: int`, `poll_interval_s: int`, `alert_repeat_s: int`.
- Produces: `load_settings(path: Path | None = None) -> Settings`, `connect(path: Path) -> sqlite3.Connection`, `init_db(conn: sqlite3.Connection) -> None`, `configure_logging(component: str) -> None`.
- Produces tables `users`, `machines`, `jobs`, `alerts`, `audit` from `labcloud/schema.sql`, matching the spec's Data model section, plus `machines.pubkey`, `machines.ssh_user`, `machines.autostart`, `machines.deleted_at`. `machines.ssh_port` is nullable, so freeing it sets `NULL`.

- [ ] **Step 1: Create the project skeleton and install dependencies**

Run:
```bash
git init
python3 -m venv .venv --system-site-packages
.venv/bin/pip install fastapi 'uvicorn[standard]' jinja2 python-multipart itsdangerous argon2-cffi httpx pytest
```
`--system-site-packages` lets the venv see apt's `python3-libvirt` installed in Task 15. `pyproject.toml` declares the same dependencies with `requires-python = ">=3.12"`, a setuptools build backend, packages `labcloud*`, and package data for `labcloud/schema.sql`, `labcloud/web/templates/*`, `labcloud/web/static/*`. `.gitignore` excludes `.venv/`, `__pycache__/`, `*.db*`, `.pytest_cache/`.

- [ ] **Step 2: Write the failing schema and settings tests**

```python
def test_init_db_creates_all_tables(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"users", "machines", "jobs", "alerts", "audit"} <= names
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"

def test_load_settings_from_toml(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('[db]\npath = "%s"\n[web]\nsession_secret = "x"\n' % (tmp_path / "l.db"))
    s = load_settings(cfg)
    assert s.db_path == tmp_path / "l.db"
    assert s.ssh_port_start == 2201 and s.guest_ram_budget_mb == 8192

def test_json_log_line_has_component_and_message():
    record = logging.LogRecord("labcloud", logging.INFO, __file__, 1, "job done", None, None)
    payload = json.loads(JsonFormatter("provisioner").format(record))
    assert payload == {"component": "provisioner", "level": "INFO", "message": "job done"}
```

- [ ] **Step 3: Run tests, expect failure**

Run: `.venv/bin/pytest tests/test_db.py -v`
Expected: FAIL, `ModuleNotFoundError: labcloud`.

- [ ] **Step 4: Implement settings, connection, schema**

`load_settings` reads TOML with `tomllib`, applies the exact defaults from Global Constraints, and raises `ValueError` if `session_secret` is empty. `connect` sets `row_factory`, `PRAGMA journal_mode=WAL`, `PRAGMA foreign_keys=ON`, `PRAGMA busy_timeout=5000`, and `isolation_level=None`. `schema.sql` uses `CREATE TABLE IF NOT EXISTS` and `UNIQUE` constraints: `users.username`, `machines(owner_id, name)`, `machines.ssh_port`, `alerts(machine_id, check, severity)`. Timestamps are Unix integers. `JsonFormatter(component)` is a `logging.Formatter` that emits one JSON object per line with `component`, `level`, `message`; `configure_logging` attaches it to the root logger at INFO.

Add tests/conftest.py fixtures now: `conn` (tmp DB + `init_db`), `settings` (tmp paths, secret `test-secret`), `user_id`, `admin_id`, `normal_user`, `machine_id` (owned by `user_id`), and `make_machine(conn, owner_id, name, size=SIZES["small"], bypass=False)` returning `(machine_id, job_id)`.

- [ ] **Step 5: Run tests, then commit**

Run: `.venv/bin/pytest tests/test_db.py -v` → PASS
```bash
git add pyproject.toml .gitignore labcloud tests
git commit -m "feat: scaffold LabCloud with settings and SQLite schema"
```

---

### Task 2: Input validation and SSH keys

**Files:**
- Create: `labcloud/validate.py`, `labcloud/keys.py`, `tests/test_validate.py`, `tests/test_keys.py`

**Interfaces:**
- Produces: `MachineSize(vcpu: int, ram_mb: int, disk_gb: int)`, `SIZES: dict[str, MachineSize]`.
- Produces: `resolve_size(name: str) -> MachineSize`, `validate_dev(vcpu: int, ram_mb: int, disk_gb: int, ports: list[int]) -> MachineSize`, `validate_machine_name(name: str) -> str`, `validate_username(name: str) -> str`, `parse_ports(text: str) -> list[int]`.
- Produces: `normalize_pubkey(text: str) -> tuple[str, str]` returning `(key_line, fingerprint)` where fingerprint is `SHA256:<base64-no-padding>`.

- [ ] **Step 1: Write the failing tests**

```python
def test_ed25519_key_fingerprint():
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJc1gIc1k8m0lF0bT7rN0mC1sQ7pQ8m7k9m0sQ7pQ8m7 alice@laptop"
    line, fp = normalize_pubkey(key)
    assert line.startswith("ssh-ed25519 AAAAC3Nza")
    assert fp.startswith("SHA256:") and len(fp) > 12

@pytest.mark.parametrize("bad", ["", "ssh-rsa not-base64", "hello world", "ssh-rsa AAAA"])
def test_bad_keys_rejected(bad):
    with pytest.raises(ValueError):
        normalize_pubkey(bad)

def test_dev_limits():
    with pytest.raises(ValueError):
        validate_dev(8, 1024, 10, [])
    assert validate_dev(2, 1536, 12, []).ram_mb == 1536

def test_ports_parse_and_limits():
    assert parse_ports("443, 8080,443") == [443, 8080]
    with pytest.raises(ValueError):
        parse_ports("22," + ",".join(str(p) for p in range(5000, 5010)))
```

- [ ] **Step 2: Run tests, expect failure**

Run: `.venv/bin/pytest tests/test_validate.py tests/test_keys.py -v`
Expected: FAIL, import error.

- [ ] **Step 3: Implement validation and key parsing**

Use stdlib `base64` and `hashlib` for the fingerprint, and plain regex for names (`[a-z][a-z0-9-]{2,31}`, reserved names `root`, `labcloud` rejected for usernames only; `admin` is a valid account name). Strict key parsing: split into type, base64 body, optional comment; accept `ssh-ed25519`, `ssh-rsa`, `ecdsa-sha2-nistp256`; decode with `base64.b64decode(validate=True)`; reject control characters and newlines. Ports: split on commas, strip, dedupe preserving order, each 1-65535, max 8. Sizes are the exact Global Constraints values.

- [ ] **Step 4: Run tests, then commit**

Run: `.venv/bin/pytest tests/test_validate.py tests/test_keys.py -v` → PASS
```bash
git add labcloud/validate.py labcloud/keys.py tests
git commit -m "feat: validate machine input and SSH public keys"
```

---

### Task 3: Passwords, sessions, CSRF, login limiter

**Files:**
- Create: `labcloud/security.py`, `tests/test_security.py`

**Interfaces:**
- Produces: `hash_password(password: str) -> str`, `verify_password(password: str, password_hash: str) -> bool`, `new_csrf_token() -> str`, `encode_session(secret: str, user_id: int, csrf: str, now: int | None = None) -> str`, `decode_session(secret: str, token: str, max_age_s: int = 86400, now: int | None = None) -> dict | None`, `class LoginLimiter` with `allow(key: str, now: int) -> bool`, `fail(key: str, now: int) -> None`, `reset(key: str) -> None`.

- [ ] **Step 1: Write the failing tests**

```python
def test_password_roundtrip():
    h = hash_password("hunter2")
    assert h != "hunter2" and verify_password("hunter2", h)
    assert not verify_password("wrong", h)

def test_session_roundtrip_and_expiry():
    t = encode_session("secret", 7, "csrf", now=1000)
    assert decode_session("secret", t, now=1001) == {"uid": 7, "csrf": "csrf"}
    assert decode_session("secret", t, now=1000 + 86401) is None
    assert decode_session("other", t, now=1001) is None

def test_limiter_blocks_after_five_failures():
    lim = LoginLimiter()
    for _ in range(5):
        lim.fail("1.2.3.4:admin", 100); assert lim.allow("1.2.3.4:admin", 100)
    assert not lim.allow("1.2.3.4:admin", 100)
    assert lim.allow("1.2.3.4:admin", 100 + 301)
```

- [ ] **Step 2: Run tests, expect failure**

Run: `.venv/bin/pytest tests/test_security.py -v` → FAIL

- [ ] **Step 3: Implement with argon2id and itsdangerous**

`hash_password` uses `argon2.PasswordHasher()`. `encode_session`/`decode_session` use `itsdangerous.URLSafeTimedSerializer(secret, salt="labcloud-session")`; decode catches `BadSignature`/`SignatureExpired` and returns `None`. Limiter keeps `dict[str, list[int]]` of failure timestamps in the last 300 s; `allow` returns `len < 5`, `fail` appends, `reset` pops.

- [ ] **Step 4: Run tests, then commit**

Run: `.venv/bin/pytest tests/test_security.py -v` → PASS
```bash
git add labcloud/security.py tests/test_security.py
git commit -m "feat: add password hashing, signed sessions, CSRF and login limits"
```

---

### Task 4: Repository, quota, ports, job claim

**Files:**
- Create: `labcloud/repo.py`, `tests/test_repo.py`

**Interfaces:**
- Produces exceptions `QuotaExceeded`, `DuplicateMachineName`, `NoFreePort`, `NotFound`, `Forbidden`.
- Produces: `create_user(conn, username, password_hash, role="user", now=None) -> int`, `get_user_by_username(conn, username) -> sqlite3.Row | None`, `get_user(conn, user_id) -> sqlite3.Row | None`, `list_users(conn) -> list[sqlite3.Row]`.
- Produces: `Limits(per_user_limit: int, ram_budget_mb: int, port_start: int, port_end: int)`; `create_machine(conn, *, owner_id: int, name: str, size: MachineSize, pubkey: str, fingerprint: str, ports: list[int], ssh_user: str, now: int, bypass_user_limit: bool = False, limits: Limits | None = None) -> tuple[int, int]` returning `(machine_id, job_id)`.
- Produces: `get_machine(conn, machine_id) -> sqlite3.Row | None`, `list_machines(conn, owner_id: int | None, include_deleted: bool = False)`, `set_machine(conn, machine_id, state, now, **fields) -> None`, `free_port(conn, machine_id) -> None`, `request_delete(conn, machine_id, user_id, is_admin, now) -> int`, `claim_next_job(conn, now, lease_s=300) -> sqlite3.Row | None`, `finish_job(conn, job_id, state, now, error=None) -> None`, `reclaim_stale_jobs(conn, now, lease_s=300) -> list[sqlite3.Row]`.
- Produces: `machine_count_for_user(conn, owner_id) -> int`, `reserved_ram_mb(conn) -> int`, `add_audit(conn, user_id, action, machine_id=None, now=None) -> None`.

- [ ] **Step 1: Write the failing tests**

```python
def test_quota_counts_only_active_states(conn, user_id):
    m1, _ = make_machine(conn, user_id, "a")
    m2, _ = make_machine(conn, user_id, "b")
    set_machine(conn, m1, "failed", now=1)
    m3, _ = make_machine(conn, user_id, "c")          # failed row freed a slot
    with pytest.raises(QuotaExceeded):
        make_machine(conn, user_id, "d")

def test_global_ram_budget_ignores_user_bypass(conn, admin_id):
    make_machine(conn, admin_id, "a", size=SIZES["large"], bypass=True)
    make_machine(conn, admin_id, "b", size=SIZES["large"], bypass=True)
    with pytest.raises(QuotaExceeded):
        make_machine(conn, admin_id, "c", size=SIZES["small"], bypass=True)

def test_lowest_free_port_and_duplicate_name(conn, user_id):
    a = make_machine(conn, user_id, "a")
    b = make_machine(conn, user_id, "b")
    assert (a_row["ssh_port"], b_row["ssh_port"]) == (2201, 2202)
    with pytest.raises(DuplicateMachineName):
        make_machine(conn, user_id, "a")

def test_failed_insert_leaves_no_machine_or_job(conn, user_id):
    make_machine(conn, user_id, "a", size=SIZES["large"])
    make_machine(conn, user_id, "b", size=SIZES["large"])
    with pytest.raises(QuotaExceeded):
        make_machine(conn, user_id, "x", size=SIZES["small"])
    assert conn.execute("SELECT COUNT(*) FROM machines").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2
```

- [ ] **Step 2: Run tests, expect failure**

Run: `.venv/bin/pytest tests/test_repo.py -v` → FAIL

- [ ] **Step 3: Implement the transaction**

`create_machine` runs `BEGIN IMMEDIATE`; checks duplicate name, per-user count (unless bypass), global RAM (always), picks the lowest unused port in `[ssh_port_start, ssh_port_end]` from `labcloud.config`-supplied constants 2201/2299; inserts machine with `domain_uuid = str(uuid.uuid4())`, `state='creating'`, `autostart=1`, JSON ports; inserts a `create` job; commits. Any exception rolls back and re-raises. Quota states are `('creating','running','stopped')`; RAM states `('creating','running')`.

`request_delete` requires owner or admin, inserts a `delete` job, sets `state='deleting'`. `add_audit` inserts one row with action `login`, `create` or `delete`. `claim_next_job` uses:
```sql
UPDATE jobs SET state='running', locked_at=?, started_at=COALESCE(started_at, ?), attempts=attempts+1
WHERE id = (SELECT id FROM jobs WHERE state='queued' ORDER BY id LIMIT 1)
RETURNING *
```
No row means `None`. `reclaim_stale_jobs` returns `running` rows with `locked_at < now - lease_s` and does not change state.

- [ ] **Step 4: Run tests, then commit**

Run: `.venv/bin/pytest tests/test_repo.py -v` → PASS
```bash
git add labcloud/repo.py tests/test_repo.py
git commit -m "feat: add machine repository with quotas, port allocation and job queue"
```

---

### Task 5: Cloud-init, seed ISO, storage

**Files:**
- Create: `labcloud/cloudinit.py`, `labcloud/storage.py`, `tests/test_cloudinit.py`, `tests/test_storage.py`

**Interfaces:**
- Produces: `render_user_data(*, hostname: str, ssh_user: str, pubkey: str, management_pubkey: str, ports: list[int], ready_path: str = "/var/lib/labcloud/ready") -> str`, `render_meta_data(*, instance_id: str, hostname: str) -> str`, `build_seed_iso(user_data: str, meta_data: str, out_path: Path) -> None`.
- Produces: `create_overlay(base_image: Path, overlay: Path, disk_gb: int) -> None`, `remove_files(*paths: Path) -> None`.

- [ ] **Step 1: Write the failing tests**

```python
def test_user_data_hardening_and_keys():
    ud = render_user_data(hostname="alice-01", ssh_user="alice",
                          pubkey="ssh-ed25519 AAAA alice", management_pubkey="ssh-ed25519 BBBB lab",
                          ports=[22, 443])
    assert "ssh_authorized_keys" in ud and "AAAA alice" in ud and "BBBB lab" in ud
    assert "PasswordAuthentication no" in ud
    assert "PermitRootLogin prohibit-password" in ud
    assert "ufw allow 22/tcp" in ud and "ufw allow 443/tcp" in ud
    assert "ufw --force enable" in ud
    assert "unattended-upgrades" in ud
    assert "systemd-journal" in ud
    assert "/var/lib/labcloud/ready" in ud and "touch /var/lib/labcloud/ready" in ud

def test_overlay_command(monkeypatch):
    seen = {}
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: seen.update(args=args))
    create_overlay(Path("/base.img"), Path("/v.qcow2"), 20)
    assert seen["args"][:4] == ["qemu-img", "create", "-f", "qcow2"]
    assert "-b" in seen["args"] and "20G" in seen["args"]

def test_seed_iso_volid(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: seen.update(args=args))
    build_seed_iso("a", "b", tmp_path / "seed.iso")
    assert "-volid" in seen["args"] and "cidata" in seen["args"]
```

- [ ] **Step 2: Run tests, expect failure**

Run: `.venv/bin/pytest tests/test_cloudinit.py tests/test_storage.py -v` → FAIL

- [ ] **Step 3: Implement**

`render_user_data` emits `#cloud-config` YAML: `hostname`, `users` with `name: ssh_user`, `groups: [sudo, systemd-journal]`, `sudo: ALL=(ALL) NOPASSWD:ALL`, `ssh_authorized_keys: [pubkey, management_pubkey]`, `lock_passwd: true`; `ssh_pwauth: false`, `disable_root: true`; `write_files` for `/etc/ssh/sshd_config.d/99-labcloud.conf` containing `PasswordAuthentication no`, `KbdInteractiveAuthentication no`, `PermitRootLogin prohibit-password`; `runcmd` starts with `command -v ufw unattended-upgrade` so a missing hardening tool fails cloud-init instead of silently skipping, then `mkdir -p /var/lib/labcloud`, `ufw default deny incoming`, `ufw default allow outgoing`, `ufw allow <port>/tcp` for each port (always include 22), `ufw --force enable`, reloads ssh, enables `unattended-upgrade`, then `touch` the ready path. The Ubuntu 24.04 cloud image already ships `ufw` and `unattended-upgrades`; do not install packages at boot, it costs the minute. Use literal block style; do not interpolate unvalidated text.

`build_seed_iso` writes `user-data` and `meta-data` into a `tempfile.TemporaryDirectory`, then runs `["genisoimage","-output",str(out),"-volid","cidata","-joliet","-rock", user_data_file, meta_file]`. `create_overlay` runs `["qemu-img","create","-f","qcow2","-b",str(base),"-F","qcow2",str(overlay),f"{disk_gb}G"]`. `remove_files` unlinks each existing path, ignoring `FileNotFoundError`.

- [ ] **Step 4: Run tests, then commit**

Run: `.venv/bin/pytest tests/test_cloudinit.py tests/test_storage.py -v` → PASS
```bash
git add labcloud/cloudinit.py labcloud/storage.py tests
git commit -m "feat: render hardening cloud-init, seed ISO and qcow2 overlays"
```

---

### Task 6: Domain XML and libvirt driver

**Files:**
- Create: `labcloud/domainxml.py`, `labcloud/driver.py`, `labcloud/libvirt_driver.py`, `tests/test_domainxml.py`

**Interfaces:**
- Produces: `MachineSpec(uuid: str, name: str, vcpu: int, ram_mb: int, disk_gb: int, ssh_port: int, overlay_path: Path, seed_path: Path)`.
- Produces: `ProvisionerDriver` Protocol with `create(spec: MachineSpec) -> None`, `destroy(spec: MachineSpec) -> None`, `start(spec: MachineSpec) -> None`, `state(spec: MachineSpec) -> str` returning `running|stopped|missing|unknown`.
- Produces: `domain_xml(spec: MachineSpec) -> str`, `class LibvirtDriver` implementing the Protocol.

- [ ] **Step 1: Write the failing XML test**

```python
def test_domain_xml_has_size_disk_and_forwarded_ssh(tmp_path):
    spec = MachineSpec(uuid="11111111-1111-1111-1111-111111111111", name="alice-01",
                       vcpu=2, ram_mb=2048, disk_gb=20, ssh_port=2201,
                       overlay_path=tmp_path / "v.qcow2", seed_path=tmp_path / "s.iso")
    xml = domain_xml(spec)
    assert "<vcpu>2</vcpu>" in xml
    assert "<memory unit='MiB'>2048</memory>" in xml
    assert str(spec.overlay_path) in xml and str(spec.seed_path) in xml
    assert "type='user'" in xml
    assert "start='2201'" in xml and "to='22'" in xml
    assert "virtio" in xml
```

- [ ] **Step 2: Run test, expect failure**

Run: `.venv/bin/pytest tests/test_domainxml.py -v` → FAIL

- [ ] **Step 3: Implement XML, driver, lazy libvirt import**

`domain_xml` builds a domain with `<name>labcloud-<uuid></name>` (unique even when two owners choose the same machine name), `<title>` holding the escaped human name, `<uuid>`, memory MiB, vcpu, `type='kvm'`, disk `driver name='qemu' type='qcow2'` pointing at the overlay, a second read-only `cdrom` disk for the seed ISO, an interface `type='user'` with `<portForward address='0.0.0.0'><port start='<ssh_port>' to='22'/></portForward>`, and a serial console. Ubuntu 24.04 ships libvirt 10, which supports `portForward`; if define fails with an XML error, stop and implement the spec's NAT plus forwarder fallback rather than shipping a broken network. `LibvirtDriver.__init__` imports `libvirt` lazily and connects read-write. `create` defines the XML, calls `setAutostart(1)` and `create()`. `destroy` is idempotent: ignore "domain not found", `destroy()` then `undefineFlags(UNDEFINE_NVRAM | UNDEFINE_MANAGED_SAVE)`. `state` maps libvirt states to the four strings; a missing domain is `missing`, a libvirt error is `unknown`.

- [ ] **Step 4: Run test, then commit**

Run: `.venv/bin/pytest tests/test_domainxml.py -v` → PASS
```bash
git add labcloud/domainxml.py labcloud/driver.py labcloud/libvirt_driver.py tests/test_domainxml.py
git commit -m "feat: generate libvirt domain XML and add the libvirt driver"
```

---

### Task 7: Provisioner create, compensation, stale jobs

**Files:**
- Create: `labcloud/provisioner.py`, `tests/test_provisioner_create.py`, `tests/conftest.py` (add `FakeDriver`, `make_machine` helper)

**Interfaces:**
- Consumes: repo functions, `render_user_data`, `build_seed_iso`, `create_overlay`, `remove_files`, `MachineSpec`, `ProvisionerDriver`, `guest.wait_ready`.
- Produces: `Provisioner(conn, driver, settings, now=None, wait_ready=None)` with `run_once() -> bool`, `reconcile() -> None`, `run_forever() -> None`. `wait_ready` defaults to `guest.wait_ready` and owns its own timeout.
- Produces: module function `spec_from_row(row: sqlite3.Row, settings: Settings) -> MachineSpec` using `images_dir / f"{domain_uuid}.qcow2"` and `images_dir / f"{domain_uuid}-seed.iso"`.

- [ ] **Step 1: Write the failing create tests**

```python
def test_create_job_provisions_and_marks_running(conn, settings, user_id, fake_storage):
    machine_id, _ = make_machine(conn, user_id, "a")
    driver = FakeDriver()
    p = Provisioner(conn, driver, settings, wait_ready=lambda **kw: True)

    assert p.run_once() is True

    row = get_machine(conn, machine_id)
    assert row["state"] == "running"
    assert driver.created[0].ssh_port == 2201
    assert conn.execute("SELECT state FROM jobs").fetchone()[0] == "done"
    assert fake_storage["removed"] == []  # success removes nothing

def test_create_failure_cleans_up_and_marks_failed(conn, settings, user_id, fake_storage):
    machine_id, job_id = make_machine(conn, user_id, "a")
    driver = FakeDriver(fail_create=True)
    p = Provisioner(conn, driver, settings, wait_ready=lambda **kw: True)

    assert p.run_once() is True

    row = get_machine(conn, machine_id)
    job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    assert row["state"] == "failed" and "boom" in row["last_error"]
    assert job["state"] == "failed" and job["error"]
    assert row["ssh_port"] is None
    assert driver.destroyed  # compensation called
    assert fake_storage["removed"]  # overlay and seed cleaned

def test_create_timeout_fails_job(conn, settings, user_id, fake_storage):
    machine_id, _ = make_machine(conn, user_id, "a")
    p = Provisioner(conn, FakeDriver(), settings, wait_ready=lambda **kw: False)
    p.run_once()
    assert get_machine(conn, machine_id)["state"] == "failed"

def test_stale_create_job_is_compensated_not_retried(conn, settings, user_id, fake_storage):
    machine_id, job_id = make_machine(conn, user_id, "a")
    conn.execute("UPDATE jobs SET state='running', locked_at=0 WHERE id=?", (job_id,))
    p = Provisioner(conn, FakeDriver(), settings, now=lambda: 1000)
    p.reconcile()
    assert get_machine(conn, machine_id)["state"] == "failed"
    assert conn.execute("SELECT attempts FROM jobs WHERE id=?", (job_id,)).fetchone()[0] == 1
```

Add a `fake_storage` fixture to `tests/conftest.py` that monkeypatches `labcloud.provisioner.create_overlay`, `build_seed_iso` and `remove_files`, and records calls in `{"created": [], "removed": []}`. Unit tests never run `qemu-img` or `genisoimage`.

- [ ] **Step 2: Run tests, expect failure**

Run: `.venv/bin/pytest tests/test_provisioner_create.py -v` → FAIL

- [ ] **Step 3: Implement create path**

`run_once` claims one job; `None` returns `False`. For `create`: load machine, build spec, `create_overlay`, render meta/user-data, `build_seed_iso`, `driver.create`, then `wait_ready(settings.management_key, row["ssh_user"], row["ssh_port"], settings.create_timeout_s)`. On success `set_machine(..., "running")` and `finish_job(..., "done")`. On any exception: best-effort `driver.destroy`, `remove_files(overlay, seed)`, `free_port`, `set_machine(..., "failed", last_error=str(e))`, `finish_job(..., "failed", error=str(e))`; never re-raise out of `run_once` for a job error. `reconcile()` first calls `reclaim_stale_jobs`; a stale `create` is failed and compensated the same way without a driver wait.

- [ ] **Step 4: Run tests, then commit**

Run: `.venv/bin/pytest tests/test_provisioner_create.py -v` → PASS
```bash
git add labcloud/provisioner.py tests
git commit -m "feat: provision machines from queued jobs with full failure compensation"
```

---

### Task 8: Provisioner delete and reconciliation

**Files:**
- Modify: `labcloud/provisioner.py`
- Create: `tests/test_provisioner_delete.py`

**Interfaces:**
- Produces: `Provisioner._delete_job(job, now) -> None` (internal), `Provisioner.reconcile()` extended to start stopped domains.
- Consumes: `driver.state`, `driver.start`, `driver.destroy`.

- [ ] **Step 1: Write the failing tests**

```python
def test_delete_removes_domain_files_port_and_row(conn, settings, user_id, fake_storage):
    machine_id, job_id = make_machine(conn, user_id, "a")
    conn.execute("UPDATE jobs SET state='done' WHERE id=?", (job_id,))
    set_machine(conn, machine_id, "running", now=1)
    request_delete(conn, machine_id, user_id, False, now=2)
    driver = FakeDriver()
    p = Provisioner(conn, driver, settings, wait_ready=lambda **kw: True)
    p.run_once()
    row = get_machine(conn, machine_id)
    assert row["state"] == "deleted" and row["deleted_at"] is not None
    assert row["ssh_port"] is None
    assert driver.destroyed and fake_storage["removed"]

def test_delete_cancels_queued_create(conn, settings, user_id, fake_storage):
    machine_id, create_job = make_machine(conn, user_id, "a")
    request_delete(conn, machine_id, user_id, False, now=1)
    driver = FakeDriver()
    Provisioner(conn, driver, settings, wait_ready=lambda **kw: True).run_once()  # cancels create
    assert get_machine(conn, machine_id)["state"] == "deleting"
    Provisioner(conn, driver, settings, wait_ready=lambda **kw: True).run_once()  # delete runs
    assert get_machine(conn, machine_id)["state"] == "deleted"
    assert driver.created == []

def test_reconcile_starts_stopped_domain_after_reboot(conn, settings, user_id):
    machine_id, _ = make_machine(conn, user_id, "a")
    set_machine(conn, machine_id, "running", now=1)
    driver = FakeDriver(state="stopped")
    Provisioner(conn, driver, settings).reconcile()
    assert driver.started == 1
    assert get_machine(conn, machine_id)["state"] == "running"

def test_reconcile_marks_stopped_when_start_fails(conn, settings, user_id):
    machine_id, _ = make_machine(conn, user_id, "a")
    set_machine(conn, machine_id, "running", now=1)
    driver = FakeDriver(state="stopped", fail_start=True)
    Provisioner(conn, driver, settings).reconcile()
    assert get_machine(conn, machine_id)["state"] == "stopped"
```

- [ ] **Step 2: Run tests, expect failure**

Run: `.venv/bin/pytest tests/test_provisioner_delete.py -v` → FAIL

- [ ] **Step 3: Implement delete and reconcile**

Delete: cancel any `queued` create job for the machine (state `cancelled`), remove files, `driver.destroy`, then `free_port`, `set_machine(state='deleted', deleted_at=now)`, `finish_job(done)`. A delete job accepts a machine in `deleting` or `running`, because a create that finishes after a delete request leaves the delete to clean up. On a driver error, leave `state='deleting'`, mark the job `queued` with `attempts` retained and `locked_at = now + 30 * attempts` so the retry respects a backoff; after `attempts >= 3`, set machine `failed` and job `failed`. `driver.state` is consulted only for `running` rows; `stopped` → `driver.start`; on success stay `running`; on error `stopped` + `last_error`. `missing` → `failed` + reason. `unknown` and a driver exception are transient: log and leave the machine `running`, holding no quota change.

- [ ] **Step 4: Run tests, then commit**

Run: `.venv/bin/pytest tests/test_provisioner_delete.py -v` → PASS
```bash
git add labcloud/provisioner.py tests/test_provisioner_delete.py
git commit -m "feat: delete machines safely and reconcile domains after reboot"
```

---

### Task 9: Guest SSH probe

**Files:**
- Create: `labcloud/guest.py`, `tests/test_guest.py`

**Interfaces:**
- Produces: `Probe(reachable: bool, disk_pct: int | None, sshd_active: bool | None, failed_logins: int | None, error: str | None)`.
- Produces: `ssh_run(key_path: Path, user: str, port: int, command: str, timeout_s: int = 10) -> tuple[int, str, str]`, `wait_ready(key_path: Path, user: str, port: int, timeout_s: int) -> bool`, `probe_machine(key_path: Path, user: str, port: int, timeout_s: int = 10) -> Probe`.

- [ ] **Step 1: Write the failing tests**

```python
def test_probe_parses_values(monkeypatch):
    monkeypatch.setattr(guest, "ssh_run", lambda *a, **k: (0, "DISK=87\nSSHD=active\nFAILS=6\n", ""))
    p = guest.probe_machine(Path("/k"), "alice", 2201)
    assert (p.reachable, p.disk_pct, p.sshd_active, p.failed_logins) == (True, 87, True, 6)

def test_probe_survives_missing_journal(monkeypatch):
    monkeypatch.setattr(guest, "ssh_run", lambda *a, **k: (0, "DISK=20\nSSHD=active\nFAILS=unknown\n", ""))
    p = guest.probe_machine(Path("/k"), "alice", 2201)
    assert p.failed_logins is None and p.reachable

def test_unreachable_probe(monkeypatch):
    monkeypatch.setattr(guest, "ssh_run", lambda *a, **k: (255, "", "Connection refused"))
    p = guest.probe_machine(Path("/k"), "alice", 2201)
    assert p.reachable is False and p.disk_pct is None and p.error

def test_ssh_options(monkeypatch):
    seen = {}
    class R:
        returncode = 0
        stdout = ""
        stderr = ""
    def fake_run(args, **kw):
        seen["args"] = args
        return R()
    monkeypatch.setattr(subprocess, "run", fake_run)
    guest.ssh_run(Path("/k"), "alice", 2201, "true")
    assert "BatchMode=yes" in seen["args"] and "StrictHostKeyChecking=no" in seen["args"]
    assert "UserKnownHostsFile=/dev/null" in seen["args"] and "ConnectTimeout=3" in seen["args"]
```

- [ ] **Step 2: Run tests, expect failure**

Run: `.venv/bin/pytest tests/test_guest.py -v` → FAIL

- [ ] **Step 3: Implement**

`ssh_run` runs `["ssh","-i",key,"-p",str(port),"-o","BatchMode=yes","-o","StrictHostKeyChecking=no","-o","UserKnownHostsFile=/dev/null","-o","ConnectTimeout=3",f"{user}@127.0.0.1",command]` and returns `(returncode, stdout, stderr)`. Ports and users are validated upstream; the only user text in the command is the fixed probe script. `probe_machine` runs one script printing `DISK=`, `SSHD=`, `FAILS=` lines: `df --output=pcent / | tail -1 | tr -dc '0-9'`; `systemctl is-active ssh 2>/dev/null || true`; `journalctl -u ssh --since '-10 min' --no-pager 2>/dev/null | grep -cE 'Failed publickey|Invalid user|Connection closed by authenticating user' || true`; map `unknown` or empty to `None`. `wait_ready` loops `ssh_run(..., f"test -f {ready_path}")` every 2 s until timeout, returns bool.

- [ ] **Step 4: Run tests, then commit**

Run: `.venv/bin/pytest tests/test_guest.py -v` → PASS
```bash
git add labcloud/guest.py tests/test_guest.py
git commit -m "feat: probe guests over SSH for disk, sshd and failed logins"
```

---

### Task 10: Alert evaluation, dedupe, escalation

**Files:**
- Create: `labcloud/alerts.py`, `tests/test_alerts.py`

**Interfaces:**
- Produces: `AlertEvent(machine_id: int, check: str, severity: str, detail: str, kind: str)` with `kind` in `fire|resolve`.
- Produces: `evaluate(conn, machine_id: int, probe: Probe, now: int, repeat_s: int = 21600) -> list[AlertEvent]`.
- Checks and severities: `reachable` critical, `sshd` critical, `disk` warning at 85-91 and critical at 92+, `auth` warning at 5+ failures.

- [ ] **Step 1: Write the failing tests**

```python
def test_first_firing_emits_once_then_dedupes(conn, user_id, machine_id):
    p = Probe(True, 90, True, 0, None)
    assert [e.kind for e in evaluate(conn, machine_id, p, now=100)] == ["fire"]
    assert evaluate(conn, machine_id, p, now=200) == []
    assert [e.kind for e in evaluate(conn, machine_id, p, now=100 + 21601)] == ["fire"]

def test_escalation_fires_immediately(conn, machine_id):
    evaluate(conn, machine_id, Probe(True, 90, True, 0, None), now=100)
    events = evaluate(conn, machine_id, Probe(True, 95, True, 0, None), now=101)
    # A severity change retires the old row silently; no false recovery message.
    assert [(e.kind, e.severity) for e in events] == [("fire", "critical")]

def test_recovery_sends_once(conn, machine_id):
    evaluate(conn, machine_id, Probe(True, 95, True, 0, None), now=100)
    events = evaluate(conn, machine_id, Probe(True, 20, True, 0, None), now=101)
    assert [(e.kind, e.severity) for e in events] == [("resolve", "critical")]

def test_unreachable_only_reports_reachable(conn, machine_id):
    events = evaluate(conn, machine_id, Probe(False, None, None, None, "refused"), now=100)
    assert [(e.check, e.kind) for e in events] == [("reachable", "fire")]

def test_unknown_failed_logins_neither_fires_nor_resolves(conn, machine_id):
    evaluate(conn, machine_id, Probe(True, 90, True, 5, None), now=100)
    assert evaluate(conn, machine_id, Probe(True, 90, True, None, None), now=200) == []
```

- [ ] **Step 2: Run tests, expect failure**

Run: `.venv/bin/pytest tests/test_alerts.py -v` → FAIL

- [ ] **Step 3: Implement condition mapping and state transitions**

Build `current: dict[check, tuple[severity, detail]]` from the probe: `reachable` when false; `sshd` when `sshd_active is False`; `disk` at thresholds; `auth` when `failed_logins is not None and >= 5`. When unreachable, only `reachable` is current. A check whose probe value is `None` (unknown, for example an unreadable journal) is skipped entirely: it neither fires nor resolves an existing alert, so a transient read failure cannot flap. Query firing rows for the machine; for a check in current with an existing firing row: same severity → fire only if `now - last_sent >= repeat_s`; different severity → resolve old (event) and insert/replace with the new severity (event). For a firing check absent from current, mark resolved and emit `resolve`. Insert/update rows with `first_seen`, `last_sent`, `resolved_at`. All in one transaction.

- [ ] **Step 4: Run tests, then commit**

Run: `.venv/bin/pytest tests/test_alerts.py -v` → PASS
```bash
git add labcloud/alerts.py tests/test_alerts.py
git commit -m "feat: evaluate alerts with dedupe, escalation and recovery"
```

---

### Task 11: Telegram sender and poller loop

**Files:**
- Create: `labcloud/telegram.py`, `labcloud/poller.py`, `tests/test_poller.py`

**Interfaces:**
- Produces: `send_telegram(settings: Settings, text: str) -> bool` (never raises).
- Produces: `Poller(conn, settings, probe=probe_machine, notifier=send_telegram, now=None)` with `run_once() -> int`, `run_forever() -> None`.
- Message format: `[LabCloud] <machine> <check>: <detail>` for fire, `[LabCloud] <machine> <check>: recovered` for resolve.

- [ ] **Step 1: Write the failing tests**

```python
def test_poller_probes_only_running_and_notifies(conn, settings, user_id):
    running, _ = make_machine(conn, user_id, "a"); set_machine(conn, running, "running", now=1)
    stopped, _ = make_machine(conn, user_id, "b"); set_machine(conn, stopped, "stopped", now=1)
    sent = []
    p = Poller(conn, settings, probe=lambda *a, **k: Probe(True, 95, True, 0, None),
               notifier=lambda s, text: sent.append(text) or True, now=lambda: 100)
    assert p.run_once() == 1
    assert any("disk" in t and "a" in t for t in sent)

def test_notifier_failure_does_not_crash(conn, settings, user_id):
    mid, _ = make_machine(conn, user_id, "a"); set_machine(conn, mid, "running", now=1)
    def boom(*a, **k): raise RuntimeError("telegram down")
    Poller(conn, settings, probe=lambda *a, **k: Probe(False, None, None, None, "x"),
           notifier=boom, now=lambda: 100).run_once()
```

- [ ] **Step 2: Run tests, expect failure**

Run: `.venv/bin/pytest tests/test_poller.py -v` → FAIL

- [ ] **Step 3: Implement**

`send_telegram` returns `False` and logs when token/chat id are missing; posts `{"chat_id":..., "text":...}` to `https://api.telegram.org/bot<token>/sendMessage` with `httpx.post(..., timeout=10)`, returns `response.json().get("ok") is True`, catches all exceptions. Log `telegram sent` on success and `telegram failed` with the error otherwise, so the e2e script can assert delivery. `Poller.run_once` selects `running` machines, calls `probe(settings.management_key, row["ssh_user"], row["ssh_port"])`, then `evaluate`, then sends each event wrapped in try/except; returns count checked. `run_forever` loops with `time.sleep(settings.poll_interval_s)`; reconciliation is not the poller's job.

- [ ] **Step 4: Run tests, then commit**

Run: `.venv/bin/pytest tests/test_poller.py -v` → PASS
```bash
git add labcloud/telegram.py labcloud/poller.py tests/test_poller.py
git commit -m "feat: poll running machines and send Telegram alerts"
```

---

### Task 12: Web app authentication and layout

**Files:**
- Create: `labcloud/web/__init__.py`, `labcloud/web/app.py`, `labcloud/web/templates/base.html`, `labcloud/web/templates/login.html`, `labcloud/web/static/app.css`, `tests/test_web_auth.py`

**Interfaces:**
- Produces: `create_app(settings: Settings | None = None) -> FastAPI` (default loads settings from `LABCLOUD_CONFIG` or `/etc/labcloud/config.toml`); session cookie name `labcloud_session`; attribute `request.state.user: sqlite3.Row | None`, `request.state.csrf: str`.
- Produces helpers `login_required`, `admin_required`, `verify_csrf` usable as FastAPI dependencies.
- Routes: `GET /login`, `POST /login`, `POST /logout`, `GET /` (redirect to `/machines`).

- [ ] **Step 1: Write the failing tests**

```python
def test_root_redirects_to_login(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"

def test_login_sets_cookie_and_logout_clears(client, seeded_user):
    r = client.post("/login", data={"username": "admin", "password": "test-pass"}, follow_redirects=False)
    assert r.status_code == 303 and "labcloud_session" in r.cookies
    assert client.get("/machines").status_code == 200
    client.post("/logout")
    assert client.get("/machines", follow_redirects=False).status_code == 303

def test_bad_password_and_rate_limit(client, seeded_user):
    for _ in range(5):
        assert client.post("/login", data={"username": "admin", "password": "bad"}).status_code == 401
    r = client.post("/login", data={"username": "admin", "password": "test-pass"})
    assert r.status_code == 429

def test_admin_page_forbidden_for_user(client, seeded_user, normal_user):
    login(client, normal_user)
    assert client.get("/admin/users").status_code == 403
```

- [ ] **Step 2: Run tests, expect failure**

Run: `.venv/bin/pytest tests/test_web_auth.py -v` → FAIL

- [ ] **Step 3: Implement**

`create_app` mounts `/static`, sets `Jinja2Templates("labcloud/web/templates")`, adds middleware that decodes the session cookie into `request.state.user` (DB lookup) and `request.state.csrf`; on `/login` POST it rate-limits by `f"{client_ip}:{username}"`, verifies argon2, resets the limiter on success, writes `add_audit(conn, user_id, "login")`, and sets the cookie (`httponly=True`, `samesite="lax"`, `secure=False`). Invalid login re-renders `login.html` with `401`. `verify_csrf` compares `request.state.csrf` with the form field `csrf` and raises `HTTPException(400)`. Base template shows nav (`Machines`, admin-only `Users`), flash message block, and the logged-in username. Minimal CSS in `app.css`; no icon fonts, no emoji.

Test fixtures for this and Task 13: `client(settings, conn)` builds `TestClient(create_app(settings))`; `seeded_user` inserts `admin` with `hash_password("test-pass")`; `normal_user` inserts `alice` with role `user`; `login(client, username, password="test-pass")` posts the form; `csrf(client)` calls `GET /machines/new` and extracts the token. Tests use the shared `conn` fixture, which points at `settings.db_path`, because the app opens its own connections.

- [ ] **Step 4: Run tests, then commit**

Run: `.venv/bin/pytest tests/test_web_auth.py -v` → PASS
```bash
git add labcloud/web tests
git commit -m "feat: add web login, sessions, CSRF and shared layout"
```

---

### Task 13: Machine pages, create form, delete, key preview

**Files:**
- Create: `labcloud/web/templates/machines.html`, `machine_detail.html`, `machine_new.html`, `_status.html`, `admin_users.html`, `tests/test_web_machines.py`
- Modify: `labcloud/web/app.py`

**Interfaces:**
- Routes: `GET /machines`, `GET /machines/new`, `POST /machines`, `GET /machines/{id}`, `GET /machines/{id}/status`, `POST /machines/{id}/delete`, `POST /keys/preview`, `GET /admin/users`.
- Produces `size_options() -> dict[str, MachineSize]` re-exported from `validate`.
- Behavior: users see only their machines; admin sees all. Cross-user detail returns 404. Create errors render the form with `400` and the message. Key preview returns the fingerprint or an error span. Delete POST is CSRF-checked and redirects to the list. Create and delete call `add_audit`.

- [ ] **Step 1: Write the failing tests**

```python
def test_create_machine_from_form(client, seeded_user):
    login(client, seeded_user)
    r = client.post("/machines", data={"name": "lab-01", "size": "small",
                                       "pubkey": TEST_PUBKEY, "csrf": csrf(client)},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/machines/")
    page = client.get(r.headers["location"])
    assert "creating" in page.text and "2201" in page.text

def test_other_user_cannot_see_machine(client, seeded_user, normal_user, machine_id):
    login(client, normal_user)
    assert client.get(f"/machines/{machine_id}").status_code == 404

def test_dev_mode_rejects_oversized_ram(client, seeded_user):
    login(client, seeded_user)
    r = client.post("/machines", data={"name": "big", "dev_mode": "1", "vcpu": "9",
                                       "ram_mb": "1024", "disk_gb": "10",
                                       "pubkey": TEST_PUBKEY, "csrf": csrf(client)})
    assert r.status_code == 400 and "vCPU" in r.text

def test_delete_requires_csrf_and_queues_job(client, seeded_user, machine_id, conn):
    login(client, seeded_user)
    assert client.post(f"/machines/{machine_id}/delete").status_code == 400
    r = client.post(f"/machines/{machine_id}/delete", data={"csrf": csrf(client)})
    assert r.status_code == 303
    assert get_machine(conn, machine_id)["state"] == "deleting"
    assert conn.execute("SELECT action FROM audit ORDER BY id DESC").fetchone()[0] == "delete"

def test_key_preview(client, seeded_user):
    login(client, seeded_user)
    r = client.post("/keys/preview", data={"pubkey": TEST_PUBKEY, "csrf": csrf(client)})
    assert r.status_code == 200 and "SHA256:" in r.text
```

- [ ] **Step 2: Run tests, expect failure**

Run: `.venv/bin/pytest tests/test_web_machines.py -v` → FAIL

- [ ] **Step 3: Implement pages and handlers**

List: name, state badge, size, SSH port, created time, owner column for admin. Detail: state, SSH command `ssh -i <your-key> <ssh_user>@localhost -p <port>`, fingerprint, ports, last error, delete form, alert list; while `creating` or `deleting`, `_status.html` polls `/machines/{id}/status` every 2 s with HTMX `hx-trigger="every 2s"` and `hx-swap="outerHTML"`. New form: size radio, developer-mode checkbox toggling numeric fields with a small inline script (no framework), key textarea with HTMX preview on `change, delay:400ms` and `hx-include="[name='csrf'],[name='pubkey']"`, ports comma field. POST validates through `validate.py`, stores through `repo.create_machine`, maps `QuotaExceeded`/`DuplicateMachineName`/`NoFreePort` to a 400 message. Admin page lists username, role, machine count. No emoji.

- [ ] **Step 4: Run tests, then commit**

Run: `.venv/bin/pytest tests/test_web_machines.py -v` → PASS
```bash
git add labcloud/web tests/test_web_machines.py
git commit -m "feat: add machine list, create form, detail, delete and key preview"
```

---

### Task 14: CLI and seed users

**Files:**
- Create: `labcloud/cli.py`, `tests/test_cli.py`

**Interfaces:**
- Produces: `seed_admin(conn, username: str, password: str) -> int`, `seed_fake_users(conn, count: int, password: str = "labcloud-test") -> list[int]`.
- CLI: `python -m labcloud.cli init-db`, `seed-admin --username admin`, `seed-users --count 3`.
- `seed-admin` reads `LABCLOUD_ADMIN_PASSWORD`, else prompts with `getpass`; refuses a password shorter than 8. `seed-users` prints usernames and the shared test password.

- [ ] **Step 1: Write the failing tests**

```python
def test_seed_admin_has_admin_role(conn, monkeypatch):
    uid = seed_admin(conn, "admin", "correct-horse")
    row = get_user(conn, uid)
    assert row["role"] == "admin" and verify_password("correct-horse", row["password_hash"])

def test_seed_fake_users_are_distinct_and_verified(conn):
    ids = seed_fake_users(conn, 3)
    assert len(set(ids)) == 3
    assert all(verify_password("labcloud-test", get_user(conn, i)["password_hash"]) for i in ids)

def test_seed_admin_rejects_short_password(conn):
    with pytest.raises(ValueError):
        seed_admin(conn, "admin", "short")
```

- [ ] **Step 2: Run tests, expect failure**

Run: `.venv/bin/pytest tests/test_cli.py -v` → FAIL

- [ ] **Step 3: Implement with argparse**

`main(argv=None)` builds an `argparse` parser with the three subcommands, loads settings from `LABCLOUD_CONFIG` or `/etc/labcloud/config.toml`, connects, runs `init_db` first, and prints the created usernames. Fake usernames `test1..testN`; skip or fail on duplicates with a clear message.

- [ ] **Step 4: Run tests, then commit**

Run: `.venv/bin/pytest tests/test_cli.py -v` → PASS
```bash
git add labcloud/cli.py tests/test_cli.py
git commit -m "feat: add CLI for schema init and seeded admin and test users"
```

---

### Task 15: Install script, systemd units, README

**Files:**
- Create: `scripts/install.sh`, `systemd/labcloud-web.service`, `systemd/labcloud-provisioner.service`, `systemd/labcloud-poller.service`, `README.md`
- Modify: none

**Interfaces:**
- `install.sh` runs as root, is idempotent, and exits non-zero with instructions when WSL RAM is below 8 GB.
- Units run as `labcloud-web` (web) and `labcloud` (provisioner, poller), `Restart=always`, `Environment=LABCLOUD_CONFIG=/etc/labcloud/config.toml`.

- [ ] **Step 1: Write the install script**

Order matters; follow it exactly:
1. Refuse if `id -u` is not 0. Read `MemTotal`; below 8 GB print the exact `.wslconfig` block (`[wsl2]`, `memory=10GB`) and exit 1 with "run wsl --shutdown, reopen WSL, rerun".
2. `apt-get update && apt-get install -y qemu-system-x86 qemu-utils libvirt-daemon-system libvirt-clients genisoimage python3-venv python3-libvirt`.
3. Create system users `labcloud` (no shell login needed, home `/var/lib/labcloud`) and `labcloud-web`; add `labcloud` to `libvirt`. Create dirs: `/var/lib/labcloud` 2770 `labcloud:labcloud`, `/etc/labcloud` 0750 `labcloud:labcloud`, `/etc/labcloud/ssh` 0700, `/var/lib/libvirt/images/labcloud` 2770 `labcloud:libvirt`.
4. Download `https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img` and `SHA256SUMS` to the images dir, verify with `sha256sum -c`, keep the `.img` as the read-only base.
5. Generate `/etc/labcloud/config.toml` if absent: DB path, image path, generated `session_secret` (`openssl rand -hex 32`), empty Telegram fields, defaults. `chmod 600`.
6. `ssh-keygen -t ed25519 -N "" -f /etc/labcloud/ssh/management_ed25519` if absent; `chown labcloud:labcloud` both halves.
7. Copy the repo to `/opt/labcloud` (`cp -a`, excluding `.git`), `chgrp -R labcloud` and `chmod -R g+rX` so the web user can read it. Build `/opt/labcloud/.venv` with `--system-site-packages`, `pip install -e /opt/labcloud`, run `/opt/labcloud/.venv/bin/python -m labcloud.cli init-db`; seed admin only when `LABCLOUD_ADMIN_PASSWORD` is set, and print how to run it otherwise.
8. Install the three unit files, `systemctl daemon-reload`, enable and restart `libvirtd`, `labcloud-provisioner`, `labcloud-poller`, `labcloud-web`.
9. Print the URL `http://127.0.0.1:8000`, the seeded admin hint, and the Telegram config keys.

- [ ] **Step 2: Write the unit files**

`labcloud-web.service`: `ExecStart=/opt/labcloud/.venv/bin/uvicorn labcloud.web.app:create_app --factory --host 127.0.0.1 --port 8000`, `User=labcloud-web`, `Group=labcloud`, `WorkingDirectory=/opt/labcloud`. Provisioner: `ExecStart=/opt/labcloud/.venv/bin/python -m labcloud.provisioner`, `User=labcloud`, `Group=labcloud`, `SupplementaryGroups=libvirt`. Poller: `ExecStart=/opt/labcloud/.venv/bin/python -m labcloud.poller`, `User=labcloud`, `Group=labcloud`. All `Restart=always`, `NoNewPrivileges=yes`, `ProtectSystem=full`, `ReadWritePaths=/var/lib/labcloud /var/lib/libvirt/images/labcloud`.

- [ ] **Step 3: Add entrypoints**

`labcloud/provisioner.py` and `labcloud/poller.py` get `if __name__ == "__main__":` blocks that call `configure_logging("provisioner"|"poller")`, load settings, connect, run reconcile once, and call `run_forever()`. The web entrypoint calls `configure_logging("web")` inside `create_app`.

- [ ] **Step 4: Write README**

Cover: what it does, the three processes, prerequisites (WSL RAM), install command, create/login flow, Telegram token setup (`@BotFather`, chat id via `getUpdates`), test commands, e2e script, known limits (one host, no snapshots, localhost only).

- [ ] **Step 5: Verify statically, then commit**

Run:
```bash
bash -n scripts/install.sh
systemd-analyze verify systemd/labcloud-web.service systemd/labcloud-provisioner.service systemd/labcloud-poller.service
```
Expected: no output from `bash -n`; `systemd-analyze` reports no errors (warnings about missing `/opt/labcloud` are acceptable before install). Full install is run by the user after the WSL memory change.

```bash
git add scripts systemd README.md labcloud/provisioner.py labcloud/poller.py
git commit -m "feat: add installer, systemd units and README"
```

---

### Task 16: End-to-end script on the real laptop

**Files:**
- Create: `scripts/e2e.sh`
- Modify: none

**Interfaces:**
- Prints `E2E PASS` as the last line only when every assertion holds; prints the failing check and exits non-zero otherwise.
- Uses a temporary key pair under `/tmp/labcloud-e2e`, cleans it up on exit, and leaves the created machine deleted.

- [ ] **Step 1: Write the script steps**

1. Check `systemctl is-active` for `libvirtd`, `labcloud-web`, `labcloud-provisioner`, `labcloud-poller`.
2. `ssh-keygen -t ed25519 -N "" -f /tmp/labcloud-e2e/key` if missing.
3. `curl -c jar -s -o /dev/null -w '%{http_code}'` for login; fail if 5xx.
4. POST login as admin with `LABCLOUD_ADMIN_PASSWORD`; expect 303.
5. GET `/machines/new`, extract `csrf` from the HTML with `grep -oP 'name="csrf" value="\K[^"]+'`.
6. POST `/machines` with `name=e2e-$(date +%s)`, `size=small`, the public key, and the CSRF token; expect 303; record the location.
7. Record start time; poll the location until it contains `running` or `failed`, max 150 s. Fail on `failed` or timeout; fail if elapsed > 120 s.
8. Extract port from the page; run `ssh -i /tmp/labcloud-e2e/key -p PORT -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null USER@127.0.0.1 'test -f /var/lib/labcloud/ready && df / && systemctl is-active ssh'`.
9. In the guest, assert hardening: `sudo sshd -T | grep -E '^(passwordauthentication no|permitrootlogin prohibit-password)$'`, `sudo ufw status | grep -q 'Status: active'`, `systemctl is-enabled unattended-upgrades`.
10. Fill the guest root filesystem to about 88% with `fallocate` (fall back to `dd`, guard free space), wait up to 180 s for a `disk` firing alert, remove the file, then wait for `resolved`. If Telegram is configured, assert a `telegram sent` log line after each transition.
11. Stop `ssh` in the guest, wait for a `reachable` firing alert, start `ssh`, then wait for `resolved`; assert `telegram sent` after each transition when configured.
12. Generate 5 failed logins from the host with a wrong key; wait up to 180 s for an `alerts` row `check='auth' AND state='firing'` via `python -c` against the DB. If Telegram is configured, assert `telegram sent`.
13. Delete through the web form with CSRF; expect 303; poll until state `deleted`; assert `ssh_port IS NULL` on the row and `virsh domstate <uuid>` reports "failed to get domain". The Windows-host SSH check is manual from a Windows terminal.

- [ ] **Step 2: Run it on the laptop**

Prerequisite: `.wslconfig` has `memory=10GB`, `wsl --shutdown` was run, `scripts/install.sh` completed, admin seeded.

Run: `bash scripts/e2e.sh`
Expected: `E2E PASS`. If create exceeds 120 s, inspect `journalctl -u labcloud-provisioner` for the phase that overran; do not raise the timeout without a reason.

- [ ] **Step 3: Commit**

```bash
git add scripts/e2e.sh
git commit -m "test: add real-VM end-to-end script for create, SSH, alerts and delete"
```

---

## Self-review notes

- Every spec section maps to a task: create (7, 13), secure (5), watch (9, 10, 11), multi-user (4, 12, 13, 14), install (15), e2e (16).
- Task 7's timeout test injects `wait_ready` returning `False`, so no test sleeps.
- `machines.ssh_port` is set to `NULL` by `free_port`; the unique constraint allows repeated `NULL` values.
- Port allocation and quota share one transaction, so a rollback cannot leak either.
