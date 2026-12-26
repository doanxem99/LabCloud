import resource
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from labcloud.cloudinit import DEFAULT_READY_PATH

POLL_INTERVAL_S = 2
MAX_OUTPUT_BYTES = 64 * 1024

# Fixed script, no user input. Each metric prints one KEY=value line.
# A missing or unreadable source prints "unknown" or nothing, never 0.
PROBE_SCRIPT = "\n".join(
    [
        "echo DISK=$(df --output=pcent / 2>/dev/null | tail -1 | tr -dc '0-9')",
        "echo SSHD=$(systemctl is-active ssh 2>/dev/null || true)",
        # Without systemd-journal, journalctl exits 0 yet prints nothing useful.
        "if id -nG | grep -qw systemd-journal"
        " && journalctl -u ssh --since '-10 min' --no-pager -q >/dev/null 2>&1; then "
        "echo FAILS=$(journalctl -u ssh --since '-10 min' --no-pager -q 2>/dev/null"
        " | grep -cE 'Failed publickey|Invalid user"
        "|Connection closed by authenticating user"
        "|Disconnected from authenticating user"
        "|Disconnecting authenticating user"
        "|Connection reset by authenticating user'"
        " || true); "
        "else echo FAILS=unknown; fi",
    ]
)


@dataclass(frozen=True)
class Probe:
    reachable: bool
    disk_pct: int | None = None
    sshd_active: bool | None = None
    failed_logins: int | None = None
    error: str | None = None


def ssh_run(
    key_path: Path, user: str, port: int, command: str, timeout_s: int = 10
) -> tuple[int, str, str]:
    args = [
        "ssh",
        "-i",
        str(key_path),
        "-p",
        str(port),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "ConnectTimeout=3",
        "-o",
        "LogLevel=ERROR",
        f"{user}@127.0.0.1",
        command,
    ]

    def _limit_output() -> None:
        resource.setrlimit(
            resource.RLIMIT_FSIZE, (MAX_OUTPUT_BYTES, MAX_OUTPUT_BYTES)
        )

    with tempfile.TemporaryFile() as out_file, tempfile.TemporaryFile() as err_file:
        try:
            proc = subprocess.run(
                args,
                stdout=out_file,
                stderr=err_file,
                timeout=timeout_s,
                check=False,
                preexec_fn=_limit_output,
            )
        except subprocess.TimeoutExpired:
            return 255, "", f"ssh timed out after {timeout_s}s"
        out_file.seek(0)
        err_file.seek(0)
        out = out_file.read(MAX_OUTPUT_BYTES).decode("utf-8", errors="replace")
        err = err_file.read(MAX_OUTPUT_BYTES).decode("utf-8", errors="replace")
    return proc.returncode, out, err


def wait_ready(key_path: Path, user: str, port: int, timeout_s: int) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = max(1, int(deadline - time.monotonic()))
        rc, _, _ = ssh_run(
            key_path,
            user,
            port,
            f"test -f {DEFAULT_READY_PATH}",
            timeout_s=min(10, remaining),
        )
        if rc == 0:
            return True
        remaining = int(deadline - time.monotonic())
        if remaining <= 0:
            return False
        time.sleep(min(POLL_INTERVAL_S, remaining))


def _int_or_none(value: str | None) -> int | None:
    try:
        return int((value or "").strip())
    except ValueError:
        return None


def probe_machine(
    key_path: Path, user: str, port: int, timeout_s: int = 10
) -> Probe:
    rc, out, err = ssh_run(key_path, user, port, PROBE_SCRIPT, timeout_s=timeout_s)
    if rc != 0:
        return Probe(reachable=False, error=err.strip() or f"ssh exited {rc}")

    values: dict[str, str] = {}
    for line in out.splitlines():
        name, sep, value = line.partition("=")
        if sep:
            values[name.strip()] = value.strip()

    sshd = values.get("SSHD", "")
    if sshd == "active":
        sshd_active = True
    elif sshd in {"inactive", "failed"}:
        sshd_active = False
    else:
        sshd_active = None

    return Probe(
        reachable=True,
        disk_pct=_int_or_none(values.get("DISK")),
        sshd_active=sshd_active,
        failed_logins=_int_or_none(values.get("FAILS")),
    )
