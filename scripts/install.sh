#!/usr/bin/env bash
# Install LabCloud on Ubuntu 24.04 inside WSL2. Run as root; safe to rerun.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
INSTALL_DIR=/opt/labcloud
DATA_DIR=/var/lib/labcloud
CONF_DIR=/etc/labcloud
CONFIG="$CONF_DIR/config.toml"
IMAGES_DIR=/var/lib/libvirt/images/labcloud
IMAGE_NAME=noble-server-cloudimg-amd64.img
IMAGE_URL=https://cloud-images.ubuntu.com/noble/current
ADMIN_USER=labcloud
WEB_USER=labcloud-web
RUNUSER=/usr/sbin/runuser

fail() {
    echo "error: $*" >&2
    exit 1
}

step() {
    echo "==> $*"
}

[ "$(id -u)" -eq 0 ] || fail "run as root. Set LABCLOUD_ADMIN_PASSWORD first; see README.md"
[ -d /run/systemd/system ] || fail "systemd is not running; set [boot] systemd=true in /etc/wsl.conf inside Ubuntu, run wsl --shutdown from Windows, reopen WSL"
[ "$REPO_DIR" != "$(realpath -m "$INSTALL_DIR")" ] || fail "run the installer from the git checkout, not from $INSTALL_DIR"

read -r MEM_KB _ < <(awk '/^MemTotal:/ {print $2}' /proc/meminfo)
MEM_MB=$((MEM_KB / 1024))
if [ "$MEM_KB" -lt $((8 * 1024 * 1024)) ]; then
    cat >&2 <<EOF
error: this WSL instance has ${MEM_MB} MB of RAM; LabCloud needs at least 8 GB.

Edit %UserProfile%\.wslconfig so it contains:

[wsl2]
memory=10GB

[general]
instanceIdleTimeout=-1

Then run wsl --shutdown from Windows, reopen WSL, and rerun this script.
EOF
    exit 1
fi

step "installing packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y nftables qemu-system-x86 qemu-utils libvirt-daemon-system libvirt-clients \
    genisoimage python3-venv python3-libvirt passt curl openssh-client

for tool in openssl ssh-keygen sha256sum; do
    command -v "$tool" >/dev/null 2>&1 || fail "required tool missing: $tool"
done
[ -x "$RUNUSER" ] || fail "required tool missing: $RUNUSER"

step "creating users and directories"
if ! getent group "$ADMIN_USER" >/dev/null 2>&1; then
    groupadd --system "$ADMIN_USER"
fi
if ! getent group "$WEB_USER" >/dev/null 2>&1; then
    groupadd --system "$WEB_USER"
fi
if ! id -u "$ADMIN_USER" >/dev/null 2>&1; then
    useradd --system --gid "$ADMIN_USER" --no-create-home --home-dir "$DATA_DIR" \
        --shell /usr/sbin/nologin "$ADMIN_USER"
fi
if ! id -u "$WEB_USER" >/dev/null 2>&1; then
    useradd --system --gid "$WEB_USER" --no-create-home --home-dir "$INSTALL_DIR" \
        --shell /usr/sbin/nologin "$WEB_USER"
fi
usermod -aG libvirt "$ADMIN_USER"

install -d -o "$ADMIN_USER" -g "$ADMIN_USER" -m 2770 "$DATA_DIR"
install -d -o "$ADMIN_USER" -g "$ADMIN_USER" -m 0750 "$CONF_DIR"
install -d -o "$ADMIN_USER" -g "$ADMIN_USER" -m 0700 "$CONF_DIR/ssh"
id -u libvirt-qemu >/dev/null 2>&1 || fail "user libvirt-qemu not found; install libvirt-daemon-system first"
install -d -o libvirt-qemu -g libvirt -m 2770 "$IMAGES_DIR"

step "checking the Ubuntu 24.04 base image"
cd "$IMAGES_DIR"
if [ -f "$IMAGE_NAME" ]; then
    echo "kept existing $IMAGE_NAME"
else
    curl -fsSL --retry 3 -o SHA256SUMS "$IMAGE_URL/SHA256SUMS"
    curl -fL --retry 3 -o "$IMAGE_NAME.part" "$IMAGE_URL/$IMAGE_NAME"
    EXPECTED_SHA="$(awk -v name="$IMAGE_NAME" '$2 == name || $2 == "*" name { print $1; exit }' SHA256SUMS)"
    [ -n "$EXPECTED_SHA" ] || fail "no checksum for $IMAGE_NAME in SHA256SUMS"
    ACTUAL_SHA="$(sha256sum "$IMAGE_NAME.part" | awk '{ print $1 }')"
    [ "$ACTUAL_SHA" = "$EXPECTED_SHA" ] \
        || fail "checksum mismatch for $IMAGE_NAME; refusing to install it"
    [ ! -e "$IMAGE_NAME" ] \
        || fail "$IMAGE_NAME appeared while downloading; leaving it unchanged"
    mv "$IMAGE_NAME.part" "$IMAGE_NAME"
