# VM console and desktop preset — design

Date: 2026-11-18
Status: draft, awaiting approval
Scope: feature on top of LabCloud phase 1

## Intent

Users can open a machine's screen inside LabCloud, with keyboard and mouse, and can create a machine that boots to a real Linux desktop instead of a text console.

Two parts:

- **Console**: a noVNC viewer in the browser, reachable from the machine page.
- **Desktop preset**: a second base image with XFCE and automatic login, offered as a size when available.

## Goals

- `Open console` on a running machine, owner or admin only.
- Live screen, keyboard, and mouse.
- No extra client, no SSH tunnel, no guest password.
- Console works for headless machines too; the phase-1 image shows a VGA `tty1` login prompt. Headless console is view-only in practice because SSH is key-only and there is no console password; it is still useful for boot and failure diagnosis.
- A `Desktop` size creates a 2 vCPU / 4 GB / 20 GB machine from a prebuilt XFCE image and boots to a usable desktop with automatic login.
- Desktop image is prebuilt, not installed by cloud-init, so create time stays near the phase-1 minute.

## Non-goals

- Audio, USB passthrough, file transfer, multiple monitors.
- Clipboard exchange. QEMU's VNC server does not implement it; the noVNC clipboard control is hidden.
- SPICE, RDP, VNC client support.
- Remote access beyond localhost.
- A general image catalog. Exactly one optional desktop image.

## Approaches considered

**Console**

- A1 screenshot polling: easy, no interaction. Rejected.
- A2 noVNC with a same-origin WebSocket proxy in FastAPI: in-browser, works for text and graphical screens, no extra service or port. Chosen.
- A3 XRDP: needs desktop packages, guest password, Windows RDP client or tunnel. Rejected as a product feature.

**Desktop**

- B1 cloud-init `apt install xfce4`: no image build, but adds 2-3 minutes and breaks the create budget. Rejected.
- B2 prebuilt XFCE image: keeps create time, one-time build script. Chosen.
- B3 external VNC client only: no browser experience. Rejected.

## Console design

- libvirt exposes VNC on `127.0.0.1` with an autoport, already in the domain XML.
- Add `machines.vnc_port`, set by the provisioner from the domain XML after create and on reconcile.
- Add `console_tokens`: id, token_hash, machine_id, user_id, created_at, expires_at, used_at.
- Web route `GET /machines/{id}/console`:
  - owner or admin, machine `running`, `vnc_port` present.
  - create a random token, store only its SHA-256, expires in 60 seconds.
  - audit `console_open`.
  - render `console.html` from FastAPI on port 8000, with the token and the same-origin websocket path.
- WebSocket route `GET /machines/{id}/console/ws?token=...`:
  - validates the token hash, expiry, `used_at`, machine state, and `vnc_port`;
  - marks the token used and opens a raw TCP connection to `127.0.0.1:<vnc_port>`;
  - bridges binary websocket frames to the VNC stream until either side closes;
  - accepts the `binary` subprotocol that noVNC requests.
- noVNC assets are vendored under `labcloud/web/static/novnc` and served by FastAPI. The page, assets, and websocket share one origin, so there is no CORS, no second port, and no separate service.
- One connection per token. Reconnect requires reloading the console page to mint a new token.
- The noVNC clipboard control is hidden; clipboard exchange is a non-goal.

Security:

- VNC stays on loopback. The proxy only listens through uvicorn on `127.0.0.1:8000`.
- Console page requires the session and owner/admin check.
- Tokens are single-use, 60 seconds, hashed at rest, and bound to one machine and user.
- The websocket refuses stopped/creating/deleted machines.
- No VNC password in phase 1; loopback plus the single-use token is the boundary. A local user who can read the token can connect, same as any localhost service.

## Desktop design

- New optional setting `images.desktop_base`, default
  `/var/lib/libvirt/images/labcloud/noble-desktop.qcow2`.
