#!/usr/bin/env bash
# Real end-to-end check on the installed host: log in, create a small machine
# through the web UI, open its console, SSH in, wait for an auth alert, then
# delete it again. When the desktop image is ready, repeat with a desktop
# machine and assert that its console paints a real desktop.
# Run as root: the database, the config and virsh are root-only.
set -euo pipefail

BASE_URL=${LABCLOUD_BASE_URL:-http://127.0.0.1:8000}
CONFIG=${LABCLOUD_CONFIG:-/etc/labcloud/config.toml}
PYTHON=${LABCLOUD_PYTHON:-/opt/labcloud/.venv/bin/python}
ADMIN_USER=${LABCLOUD_ADMIN_USER:-admin}
ADMIN_PASSWORD=${LABCLOUD_ADMIN_PASSWORD:-}

TMP_DIR=/tmp/labcloud-e2e
KEY=$TMP_DIR/key
WRONG_KEY=$TMP_DIR/wrong-key
PUBKEY=$KEY.pub
JAR=$TMP_DIR/cookies

SERVICES=(libvirtd labcloud-web labcloud-provisioner labcloud-poller)
CREATE_BUDGET_S=120
CREATE_POLL_MAX_S=150
DELETE_POLL_MAX_S=120
ALERT_POLL_MAX_S=180
DESKTOP_SHOT_MAX_S=300
POLL_EVERY_S=5

MACHINE_ID=""
CSRF=""
PORT=""
UUID=""
STATE=""
MACHINE_DELETED=0

fail() {
    echo "E2E FAIL: $*" >&2
    exit 1
}

note() {
    echo "ok: $*"
}

cleanup() {
    # Best effort: a failed run must not leave the test machine behind.
    if [ -n "$MACHINE_ID" ] && [ "$MACHINE_DELETED" -ne 1 ] && [ -n "$CSRF" ]; then
        curl -sS -o /dev/null -b "$JAR" -c "$JAR" \
            --data-urlencode "csrf=$CSRF" \
            "$BASE_URL/machines/$MACHINE_ID/delete" >/dev/null 2>&1 || true
    fi
    rm -rf "$TMP_DIR"
}
trap cleanup EXIT

[ "$(id -u)" -eq 0 ] || fail "run as root: sudo bash scripts/e2e.sh"
[ -n "$ADMIN_PASSWORD" ] || fail "set LABCLOUD_ADMIN_PASSWORD to the seeded admin password"
[ -r "$CONFIG" ] || fail "cannot read $CONFIG; run the installer first"
[ -x "$PYTHON" ] || fail "missing product python at $PYTHON; run the installer first"
export LABCLOUD_CONFIG="$CONFIG"

for unit in "${SERVICES[@]}"; do
    systemctl is-active --quiet "$unit" || fail "service $unit is not active"
done
note "services active"

DB_PATH=$("$PYTHON" -c 'from labcloud.config import load_settings; print(load_settings().db_path)') \
    || fail "cannot read the database path from $CONFIG"

db() {
    "$PYTHON" - "$DB_PATH" "$@" <<'PY'
import sqlite3
import sys

with sqlite3.connect(sys.argv[1]) as conn:
    row = conn.execute(sys.argv[2], sys.argv[3:]).fetchone()
print("NULL" if row is None or row[0] is None else row[0])
PY
}

telegram=$("$PYTHON" -c '
from labcloud.config import load_settings
s = load_settings()
print("yes" if s.telegram_bot_token and s.telegram_chat_id else "no")
')
poll_interval_s=$("$PYTHON" -c '
from labcloud.config import load_settings
print(load_settings().poll_interval_s)
')
ssh_restart_after_s=$(( poll_interval_s + 30 ))

wait_for_alert() {
    local check=$1 state=$2 deadline
    deadline=$(( $(date +%s) + ALERT_POLL_MAX_S ))
    while :; do
        count=$(db 'SELECT COUNT(*) FROM alerts WHERE machine_id = ? AND "check" = ? AND state = ?' \
            "$MACHINE_ID" "$check" "$state")
        [ "$count" -gt 0 ] && return 0
        [ "$(date +%s)" -lt "$deadline" ] \
            || fail "no $state $check alert after ${ALERT_POLL_MAX_S}s"
        sleep "$POLL_EVERY_S"
    done
}

wait_for_telegram() {
    local since=$1 label=$2 deadline
    [ "$telegram" = yes ] || return 0
    deadline=$(( $(date +%s) + 45 ))
    while :; do
        if journalctl -u labcloud-poller --no-pager -q --since "@$since" \
            | grep -q 'telegram sent'; then
            note "Telegram alert sent: $label"
            return 0
        fi
        [ "$(date +%s)" -lt "$deadline" ] \
            || fail "poller journal has no 'telegram sent' line for $label"
        sleep 2
    done
}

create_machine() {
    # $1 name, $2 size. Sets MACHINE_ID and waits for the running state.
    local name=$1 size=$2 start elapsed location detail
    MACHINE_DELETED=0
    UUID=""
    start=$(date +%s)

    code=$(curl -sS -D "$TMP_DIR/create.headers" -o "$TMP_DIR/create.body" -w '%{http_code}' \
        -c "$JAR" -b "$JAR" \
        --data-urlencode "csrf=$CSRF" \
        --data-urlencode "name=$name" \
        --data-urlencode "size=$size" \
        --data-urlencode "ports=" \
        --data-urlencode "pubkey@$PUBKEY" \
        "$BASE_URL/machines")
    [ "$code" = 303 ] || fail "POST /machines returned $code (expected 303)"

    location=$(tr -d '\r' <"$TMP_DIR/create.headers" | grep -i '^location:' | tail -n1 | awk '{print $2}' || true)
    [ -n "$location" ] || fail "create response has no Location header"
    MACHINE_ID=${location##*/}
    case "$MACHINE_ID" in
    '' | *[!0-9]*) fail "unexpected Location header: $location" ;;
    esac
    note "machine $MACHINE_ID ($size) created"

    STATE=""
    while :; do
        code=$(curl -sS -o "$TMP_DIR/detail.html" -w '%{http_code}' -b "$JAR" \
            "$BASE_URL/machines/$MACHINE_ID")
        elapsed=$(( $(date +%s) - start ))
        if [ "$code" = 200 ]; then
            STATE=$(grep -oP 'class="badge badge-\K[a-z]+' "$TMP_DIR/detail.html" | head -n1 || true)
            [ -n "$STATE" ] || fail "cannot read the machine state from the detail page"
            case "$STATE" in
            running)
                [ "$elapsed" -le "$CREATE_BUDGET_S" ] \
                    || fail "create took ${elapsed}s (budget ${CREATE_BUDGET_S}s)"
                break
                ;;
            failed)
                detail=$(grep -oP 'class="status-error">\K[^<]+' "$TMP_DIR/detail.html" | head -n1 || true)
                fail "machine failed: ${detail:-no reason shown}"
                ;;
            esac
        fi
        [ "$elapsed" -lt "$CREATE_POLL_MAX_S" ] \
            || fail "machine not running after ${CREATE_POLL_MAX_S}s (state ${STATE:-unknown})"
        sleep "$POLL_EVERY_S"
    done
    note "machine $MACHINE_ID running in $(( $(date +%s) - start ))s"
}

delete_machine() {
    # Deletes MACHINE_ID through the web UI and checks the row and domain are gone.
    local deadline csrf domstate reason
    csrf=$(grep -oP 'name="csrf" value="\K[^"]+' "$TMP_DIR/detail.html" | head -n1 || true)
    [ -n "$csrf" ] || fail "no CSRF token on the machine detail page"
    CSRF=$csrf
    code=$(curl -sS -o /dev/null -w '%{http_code}' -c "$JAR" -b "$JAR" \
        --data-urlencode "csrf=$CSRF" \
        "$BASE_URL/machines/$MACHINE_ID/delete")
    [ "$code" = 303 ] || fail "POST delete returned $code (expected 303)"

    deadline=$(( $(date +%s) + DELETE_POLL_MAX_S ))
    while :; do
        code=$(curl -sS -o "$TMP_DIR/status.html" -w '%{http_code}' -b "$JAR" \
            "$BASE_URL/machines/$MACHINE_ID/status")
        [ "$code" = 200 ] || fail "GET machine status returned $code"
        STATE=$(grep -oP 'class="badge badge-\K[a-z]+' "$TMP_DIR/status.html" | head -n1 || true)
        [ "$STATE" = deleted ] && break
        if [ "$STATE" = failed ]; then
            reason=$(db 'SELECT last_error FROM machines WHERE id = ?' "$MACHINE_ID")
            fail "delete failed: $reason"
        fi
        [ "$(date +%s)" -lt "$deadline" ] || fail "machine not deleted after ${DELETE_POLL_MAX_S}s"
        sleep 2
    done
    MACHINE_DELETED=1

    [ "$(db 'SELECT state FROM machines WHERE id = ?' "$MACHINE_ID")" = deleted ] \
        || fail "machines row is not deleted"
    [ "$(db 'SELECT ssh_port FROM machines WHERE id = ?' "$MACHINE_ID")" = NULL ] \
        || fail "ssh_port was not released"
    UUID=$(db 'SELECT domain_uuid FROM machines WHERE id = ?' "$MACHINE_ID")
    [ "$UUID" != NULL ] || fail "machine has no domain uuid"
    domstate=$(virsh -c qemu:///system domstate "$UUID" 2>&1 || true)
    case "$domstate" in
    *"failed to get domain"*) ;;
    *) fail "domain $UUID still exists: $domstate" ;;
    esac
    note "delete, port release and domain removal"
}

