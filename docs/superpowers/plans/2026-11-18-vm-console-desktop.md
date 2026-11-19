# VM Console and Desktop Preset Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add an in-browser noVNC console and an optional prebuilt XFCE desktop size to LabCloud.

**Architecture:** FastAPI serves the noVNC page and assets, mints single-use console tokens, and proxies binary WebSocket frames to the machine's loopback VNC port. A prebuilt desktop qcow2 is offered as a new size when the provisioner marks it available in `app_meta`.

**Tech Stack:** Python 3.12, FastAPI/Starlette WebSocket, asyncio sockets, vendored noVNC, libvirt VNC, XFCE + lightdm image.

**Spec:** `docs/superpowers/specs/2026-11-18-vm-console-desktop-design.md`

## Global Constraints

- Python 3.12. Extend phase 1; keep its stack. No new service, no second port.
- Console page, noVNC assets and websocket all on `127.0.0.1:8000`.
- VNC stays on `127.0.0.1`. The browser never gets the VNC port.
- Tokens: random 32 bytes, SHA-256 at rest, 60 s expiry, single use, bound to machine and user.
- Owner or admin only; machine must be `running` with `vnc_port`.
- No clipboard exchange; hide the noVNC clipboard control.
- Desktop size: 2 vCPU / 4096 MB / 20 GB, image `desktop`.
- Desktop offered only when `app_meta.desktop_image_ready == "1"`.
- Default image remains headless; SSH stays key-only.
- No emoji or icons. No CDN assets.
- Unit tests use tmp DB and fakes; no real libvirt, no network.

## Review Focus

- Expired or reused token: websocket closes with 4401, no VNC connection made.
- Non-owner console request: 404, no token row.
- VNC port missing or machine stopped: 409, no websocket.
- Websocket proxy half-close: both sockets close, no task leak.
- Desktop image disappears after machines were created: new size hidden, existing machines still boot or fail with a clear message.
- NoVNC page on a non-running machine: clear error, no blank canvas.

---

### Task 1: Schema, settings, migrations

**Files:**
- Modify: `labcloud/schema.sql`, `labcloud/db.py`, `labcloud/config.py`
- Test: `tests/test_db.py`

**Interfaces:**
- Adds columns `machines.image TEXT NOT NULL DEFAULT 'base'`, `machines.vnc_port INTEGER`.
- Adds tables `console_tokens(id, token_hash UNIQUE, machine_id, user_id, created_at, expires_at, used_at)` and `app_meta(key PRIMARY KEY, value)`.
- Adds `Settings.desktop_base: Path`, loaded from `[images] desktop`, default `images_dir / "noble-desktop.qcow2"`.
- Adds `migrate(conn)` called by `init_db`, using `PRAGMA table_info` before `ALTER TABLE`.

- [ ] **Step 1: Write failing tests**

```python
def test_migration_adds_console_columns(tmp_path):
    conn = connect(tmp_path / "old.db")
    conn.execute("CREATE TABLE machines (id INTEGER PRIMARY KEY, name TEXT)")
    init_db(conn)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(machines)")}
    assert {"image", "vnc_port"} <= cols
    assert conn.execute("PRAGMA table_info(console_tokens)").fetchall()
    assert conn.execute("PRAGMA table_info(app_meta)").fetchall()

def test_desktop_base_default(tmp_path):
    s = load_settings(write_config(tmp_path))
    assert s.desktop_base == s.images_dir / "noble-desktop.qcow2"
```

Add a `write_config(tmp_path)` helper to `tests/conftest.py` that writes the minimal TOML used by settings tests.

- [ ] **Step 2: Run tests, expect failure**

Run: `.venv/bin/pytest tests/test_db.py -v`
Expected: FAIL, missing columns/settings.

- [ ] **Step 3: Implement schema, migration, setting**

`migrate` runs after `executescript(schema.sql)`: add missing machine columns with defaults, then `CREATE TABLE IF NOT EXISTS` for the new tables and the expiry index. Parse `[images] desktop` with `Path`, defaulting under `images_dir`.

- [ ] **Step 4: Run and commit**

