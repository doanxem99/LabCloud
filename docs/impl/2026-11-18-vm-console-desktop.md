# VM console and desktop preset — implementation record

Goal: in-browser noVNC console and an optional prebuilt XFCE desktop size.
Plan: `docs/superpowers/plans/2026-11-18-vm-console-desktop.md`
Spec: `docs/superpowers/specs/2026-11-18-vm-console-desktop-design.md`

## Files

| File | Responsibility |
|---|---|
| `labcloud/schema.sql`, `db.py` | console tokens, app_meta, machine image/vnc_port, migration |
| `labcloud/config.py` | desktop image path |
| `labcloud/repo.py` | image field, meta, console token issue/consume |
| `labcloud/driver.py`, `libvirt_driver.py` | VNC port discovery |
| `labcloud/provisioner.py` | store VNC port, desktop availability |
| `labcloud/validate.py` | desktop size |
| `labcloud/console.py` | WebSocket-to-VNC bridge |
| `labcloud/web/app.py`, templates | console page, button, desktop option |
| `labcloud/web/static/novnc/` | vendored noVNC |
| `scripts/build-desktop-image.sh` | one-time XFCE image |
| `scripts/e2e.sh` | console and desktop acceptance |

## Verification

- `.venv/bin/pytest -q` all pass.
- `bash -n` install/build/e2e, `systemd-analyze verify`.
- Real console: headless VM shows a non-blank VGA frame.
- Real desktop: desktop image boots to XFCE, console shows it, keyboard works.
- Token: expired/reused refused; non-owner 404.

## Risks

- WebSocket bridge is new network code; covered by fake socket tests plus real e2e.
- Desktop image build is host-side and manual; not unit-tested.
- Clipboard is a non-goal.