- Add `machines.image` with `base` or `desktop`.
- `SIZES` gains `desktop`: 2 vCPU / 4096 MB / 20 GB disk, image `desktop`.
- Availability is a host fact, not a web permission: add `app_meta(key, value)`. On startup and each reconcile, the provisioner checks `desktop_base` and upserts `desktop_image_ready=1|0`. The web reads that row and offers the size only when it is `1`. The web never needs access to the images directory.
- `create_machine` accepts the image key and stores it.
- `spec_from_row` chooses `desktop_base` when `image == "desktop"`, else `base_image`.
- Desktop image build: `scripts/build-desktop-image.sh`, run once as root:
  1. create an overlay from the phase-1 base;
  2. boot it with a temporary cloud-init seed that creates `admin`, installs `xfce4 xfce4-terminal lightdm dbus-x11`, writes `/etc/lightdm/lightdm.conf.d/50-labcloud.conf` with autologin for `admin`, and marks ready;
  3. shut down, convert the overlay to a standalone qcow2;
  4. place it at `desktop_base`, verify it boots and lightdm starts.
- The installer does not build the image by default; it installs nothing extra. README documents the one-time build. Until the provisioner sets `desktop_image_ready=1`, the Desktop size is hidden.
- Autologin means no guest password for the desktop session. SSH remains key-only.

## UI

- Machine detail: `Open console` next to `Connect`, disabled with a reason when not running. The page lists the console URL only after the token is minted; no token in logs.
- Create form: `Desktop 2 vCPU / 4 GB / 20 GB` radio when available, with a short note: "Boots to an XFCE desktop. Console opens in the browser."
- Console page: minimal chrome, machine name, `Back to machine`, and the noVNC canvas. No emoji, no external assets.

## Data model changes

- `machines.image TEXT NOT NULL DEFAULT 'base'`
- `machines.vnc_port INTEGER`
- `console_tokens(id INTEGER PRIMARY KEY, token_hash TEXT UNIQUE, machine_id INTEGER, user_id INTEGER, created_at INTEGER, expires_at INTEGER, used_at INTEGER)`
- `app_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)`
- Index on `console_tokens(expires_at)`.

Existing rows migrate with `ALTER TABLE ... ADD COLUMN` guarded by `PRAGMA table_info` in `init_db`.

## Failure handling

- VNC port missing: detail page shows `Console unavailable: machine has no display`.
- Token expired or used: noVNC shows connection rejected; the page offers `Reload console`.
- websockify down: console page shows a clear connection error and a retry button.
- Desktop image missing: size hidden; stored `desktop` machine fails create with "desktop image not found".

## Testing

- Console token: valid token connects, expired rejected, reused rejected, unknown rejected, stopped machine rejected.
- Websocket proxy: binary frames pass in both directions; closes cleanly when either side closes.
- Web: owner can open console, non-owner 404, admin allowed, stopped machine 409, no VNC port 409, audit row written.
- Headless VM: verify the phase-1 image shows a VGA `tty1` login prompt in the console; assert a non-blank frame.
- Size: desktop offered only when `desktop_image_ready=1`; mapping is 2/4096/20; machine stores `image`.
- Provisioner: extracts VNC port from domain XML; missing port stores NULL; updates `desktop_image_ready` when the image appears or disappears.
- Manual e2e: build desktop image, create a Desktop machine, open console, show XFCE, type in a terminal, delete.

## Constraints

- No extra service and no second port: console page, noVNC assets and websocket all share FastAPI on `127.0.0.1:8000`.
- No new cloud dependency; noVNC assets are vendored. The websocket bridge uses asyncio sockets and Starlette's websocket support.
- Console and desktop must not weaken the phase-1 trust split: web never gets libvirt access, provisioner remains the only libvirt client.
- Desktop build is a host-side script, not a web action.

## Open questions for the builder

- noVNC version to vendor and the minimum static file set, including the `binary` subprotocol.
- Exact framing and close semantics for the asyncio VNC bridge under Starlette.
- Whether the desktop image build can use `virt-customize` or must boot a temporary VM; choose whichever works on this WSL host without extra heavy packages.
- Lightdm autologin behavior when the `admin` user is created by cloud-init on first boot.