Run: `.venv/bin/pytest tests/test_db.py -v` → PASS
```bash
git add labcloud/schema.sql labcloud/db.py labcloud/config.py tests/test_db.py
git commit -m "feat: add console schema, migration and desktop image setting"
```

---

### Task 2: Repository image, meta and console tokens

**Files:**
- Modify: `labcloud/repo.py`
- Test: `tests/test_repo.py`, new `tests/test_console_tokens.py`

**Interfaces:**
- `create_machine(..., image: str = "base")` stores `image` (`base|desktop`).
- `get_meta(conn, key) -> str | None`, `set_meta(conn, key, value)`.
- `create_console_token(conn, *, machine_id, user_id, now, ttl_s=60) -> str` returns the plaintext token.
- `consume_console_token(conn, token, machine_id, user_id, now) -> bool`; atomic update of `used_at`, expiry check, hash comparison.
- Token hash: `hashlib.sha256(token.encode()).hexdigest()`.

- [ ] **Step 1: Write failing tests**

```python
def test_console_token_single_use(conn, user_id, machine_id):
    token = create_console_token(conn, machine_id=machine_id, user_id=user_id, now=100)
    assert consume_console_token(conn, token, machine_id, user_id, now=101)
    assert not consume_console_token(conn, token, machine_id, user_id, now=102)

def test_console_token_expiry_and_binding(conn, user_id, machine_id):
    token = create_console_token(conn, machine_id=machine_id, user_id=user_id, now=100)
    assert not consume_console_token(conn, token, machine_id, user_id, now=161)
    assert not consume_console_token(conn, token, machine_id, 999, now=101)

def test_nothing_plaintext_stored(conn, user_id, machine_id):
    token = create_console_token(conn, machine_id=machine_id, user_id=user_id, now=100)
    row = conn.execute("SELECT token_hash FROM console_tokens").fetchone()
    assert row["token_hash"] != token and len(row["token_hash"]) == 64

def test_machine_image_defaults_to_base(conn, user_id):
    mid, _ = make_machine(conn, user_id, "web-1")
    assert get_machine(conn, mid)["image"] == "base"
```

- [ ] **Step 2: Run, expect failure**

Run: `.venv/bin/pytest tests/test_repo.py tests/test_console_tokens.py -v` → FAIL

- [ ] **Step 3: Implement**

Add `image` to the insert and `MachineSize` path unchanged. `consume_console_token`:
```sql
UPDATE console_tokens SET used_at=?
WHERE token_hash=? AND machine_id=? AND user_id=? AND used_at IS NULL AND expires_at>?
RETURNING id
```
`fetchone() is not None`.

- [ ] **Step 4: Run and commit**

Run: `.venv/bin/pytest tests/test_repo.py tests/test_console_tokens.py -v` → PASS
```bash
git add labcloud/repo.py tests
git commit -m "feat: store machine image and single-use console tokens"
```

---

### Task 3: VNC port, desktop readiness, provisioner wiring

**Files:**
- Modify: `labcloud/driver.py`, `labcloud/libvirt_driver.py`, `labcloud/provisioner.py`
- Test: `tests/test_provisioner_create.py`, `tests/test_provisioner_delete.py`, `tests/test_domainxml.py`

**Interfaces:**
- `ProvisionerDriver.vnc_port(spec) -> int | None`.
- `LibvirtDriver.vnc_port` reads the domain XML graphics element; returns `int(port)` or `None`.
- Provisioner after create/start stores `vnc_port` on the machine.
- `Provisioner.reconcile` sets `app_meta["desktop_image_ready"] = "1" | "0"` from `settings.desktop_base.exists()` every pass.
- `FakeDriver.vnc_port` returns a configurable value.

- [ ] **Step 1: Write failing tests**