console_check() {
    # $1 machine id. The page must be served, the viewer assets must exist, and
    # the websocket must answer 101 and push a binary frame from VNC.
    local machine_id=$1
    code=$(curl -sS -o "$TMP_DIR/console.html" -w '%{http_code}' -b "$JAR" \
        "$BASE_URL/machines/$machine_id/console")
    [ "$code" = 200 ] || fail "GET console page returned $code"
    code=$(curl -sS -o /dev/null -w '%{http_code}' "$BASE_URL/static/novnc/core/rfb.js")
    [ "$code" = 200 ] || fail "the installed package does not serve noVNC (HTTP $code)"

    "$PYTHON" - "$BASE_URL" "$TMP_DIR/console.html" "$JAR" "$machine_id" <<'PY' \
        || fail "console websocket check failed for machine $machine_id"
import base64
import os
import re
import socket
import sys
from urllib.parse import urlsplit

base_url, page_path, jar_path, machine_id = sys.argv[1:5]
parts = urlsplit(base_url)
if parts.scheme != "http":
    raise SystemExit(f"console check needs an http base url, got {base_url}")
host = parts.hostname or "127.0.0.1"
port = parts.port or 80

# The curl jar is Netscape format; #HttpOnly_ lines are cookies too.
pairs = []
with open(jar_path, encoding="utf-8") as jar:
    for line in jar:
        line = line.rstrip("\n")
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_") :]
        elif line.startswith("#") or not line:
            continue
        fields = line.split("\t")
        if len(fields) >= 7:
            pairs.append(f"{fields[5]}={fields[6]}")
if not pairs:
    raise SystemExit("no cookies in the curl jar")
cookie = "; ".join(pairs)

with open(page_path, encoding="utf-8") as page:
    html = page.read()
match = re.search(r'const token = "([A-Za-z0-9_-]+)";', html)
if match is None:
    raise SystemExit("the console page carries no token")
token = match.group(1)

sock = socket.create_connection((host, port), timeout=15)
key = base64.b64encode(os.urandom(16)).decode()
request = (
    f"GET /machines/{machine_id}/console/ws HTTP/1.1\r\n"
    f"Host: {host}:{port}\r\n"
    "Upgrade: websocket\r\n"
    "Connection: Upgrade\r\n"
    f"Sec-WebSocket-Key: {key}\r\n"
    "Sec-WebSocket-Version: 13\r\n"
    f"Sec-WebSocket-Protocol: binary, labcloud-token.{token}\r\n"
    f"Cookie: {cookie}\r\n"
    "\r\n"
)
sock.sendall(request.encode())

buffer = b""
while b"\r\n\r\n" not in buffer:
    chunk = sock.recv(65536)
    if not chunk:
        raise SystemExit("the websocket closed before the handshake reply")
    buffer += chunk
head, _, buffer = buffer.partition(b"\r\n\r\n")
lines = head.decode("latin-1").split("\r\n")
if " 101 " not in lines[0]:
    raise SystemExit(f"websocket handshake returned {lines[0]!r}")
headers = {}
for line in lines[1:]:
    name, _, value = line.partition(":")
    headers[name.strip().lower()] = value.strip()
if headers.get("sec-websocket-protocol") != "binary":
    raise SystemExit("websocket handshake did not select the binary subprotocol")


def take(count):
    global buffer
    while len(buffer) < count:
        chunk = sock.recv(65536)
        if not chunk:
            raise SystemExit("the websocket closed before the first frame")
        buffer += chunk
    head, buffer = buffer[:count], buffer[count:]
    return head


first = take(2)
opcode = first[0] & 0x0F
length = first[1] & 0x7F
if length == 126:
    length = int.from_bytes(take(2), "big")
elif length == 127:
    length = int.from_bytes(take(8), "big")
payload = take(length) if length else b""
sock.close()
if opcode == 0x8:
    code = int.from_bytes(payload[:2], "big") if len(payload) >= 2 else 0
    raise SystemExit(f"the websocket closed with code {code} instead of streaming VNC")
if opcode != 0x2 or not payload:
    raise SystemExit(f"the websocket sent opcode {opcode}, not a binary VNC frame")
print(f"console websocket 101, first binary frame has {len(payload)} bytes")
PY
    note "console page, noVNC assets and websocket"
}

