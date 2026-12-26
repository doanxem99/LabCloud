import subprocess
from pathlib import Path

import pytest

from labcloud.cloudinit import build_seed_iso, render_meta_data, render_user_data

PUBKEY = "ssh-ed25519 AAAA alice"
MGMT = "ssh-ed25519 BBBB lab"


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


def _user_data(**overrides):
    kwargs = dict(
        hostname="alice-01",
        ssh_user="alice",
        pubkey=PUBKEY,
        management_pubkey=MGMT,
        ports=[22, 443],
    )
    kwargs.update(overrides)
    return render_user_data(**kwargs)


def _runcmd(ud):
    body = ud.split("runcmd:", 1)[1]
    return [line.strip()[2:] for line in body.splitlines() if line.strip().startswith("- ")]


def test_user_data_hardening_and_keys():
    ud = _user_data()
    assert ud.startswith("#cloud-config\n")
    assert "ssh_authorized_keys" in ud and "AAAA alice" in ud and "BBBB lab" in ud
    assert "PasswordAuthentication no" in ud
    assert "PermitRootLogin prohibit-password" in ud
    assert "ufw allow 22/tcp" in ud and "ufw allow 443/tcp" in ud
    assert "ufw --force enable" in ud
    assert "unattended-upgrades" in ud
    assert "systemd-journal" in ud
    assert "/var/lib/labcloud/ready" in ud and "touch /var/lib/labcloud/ready" in ud


def test_user_data_owner_account_and_ssh_policy():
    ud = _user_data()
    assert "  - name: \"alice\"" in ud
    assert "sudo: ALL=(ALL) NOPASSWD:ALL" in ud
    assert "groups: [sudo, systemd-journal]" in ud
    assert "  - labcloud-users" in ud
    assert 'primary_group: "labcloud-users"' in ud
    assert "lock_passwd: true" in ud
    assert "ssh_pwauth: false" in ud
    assert "disable_root: true" in ud
    assert "KbdInteractiveAuthentication no" in ud
    assert "/etc/ssh/sshd_config.d/00-labcloud.conf" in ud
    assert "99-labcloud.conf" not in ud


def test_runcmd_fails_loudly_first_and_marks_ready_last():
    ud = _user_data()
    cmds = _runcmd(ud)
    assert cmds[0] == "set -e"
    assert cmds[1] == "command -v ufw unattended-upgrade"
    assert cmds[-1] == "touch /var/lib/labcloud/ready"
    assert "ufw --force enable" in cmds
    assert "sshd -T | grep -qx 'passwordauthentication no'" in cmds
    assert "systemctl daemon-reload" in cmds
    assert cmds.index("command -v ufw unattended-upgrade") < cmds.index("ufw default deny incoming")
    assert cmds.index("ufw --force enable") < cmds.index("sshd -T | grep -qx 'passwordauthentication no'")
    assert cmds.index("systemctl daemon-reload") < cmds.index(
        "touch /var/lib/labcloud/ready"
    )
    assert cmds.index("sshd -T | grep -qx 'passwordauthentication no'") < cmds.index(
        "touch /var/lib/labcloud/ready"
    )
    assert "systemctl reload ssh || systemctl restart ssh" in cmds
    assert "systemctl reload ssh" not in cmds
    assert not any(cmd.startswith("apt") or "install" in cmd for cmd in cmds)


def test_user_data_configures_tty1_rescue_autologin_and_keeps_ssh_key_only():
    ud = _user_data(ssh_user="alice")
    assert "/etc/systemd/system/getty@tty1.service.d/autologin.conf" in ud
    assert (
        "      [Service]\n"
        "      ExecStart=\n"
        "      ExecStart=-/sbin/agetty --autologin alice --noclear %I $TERM\n"
        in ud
    )
    assert "ssh_pwauth: false" in ud
    assert "PasswordAuthentication no" in ud
    assert "KbdInteractiveAuthentication no" in ud
    assert "autologin alice" in ud


def test_ports_always_include_22_and_are_deduplicated():
    ud = _user_data(ports=[443, 443, 8000])
    assert ud.count("ufw allow 22/tcp") == 1
    assert ud.count("ufw allow 443/tcp") == 1
    assert ud.count("ufw allow 8000/tcp") == 1


def test_user_data_rejects_invalid_port():
    with pytest.raises(ValueError):
        _user_data(ports=[70000])


def test_user_data_quotes_key_comments_so_they_cannot_inject_yaml():
    ud = _user_data(pubkey="ssh-ed25519 AAAA x # not a comment: [1]")
    assert '"ssh-ed25519 AAAA x # not a comment: [1]"' in ud
    assert "ssh_authorized_keys: [ssh-ed25519" not in ud


def test_user_data_rejects_unvalidated_names():
    with pytest.raises(ValueError):
        _user_data(hostname="Bad_Host")
    with pytest.raises(ValueError):
        _user_data(ssh_user="root")


def test_meta_data():
    md = render_meta_data(instance_id="0f1e2d3c", hostname="alice-01")
    assert "instance-id: \"0f1e2d3c\"" in md
    assert "local-hostname: \"alice-01\"" in md


def test_seed_iso_volid(monkeypatch, tmp_path):
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"] = args
        seen["contents"] = {
            "user-data": Path(args[-2]).read_text(encoding="utf-8"),
            "meta-data": Path(args[-1]).read_text(encoding="utf-8"),
        }

    monkeypatch.setattr(subprocess, "run", fake_run)
    out = tmp_path / "seed.iso"
    build_seed_iso("a", "b", out)
    assert seen["args"][0] == "genisoimage"
    assert seen["args"][1] == "-output" and seen["args"][2] == str(out)
    assert "-volid" in seen["args"] and "cidata" in seen["args"]
    assert "-joliet" in seen["args"] and "-rock" in seen["args"]
    assert seen["args"][2] == str(out)
    assert seen["contents"] == {"user-data": "a", "meta-data": "b"}