```python
def test_create_records_vnc_port(conn, settings, user_id, fake_storage):
    mid, _ = make_machine(conn, user_id, "web-1")
    driver = FakeDriver(vnc_port=5907)
    Provisioner(conn, driver, settings, wait_ready=lambda **kw: True).run_once()
    assert get_machine(conn, mid)["vnc_port"] == 5907

def test_reconcile_sets_desktop_ready(conn, settings, tmp_path):
    settings.desktop_base = tmp_path / "desk.qcow2"
    settings.desktop_base.write_bytes(b"x")
    Provisioner(conn, FakeDriver(), settings).reconcile()
    assert get_meta(conn, "desktop_image_ready") == "1"
    settings.desktop_base.unlink()
    Provisioner(conn, FakeDriver(), settings).reconcile()
    assert get_meta(conn, "desktop_image_ready") == "0"
```

Extend `FakeDriver` in `tests/conftest.py` with `vnc_port=5907` and a `vnc_port()` method returning it.

- [ ] **Step 2: Run, expect failure**

Run: `.venv/bin/pytest tests/test_provisioner_create.py tests/test_provisioner_delete.py -v` → FAIL

- [ ] **Step 3: Implement**

`LibvirtDriver.vnc_port` parses `domain.XMLDesc(0)` with `xml.etree.ElementTree`, finds `.//graphics[@type='vnc']`, returns `port` when >0. Provisioner calls it after successful create and in reconcile for running machines, storing with `repo.set_machine`. Reconcile always writes the desktop flag, before machine loop.

- [ ] **Step 4: Run and commit**

Run the two files → PASS
```bash
git add labcloud/driver.py labcloud/libvirt_driver.py labcloud/provisioner.py tests
git commit -m "feat: record VNC port and desktop image availability"
```

---

### Task 4: Desktop size and image selection

**Files:**
- Modify: `labcloud/validate.py`, `labcloud/repo.py`, `labcloud/provisioner.py`, `labcloud/web/app.py`
- Test: `tests/test_validate.py`, `tests/test_repo.py`, `tests/test_web_machines.py`

**Interfaces:**
- `SIZES["desktop"] = MachineSize(2, 4096, 20)`; `resolve_size` accepts it.
- `size_options(desktop_ready: bool) -> dict[str, MachineSize]` (web helper) hides `desktop` when false.
- `create_machine(..., image="base")`; web passes `image="desktop"` for the desktop size.
- `spec_from_row(row, settings)` picks `settings.desktop_base` when `row["image"] == "desktop"`.
- Missing desktop file at create: machine fails with `desktop image not found: <path>`.

- [ ] **Step 1: Write failing tests**

```python
def test_desktop_size_values():
    assert (SIZES["desktop"].vcpu, SIZES["desktop"].ram_mb, SIZES["desktop"].disk_gb) == (2, 4096, 20)

def test_size_options_hide_desktop_when_missing():
    assert "desktop" not in size_options(False)
    assert "desktop" in size_options(True)

def test_spec_from_row_uses_desktop_base(conn, settings, user_id):
    mid, _ = make_machine(conn, user_id, "web-1", image="desktop")
    spec = spec_from_row(get_machine(conn, mid), settings)
    assert spec.overlay_path != settings.base_image

def test_missing_desktop_image_fails_cleanly(conn, settings, user_id, fake_storage):
    settings.desktop_base = Path("/nonexistent/desk.qcow2")
    mid, _ = make_machine(conn, user_id, "desk-1", image="desktop")
    Provisioner(conn, FakeDriver(), settings, wait_ready=lambda **kw: True).run_once()
    assert "desktop image not found" in get_machine(conn, mid)["last_error"]
```

Extend the `make_machine` conftest helper with `image="base"` and pass it through to `create_machine`.

- [ ] **Step 2: Run, expect failure**

Run: `.venv/bin/pytest tests/test_validate.py tests/test_repo.py tests/test_web_machines.py -v` → FAIL

- [ ] **Step 3: Implement**

Add the size, web helper reading `get_meta(conn, "desktop_image_ready")`, pass image in `create_machine`. In provisioner, before overlay creation, `if row["image"] == "desktop" and not settings.desktop_base.exists(): raise FileNotFoundError(...)`, which the existing compensation catches.

- [ ] **Step 4: Run and commit**

Run the three files → PASS
```bash
git add labcloud/validate.py labcloud/repo.py labcloud/provisioner.py labcloud/web/app.py tests
git commit -m "feat: add desktop size and image selection"
```

---

### Task 5: Console token route and page