frame_lit_share() {
    # $1 png path, $2 minimum lit share as a fraction. Prints the share and
    # fails when the frame has that share or less, so 0 means "not black".
    "$PYTHON" - "$1" "$2" <<'PY'
import struct
import sys
import zlib

path, minimum = sys.argv[1], float(sys.argv[2])
with open(path, "rb") as shot:
    data = shot.read()
if not data.startswith(b"\x89PNG\r\n\x1a\n"):
    raise SystemExit(f"{path} is not a PNG")

offset = 8
width = height = depth = colour = None
chunks = []
while offset + 8 <= len(data):
    length, kind = struct.unpack(">I4s", data[offset : offset + 8])
    body = data[offset + 8 : offset + 8 + length]
    offset += 12 + length
    if kind == b"IHDR":
        width, height, depth, colour = struct.unpack(">IIBB", body[:10])
    elif kind == b"IDAT":
        chunks.append(body)
    elif kind == b"IEND":
        break
if width is None or not chunks:
    raise SystemExit(f"{path} has no image data")
if depth != 8 or colour not in (0, 2, 4, 6):
    raise SystemExit(f"{path} uses PNG depth {depth} colour type {colour}")

channels = {0: 1, 2: 3, 4: 2, 6: 4}[colour]
stride = width * channels
raw = zlib.decompress(b"".join(chunks))
previous = bytearray(stride)
position = 0
lit = total = 0
for y in range(height):
    kind = raw[position]
    position += 1
    row = bytearray(raw[position : position + stride])
    position += stride
    if kind == 1:
        for i in range(channels, stride):
            row[i] = (row[i] + row[i - channels]) & 0xFF
    elif kind == 2:
        for i in range(stride):
            row[i] = (row[i] + previous[i]) & 0xFF
    elif kind == 3:
        for i in range(stride):
            left = row[i - channels] if i >= channels else 0
            row[i] = (row[i] + ((left + previous[i]) >> 1)) & 0xFF
    elif kind == 4:
        for i in range(stride):
            left = row[i - channels] if i >= channels else 0
            up = previous[i]
            corner = previous[i - channels] if i >= channels else 0
            guess = left + up - corner
            pa, pb, pc = abs(guess - left), abs(guess - up), abs(guess - corner)
            if pa <= pb and pa <= pc:
                predicted = left
            elif pb <= pc:
                predicted = up
            else:
                predicted = corner
            row[i] = (row[i] + predicted) & 0xFF
    elif kind != 0:
        raise SystemExit(f"{path} uses PNG filter {kind}")
    previous = row
    if y % 2:
        continue
    for x in range(0, width, 2):
        base = x * channels
        if colour == 4:
            value = row[base]
        else:
            value = (row[base] + row[base + 1] + row[base + 2]) // 3
        total += 1
        if value > 16:
            lit += 1

share = lit / total
print(f"frame {path}: {share:.1%} of pixels are lit")
if share <= minimum:
    raise SystemExit(1)
PY
}