fi
chown root:root "$IMAGE_NAME"
chmod 0444 "$IMAGE_NAME"

step "writing configuration"
if [ ! -f "$CONFIG" ]; then
    SESSION_SECRET="$(openssl rand -hex 32)"
    umask 077
    cat >"$CONFIG" <<EOF
[db]
path = "$DATA_DIR/labcloud.db"

[images]
dir = "$IMAGES_DIR"
base = "$IMAGES_DIR/$IMAGE_NAME"

[ssh]
management_key = "$CONF_DIR/ssh/management_ed25519"
port_start = 2201
port_end = 2299

[web]
session_secret = "$SESSION_SECRET"

[network]
# Public name users connect to, e.g. labcloud-laptop.tailnet.ts.net
ssh_host = ""
# Set true when the web is served over HTTPS by Tailscale Serve.
cookie_secure = false

[telegram]
bot_token = ""
chat_id = ""

[quota]
ram_budget_mb = 8192
per_user = 2

[timing]
create_timeout_s = 120
job_poll_interval_s = 2
poll_interval_s = 60
alert_repeat_s = 21600
EOF
    umask 022
    echo "created $CONFIG"
else
    echo "kept existing $CONFIG"
fi
chown "$ADMIN_USER:$ADMIN_USER" "$CONFIG"
chmod 600 "$CONFIG"

# The web user is in the labcloud group, so this file carries only what the web
# process needs. The full config stays 0600 and the web process never sees the
# Telegram token or the management key. Both values come from config.toml, so a
# changed DB path cannot split the web process onto another database.
step "writing web configuration"
WEB_CONFIG="$CONF_DIR/web.toml"
(
    umask 077
    python3 - "$CONFIG" "$WEB_CONFIG" <<'PY'
import json
import sys
import tomllib
from pathlib import Path

data = tomllib.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
secret = data.get("web", {}).get("session_secret", "")
db_path = data.get("db", {}).get("path", "/var/lib/labcloud/labcloud.db")
if not secret:
    raise SystemExit(f"web.session_secret is required in {sys.argv[1]}")
network = data.get("network", {})
lines = [
    "[db]",
    f"path = {json.dumps(db_path)}",
    "",
    "[web]",
    f"session_secret = {json.dumps(secret)}",
    "",
    "[network]",
    f"ssh_host = {json.dumps(network.get('ssh_host', ''))}",
    f"cookie_secure = {json.dumps(bool(network.get('cookie_secure', False)))}",
]
quota = data.get("quota", {})
quota_keys = [key for key in ("ram_budget_mb", "per_user") if key in quota]
if quota_keys:
    lines.extend(["", "[quota]"])
    for key in quota_keys:
        lines.append(f"{key} = {json.dumps(quota[key])}")
ssh = data.get("ssh", {})
ssh_keys = [key for key in ("port_start", "port_end") if key in ssh]
if ssh_keys:
    lines.extend(["", "[ssh]"])
    for key in ssh_keys:
        lines.append(f"{key} = {json.dumps(ssh[key])}")
Path(sys.argv[2]).write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
)
chown "$ADMIN_USER:$ADMIN_USER" "$WEB_CONFIG"
chmod 640 "$WEB_CONFIG"

step "creating the management SSH key"
if [ ! -f "$CONF_DIR/ssh/management_ed25519" ]; then
    ssh-keygen -q -t ed25519 -N "" -C labcloud-management \
        -f "$CONF_DIR/ssh/management_ed25519"
fi
chown "$ADMIN_USER:$ADMIN_USER" \
    "$CONF_DIR/ssh/management_ed25519" "$CONF_DIR/ssh/management_ed25519.pub"
chmod 600 "$CONF_DIR/ssh/management_ed25519"
chmod 644 "$CONF_DIR/ssh/management_ed25519.pub"

step "installing the application into $INSTALL_DIR"
install -d -o root -g "$ADMIN_USER" -m 2750 "$INSTALL_DIR"
shopt -s dotglob nullglob
for entry in "$REPO_DIR"/*; do
    name="${entry##*/}"
    case "$name" in
    .git | .superpowers | .venv | .pytest_cache | *.egg-info) continue ;;
    esac
    rm -rf "${INSTALL_DIR:?}/$name"
    cp -a "$entry" "$INSTALL_DIR/$name"
done
shopt -u dotglob nullglob
if [ ! -x "$INSTALL_DIR/.venv/bin/python" ]; then
    python3 -m venv --system-site-packages "$INSTALL_DIR/.venv"
fi
"$INSTALL_DIR/.venv/bin/pip" install --quiet --disable-pip-version-check -e "$INSTALL_DIR"

# The console needs the vendored noVNC viewer; a missing asset means the package
# data did not come along with the source copy.
[ -f "$INSTALL_DIR/labcloud/web/static/novnc/core/rfb.js" ] \
    || fail "noVNC assets are missing from $INSTALL_DIR/labcloud/web/static"