**Files:**
- Modify: `labcloud/web/app.py`, create `labcloud/web/templates/console.html`
- Test: `tests/test_web_console.py`

**Interfaces:**
- `GET /machines/{id}/console`: owner/admin; machine `running`; `vnc_port` not null; mints token; audit `console_open`; renders `console.html` with `machine`, `token`, `ws_path`.
- Non-owner: 404. Stopped or no VNC port: 409 with visible reason.
- `ws_path = f"/machines/{id}/console/ws?token={token}"`.

- [ ] **Step 1: Write failing tests**

```python
def test_owner_opens_console(client, seeded_user, running_machine, conn):
    login(client, "admin")
    r = client.get(f"/machines/{running_machine}/console")
    assert r.status_code == 200 and "noVNC" in r.text
    assert conn.execute("SELECT COUNT(*) FROM console_tokens").fetchone()[0] == 1
    assert conn.execute("SELECT action FROM audit ORDER BY id DESC").fetchone()[0] == "console_open"

def test_non_owner_and_stopped(client, seeded_user, normal_user, running_machine, stopped_machine):
    login(client, "alice")
    assert client.get(f"/machines/{running_machine}/console").status_code == 404
    login(client, "admin")
    assert client.get(f"/machines/{stopped_machine}/console").status_code == 409

def test_missing_vnc_port_is_409(client, seeded_user, machine_without_vnc):
    login(client, "admin")
    assert client.get(f"/machines/{machine_without_vnc}/console").status_code == 409
```

Add conftest fixtures `running_machine` (state running, `vnc_port=5907`, owned by admin), `stopped_machine`, and `machine_without_vnc`.

- [ ] **Step 2: Run, expect failure**

Run: `.venv/bin/pytest tests/test_web_console.py -v` → FAIL

- [ ] **Step 3: Implement route and template**

Use the existing visibility helper and `repo.create_console_token`. Template loads `static/novnc/app/ui.js`-based page only after assets exist (Task 7). For this task render a placeholder page containing a `data-ws` attribute and the token; the real viewer is Task 7.

- [ ] **Step 4: Run and commit**

Run: `.venv/bin/pytest tests/test_web_console.py -v` → PASS
```bash
git add labcloud/web/app.py labcloud/web/templates/console.html tests/test_web_console.py
git commit -m "feat: mint console tokens from the machine page"
```

---

### Task 6: WebSocket to VNC bridge

**Files:**
- Create: `labcloud/console.py`
- Modify: `labcloud/web/app.py`
- Test: `tests/test_console_bridge.py`

**Interfaces:**
- `async def bridge(ws, host: str, port: int, *, connect=asyncio.open_connection) -> None`.
- Route `WS /machines/{id}/console/ws?token=...`:
  - session user must match token user; token consumed atomically;
  - machine must be running; `vnc_port` from DB;
  - reject 4401 for bad token, 4404 for missing machine, 4409 for not running;
  - accepts subprotocol `binary`.

- [ ] **Step 1: Write failing tests (fake websocket and echo TCP server)**

```python
@pytest.mark.asyncio
async def test_bridge_pumps_both_ways():
    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    ws = FakeWS([b"hello"])
    await bridge(ws, "127.0.0.1", port)
    assert ws.sent[0] == b"hello"

@pytest.mark.asyncio
async def test_bad_token_closes_4401(client, conn, running_machine):
    with pytest.raises(WebSocketDisconnect) as e:
        client.websocket_connect(f"/machines/{running_machine}/console/ws?token=bad")
    assert e.value.code == 4401
```

- [ ] **Step 2: Run, expect failure**

Run: `.venv/bin/pytest tests/test_console_bridge.py -v` → FAIL (add `pytest-asyncio` if not present; otherwise use `asyncio.run` in sync tests).

- [ ] **Step 3: Implement**

`bridge` opens the TCP connection, runs two tasks (`tcp_to_ws`, `ws_to_tcp`) with `asyncio.wait(FIRST_COMPLETED)`, cancels the other, closes both. Route validates token and state, then `await ws.accept(subprotocol="binary")` and bridges. Catch `OSError` and close 1011.

