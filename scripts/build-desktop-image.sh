#!/usr/bin/env bash
# Build the one-time XFCE desktop image from the pinned Ubuntu cloud base.
# Run as your normal user (member of the libvirt group), never with sudo.
set -euo pipefail

IMAGES_DIR=${LABCLOUD_IMAGES_DIR:-/var/lib/libvirt/images/labcloud}
BASE_IMAGE=${LABCLOUD_BASE_IMAGE:-$IMAGES_DIR/noble-server-cloudimg-amd64.img}
DESKTOP_IMAGE=${LABCLOUD_DESKTOP_IMAGE:-$IMAGES_DIR/noble-desktop.qcow2}
DOMAIN=labcloud-desktop-build
PORT=2299
SSH_USER="admin"
DISK_GB=20
RAM_MB=4096
VCPU=2
READY_PATH=/var/lib/labcloud/ready
BOOT_TIMEOUT_S=600
SHUTDOWN_TIMEOUT_S=180

OVERLAY="$IMAGES_DIR/$DOMAIN.qcow2"
SEED="$IMAGES_DIR/$DOMAIN-seed.iso"
WORK=$(mktemp -d "${TMPDIR:-/tmp}/$DOMAIN.XXXXXX")

fail() {
    echo "error: $*" >&2
    exit 1
}

step() {
    echo "==> $*"
}

ssh_guest() {
    ssh -i "$WORK/build_key" -p "$PORT" \
        -o BatchMode=yes -o StrictHostKeyChecking=no \
        -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR \
        -o ConnectTimeout=5 -o ServerAliveInterval=15 \
        "$SSH_USER@127.0.0.1" "$@"
}

# On any exit: drop the temporary domain, overlay and seed. The finished image
# is renamed into place only at the very end, so it survives a failed run.
cleanup() {
    status=$?
    virsh -c qemu:///system destroy "$DOMAIN" >/dev/null 2>&1 || true
    virsh -c qemu:///system undefine "$DOMAIN" >/dev/null 2>&1 || true
    rm -f "$OVERLAY" "$SEED" "$DESKTOP_IMAGE.tmp"
    rm -rf "$WORK"
    if [ "$status" -ne 0 ]; then
        echo "error: build failed; temporary domain and files removed" >&2
    fi
    exit "$status"
}
trap cleanup EXIT

step "checking prerequisites"
for tool in virsh qemu-img genisoimage ssh ssh-keygen ss; do
    command -v "$tool" >/dev/null 2>&1 || fail "required tool missing: $tool"
done
[ -r "$BASE_IMAGE" ] || fail "base image not found: $BASE_IMAGE"
[ -w "$IMAGES_DIR" ] || fail "no write access to $IMAGES_DIR; run as a user in the libvirt group, not with sudo"
id -nG | tr ' ' '\n' | grep -qx libvirt || fail "current user is not in the libvirt group; run: sudo usermod -aG libvirt \"\$USER\""

if [ -f "$DESKTOP_IMAGE" ]; then
    step "desktop image already exists; leaving it unchanged"
    ls -lh "$DESKTOP_IMAGE"
    exit 0
fi

if virsh -c qemu:///system dominfo "$DOMAIN" >/dev/null 2>&1; then
    step "removing leftovers from an earlier failed run"
    virsh -c qemu:///system destroy "$DOMAIN" >/dev/null 2>&1 || true
    virsh -c qemu:///system undefine "$DOMAIN" >/dev/null 2>&1 || true
fi
rm -f "$OVERLAY" "$SEED" "$DESKTOP_IMAGE.tmp"

if ss -ltnH "sport = :$PORT" | grep -q .; then
    fail "host port $PORT is already in use; stop that process and rerun"
fi

step "creating temporary SSH key and cloud-init seed"
ssh-keygen -q -t ed25519 -N "" -C labcloud-desktop-build -f "$WORK/build_key"
BUILD_PUBKEY=$(cat "$WORK/build_key.pub")
mkdir -p "$WORK/seed"
cat >"$WORK/seed/user-data" <<EOF
#cloud-config
hostname: $DOMAIN
preserve_hostname: false
manage_etc_hosts: true
groups:
  - labcloud-users
users:
  - name: "$SSH_USER"
    primary_group: "labcloud-users"
    groups: [sudo, systemd-journal]
    sudo: ALL=(ALL) NOPASSWD:ALL
    shell: /bin/bash
    lock_passwd: true
    ssh_authorized_keys: ["$BUILD_PUBKEY"]
ssh_pwauth: false
disable_root: true
write_files:
  - path: /etc/ssh/sshd_config.d/00-labcloud.conf
    permissions: '0644'
    content: |
      PasswordAuthentication no
      KbdInteractiveAuthentication no
      PermitRootLogin prohibit-password
      PubkeyAuthentication yes
runcmd:
  - mkdir -p $(dirname "$READY_PATH")
  - systemctl reload ssh || systemctl restart ssh
  - touch $READY_PATH
EOF
printf 'instance-id: %s\nlocal-hostname: %s\n' "$DOMAIN" "$DOMAIN" \
    >"$WORK/seed/meta-data"
genisoimage -quiet -output "$SEED" -volid cidata -joliet -rock \
    "$WORK/seed/user-data" "$WORK/seed/meta-data"