headless_frame_check() {
    # A running domain must paint something at all: the RFB greeting alone does
    # not prove the guest reached its console.
    UUID=$(db 'SELECT domain_uuid FROM machines WHERE id = ?' "$MACHINE_ID")
    [ "$UUID" != NULL ] || fail "machine has no domain uuid"
    virsh -c qemu:///system screenshot "$UUID" "$TMP_DIR/headless.png" >/dev/null \
        || fail "virsh screenshot failed for machine $MACHINE_ID"
    frame_lit_share "$TMP_DIR/headless.png" 0 \
        || fail "the console frame is uniformly black"
    note "console frame is painted"
}

wait_for_desktop_frame() {
    # Screenshots start on the black text console; wait until enough pixels are
    # lit to prove lightdm painted the desktop.
    # shortcut: 5% lit bar is not a lightdm probe, upgrade if the wallpaper goes dark
    local deadline
    deadline=$(( $(date +%s) + DESKTOP_SHOT_MAX_S ))
    while :; do
        if virsh -c qemu:///system screenshot "$UUID" "$TMP_DIR/desktop.png" \
            >/dev/null 2>&1 \
            && frame_lit_share "$TMP_DIR/desktop.png" 0.05
        then
            return 0
        fi
        [ "$(date +%s)" -lt "$deadline" ] \
            || fail "desktop frame stayed blank after ${DESKTOP_SHOT_MAX_S}s"
        sleep "$POLL_EVERY_S"
    done
}