- [ ] **Step 4: Run and commit**

Run: `.venv/bin/pytest tests/test_console_bridge.py -v` → PASS
```bash
git add labcloud/console.py labcloud/web/app.py tests/test_console_bridge.py
git commit -m "feat: proxy websocket frames to the loopback VNC port"
```

---

### Task 7: Vendor noVNC and build the console page

**Files:**
- Create: `labcloud/web/static/novnc/` (vendored release)
- Modify: `labcloud/web/templates/console.html`, `labcloud/web/app.py`, `pyproject.toml`
- Test: `tests/test_web_console.py`

**Interfaces:**
- Static mount serves `/static/novnc/...`.
- Page imports `app/ui.js`, creates `new RFB(canvas, wsUrl, { credentials: { password: "" } })`, sets `scaleViewport = true`, `clipViewport = true`, focuses canvas.
- Clipboard button hidden; no clipboard JS.
- `wsUrl` uses `location.protocol === "https:" ? "wss" : "ws"` and `location.host`.

- [ ] **Step 1: Vendor noVNC**

Download the pinned noVNC release tarball (1.5.0), copy `vnc.html` assets under `labcloud/web/static/novnc/`, remove examples/tests. Package data already includes `web/static/*`; verify `pyproject.toml`.

- [ ] **Step 2: Write failing page test**

```python
def test_console_page_points_at_websocket(client, seeded_user, running_machine):
    login(client, "admin")
    html = client.get(f"/machines/{running_machine}/console").text
    assert "RFB" in html
    assert "/console/ws?token=" in html
    assert "novnc" in html
```

- [ ] **Step 3: Implement template and JS wiring**

Replace the placeholder. Use `{{ token|tojson }}` inside a `<script>` for safe embedding. Handle `connect` and `disconnect` events to show `Connecting`, `Connected`, `Disconnected - reload to reconnect`.

- [ ] **Step 4: Run, static check, commit**

Run: `.venv/bin/pytest tests/test_web_console.py -v` → PASS
Check: `python -c "from pathlib import Path; print(Path('labcloud/web/static/novnc/app/ui.js').exists())"`
```bash
git add labcloud/web/static/novnc labcloud/web/templates/console.html labcloud/web/app.py tests/test_web_console.py pyproject.toml
git commit -m "feat: add noVNC console viewer"
```

---

### Task 8: Console button and desktop option in the UI

**Files:**
- Modify: `labcloud/web/templates/machine_detail.html`, `labcloud/web/templates/machine_new.html`, `labcloud/web/app.py`
- Test: `tests/test_web_machines.py`, `tests/test_web_console.py`

**Interfaces:**
- Detail shows `Open console` for running machines with a VNC port; otherwise a disabled button with the reason.
- Create form shows `Desktop` radio only when `size_options(get_meta(...) == "1")`.
- Desktop selection posts `size=desktop`; server maps image `desktop`.

- [ ] **Step 1: Write failing tests**

```python
def test_detail_has_console_button(client, seeded_user, running_machine):
    login(client, "admin")
    html = client.get(f"/machines/{running_machine}").text
    assert "Open console" in html and "/console" in html

def test_desktop_radio_only_when_ready(client, seeded_user, conn):
    login(client, "admin")
    assert "Desktop" not in client.get("/machines/new").text
    set_meta(conn, "desktop_image_ready", "1")
    assert "Desktop" in client.get("/machines/new").text

def test_desktop_create_stores_image(client, seeded_user, conn):
    login(client, "admin")
    set_meta(conn, "desktop_image_ready", "1")
    r = client.post("/machines", data={..., "size": "desktop", "csrf": csrf(client)})
    assert get_machine(conn, id_from(r)).image == "desktop"
```

- [ ] **Step 2: Run, expect failure**

Run: `.venv/bin/pytest tests/test_web_machines.py tests/test_web_console.py -v` → FAIL

- [ ] **Step 3: Implement UI**

Keep the existing button and badge vocabulary. Detail: primary `Open console` and the SSH block. A stopped machine shows `Console needs a running machine`. Create: desktop radio with the note "Boots to an XFCE desktop; console opens in the browser."

