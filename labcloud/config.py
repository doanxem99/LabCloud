import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CONFIG = Path("/etc/labcloud/config.toml")
DEFAULT_DB = Path("/var/lib/labcloud/labcloud.db")
DEFAULT_IMAGES_DIR = Path("/var/lib/libvirt/images/labcloud")
DEFAULT_BASE_IMAGE_NAME = "noble-server-cloudimg-amd64.img"
DEFAULT_DESKTOP_IMAGE_NAME = "noble-desktop.qcow2"
DEFAULT_MANAGEMENT_KEY = Path("/etc/labcloud/ssh/management_ed25519")
DEFAULT_SSH_PORT_START = 2201
DEFAULT_SSH_PORT_END = 2299
DEFAULT_GUEST_RAM_BUDGET_MB = 8192
DEFAULT_PER_USER_LIMIT = 2
DEFAULT_CREATE_TIMEOUT_S = 120
DEFAULT_JOB_POLL_INTERVAL_S = 2
DEFAULT_POLL_INTERVAL_S = 60
DEFAULT_ALERT_REPEAT_S = 6 * 60 * 60


@dataclass
class Settings:
    db_path: Path
    images_dir: Path
    base_image: Path
    desktop_base: Path
    management_key: Path
    session_secret: str
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    ssh_port_start: int = DEFAULT_SSH_PORT_START
    ssh_port_end: int = DEFAULT_SSH_PORT_END
    guest_ram_budget_mb: int = DEFAULT_GUEST_RAM_BUDGET_MB
    per_user_limit: int = DEFAULT_PER_USER_LIMIT
    create_timeout_s: int = DEFAULT_CREATE_TIMEOUT_S
    job_poll_interval_s: int = DEFAULT_JOB_POLL_INTERVAL_S
    poll_interval_s: int = DEFAULT_POLL_INTERVAL_S
    alert_repeat_s: int = DEFAULT_ALERT_REPEAT_S
    ssh_host: str = ""
    cookie_secure: bool = False


def load_settings(path: Path | None = None) -> Settings:
    config_path = (
        Path(path)
        if path is not None
        else Path(os.environ.get("LABCLOUD_CONFIG", DEFAULT_CONFIG))
    )
    data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    db = data.get("db", {})
    images = data.get("images", {})
    ssh = data.get("ssh", {})
    web = data.get("web", {})
    telegram = data.get("telegram", {})
    quota = data.get("quota", {})
    timing = data.get("timing", {})
    network = data.get("network", {})

    secret = web.get("session_secret", "")
    if not secret:
        raise ValueError("web.session_secret is required")

    images_dir = Path(images.get("dir", DEFAULT_IMAGES_DIR))
    return Settings(
        db_path=Path(db.get("path", DEFAULT_DB)),
        images_dir=images_dir,
        base_image=Path(images.get("base", images_dir / DEFAULT_BASE_IMAGE_NAME)),
        desktop_base=Path(images.get("desktop", images_dir / DEFAULT_DESKTOP_IMAGE_NAME)),
        management_key=Path(ssh.get("management_key", DEFAULT_MANAGEMENT_KEY)),
        session_secret=secret,
        telegram_bot_token=telegram.get("bot_token") or None,
        telegram_chat_id=telegram.get("chat_id") or None,
        ssh_port_start=int(ssh.get("port_start", DEFAULT_SSH_PORT_START)),
        ssh_port_end=int(ssh.get("port_end", DEFAULT_SSH_PORT_END)),
        guest_ram_budget_mb=int(quota.get("ram_budget_mb", DEFAULT_GUEST_RAM_BUDGET_MB)),
        per_user_limit=int(quota.get("per_user", DEFAULT_PER_USER_LIMIT)),
        create_timeout_s=int(timing.get("create_timeout_s", DEFAULT_CREATE_TIMEOUT_S)),
        job_poll_interval_s=int(
            timing.get("job_poll_interval_s", DEFAULT_JOB_POLL_INTERVAL_S)
        ),
        poll_interval_s=int(timing.get("poll_interval_s", DEFAULT_POLL_INTERVAL_S)),
        alert_repeat_s=int(timing.get("alert_repeat_s", DEFAULT_ALERT_REPEAT_S)),
        ssh_host=str(network.get("ssh_host", "")).strip(),
        cookie_secure=bool(network.get("cookie_secure", False)),
    )