step "creating a ${DISK_GB}G overlay on $BASE_IMAGE"
qemu-img create -q -f qcow2 -b "$BASE_IMAGE" -F qcow2 "$OVERLAY" "${DISK_GB}G"

step "defining temporary domain $DOMAIN"
cat >"$WORK/domain.xml" <<EOF
<domain type='kvm'>
  <name>$DOMAIN</name>
  <memory unit='MiB'>$RAM_MB</memory>
  <vcpu>$VCPU</vcpu>
  <cpu mode='host-passthrough' check='none'/>
  <os>
    <type arch='x86_64'>hvm</type>
    <boot dev='hd'/>
  </os>
  <features>
    <acpi/>
    <apic/>
  </features>
  <devices>
    <disk type='file' device='disk'>
      <driver name='qemu' type='qcow2'/>
      <source file='$OVERLAY'/>
      <target dev='vda' bus='virtio'/>
    </disk>
    <disk type='file' device='cdrom'>
      <driver name='qemu' type='raw'/>
      <source file='$SEED'/>
      <target dev='sda' bus='sata'/>
      <readonly/>
    </disk>
    <interface type='user'>
      <backend type='passt'/>
      <model type='virtio'/>
      <portForward proto='tcp' address='0.0.0.0'>
        <range start='$PORT' to='22'/>
      </portForward>
    </interface>
    <graphics type='vnc' listen='127.0.0.1' autoport='yes'/>
    <serial type='pty'>
      <target port='0'/>
    </serial>
    <console type='pty'>
      <target type='serial' port='0'/>
    </console>
  </devices>
</domain>
EOF
virsh -c qemu:///system define "$WORK/domain.xml" >/dev/null
virsh -c qemu:///system start "$DOMAIN" >/dev/null

step "waiting for $READY_PATH (up to ${BOOT_TIMEOUT_S}s)"
deadline=$((SECONDS + BOOT_TIMEOUT_S))
until ssh_guest "test -f $READY_PATH" >/dev/null 2>&1; do
    [ "$(virsh -c qemu:///system domstate "$DOMAIN" 2>/dev/null)" = "running" ] \
        || fail "temporary domain stopped before cloud-init finished"
    [ "$SECONDS" -lt "$deadline" ] || fail "cloud-init did not finish within ${BOOT_TIMEOUT_S}s"
    sleep 5
done

step "installing XFCE and configuring autologin in the guest"
ssh_guest "sudo bash -s" <<'GUEST'
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y xfce4 xfce4-terminal lightdm dbus-x11

session=xfce
if [ -f /usr/share/xsessions/xfce4.desktop ] && [ ! -f /usr/share/xsessions/xfce.desktop ]; then
    session=xfce4
fi
[ -f "/usr/share/xsessions/$session.desktop" ] \
    || { echo "no XFCE session under /usr/share/xsessions" >&2; ls /usr/share/xsessions >&2; exit 1; }
install -d /etc/lightdm/lightdm.conf.d
cat >/etc/lightdm/lightdm.conf.d/50-labcloud-autologin.conf <<CONF
[Seat:*]
autologin-user=admin
autologin-user-timeout=0
autologin-session=$session
CONF
if getent group nopasswdlogin >/dev/null; then
    usermod -aG nopasswdlogin admin
fi
systemctl enable lightdm >/dev/null 2>&1
systemctl restart lightdm

for _ in $(seq 1 30); do
    pgrep -u admin -f xfce4-session >/dev/null && break
    sleep 2
done
pgrep -u admin -f xfce4-session >/dev/null \
    || {
        echo "lightdm did not start an XFCE session for admin" >&2
        tail -40 /var/log/lightdm/lightdm.log >&2 || true
        tail -40 /var/log/Xorg.0.log >&2 || true
        exit 1
    }
systemctl is-active --quiet lightdm

# Golden image hygiene: next boot must rerun cloud-init with a fresh identity.
# The build seed's ready marker must not ship: each machine writes its own only
# after its cloud-init finishes.
rm -f /var/lib/labcloud/ready
rm -f /home/admin/.ssh/authorized_keys
cloud-init clean --logs --seed
rm -f /etc/ssh/ssh_host_*
: >/etc/machine-id
rm -f /var/lib/dbus/machine-id
sync
GUEST

step "shutting the guest down"
ssh_guest "sudo systemctl poweroff" >/dev/null 2>&1 || true
deadline=$((SECONDS + SHUTDOWN_TIMEOUT_S))
while [ "$(virsh -c qemu:///system domstate "$DOMAIN" 2>/dev/null)" != "shut off" ]; do
    if [ "$SECONDS" -ge "$deadline" ]; then
        virsh -c qemu:///system destroy "$DOMAIN" >/dev/null
        break
    fi
    sleep 3
done

step "converting the overlay to a standalone qcow2"
qemu-img convert -O qcow2 "$OVERLAY" "$DESKTOP_IMAGE.tmp"
chmod 0444 "$DESKTOP_IMAGE.tmp"
mv "$DESKTOP_IMAGE.tmp" "$DESKTOP_IMAGE"

step "desktop image ready"
ls -lh "$DESKTOP_IMAGE"
echo "The Desktop size appears after the provisioner's next reconcile cycle."