- [ ] **Step 4: Run and commit**

Run the two files → PASS
```bash
git add labcloud/web/templates labcloud/web/app.py tests
git commit -m "feat: add console button and desktop size to the UI"
```

---

### Task 9: Desktop image build script and docs

**Files:**
- Create: `scripts/build-desktop-image.sh`
- Modify: `README.md`, `scripts/install.sh`
- Test: manual verification

**Interfaces:**
- Script creates `settings.desktop_base` (default `noble-desktop.qcow2`) from the phase-1 base.
- Installs `xfce4 xfce4-terminal lightdm dbus-x11`, configures lightdm autologin for `admin`, shuts down, converts to standalone qcow2.
- Prints the image path and size; exits non-zero on any failure.

- [ ] **Step 1: Write the script**

Order: check `virsh`/`qemu-img`; create overlay and NoCloud seed with cloud-init; define a temporary domain `labcloud-desktop-build` with 2 vCPU / 4 GB / 20 GB and a tmp port 2299; wait for `/var/lib/labcloud/ready` over SSH with the build key; write lightdm autologin; shut down; `qemu-img convert -O qcow2`; move into place; undefine; print result. The script must be idempotent and remove its temp files on failure.

- [ ] **Step 2: Document and optionally trigger**

README: prerequisites, one-time run, `desktop_image_ready` appears after the provisioner's next cycle, disk/time cost. `install.sh` prints the command if the image is missing; it never builds it.

- [ ] **Step 3: Run it once on the laptop**

Run: `bash scripts/build-desktop-image.sh`
Expected: image at `/var/lib/libvirt/images/labcloud/noble-desktop.qcow2`; `virsh list` clean; provisioner log shows `desktop_image_ready=1`.

- [ ] **Step 4: Build image and commit**

```bash
git add scripts/build-desktop-image.sh README.md scripts/install.sh
git commit -m "feat: add one-time desktop image build"
```

---

### Task 10: Installer, package data and end-to-end

**Files:**
- Modify: `scripts/install.sh`, `scripts/e2e.sh`, `pyproject.toml`
- Test: static checks plus real run

**Interfaces:**
- Installer installs no new service; copies noVNC static assets; leaves an existing desktop image alone.
- E2E adds: open a headless console and assert a non-blank frame; create a Desktop machine only when `desktop_image_ready=1`, open console, assert the desktop appears; delete.

- [ ] **Step 1: Verify packaging**

Run: `python -c "import labcloud.web.app as a; print(a.__file__)"` from `/opt/labcloud/.venv`; confirm `static/novnc` ships in the installed package.

- [ ] **Step 2: Extend e2e**

Headless console: `GET /machines/{id}/console`, extract token, connect with a small Playwright/noVNC page or assert the websocket handshake returns 101; take a VNC screenshot and assert the PNG is not uniformly black.

Desktop: if `app_meta.desktop_image_ready == 1`, create `desktop` size, wait running, open console, wait for lightdm, take a screenshot, assert non-black and not the text login, then delete.

- [ ] **Step 3: Run static and unit checks**

```bash
bash -n scripts/install.sh scripts/build-desktop-image.sh scripts/e2e.sh
.venv/bin/pytest -q
systemd-analyze verify systemd/*.service
```

- [ ] **Step 4: Real run**

Run: `sudo bash scripts/install.sh`, then `sudo bash scripts/e2e.sh`.
Expected: existing e2e plus console checks pass; `E2E PASS`.

- [ ] **Step 5: Commit**

```bash
git add scripts systemd pyproject.toml
git commit -m "test: cover browser console and desktop preset"
```

---

## Self-review notes

- Every spec section maps to a task: schema/meta (1,2), VNC port/readiness (3), desktop size (4), token/page (5), proxy (6), viewer (7), UI (8), image build (9), packaging/e2e (10).
- Token consumption is one atomic update, so a reused token cannot open two sockets.
- The websocket proxy is same-origin and adds no service; noVNC assets are vendored.
- Desktop availability is driven by the provisioner, so the web keeps its no-images-directory rule.
- Headless console is view-only in practice; the desktop preset is the interactive path.
