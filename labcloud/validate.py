import re
from dataclasses import dataclass

NAME_RE = re.compile(r"[a-z][a-z0-9-]{1,30}[a-z0-9]")
VCPU_RANGE = (1, 4)
RAM_RANGE = (512, 6144)
DISK_RANGE = (8, 40)
MAX_EXTRA_PORTS = 8
PORT_RANGE = (1, 65535)
RESERVED_USERNAMES = frozenset(
    {
        "root",
        "labcloud",
        "daemon",
        "bin",
        "sys",
        "sync",
        "games",
        "man",
        "mail",
        "news",
        "uucp",
        "proxy",
        "www-data",
        "backup",
        "list",
        "irc",
        "nobody",
    }
)
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class MachineSize:
    vcpu: int
    ram_mb: int
    disk_gb: int


SIZES = {
    "small": MachineSize(vcpu=1, ram_mb=1024, disk_gb=10),
    "medium": MachineSize(vcpu=2, ram_mb=2048, disk_gb=20),
    "large": MachineSize(vcpu=4, ram_mb=4096, disk_gb=40),
    "desktop": MachineSize(vcpu=2, ram_mb=4096, disk_gb=20),
}


def _check_range(label: str, value: int, low: int, high: int) -> None:
    if not low <= value <= high:
        raise ValueError(f"{label} must be between {low} and {high}")


def size_options(desktop_ready: bool = False) -> dict[str, MachineSize]:
    return {
        name: size
        for name, size in SIZES.items()
        if name != "desktop" or desktop_ready
    }


def resolve_size(name: str) -> MachineSize:
    try:
        return SIZES[name]
    except KeyError:
        raise ValueError(f"unknown size: {name}") from None


def _check_port(port: int) -> None:
    _check_range("port", port, *PORT_RANGE)


def validate_dev(
    vcpu: int, ram_mb: int, disk_gb: int, ports: list[int]
) -> MachineSize:
    _check_range("vCPU count", vcpu, *VCPU_RANGE)
    _check_range("RAM (MB)", ram_mb, *RAM_RANGE)
    _check_range("disk (GB)", disk_gb, *DISK_RANGE)
    unique = list(dict.fromkeys(ports))
    if len(unique) > MAX_EXTRA_PORTS:
        raise ValueError(f"at most {MAX_EXTRA_PORTS} extra ports")
    for port in unique:
        _check_port(port)
    return MachineSize(vcpu=vcpu, ram_mb=ram_mb, disk_gb=disk_gb)


def _check_name(name: str) -> str:
    name = name.strip()
    if not NAME_RE.fullmatch(name):
        raise ValueError(
            f"name must match {NAME_RE.pattern} (3-32 chars, lowercase)"
        )
    return name


def validate_machine_name(name: str) -> str:
    return _check_name(name)


MAX_KEY_NAME_LEN = 64


def validate_key_name(name: str) -> str:
    clean = name.strip()
    if not clean or len(clean) > MAX_KEY_NAME_LEN or CONTROL_RE.search(clean):
        raise ValueError(
            f"key name must be 1-{MAX_KEY_NAME_LEN} characters without control characters"
        )
    return clean


def validate_username(name: str) -> str:
    name = _check_name(name)
    if name in RESERVED_USERNAMES:
        raise ValueError(f"username {name!r} is reserved")
    return name


def parse_ports(text: str) -> list[int]:
    ports: list[int] = []
    for chunk in text.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            port = int(chunk)
        except ValueError:
            raise ValueError(f"invalid port: {chunk!r}") from None
        _check_port(port)
        if port not in ports:
            ports.append(port)
    if len(ports) > MAX_EXTRA_PORTS:
        raise ValueError(f"at most {MAX_EXTRA_PORTS} extra ports")
    return ports
