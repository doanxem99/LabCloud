import json
import shlex
import subprocess
import tempfile
from pathlib import Path, PurePosixPath

from labcloud.validate import PORT_RANGE, validate_machine_name, validate_username

DEFAULT_READY_PATH = "/var/lib/labcloud/ready"
SSHD_CONFIG_PATH = "/etc/ssh/sshd_config.d/00-labcloud.conf"
AUTOLOGIN_CONF_PATH = "/etc/systemd/system/getty@tty1.service.d/autologin.conf"
SSH_PORT = 22


def _q(value: str) -> str:
    # JSON strings are valid YAML double-quoted scalars, so no value can inject structure.
    return json.dumps(value)


def render_user_data(
    *,
    hostname: str,
    ssh_user: str,
    pubkeys: list[str] | None = None,
    pubkey: str | None = None,
    management_pubkey: str,
    ports: list[int],
    ready_path: str = DEFAULT_READY_PATH,
) -> str:
    hostname = validate_machine_name(hostname)
    ssh_user = validate_username(ssh_user)
    key_list = list(pubkeys) if pubkeys is not None else ([pubkey] if pubkey else [])
    if not key_list:
        raise ValueError("at least one SSH public key is required")
    authorized_keys = ", ".join(_q(k) for k in [*key_list, management_pubkey])
    open_ports = [SSH_PORT]
    for port in ports:
        if not isinstance(port, int) or not PORT_RANGE[0] <= port <= PORT_RANGE[1]:
            raise ValueError(f"invalid port: {port!r}")
        if port not in open_ports:
            open_ports.append(port)
    lib_dir = str(PurePosixPath(ready_path).parent)

    lines = [
        "#cloud-config",
        "# Hardening: ufw, key-only SSH, unattended-upgrades. No package install at boot.",
        "",
        f"hostname: {_q(hostname)}",
        "preserve_hostname: false",
        "manage_etc_hosts: true",
        "",
        "groups:",
        "  - labcloud-users",
        "users:",
        f"  - name: {_q(ssh_user)}",
        '    primary_group: "labcloud-users"',
        "    groups: [sudo, systemd-journal]",
        "    sudo: ALL=(ALL) NOPASSWD:ALL",
        "    shell: /bin/bash",
        "    lock_passwd: true",
        f"    ssh_authorized_keys: [{authorized_keys}]",
        "",
        "ssh_pwauth: false",
        "disable_root: true",
        "",
        "write_files:",
        f"  - path: {SSHD_CONFIG_PATH}",
        "    permissions: '0644'",
        "    content: |",
        "      PasswordAuthentication no",
        "      KbdInteractiveAuthentication no",
        "      PermitRootLogin prohibit-password",
        "      PubkeyAuthentication yes",
        f"  - path: {AUTOLOGIN_CONF_PATH}",
        "    permissions: '0644'",
        "    content: |",
        "      [Service]",
        "      ExecStart=",
        f"      ExecStart=-/sbin/agetty --autologin {ssh_user} --noclear %I $TERM",
        "",
        "runcmd:",
        # Fail cloud-init loudly on any failed hardening step instead of reaching the ready marker.
        "  - set -e",
        "  - command -v ufw unattended-upgrade",
        f"  - mkdir -p {shlex.quote(lib_dir)}",
        "  - ufw default deny incoming",
        "  - ufw default allow outgoing",
    ]
    lines += [f"  - ufw allow {port}/tcp" for port in open_ports]
    lines += [
        "  - ufw --force enable",
        "  - systemctl reload ssh || systemctl restart ssh",
        "  - systemctl daemon-reload",
        "  - systemctl enable --now unattended-upgrades",
        # Verify the effective sshd config; under set -e a miss blocks the ready marker.
        "  - sshd -T | grep -qx 'passwordauthentication no'",
        # Last: the poller treats this marker as "boot finished".
        f"  - touch {shlex.quote(ready_path)}",
    ]
    return "\n".join(lines) + "\n"


def render_meta_data(*, instance_id: str, hostname: str) -> str:
    hostname = validate_machine_name(hostname)
    return f"instance-id: {_q(instance_id)}\nlocal-hostname: {_q(hostname)}\n"


def build_seed_iso(user_data: str, meta_data: str, out_path: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        user_data_file = Path(tmp) / "user-data"
        meta_data_file = Path(tmp) / "meta-data"
        user_data_file.write_text(user_data, encoding="utf-8")
        meta_data_file.write_text(meta_data, encoding="utf-8")
        subprocess.run(
            [
                "genisoimage",
                "-output",
                str(out_path),
                "-volid",
                "cidata",
                "-joliet",
                "-rock",
                str(user_data_file),
                str(meta_data_file),
            ],
            check=True,
        )