umask 077
mkdir -p "$TMP_DIR"
[ -f "$KEY" ] || ssh-keygen -q -t ed25519 -N "" -C labcloud-e2e -f "$KEY"
[ -f "$WRONG_KEY" ] || ssh-keygen -q -t ed25519 -N "" -C labcloud-e2e-wrong -f "$WRONG_KEY"

code=$(curl -sS -o /dev/null -w '%{http_code}' -c "$JAR" -b "$JAR" "$BASE_URL/login")
[ "$code" = 200 ] || fail "GET /login returned $code"

code=$(printf '%s' "$ADMIN_PASSWORD" | curl -sS -o /dev/null -w '%{http_code}' \
    -c "$JAR" -b "$JAR" \
    --data-urlencode "username=$ADMIN_USER" \
    --data-urlencode "password@-" \
    "$BASE_URL/login")
[ "$code" = 303 ] || fail "POST /login returned $code (expected 303)"
note "admin login"

code=$(curl -sS -o "$TMP_DIR/new.html" -w '%{http_code}' -c "$JAR" -b "$JAR" \
    "$BASE_URL/machines/new")
[ "$code" = 200 ] || fail "GET /machines/new returned $code"
CSRF=$(grep -oP 'name="csrf" value="\K[^"]+' "$TMP_DIR/new.html" | head -n1 || true)
[ -n "$CSRF" ] || fail "no CSRF token on /machines/new"

NAME="e2e-$(date +%s)"
create_machine "$NAME" small

PORT=$(grep -oP -- '-p \K[0-9]+' "$TMP_DIR/detail.html" | head -n1 || true)
[ -n "$PORT" ] || fail "detail page shows no SSH port"

console_check "$MACHINE_ID"
headless_frame_check

SSH_OPTS=(-o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=no
    -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10)

guest() {
    timeout 60 ssh -i "$KEY" -p "$PORT" "${SSH_OPTS[@]}" "$ADMIN_USER@127.0.0.1" "$@"
}

guest true || fail "SSH to machine on port $PORT failed"
guest 'test -f /var/lib/labcloud/ready' || fail "guest ready marker is missing"
guest 'df /' >/dev/null || fail "df failed in the guest"
[ "$(guest 'systemctl is-active ssh' || true)" = active ] || fail "sshd is not active in the guest"
note "SSH, ready marker, df and sshd"

hardening=$(guest "sudo -n sshd -T | grep -Ec '^(passwordauthentication no|permitrootlogin (prohibit|without)-password)$'" || true)
[ "$hardening" = 2 ] || fail "sshd -T did not show the hardened SSH settings"
guest "sudo -n ufw status | grep -q 'Status: active'" || fail "ufw is not active in the guest"
[ "$(guest 'systemctl is-enabled unattended-upgrades' || true)" = enabled ] \
    || fail "unattended-upgrades is not enabled in the guest"
note "guest hardening (sshd, ufw, unattended-upgrades)"

