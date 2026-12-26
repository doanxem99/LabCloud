import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "scripts" / "install.sh"
README = ROOT / "README.md"


def install_text():
    return INSTALL.read_text(encoding="utf-8")


def readme_text():
    return README.read_text(encoding="utf-8")


def test_installer_never_replaces_existing_base_image():
    text = install_text()
    assert not re.search(r"rm\s+-[^\n]*\s\"?\$IMAGE_NAME\"?(?:\s|$)", text)
    assert re.search(r'if \[ -f "\$IMAGE_NAME" \]; then', text)
    assert 'mv "$IMAGE_NAME.part" "$IMAGE_NAME"' in text
    move_at = text.index('mv "$IMAGE_NAME.part" "$IMAGE_NAME"')
    verify_at = text.index('sha256sum "$IMAGE_NAME.part"')
    assert verify_at < move_at
    assert "SHA256SUMS" in text[:move_at]
    assert re.search(
        r'\[ .*"\$ACTUAL_SHA".*"\$EXPECTED_SHA".*\]', text[:move_at]
    ) or "ACTUAL_SHA" in text[:move_at] and "EXPECTED_SHA" in text[:move_at]


def test_installer_images_dir_owned_by_libvirt_qemu():
    text = install_text()
    assert "libvirt-qemu" in text
    assert re.search(
        r'install -d -o libvirt-qemu -g libvirt -m 2770 "\$IMAGES_DIR"', text
    )
    assert not re.search(r'install -d -o "\$ADMIN_USER" -g libvirt.*"\$IMAGES_DIR"', text)