chgrp -R "$ADMIN_USER" "$INSTALL_DIR"
chmod -R g+rX "$INSTALL_DIR"

step "initialising the database"
(
    umask 002
    # Environment assignments go to runuser itself, so no secret appears in a
    # child argv. runuser keeps these variables for the target process.
    LABCLOUD_CONFIG="$CONFIG" "$RUNUSER" -u "$ADMIN_USER" -- \
        "$INSTALL_DIR/.venv/bin/python" -m labcloud.cli init-db
    chown -R "$ADMIN_USER:$ADMIN_USER" "$DATA_DIR"
    chmod -R g+rwX "$DATA_DIR"
    # Backups hold a full config copy, so keep them out of the shared group.
    # Create it first: on a fresh install the recursive pass above creates only
    # the database, and chmod on a missing directory aborts the script.
    install -d -o "$ADMIN_USER" -g "$ADMIN_USER" -m 0750 "$DATA_DIR/backups"
    find "$DATA_DIR/backups" -maxdepth 1 -type f -name '*.tar.gz' -exec chmod 600 {} +

    admin_exists() {
        LABCLOUD_CONFIG="$CONFIG" "$RUNUSER" -u "$ADMIN_USER" -- \
            "$INSTALL_DIR/.venv/bin/python" - <<'PY'
import sys

from labcloud.config import load_settings
from labcloud.db import connect
from labcloud.repo import get_user_by_username

conn = connect(load_settings().db_path)
sys.exit(0 if get_user_by_username(conn, "admin") is not None else 1)
PY
    }

    if admin_exists; then
        echo "admin user already exists; left unchanged"
    elif [ -n "${LABCLOUD_ADMIN_PASSWORD:-}" ]; then
        LABCLOUD_CONFIG="$CONFIG" LABCLOUD_ADMIN_PASSWORD="$LABCLOUD_ADMIN_PASSWORD" \
            "$RUNUSER" -u "$ADMIN_USER" -- \
            "$INSTALL_DIR/.venv/bin/python" -m labcloud.cli seed-admin
    else
        echo "admin user not created: LABCLOUD_ADMIN_PASSWORD was not set"
        echo "to seed it later, follow the Install section of README.md"
    fi
)

step "installing systemd units"
install -m 0644 "$REPO_DIR/systemd/labcloud-vnc.nft" /etc/labcloud/labcloud-vnc.nft
install -m 0644 "$REPO_DIR/systemd/labcloud-firewall.service" /etc/systemd/system/
install -m 0644 "$REPO_DIR/systemd/labcloud-web.service" /etc/systemd/system/
install -m 0644 "$REPO_DIR/systemd/labcloud-provisioner.service" /etc/systemd/system/
install -m 0644 "$REPO_DIR/systemd/labcloud-poller.service" /etc/systemd/system/
install -m 0644 "$REPO_DIR/systemd/labcloud-backup.service" /etc/systemd/system/
install -m 0644 "$REPO_DIR/systemd/labcloud-backup.timer" /etc/systemd/system/
install -d -o "$ADMIN_USER" -g "$ADMIN_USER" -m 0750 "$DATA_DIR/backups"
systemctl daemon-reload
systemctl enable libvirtd labcloud-firewall labcloud-provisioner labcloud-poller labcloud-web
systemctl enable --now labcloud-backup.timer
systemctl restart labcloud-firewall
systemctl restart libvirtd labcloud-provisioner labcloud-poller labcloud-web

deadline=$((SECONDS + 30))
for unit in libvirtd labcloud-firewall labcloud-provisioner labcloud-poller labcloud-web; do
    while ! systemctl is-active --quiet "$unit"; do
        if [ "$SECONDS" -ge "$deadline" ]; then
            fail "$unit is not active after 30s; inspect: journalctl -u $unit -n 50"
        fi
        sleep 1
    done
done

if [ ! -f "$IMAGES_DIR/noble-desktop.qcow2" ]; then
    cat <<'EOF'

The Desktop size is not available yet: its image is not built. Build it once
as your normal user (member of the libvirt group), without sudo:

  bash scripts/build-desktop-image.sh

EOF
fi

cat <<EOF

LabCloud is running at http://127.0.0.1:8000
Admin user: admin (seeded only when LABCLOUD_ADMIN_PASSWORD was set)
To seed it later, follow the Install section of README.md.

Backups run daily at /var/lib/labcloud/backups. Check or trigger them with:
  systemctl list-timers labcloud-backup.timer
  sudo systemctl start labcloud-backup.service

To reach this host from other machines over Tailscale, follow the Phase 2
section of README.md: install Tailscale inside WSL, enable MagicDNS and HTTPS,
set [network] ssh_host to the tailnet name, then run:
  tailscale serve --bg 8000

Telegram alerts, in $CONFIG under [telegram]:
  bot_token = "<token from @BotFather>"
  chat_id = "<numeric chat id>"
Then restart the poller: systemctl restart labcloud-poller

Logs: journalctl -u labcloud-web -u labcloud-provisioner -u labcloud-poller -f
EOF