DISK_FILE=/var/tmp/labcloud-e2e-fill
DISK_DF=$(guest 'df -Pm /') || fail "df failed in the guest"
read -r TOTAL_MB USED_MB AVAIL_MB <<< "$(awk 'NR==2 {print $2, $3, $4}' <<< "$DISK_DF")"
TARGET_MB=$(( TOTAL_MB * 88 / 100 - USED_MB ))
if [ "$TARGET_MB" -ge "$AVAIL_MB" ]; then
    TARGET_MB=$(( AVAIL_MB - 128 ))
fi
[ "$TARGET_MB" -gt 0 ] || fail "guest root filesystem has no room for a disk alert"
DISK_START=$(date +%s)
guest "sudo -n fallocate -l ${TARGET_MB}M $DISK_FILE" \
    || guest "sudo -n dd if=/dev/zero of=$DISK_FILE bs=1M count=$TARGET_MB status=none" \
    || fail "cannot fill the guest root filesystem"
wait_for_alert disk firing
wait_for_telegram "$DISK_START" "disk firing"
guest "sudo -n rm -f $DISK_FILE"
DISK_CLEAR=$(date +%s)
wait_for_alert disk resolved
wait_for_telegram "$DISK_CLEAR" "disk resolved"
note "disk alert fired and resolved"

# A dead sshd is observed as the reachable alert: the poller reaches the guest
# over SSH. Schedule the restart from inside the guest before stopping it, so
# the e2e does not need the channel it just closed. Keep sshd down for longer
# than one poller pass, otherwise the next probe may see it already recovered.
SSH_START=$(date +%s)
guest "sudo -n systemd-run --on-active=$ssh_restart_after_s --unit=e2e-restart-ssh systemctl start ssh" \
    || fail "cannot schedule the ssh restart in the guest"
guest 'sudo -n systemctl stop ssh.socket ssh.service 2>/dev/null || sudo -n systemctl stop ssh' \
    || fail "cannot stop ssh in the guest"
wait_for_alert reachable firing
wait_for_telegram "$SSH_START" "reachable firing"
SSH_CLEAR=$(date +%s)
wait_for_alert reachable resolved
wait_for_telegram "$SSH_CLEAR" "reachable resolved"
note "dead-service alert fired and resolved"

FAIL_START=$(date +%s)
for _ in 1 2 3 4 5; do
    timeout 20 ssh -i "$WRONG_KEY" -p "$PORT" "${SSH_OPTS[@]}" \
        -o PreferredAuthentications=publickey "$ADMIN_USER@127.0.0.1" true \
        >/dev/null 2>&1 || true
done

deadline=$(( $(date +%s) + ALERT_POLL_MAX_S ))
while :; do
    firing=$(db 'SELECT COUNT(*) FROM alerts WHERE machine_id = ? AND "check" = ? AND state = ?' \
        "$MACHINE_ID" auth firing)
    [ "$firing" -gt 0 ] && break
    [ "$(date +%s)" -lt "$deadline" ] || fail "no firing auth alert after ${ALERT_POLL_MAX_S}s"
    sleep "$POLL_EVERY_S"
done
note "auth alert firing"
wait_for_telegram "$FAIL_START" "auth firing"

delete_machine

if [ "$(db 'SELECT value FROM app_meta WHERE key = ?' desktop_image_ready)" = 1 ]; then
    create_machine "e2e-desktop-$(date +%s)" desktop
    console_check "$MACHINE_ID"
    UUID=$(db 'SELECT domain_uuid FROM machines WHERE id = ?' "$MACHINE_ID")
    wait_for_desktop_frame
    PORT=$(grep -oP -- '-p \K[0-9]+' "$TMP_DIR/detail.html" | head -n1 || true)
    [ -n "$PORT" ] || fail "desktop detail page shows no SSH port"
    guest 'sudo -n pgrep -u admin -f xfce4-session' >/dev/null \
        || fail "no xfce4-session for admin after the desktop frame check"
    note "desktop console painted the XFCE session and autologin started it"
    delete_machine
else
    desktop_image=$("$PYTHON" -c \
        'from labcloud.config import load_settings; print(load_settings().desktop_base)' \
        2>/dev/null || true)
    if [ -n "$desktop_image" ] && [ -f "$desktop_image" ]; then
        echo "warning: $desktop_image exists but desktop_image_ready is 0;" \
            "the provisioner has not reconciled it yet" >&2
    fi
    echo "skip: the desktop image is not ready (desktop_image_ready is not 1)"
fi

echo "E2E PASS"