def test_web_toml_generator_copies_quota_and_ssh_without_secrets(tmp_path):
    text = install_text()
    match = re.search(
        r"python3 - \"\$CONFIG\" \"\$WEB_CONFIG\" <<'PY'\n(.*?)\nPY\n", text, re.S
    )
    assert match, "web.toml generator heredoc not found"
    generator = match.group(1)

    config = tmp_path / "config.toml"
    web_config = tmp_path / "web.toml"
    config.write_text(
        """
[db]
path = "/tmp/custom.db"

[web]
session_secret = "session-secret"

[network]
ssh_host = "labcloud.example"
cookie_secure = true

[quota]
ram_budget_mb = 4096
per_user = 3

[ssh]
management_key = "/etc/labcloud/ssh/management_ed25519"
port_start = 2301
port_end = 2399

[telegram]
bot_token = "telegram-token"
chat_id = "12345"
""",
        encoding="utf-8",
    )
    res = subprocess.run(
        [sys.executable, "-c", generator, str(config), str(web_config)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    generated_text = web_config.read_text(encoding="utf-8")
    data = tomllib.loads(generated_text)
    assert data["db"]["path"] == "/tmp/custom.db"
    assert data["web"]["session_secret"] == "session-secret"
    assert data["network"] == {"ssh_host": "labcloud.example", "cookie_secure": True}
    assert data["quota"] == {"ram_budget_mb": 4096, "per_user": 3}
    assert data["ssh"] == {"port_start": 2301, "port_end": 2399}
    assert "management_key" not in generated_text
    assert "management_ed25519" not in generated_text
    assert "telegram" not in generated_text
    assert "telegram-token" not in generated_text
    assert "bot_token" not in generated_text


def test_installer_messages_use_wsl_conf_and_userprofile():
    text = install_text()
    assert "C:\\\\Users\\\\ASUS" not in text
    assert r"%UserProfile%\.wslconfig" in text
    assert "/etc/wsl.conf" in text
    assert "[boot]" in text
    assert "memory=10GB" in text
    assert "memory=9GB" not in text
    assert "instanceIdleTimeout=-1" in text
    assert "wsl --shutdown" in text


def test_readme_wsl_config_split_and_idle_timeout():
    text = readme_text()
    assert r"%UserProfile%\.wslconfig" in text or r"C:\Users\<you>\.wslconfig" in text
    assert "memory=10GB" in text
    assert "memory=9GB" not in text
    assert "instanceIdleTimeout=-1" in text
    assert "/etc/wsl.conf" in text
    assert "wsl --shutdown" in text
    assert re.search(r"\[boot\]\s*\n\s*systemd=true", text)
    assert "Warning" in text or "warning" in text


def test_readme_restore_and_backup_guidance():
    text = readme_text()
    assert "-m 0660" in text
    assert "off-host" in text
    assert "session_secret" in text or "session secret" in text
    assert "Telegram bot token" in text or "Telegram token" in text
    assert "powercfg /setactive SCHEME_CURRENT" in text
    setac_at = text.index("powercfg /setacvalueindex")
    setactive_at = text.index("powercfg /setactive SCHEME_CURRENT")
    assert setactive_at > setac_at


def test_readme_e2e_test_accounts_and_config_rerun_guidance():
    text = readme_text()
    e2e_at = text.index("## End-to-end test")
    e2e_section = text[e2e_at : text.index("## Phase 2", e2e_at)]
    assert "LABCLOUD_ADMIN_PASSWORD" in e2e_section
    assert "sudo" in e2e_section or "root" in e2e_section
    invite_at = text.index("### Invite users")
    invite_section = text[invite_at : text.index("### Backups", invite_at)]
    assert "no delete-user" in invite_section
    assert "Reset password" in invite_section
    config_at = text.index("## Configuration")
    config_section = text[config_at : text.index("## Tests", config_at)]
    assert "[quota]" in config_section
    assert "[ssh]" in config_section
    assert "rerun" in config_section


def test_readme_desktop_rebuild_guidance():
    text = readme_text()
    desktop_at = text.index("## Desktop image")
    desktop_section = text[desktop_at : text.index("## Log in", desktop_at)]
    assert "noble-desktop-v2.qcow2" in desktop_section
    assert "LABCLOUD_DESKTOP_IMAGE" in desktop_section
    assert "[images] desktop" in desktop_section or "[images]\ndesktop" in desktop_section
    assert "old" in desktop_section


def test_gitattributes_enforces_lf():
    attrs = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "* text=auto eol=lf" in attrs


def test_vnc_firewall_nft_rule_and_service():
    nft = (ROOT / "systemd" / "labcloud-vnc.nft").read_text(encoding="utf-8")
    assert "table inet labcloud" in nft
    assert "chain output" in nft
    assert "type filter hook output priority 0; policy accept;" in nft
    assert 'oifname "lo" tcp dport 5900-5999 meta skuid != "labcloud-web" reject' in nft
    unit = (ROOT / "systemd" / "labcloud-firewall.service").read_text(encoding="utf-8")
    assert "Type=oneshot" in unit
    assert "ExecStart=/usr/sbin/nft -f /etc/labcloud/labcloud-vnc.nft" in unit
    assert "RemainAfterExit=yes" in unit
    assert "Before=labcloud-web.service" in unit
    assert "WantedBy=multi-user.target" in unit


def test_installer_installs_and_enables_vnc_firewall():
    text = install_text()
    assert re.search(r"apt-get install -y[^\n]*\bnftables\b|apt-get install -y[\s\S]*?\bnftables\b", text)
    assert '"$REPO_DIR/systemd/labcloud-vnc.nft"' in text
    assert "/etc/labcloud/labcloud-vnc.nft" in text
    assert '"$REPO_DIR/systemd/labcloud-firewall.service"' in text
    assert "systemctl enable" in text and "labcloud-firewall" in text
    enable_at = text.index("systemctl enable")
    firewall_restart = text.index("systemctl restart labcloud-firewall")
    web_restart = text.index("systemctl restart libvirtd", firewall_restart)
    assert enable_at < firewall_restart < web_restart
    assert "labcloud-web" in text[web_restart : web_restart + 200]
